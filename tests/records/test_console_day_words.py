"""AGE-3184: dates on the console read as words, "Sep 3, 2026", never zero-padded or with a zone code (synthetic)."""
import unittest
from datetime import date, datetime, timezone

from campaign_tool.records import console_layout, console_page_asks


class DayWords(unittest.TestCase):
    # Live census 12-15 01:50 (GET only): "The legal deadline passed on Sep 03, 2026", "Estimated due date Nov 09, 2026",
    # and "Mail checked Dec 15, 2026 at 03:05 AM PST". Fails if a leading zero or a zone code comes back.
    def test_day_has_no_leading_zero(self):
        self.assertEqual(console_layout.day(date(2026, 9, 3)), "Sep 3, 2026")
        self.assertEqual(console_layout.day(date(2026, 12, 15)), "Dec 15, 2026")
        self.assertEqual(console_layout.day(date(2026, 12, 1), year=False), "Dec 1")
        self.assertEqual(console_layout.day(datetime(2026, 11, 9, 23, 59, tzinfo=timezone.utc)), "Nov 9, 2026")

    def test_mail_check_time_reads_as_words_without_a_zone_code(self):
        self.assertEqual(console_page_asks._checked("2026-12-15T11:05:00+00:00"), "Mail checked Dec 15, 2026 at 3:05 AM")
        self.assertEqual(console_page_asks._checked("2026-07-01T19:30:00+00:00"), "Mail checked Jul 1, 2026 at 12:30 PM")
        self.assertEqual(console_page_asks._checked("2026-07-02T07:00:00+00:00"), "Mail checked Jul 2, 2026 at 12:00 AM")
        self.assertEqual(console_page_asks._checked("not a time"), "Last mail check unknown")

    def test_scanned_page_day_reads_as_words_in_pacific_time(self):
        self.assertEqual(console_layout.pacific_day("2026-11-02T20:00:00Z"), "Nov 2, 2026")
        self.assertEqual(console_layout.pacific_day("2026-11-03T05:00:00Z"), "Nov 2, 2026")  # still Nov 2 in California
        self.assertIsNone(console_layout.pacific_day("2026-11-02T20:00:00"))  # no zone: the day is not known
        self.assertIsNone(console_layout.pacific_day("not a time"))


if __name__ == "__main__":
    unittest.main()
