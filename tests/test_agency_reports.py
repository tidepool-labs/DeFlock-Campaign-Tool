"""DF0237-02: published ALPR usage reports on record (``profile.reports``), as an organizer transcribed them.

The agency card and page list each report with its own source link and checked date, newest reporting period first;
the "At a glance" table gains a "Latest report" column; data/agencies.json carries the same list. Nothing here says a
report is required, late or missing. Offline, synthetic agencies, titles and URLs only.
"""
import unittest
from datetime import date

from campaign_tool.content import ContentError, _reports

BUILD_DAY = date(2026, 11, 1)
SHERIFF, CEDAR = 0, 1  # indexes in the example's agencies.json: Cedar PD has an agency page, the sheriff has none
LABEL = f"content/agencies.json[{CEDAR}].profile.reports"
REPORT = {"title": "Synthetic ALPR annual report 2025", "kind": "annual_report", "period_start": "2025-01-01",
          "period_end": "2025-12-31", "source_url": "https://example.invalid/cedar/report-2025", "checked_on": "2026-10-21"}
SENTINEL = "Zq-private-sentinel-91"
LIST_ERROR = ": must be a list of 1 to 20 report entries"
SHAPE_ERROR = ": needs title, kind, period_start, period_end, source_url and checked_on, and may add only published_on"
KIND_ERROR = ".kind: choose one of ['annual_report', 'audit_summary', 'usage_statistics', 'surveillance_report', 'other']"
DAY_ERROR = ".{}: must be a real YYYY-MM-DD calendar date"
ORDER_ERROR = ".period_end: must be after period_start"
FUTURE_ERROR = ".checked_on: must not be after the build date"
PUBLISHED_ERROR = ".published_on: must not be after checked_on"
SOURCE_ERRORS = (".source_url: must be an https:// URL", ".source_url: invalid URL host")


def entry(**changes):
    return {**REPORT, **changes}


def is_refused(value, tail, today=BUILD_DAY, label=LABEL):
    try:
        _reports(value, label, today)
    except ContentError as caught:
        return str(caught) == label + tail
    return False


class ReportsTests(unittest.TestCase):

    def assert_refused(self, reports, tail, today=BUILD_DAY, alternatives=None):
        """Refused with exactly ``ITEM``-style text; the message never repeats a submitted value."""
        with self.assertRaises(ContentError) as caught:
            _reports(reports, LABEL, today)
        self.assertIn(str(caught.exception), [LABEL + t for t in (alternatives or (tail,))])
        self.assertNotIn(SENTINEL, str(caught.exception))

    # -- validation ----------------------------------------------------------
    def test_list_shapes_and_exact_keys(self):
        self.assertEqual(len(_reports([REPORT], LABEL, BUILD_DAY)), 1)
        twenty = [entry(title=f"Synthetic report {n}") for n in range(20)]
        self.assertEqual(len(_reports(twenty, LABEL, BUILD_DAY)), 20)
        for bad in ([], None, {}, REPORT, [entry(title=f"Synthetic report {n}") for n in range(21)], "x", 5, True, (REPORT,)):
            with self.subTest(shape=repr(bad)[:40]):
                self.assert_refused(bad, LIST_ERROR)
        for bad in (None, "x", 5, [REPORT], True):
            with self.subTest(entry=bad):
                self.assert_refused([bad], "[0]: expected an object")
        for key in REPORT:
            with self.subTest(missing=key):
                self.assert_refused([{k: v for k, v in REPORT.items() if k != key}], "[0]" + SHAPE_ERROR)
        self.assert_refused([{**REPORT, SENTINEL: "x"}], "[0]" + SHAPE_ERROR)  # an unknown key is never echoed
        self.assert_refused([{**REPORT, "summary": SENTINEL}], "[0]" + SHAPE_ERROR)
        for kind in ("Annual_Report", "annual report", "", None, 5, True, ["annual_report"], {"kind": "other"}, SENTINEL):
            with self.subTest(kind=kind):
                self.assert_refused([entry(kind=kind)], "[0]" + KIND_ERROR)
        for kind in ("annual_report", "audit_summary", "usage_statistics", "surveillance_report", "other"):
            self.assertEqual(_reports([entry(kind=kind)], LABEL, BUILD_DAY)[0]["kind"], kind)
        self.assert_refused([REPORT, entry(kind="bogus")], "[1]" + KIND_ERROR)  # the index names the entry

    def test_dates_and_injected_build_day(self):
        for day in ("2024-02-29", "2000-01-01"):  # a real leap day
            self.assertEqual(_reports([entry(period_start=day)], LABEL, BUILD_DAY)[0]["period_start"], day)
        junk = ("2025-02-29", "2026-02-30", "2026-13-01", "2026-00-10", "0000-01-01", "2026-1-5", "20260101", "2026-01-01T00:00:00",
                "2026-01-01 ", " 2026-01-01", "2026-01-01\n", "２０２６-01-01", "", 20260101, None, True, ["2026-01-01"])
        for key in ("period_start", "period_end", "checked_on"):
            for day in junk:
                with self.subTest(key=key, day=repr(day)):
                    self.assert_refused([entry(**{key: day})], "[0]" + DAY_ERROR.format(key))
        for day in junk:
            with self.subTest(key="published_on", day=repr(day)):
                self.assert_refused([entry(published_on=day)], "[0]" + DAY_ERROR.format("published_on"))
        self.assert_refused([entry(period_start="2025-06-01", period_end="2025-06-01")], "[0]" + ORDER_ERROR)  # same day
        self.assert_refused([entry(period_start="2025-06-02", period_end="2025-06-01")], "[0]" + ORDER_ERROR)  # reversed
        self.assertEqual(len(_reports([entry(period_start="2025-06-01", period_end="2025-06-02")], LABEL, BUILD_DAY)), 1)
        # a period may end after the build date or after publication: the document's stated scope is kept
        self.assertEqual(len(_reports([entry(period_end="2031-12-31", published_on="2026-01-02")], LABEL, BUILD_DAY)), 1)
        self.assertEqual(_reports([entry(checked_on="2026-11-01")], LABEL, BUILD_DAY)[0]["checked_on"], "2026-11-01")  # build day itself
        self.assert_refused([entry(checked_on="2026-11-02")], "[0]" + FUTURE_ERROR)  # the next day, though long past today
        self.assertEqual(_reports([entry(checked_on="2026-11-02")], LABEL, date(2026, 11, 2))[0]["checked_on"], "2026-11-02")
        self.assertEqual(_reports([entry(checked_on="2026-10-21", published_on="2026-10-21")], LABEL, BUILD_DAY)[0]["published_on"],
                         "2026-10-21")
        self.assert_refused([entry(checked_on="2026-10-21", published_on="2026-10-22")], "[0]" + PUBLISHED_ERROR)
        self.assert_refused([entry(published_on="2099-01-01")], "[0]" + PUBLISHED_ERROR)
        self.assertNotIn("published_on", _reports([REPORT], LABEL, BUILD_DAY)[0])  # never inferred
        for url in ("http://example.invalid/x", "https://user@example.invalid/x", "https:///x", "https://", "ftp://example.invalid/x",
                    "example.invalid/x", "https://exa mple.invalid/x", "", None, 5, ["https://a.invalid"]):
            with self.subTest(source=url):
                self.assert_refused([entry(source_url=url)], "[0]", alternatives=["[0]" + t for t in SOURCE_ERRORS])

if __name__ == "__main__":
    unittest.main()
