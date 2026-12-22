"""DF0237-03: organizer-recorded archived copies (``archived_url`` + ``archived_on``) of agency source links.

Five link objects may carry the pair: profile.alpr_policy, profile.contract, each profile.transparency snapshot, each
profile.funding entry and each profile.reports entry. The card and page show ``archived copy (DATE)`` after the source
link and data/agencies.json carries both fields. The tool fetches nothing and submits nothing to an archive.
Offline, synthetic agencies and URLs only.
"""
import copy
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from campaign_tool.content import ContentError, _archive_fields, default_agencies, load_agencies

BUILD_DAY = date(2026, 11, 1)
WAY = "https://web.archive.org/web/20261020120000/https://example.invalid/cedar/doc?a=1&b=2"
PAIR = {"archived_url": WAY, "archived_on": "2026-10-20"}


def pair(url, on="2026-10-20"):
    return {"archived_url": url, "archived_on": on}


def way(stamp, target="https://example.invalid/x"):
    return f"https://web.archive.org/web/{stamp}/{target}"


def refuse_network(*args, **kwargs):
    raise AssertionError("network access attempted")


def refusal(value, today=BUILD_DAY):
    try:
        _archive_fields(value, "L", today)
    except ContentError as caught:
        return str(caught)
    return ""


def profile(**parts):
    """A Cedar PD entry (verified, with a transparency slug) whose profile holds ``parts``."""
    return [{"agency_id": "ca-cedar-police", "slug": "cedar", "name": "Cedar PD", "kind": "police", "verified": True,
             "verification": {"source_url": "https://example.invalid/contact", "checked_on": "2026-01-15"},
             "flock_transparency_slug": "cedar-pd-example", "profile": parts}]


POLICY = {"url": "https://example.invalid/cedar/policy.pdf", "source_url": "https://example.invalid/cedar/found",
          "checked_on": "2026-10-21"}
CONTRACT = {"vendor": "Synthetic vendor", "start": "2025-01-01", "end": "2027-01-01", "renewal_note": "",
            "source_url": "https://example.invalid/cedar/contract", "checked_on": "2026-10-21"}
SNAPSHOT = {"checked_on": "2026-10-21", "source_url": "https://transparency.flocksafety.com/cedar-pd-example", "cameras": 4}
FUNDING = {"kind": "grant", "name": "Synthetic grant", "as_stated_in": "Grant letter",
           "source_url": "https://example.invalid/cedar/grant", "checked_on": "2026-10-21"}
REPORT = {"title": "Synthetic annual report", "kind": "annual_report", "period_start": "2025-01-01",
          "period_end": "2025-12-31", "source_url": "https://example.invalid/cedar/report", "checked_on": "2026-10-21"}


class ArchiveValidationTests(unittest.TestCase):
    def test_pair_shapes_for_every_location(self):
        locations = {"alpr_policy": (POLICY, lambda o: o), "contract": (CONTRACT, lambda o: o),
                     "transparency": (SNAPSHOT, lambda o: [o]), "funding": (FUNDING, lambda o: [o]),
                     "reports": (REPORT, lambda o: [o])}
        for name, (base, wrap) in locations.items():
            def load(**extra):
                return load_agencies(profile(**{name: wrap({**base, **extra})}), "content/agencies.json", BUILD_DAY)[0]
            suffix = "" if name in ("alpr_policy", "contract") else "[0]"
            plain = load()
            self.assertNotIn("archived_url", json.dumps(plain))
            with self.subTest(location=name):
                got = load(**PAIR)
                holder = got["transparency"][0] if name == "transparency" else (
                    got[name][0] if name in ("funding", "reports") else got[name])
                self.assertEqual((holder["archived_url"], holder["archived_on"]), (WAY, "2026-10-20"))
                for bad, field in (({"archived_url": WAY}, "archived_on"), ({"archived_on": "2026-10-20"}, "archived_url")):
                    with self.assertRaises(ContentError) as caught:
                        load(**bad)
                    self.assertIn(f".profile.{name}{suffix}.{field}", str(caught.exception))
                for junk in (None, "", True, 5, ["x"], {"a": 1}):
                    with self.assertRaises(ContentError) as caught:
                        load(archived_url=junk, archived_on="2026-10-20")
                    self.assertIn(f".profile.{name}{suffix}.archived_url", str(caught.exception))
                    with self.assertRaises(ContentError) as caught:
                        load(archived_url=WAY, archived_on=junk)
                    self.assertIn(f".profile.{name}{suffix}.archived_on", str(caught.exception))
        # required sets are unchanged: the pair never stands in for a missing source or date
        with self.assertRaises(ContentError):
            load_agencies(profile(contract={k: v for k, v in CONTRACT.items() if k != "source_url"} | PAIR),
                          "content/agencies.json", BUILD_DAY)
        self.assertIsNone(load_agencies(profile(contract=None), "content/agencies.json", BUILD_DAY)[0]["contract"])

    def test_host_parser_is_exact(self):
        for url in (WAY, "https://archive.ph/AbCd1", "https://archive.today/2026.10.20-120000/https://example.invalid/x",
                    "https://ARCHIVE.PH/AbCd1"):
            self.assertEqual("", refusal(pair(url)), url)
        for url in ("https://web.archive.org.evil.invalid/web/20261020120000/https://example.invalid/x",
                    "https://evilweb.archive.org/web/20261020120000/https://example.invalid/x",
                    "https://sub.archive.ph/AbCd1", "https://archive.is/AbCd1", "https://archive.ph./AbCd1",
                    "https://notarchive.ph/AbCd1", "https://archive.ph.evil.invalid/AbCd1",
                    "https://user@archive.ph/AbCd1", "https://archive.ph:443/AbCd1", "https://archive.ph:99999/AbCd1",
                    "https://archive.ph:/AbCd1", "http://archive.ph/AbCd1", "//archive.ph/AbCd1",
                    "https://archive.ph/ab cd", "https://archive.ph/ab\ncd", "https://archive.ph/ab%2Fcd@x",
                    "https://example.invalid/web/20261020120000/https://example.invalid/x",
                    "https://archive.ph", "https://archive.ph/", "https://archive.ph/?x=1"):
            message = refusal(pair(url))
            with self.subTest(url=url):
                self.assertNotEqual(message, "")
                self.assertTrue(message.startswith("L.archived_url: "), message)
                self.assertNotIn("evil", message)
                self.assertNotIn("AbCd1", message)

    def test_wayback_timestamp_and_target(self):
        for stamp, day in (("20240229000000", "2024-02-29"), ("20261020235959", "2026-10-20"), ("20261020000000", "2026-10-20")):
            self.assertEqual("", refusal(pair(way(stamp), day)), stamp)
        self.assertEqual("", refusal(pair(way("20261020120000", "http://example.invalid:8080/x"))))
        for stamp in ("2026102012000", "202610201200000", "２０２６１０２０１２００００", "20261020120000id_", "2026*",
                      "20261320120000", "20230229120000", "20261032120000", "20261020250000", "20261020126000",
                      "20261020120060", "00000000000000", "latest", "%32026102012000"):
            message = refusal(pair(way(stamp)))
            with self.subTest(stamp=stamp):
                self.assertTrue(message.startswith("L.archived_url: "), message)
        for url in ("https://web.archive.org/web/20261020120000/", "https://web.archive.org/web/20261020120000",
                    "https://web.archive.org/web/20261020120000/example.invalid/x",
                    "https://web.archive.org/web/20261020120000/ftp://example.invalid/x",
                    "https://web.archive.org/web/20261020120000/https:///x",
                    "https://web.archive.org/web/20261020120000/https://user@example.invalid/x",
                    "https://web.archive.org/save/https://example.invalid/x", "https://web.archive.org/"):
            self.assertTrue(str(refusal(pair(url))).startswith("L.archived_url: "), url)
        # the date must be the timestamp's own date, and the error names archived_on, not archived_url
        self.assertEqual(refusal(pair(way("20261020120000"), "2026-10-19")),
                         "L.archived_on: must equal the date of the archived_url timestamp")
        self.assertEqual("", refusal(pair("https://archive.ph/AbCd1", "2020-01-01")))  # other hosts: date supplied by hand

    def test_archive_calendar_uses_build_day(self):
        self.assertEqual("", refusal(pair("https://archive.ph/AbCd1", "2026-11-01")))
        self.assertEqual(refusal(pair("https://archive.ph/AbCd1", "2026-11-02")), "L.archived_on: must not be after the build date")
        self.assertNotEqual("", refusal(pair("https://archive.ph/AbCd1", "2026-11-02"), today=date(2026, 1, 1)))
        self.assertEqual(refusal(pair(way("20261102000000"), "2026-11-02")), "L.archived_on: must not be after the build date")
        for on in ("2026-02-29", "2026-2-1", "20261020", "2026-10-20T00:00", " 2026-10-20", "２０２６-10-20", "2026-10-20\n"):
            self.assertEqual(refusal(pair("https://archive.ph/AbCd1", on)), "L.archived_on: must be a real YYYY-MM-DD calendar date", on)
        self.assertEqual("", refusal(pair("https://archive.ph/AbCd1", "2024-02-29")))
        # no relation to checked_on is invented: older and newer than it are both fine
        for on in ("2026-01-01", "2026-10-30"):
            got = load_agencies(profile(contract={**CONTRACT, **pair("https://archive.ph/AbCd1", on)}), "content/agencies.json", BUILD_DAY)
            self.assertEqual(got[0]["contract"]["archived_on"], on)

    def test_no_fetch_and_input_not_mutated(self):
        source = profile(funding=[{**FUNDING, **PAIR}])
        before = copy.deepcopy(source)
        with mock.patch("urllib.request.urlopen", side_effect=refuse_network), \
                mock.patch("socket.create_connection", side_effect=refuse_network):
            load_agencies(source, "content/agencies.json", BUILD_DAY)
        self.assertEqual(source, before)

    def test_kit_fallback_uses_the_injected_day(self):
        with tempfile.TemporaryDirectory(prefix="synthetic-kit-") as tmp:
            (Path(tmp) / "kit").mkdir()
            entry = profile(contract={**CONTRACT, **pair("https://archive.ph/AbCd1", "2026-11-01")})[0]
            entry.pop("verified"), entry.pop("verification"), entry.pop("flock_transparency_slug")
            (Path(tmp) / "kit" / "agencies.json").write_text(json.dumps([entry]), encoding="utf-8")
            self.assertEqual(default_agencies(tmp, date(2026, 11, 1))[0]["contract"]["archived_on"], "2026-11-01")
            with self.assertRaises(ContentError) as caught:
                default_agencies(tmp, date(2026, 10, 31))
            self.assertIn("kit/agencies.json[0].profile.contract.archived_on", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
