"""load_finding and the campaign's agency list: synthetic documents only, no network."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from campaign_tool.content import ContentError, _https, load_agencies, load_campaign_agencies, load_finding, plain_text, utc_moment

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = REPO_ROOT / "examples" / "fictional-campaign"
SOURCE = {"sha256": "ab" * 32, "locator": "page:1", "title": "Source record", "rule_id": None}
# the document as tools/flock_publish_stage.py sends it
FINDING = {"id": "fnd_0123456789abcdef", "title": "Retention of plate reads", "slug": "retention", "summary": "The record states 30 days.",
           "classification": "information_gap", "confidence": "verified", "event_date": "2026-10-01", "sources": [SOURCE],
           "published_at": "2026-10-30T12:00:00+00:00", "updated_at": None, "corrections": [], "state": "published", "author": "Ada",
           "limitations": ["One record."], "counterevidence": []}


class FindingTests(unittest.TestCase):
    def refused(self, why, **change):
        with self.subTest(change=ascii(change)[:90]), self.assertRaisesRegex(ContentError, why) as caught:
            load_finding({**FINDING, **change}, "f")
        return str(caught.exception)

    def test_the_document_of_the_stage_tool_loads(self):
        for change in ({}, {"agency_id": None}, {"agency_id": "ca-cedar-police"}, {"classification": "documented_fact"},
                       {"limitations": ["x"] * 100, "summary": "x" * 20000}, {"sources": [SOURCE] * 3}):
            with self.subTest(change=sorted(change)):
                load_finding({**FINDING, **change}, "f")

    def test_only_the_keys_of_the_stage_tool_and_all_of_them(self):
        for key in ("agency_response", "also_agency_ids", "body_md", "duty", "exceptions", "private_note", "rule_ids", "rule_version", "updates"):
            self.refused("unknown field.*" + key, **{key: "x"})
        for key in ("page", "quote"):
            self.refused(r"sources\[0\]: unknown field.*" + key, sources=[{**SOURCE, key: 1}])
        for key in FINDING:
            with self.subTest(without=key), self.assertRaisesRegex(ContentError, "missing field.*" + key):
                load_finding({k: v for k, v in FINDING.items() if k != key}, "f")
        for key in SOURCE:
            self.refused(r"sources\[0\]: missing field.*" + key, sources=[{k: v for k, v in SOURCE.items() if k != key}])
        with self.assertRaisesRegex(ContentError, "f: expected an object"):
            load_finding([FINDING], "f")

    def test_every_check_of_a_value_refuses(self):
        for change in ({"state": "staged"}, {"confidence": "likely"}, {"corrections": [{"date": "2026-11-01", "note": "x"}]}, {"updated_at": "2026-11-01T00:00:00Z"}):
            self.refused("expected a first publication", **change)
        for why, key, *values in (("classification: choose", "classification", "confirmed_conflict", "rumour"),
                                  ("slug: must be", "slug", 7, "Bad Slug", "1st", "../x", "a" * 65),
                                  ("slug: '[a-z]+' is reserved", "slug", *"index agencies findings sources meetings about glossary supporters newsletters faq sharing elsewhere events".split()),
                                  ("title: must be plain text", "title", 7, "a<b", "a>b"), ("summary: must be plain text", "summary", "a\u200bb", "x" * 20001),
                                  ("author: must not be empty", "author", "", " \n"),
                                  ("limitations: must be a list", "limitations", "x", ["x"] * 101, ["<b>"], [7]), ("counterevidence: must be a list", "counterevidence", None),
                                  ("sources: a finding needs", "sources", [], {}, None, "x"), (r"sources\[0\]: expected an object", "sources", ["x"]),
                                  (r"sources\[1\].sha256: must be 64", "sources", [SOURCE, {**SOURCE, "sha256": "AB" * 32}], [SOURCE, {**SOURCE, "sha256": None}]),
                                  (r"locator: must be plain", "sources", [{**SOURCE, "locator": "<1>"}]), (r"locator: must not be empty", "sources", [{**SOURCE, "locator": " "}]),
                                  ("published_at: invalid", "published_at", 7, None, "soon"), ("event_date: invalid", "event_date", 7, "January 2026", "2026-02-30"),
                                  ("agency_id: invalid", "agency_id", 7, "", "Cedar")):
            for value in values:
                self.refused(why, **{key: value})

    def test_an_edit_marker_is_refused_wherever_it_stands(self):
        for text in ("[EDIT ME: x]", "see [ edit  me : x]", "[\nEDIT ME: x]", "[EDIT\nME: x]", "[\u00a0Edit\u00a0me: x]"):
            for key, value in (("title", text), ("summary", text), ("author", text), ("limitations", ["x", text]), ("counterevidence", [text]),
                               ("sources", [SOURCE, {**SOURCE, "locator": "page:" + text}]), ("sources", [{**SOURCE, "title": text}])):
                self.refused(r"edit marker left in \['%s'\]" % key, **{key: value})
        load_finding({**FINDING, "summary": "see [EDIT ME"}, "f")

    def test_a_legal_conclusion_in_title_or_summary_is_refused_and_not_repeated(self):
        for text in ("A Violation occurred.", "They violated it.", "Stored ILLEGALLY.", "Acted unlawfully.", "He broke  the\nlaw.", "Criminally negligent.",
                     "\uff49\uff4c\uff4c\uff45\uff47\uff41\uff4c"):
            for key in ("title", "summary"):
                message = self.refused(r"legal conclusion wording in \['%s'\]" % key, **{key: text})
                self.assertNotRegex(message.lower(), "violat|illegal|unlawful|broke|criminal")
        self.refused(r"\['summary', 'title'\]", title="Unlawful", summary="Unlawful")
        for text in ("A violet sign.", "Lawful retention.", "An illegible page.", "The law was cited.", "An inviolate rule.", "broke the lawn"):
            with self.subTest(text=text):
                load_finding({**FINDING, "title": text, "summary": text}, "f")

    def test_plain_text_and_https(self):
        self.assertTrue(plain_text("two\nlines\tand a tab"))
        for bad in ("a\u200bb", "a\u202eb", "a\u2028b", "a\u2029b", "a\x07b", "a<b", None):
            with self.subTest(bad=bad):
                self.assertFalse(plain_text(bad))
        self.assertEqual(_https("https://cedar.example/a?b=1", "u"), "https://cedar.example/a?b=1")
        for bad in (None, "http://cedar.example/", "https://user@cedar.example/", "https:///a", "https://localhost/a", "https://-a.example/"):
            with self.subTest(bad=bad), self.assertRaises(ContentError):
                _https(bad, "u")

    def test_a_time_without_a_zone_is_utc(self):
        self.assertEqual(utc_moment("2026-10-30T12:00:00"), datetime(2026, 10, 30, 12, tzinfo=timezone.utc))


class AgencyListTests(unittest.TestCase):
    ROW = {"agency_id": "ca-cedar-police", "name": "Cedar Police"}

    def load(self, *rows):
        return load_agencies([{**self.ROW, **row} for row in rows], "a")

    def test_the_example_and_every_county_of_the_list_load_as_they_stand(self):
        self.assertEqual([(a["agency_id"], a["slug"]) for a in load_campaign_agencies(EXAMPLE)],
                         [("ca-cedar-county-sheriff", "cedar-county-sheriff"), ("ca-cedar-police", "cedar"), ("ca-cedar-city-council", "cedar-city-council")])
        for county in json.loads((REPO_ROOT / "data/agencies/us-ca.json").read_text(encoding="utf-8"))["counties"]:
            with self.subTest(county=county["name"]):
                self.assertEqual([a["name"] for a in load_agencies(county["agencies"], "a")], [a["name"] for a in county["agencies"]])
        self.assertEqual(self.load({"selected": False}), [])

    def test_a_row_with_every_known_field_loads(self):
        profile = ("vendor status summary cameraCount facts open flags contract contract_check alpr_policy policy_check policy_search transparency funding reports "
                   "pre_implementation_meeting sharing")
        row = {**dict.fromkeys(("kind jurisdiction_name records_url records_email verified sources place_fips flock_transparency_slug muckrock_agency_id notes "
                                "verification asked").split()), "portal": {"vendor": "none", "url": None}, "selected": True, "profile": dict.fromkeys(profile.split())}
        self.assertEqual(self.load(row), [{"agency_id": "ca-cedar-police", "slug": "cedar-police", "name": "Cedar Police"}])

    def test_two_rows_with_one_id_or_slug_are_refused_after_the_cut_too(self):
        long = "ca-" + "a" * 64
        self.assertEqual(self.load({"agency_id": long + "-one"})[0]["slug"], "a" * 64)
        for rows in (({}, {"slug": "other"}), ({"slug": "cedar"}, {"agency_id": "ca-other", "slug": "cedar"}), ({"agency_id": long + "-one"}, {"agency_id": long + "-two"})):
            with self.subTest(rows=rows), self.assertRaisesRegex(ContentError, "duplicate"):
                self.load(*rows)

    def test_every_check_of_a_row_refuses(self):
        for why, row in (("unknown field.*note_to_self", {"note_to_self": "x"}), ("unknown field.*mailing_address", {"mailing_address": ["x", "y"]}),
                         ("portal: unknown field", {"portal": {"vendor": "none", "login": "x"}}), ("profile: unknown field", {"profile": {"county_profile": 1}}),
                         ("name: must be plain text", {"name": "<b>Cedar</b>"}), ("name: must not be empty", {"name": " "}),
                         ("agency_id: invalid", {"agency_id": "Cedar Police"}), ("agency_id: invalid", {"agency_id": 7}), ("slug: must be", {"slug": "Cedar!"})):
            with self.subTest(why=why), self.assertRaisesRegex(ContentError, why):
                self.load(row)
        for why, document in (("missing field.*name", [{"agency_id": "ca-cedar-police"}]), ("missing field.*agency_id", [{"name": "Cedar Police"}]), ("must be a list", {}), ("expected an object", ["x"]),
                              ("must be a list", [{"agency_id": f"ca-a{n}", "name": "A"} for n in range(501)])):
            with self.subTest(why=why), self.assertRaisesRegex(ContentError, why):
                load_agencies(document, "a")

    def test_the_file_is_read_strictly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "content" / "agencies.json"
            path.parent.mkdir()
            self.assertEqual(load_campaign_agencies(tmp), [])
            for data, why in ((b"[" + b" " * 2 * 1024 * 1024 + b"]", "too large"), (b"[", "not valid"), (b'"\xff"', "not valid")):
                path.write_bytes(data)
                with self.subTest(why=why), self.assertRaisesRegex(ContentError, why):
                    load_campaign_agencies(tmp)
            path.rename(path.with_name("real.json"))
            path.symlink_to("real.json")
            with self.assertRaisesRegex(ContentError, "symlinks"):
                load_campaign_agencies(tmp)


if __name__ == "__main__":
    unittest.main()
