"""DF0022-10: organizer-verified regular meeting schedules, agenda-watch prompts and the meetings.html rule line.

Synthetic bodies and URLs only; no network. Run from the repository root:
python3 -B -m unittest tests.test_body_schedules -v
"""
import calendar
import unittest
from datetime import date, timedelta

from campaign_tool import body_schedules
from campaign_tool.body_schedules import load_body_schedules, next_expected_dates, stale
from campaign_tool.content import ContentError

TODAY = date(2026, 11, 4)
BODY = "Synthetic Council"
URL = "https://example.invalid/calendar"


def row(**changes):
    base = {"body": BODY, "weekday": "tuesday", "ordinals": [1, 3], "local_start_time": "18:30",
            "time_zone": "America/Los_Angeles", "source_url": URL, "checked_on": "2026-10-01"}
    base.update(changes)
    return base


def document(*rows):
    return {"schema_version": 1, "schedules": list(rows)}


def staged(starts_at, body=BODY, status="scheduled"):
    return {"body": body, "starts_at": starts_at, "status": status}


class FormatTests(unittest.TestCase):
    def refused(self, value, needle):
        with self.assertRaises(ContentError) as caught:
            load_body_schedules(value, today=TODAY)
        self.assertIn(needle, str(caught.exception))

    def test_valid_rows_are_sorted_by_literal_body_and_ordinals_canonical(self):
        rows = load_body_schedules(document(row(body="b council", ordinals=["last", 3, 1]), row(body="B Council"),
                                            row(body="Zed", checked_on="2026-11-04")), today=TODAY)
        self.assertEqual([r["body"] for r in rows], ["B Council", "Zed", "b council"])
        self.assertEqual(rows[2]["ordinals"], [1, 3, "last"])
        self.assertEqual(load_body_schedules(document(), today=TODAY), [])
        self.assertEqual(load_body_schedules(document(row()), today=TODAY), [row()])  # every field comes back
        self.refused({"schedules": []}, "schema_version")
        self.assertEqual(load_body_schedules(document(row(checked_on="2000-01-01")), today=TODAY)[0]["checked_on"],
                         "2000-01-01")  # an old date is valid (and stale)

    def test_format_refusals_name_field(self):
        label = "body-schedules.json.schedules[0]"
        self.refused(document(row(), row()), f"body-schedules.json: duplicate body {BODY}")
        for weekday in ("Tuesday", "funday", "", 2, None, ["tuesday"]):
            self.refused(document(row(weekday=weekday)), f"{label}.weekday: must be monday through sunday")
        for ordinals in ([], [5], [0], [-1], ["1"], [True], [1.0], [None], [1, 1], ["last", "last"], "1", 1, None,
                         [1, "Last"], [[1]], ["fifth"]):
            self.refused(document(row(ordinals=ordinals)), f"{label}.ordinals: use unique 1, 2, 3, 4 or last")
        for start in ("6:30", "18:30:00", "24:00", "18:60", "18:30Z", "18:30-07:00", "\uff11\uff18:30", 1830, None, "", "18:3"):
            self.refused(document(row(local_start_time=start)), f"{label}.local_start_time")
        self.refused(document(row(time_zone="Nowhere/Land")), f"{label}.time_zone: unknown time zone Nowhere/Land")
        for zone in ("", "../etc/passwd", "/etc/passwd", 5, None, "America/Los_Angeles ", "x" * 80):
            self.refused(document(row(time_zone=zone)), f"{label}.time_zone")
        for url in ("http://example.invalid/x", "https://user@example.invalid/", "javascript:alert(1)", None, 5,
                    "https://example.invalid/" + "a" * 500, "https://"):
            self.refused(document(row(source_url=url)), f"{label}.source_url")
        for checked in ("2026-13-01", "2026-02-30", "2026-1-1", "20261101", "2026-11-01T00:00:00", "", None, 20261101,
                        "２０２６-11-01", "0000-01-01", "2026-11-05"):
            self.refused(document(row(checked_on=checked)), f"{label}.checked_on")
        for body in ("", " Council", "Council ", "Council\nTwo", "Council\tTwo", "<b>Council</b>", 5, None, "x" * 201):
            self.refused(document(row(body=body)), f"{label}.body")
        self.refused(document(row(), row(body="Other", nickname="x")), "body-schedules.json.schedules[1]: unknown field(s) ['nickname']")
        bare = row()
        del bare["time_zone"]
        self.refused(document(bare), "missing field(s) ['time_zone']")
        self.refused(document(row(), "text"), "schedules[1]: expected an object")
        self.refused(document(*[row(body=f"Body {n}") for n in range(101)]), "at most 100")
        self.assertEqual(len(load_body_schedules(document(*[row(body=f"Body {n}") for n in range(100)]), today=TODAY)), 100)
        for version in (2, 0, True, "1", None, 1.0):
            self.refused({"schema_version": version, "schedules": []}, "body-schedules.json.schema_version: must be 1")
        self.refused({"schema_version": 1}, "missing field(s) ['schedules']")
        self.refused({"schema_version": 1, "schedules": [], "extra": 1}, "unknown field(s) ['extra']")
        self.refused({"schema_version": 1, "schedules": {}}, "schedules: must be a list")
        for root in (None, [], "text", 5, [row()]):
            self.refused(root, "body-schedules.json: expected an object")

    def test_future_checked_on_is_judged_against_the_injected_day(self):
        load_body_schedules(document(row(checked_on="2026-11-05")), today=date(2026, 11, 5))
        self.refused(document(row(checked_on="2026-11-05")), "checked_on: 2026-11-05 is in the future")

    def test_without_a_day_checked_on_is_judged_against_today(self):
        today = date.today()
        load_body_schedules(document(row(checked_on=today.isoformat())))
        with self.assertRaisesRegex(ContentError, "is in the future"):
            load_body_schedules(document(row(checked_on=(today + timedelta(days=2)).isoformat())))  # two: midnight may pass


class CalendarTests(unittest.TestCase):
    def dates(self, as_of, ordinals, weekday="tuesday", meetings=(), limit=2, zone="America/Los_Angeles"):
        schedule = load_body_schedules(document(row(weekday=weekday, ordinals=ordinals, time_zone=zone)), today=TODAY)[0]
        return next_expected_dates(schedule, list(meetings), as_of, limit=limit)

    def test_calendar_first_fourth_last_leap_and_year_rollover(self):
        # February: leap 2028 (29 days; Feb 29 is a Tuesday) and 2026 (28 days; fourth Tuesday is also the last).
        self.assertEqual(self.dates(date(2028, 2, 1), [4, "last"]), [date(2028, 2, 22), date(2028, 2, 29)])
        self.assertEqual(self.dates(date(2026, 2, 1), [4, "last"], limit=3), [date(2026, 2, 24), date(2026, 3, 24), date(2026, 3, 31)])
        # four-versus-five-weekday months: March 2026 has five Tuesdays; last is the 31st, never a fifth by arithmetic.
        self.assertEqual(self.dates(date(2026, 3, 1), ["last"], limit=3), [date(2026, 3, 31), date(2026, 4, 28), date(2026, 5, 26)])
        self.assertEqual(self.dates(date(2026, 3, 1), [1, 2, 3, 4], limit=6),
                         [date(2026, 3, 3), date(2026, 3, 10), date(2026, 3, 17), date(2026, 3, 24), date(2026, 4, 7), date(2026, 4, 14)])
        # December to January; today (as_of) is included.
        self.assertEqual(self.dates(date(2026, 12, 20), [1]), [date(2027, 1, 5), date(2027, 2, 2)])
        self.assertEqual(self.dates(date(2026, 12, 29), ["last"]), [date(2026, 12, 29), date(2027, 1, 26)])
        self.assertEqual(self.dates(date(2026, 3, 3), [1, 3]), [date(2026, 3, 3), date(2026, 3, 17)])
        self.assertEqual(self.dates(date(2026, 3, 4), [1, 3]), [date(2026, 3, 17), date(2026, 4, 7)])
        # ordinals given in any order are sorted and de-duplicated by date
        self.assertEqual(self.dates(date(2026, 3, 1), ["last", 4, 1], limit=4),
                         [date(2026, 3, 3), date(2026, 3, 24), date(2026, 3, 31), date(2026, 4, 7)])

    def test_every_weekday_and_ordinal_matches_the_calendar(self):
        for index, weekday in enumerate(body_schedules.WEEKDAYS):
            for ordinal in (1, 2, 3, 4, "last"):
                for year, month in ((2026, 2), (2026, 3), (2028, 2), (2027, 12)):
                    days = [d for d in range(1, calendar.monthrange(year, month)[1] + 1)
                            if date(year, month, d).weekday() == index]
                    want = date(year, month, days[-1] if ordinal == "last" else days[ordinal - 1])
                    self.assertEqual(self.dates(date(year, month, 1), [ordinal], weekday=weekday)[0], want,
                                     (weekday, ordinal, year, month))

    def test_date_max_terminates_without_a_day_scan(self):
        last = date.max
        other = body_schedules.WEEKDAYS[(last.weekday() + 1) % 7]
        self.assertEqual(self.dates(last, [1, 2, 3, 4, "last"], weekday=other), [])
        self.assertEqual(self.dates(last, ["last"], weekday=body_schedules.WEEKDAYS[last.weekday()]), [last])
        found = self.dates(date(9999, 12, 1), [1, 2, 3, 4, "last"], weekday=body_schedules.WEEKDAYS[last.weekday()], limit=50)
        self.assertTrue(found and all(date(9999, 12, 1) <= d <= last for d in found))
        self.assertEqual(found, sorted(set(found)))

    def test_suppression_uses_exact_body_and_local_date(self):
        # 2026-03-03 is the first Tuesday, 2026-03-17 the third.
        free = [date(2026, 3, 3), date(2026, 3, 17)]
        self.assertEqual(self.dates(date(2026, 3, 1), [1, 3]), free)
        # a staged meeting of this body on a candidate date answers it, whatever its time or status; the walk continues
        for status in ("scheduled", "cancelled"):
            self.assertEqual(self.dates(date(2026, 3, 1), [1, 3], meetings=[staged("2026-03-03T18:00:00-08:00", status=status)]),
                             [date(2026, 3, 17), date(2026, 4, 7)])
        # several staged items on one date suppress it once; two unstaged dates are still returned
        twice = [staged("2026-03-03T09:00:00-08:00"), staged("2026-03-03T18:30:00-08:00"), staged("2026-03-17T18:30:00-07:00")]
        self.assertEqual(self.dates(date(2026, 3, 1), [1, 3], meetings=twice), [date(2026, 4, 7), date(2026, 4, 21)])
        # a different body or a different spelling never suppresses
        other = [staged("2026-03-03T18:30:00-08:00", body="Other Council"), staged("2026-03-03T18:30:00-08:00", body="synthetic council"),
                 staged("2026-03-03T18:30:00-08:00", body=BODY + " ")]
        self.assertEqual(self.dates(date(2026, 3, 1), [1, 3], meetings=other), free)
        # the schedule zone decides the local day: 02:00Z on the 4th is 18:00 on the 3rd in Los Angeles
        for starts in ("2026-03-04T02:00:00Z", "2026-03-04T02:00:00+00:00", "2026-03-03T21:00:00-05:00"):
            self.assertEqual(self.dates(date(2026, 3, 1), [1, 3], meetings=[staged(starts)]), [date(2026, 3, 17), date(2026, 4, 7)], starts)
        # ... and a meeting at 00:30 local on the 4th is not on the 3rd
        self.assertEqual(self.dates(date(2026, 3, 1), [1, 3], meetings=[staged("2026-03-04T00:30:00-08:00")]), free)
        self.assertEqual(self.dates(date(2026, 3, 1), [1, 3], meetings=[staged("2026-03-03T23:30:00-08:00")]),
                         [date(2026, 3, 17), date(2026, 4, 7)])
        # the same instant in another zone is another local date
        self.assertEqual(self.dates(date(2026, 3, 1), [1, 3], meetings=[staged("2026-03-04T02:00:00Z")], zone="Pacific/Auckland"), [
            date(2026, 3, 3), date(2026, 3, 17)])

    def test_dst_transitions_use_the_instant_and_iana_zone(self):
        # 2026-03-08 (second Sunday) is the US spring-forward day; 2026-11-01 (first Sunday) the fall-back day.
        sundays = dict(weekday="sunday")
        self.assertEqual(self.dates(date(2026, 3, 1), [2], meetings=[staged("2026-03-08T10:00:00-07:00")], **sundays),
                         [date(2026, 4, 12), date(2026, 5, 10)])
        # 07:30Z on Nov 2 is 23:30 PST on Nov 1 (a UTC-date comparison would miss it)
        self.assertEqual(self.dates(date(2026, 11, 1), [1], meetings=[staged("2026-11-02T07:30:00Z")], **sundays),
                         [date(2026, 12, 6), date(2027, 1, 3)])
        for starts in ("2026-11-01T01:30:00-07:00", "2026-11-01T01:30:00-08:00"):  # both readings of the repeated hour
            self.assertEqual(self.dates(date(2026, 11, 1), [1], meetings=[staged(starts)], **sundays),
                             [date(2026, 12, 6), date(2027, 1, 3)], starts)
        # a nonexistent local time (02:30 on Mar 8) is never materialized: only dates come back
        for day in self.dates(date(2026, 3, 1), [2], **sundays):
            self.assertIs(type(day), date)

    def test_stale_boundary(self):
        def fresh(checked, as_of):
            return not stale(load_body_schedules(document(row(checked_on=checked)), today=as_of)[0], as_of)
        self.assertTrue(fresh("2025-11-04", date(2026, 11, 4)))   # exactly 365 days
        self.assertFalse(fresh("2025-11-03", date(2026, 11, 4)))  # 366
        self.assertTrue(fresh("2026-11-04", date(2026, 11, 4)))
        self.assertTrue(fresh("2027-03-02", date(2028, 3, 1)))    # leap-year span: 365 days across Feb 29
        self.assertFalse(fresh("2027-03-01", date(2028, 3, 1)))   # 366 days
        self.assertTrue(fresh("2024-02-29", date(2025, 2, 28)))
        self.assertFalse(fresh("2024-02-29", date(2025, 3, 1)))


class SpyBytes(bytes):
    """Payload bytes that record whether the reader decoded them."""
    decoded = []

    def decode(self, *args, **kwargs):
        SpyBytes.decoded.append(len(self))
        return super().decode(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()
