"""Synthetic-only register contract and real outputs-stage integration.

No services, mailboxes, CAS bytes, network, real tracker rows or canonical writes.
Local run residue stays under .git; no retained evidence is deleted by tests.
"""
import contextlib
import copy
import csv
from datetime import date, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

from campaign_tool import law
from campaign_tool.records import followup_clock, run_stages
from campaign_tool.records.ledger.migrations import v001
from campaign_tool.records.outcomes import register, timeline
from contextlib import closing

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "outcome_register" / "tracker.csv"
TODAY = "2030-01-12"


def request(rid="r1", agency="a1", ref="FB-01", **values):
    return {"id": rid, "agency_id": agency, "external_ref": ref,
            "submitted_at": "2030-01-01", "determination_due_at": None,
            "determination_at": None, "production_at": None, "status": "open", **values}


def data():
    result = {table: [] for table in register.correspondence.TABLES}
    result["agencies"] = [{"id": "a1", "name": "Fable Bay Police"},
                          {"id": "a2", "name": "Juniper County Sheriff"}]
    result["requests"] = [request(status="partial"), request("r2", ref="FB-02"), request("r3", "a2", status="complete")]
    return result


def original(sha, **values):
    return {"sha256": sha, "bytes": 1, "mime_detected": "application/pdf",
            "preservation_status": "preserved", "role": "record", "scope": "in_scope", **values}


def occurrence(oid, sha, parent=None, **values):
    return {"id": oid, "original_sha256": sha, "kind": "attachment", "source_ref": "synthetic",
            "parent_occurrence_id": parent, "acquired_at": "2030-01-05T10:00:00-08:00",
            "evidence": "{}", **values}


def join(sha, **values):
    return {"id": "j1", "original_sha256": sha, "agency_id": "a1", "request_id": "r1",
            "join_type": "request", "status": "typed", "blocked_reason": None,
            "evidence": json.dumps({"source_sha256": sha, "locator": "message/request reference"}), **values}


class RegisterTests(unittest.TestCase):
    def setUp(self):
        self.rows, self.gaps = register.read_tracker(FIXTURE)
        self.data = data()

    def report(self, **kwargs):
        return register.build_register(self.data, self.rows, as_of=TODAY, **kwargs)

    def test_all_requests_agency_scoped_dedup_and_tracker_only(self):
        report = self.report()
        self.assertEqual(report["request_count"], 4)
        rows = {(r["agency"], r["request_id"]): r for r in report["requests"]}
        self.assertEqual(len(rows), 4)
        first = rows[("Fable Bay Police", "FB-01")]
        self.assertEqual(first["asked"], "ALPR retention policy")
        self.assertEqual(first["missing"], "Sharing list")
        self.assertEqual(first["reported_arrived"], "One policy PDF")
        self.assertEqual(first["production_at"], "2030-01-05")
        self.assertEqual(first["next_action"], "follow up")
        complete = rows[("Juniper County Sheriff", "FB-01")]
        self.assertEqual(complete["next_action"], "nothing")
        self.assertFalse(complete["deadline"]["running"])
        self.assertEqual(complete["fulfillment"], "not_assessed")
        self.assertEqual(len(first["sources"]), 2)
        self.assertEqual(first["sources"][0], {"table": "requests", "id": "r1"})
        self.assertEqual(first["sources"][1]["row"], 2)
        tracker_only = rows[("Quartz Town Clerk", "QT-09")]
        self.assertEqual(tracker_only["submitted_at"], "2030-01-01")
        self.assertEqual(self.gaps, [])

    def test_calendar_ten_plus_fourteen_and_date_boundaries(self):
        row = {"submitted_at": "2030-01-01"}
        for day, state in (("2030-01-10", "running"), ("2030-01-11", "due_today"),
                           ("2030-01-12", "past_due_reminder")):
            with self.subTest(day=day):
                issues = []
                clock = register.deadline(row, register._day(day), issues)
                self.assertEqual(clock["due"], "2030-01-11")
                self.assertEqual(clock["state"], state)
                self.assertTrue(clock["running"])
                self.assertEqual(issues, [])
        clock = register.deadline({**row, "extension": "Yes"}, register._day(TODAY), [])
        self.assertEqual((clock["due"], clock["base_due"], clock["extended_due"]),
                         ("2030-01-25", "2030-01-11", "2030-01-25"))
        self.assertEqual(clock["state"], "running")
        self.assertEqual(self.report()["requests"][1]["next_action"], "wait")

    def test_weekend_last_days_roll_to_monday_for_both_periods(self):
        # Literal dates are independent expectations: Jan 12/26 are Saturdays,
        # Jan 13/27 are Sundays; Jan 14/28 are Mondays.
        for start in ("2030-01-02", "2030-01-03"):
            for extension, due in (("No", "2030-01-14"), ("Yes", "2030-01-28")):
                for offset, state, action in ((-1, "running", "wait"),
                                              (0, "due_today", "follow up"),
                                              (1, "past_due_reminder", "follow up")):
                    with self.subTest(start=start, extension=extension, offset=offset):
                        day = date.fromisoformat(due) + timedelta(days=offset)
                        source = data()
                        source["requests"] = [request(submitted_at=start)]
                        tracker = [{"agency": "a1", "request_id": "FB-01", "asked": "Audit logs",
                                    "extension": extension, "source": {"file": "synthetic.csv", "row": 2}}]
                        row = register.build_register(source, tracker, as_of=day.isoformat())["requests"][0]
                        self.assertEqual(row["deadline"]["base_due"], "2030-01-14")
                        self.assertEqual(row["deadline"]["extended_due"], "2030-01-28")
                        self.assertEqual(row["deadline"]["due"], due)
                        self.assertEqual(row["deadline"]["state"], state)
                        self.assertEqual(row["next_action"], action)
                        self.assertEqual(row["issues"], [])

    def test_listed_holidays_roll_both_periods_like_weekends(self):
        # Contract: a custodian-listed last day moves forward exactly as a weekend does, repeatedly.
        # Start 2029-12-31 -> Thursdays 01-10 / 01-24; start 2030-01-01 -> Fridays 01-11 / 01-25.
        for start, days, base, extended, label in (
                ("2030-01-01", (), "2030-01-11", "2030-01-25", "no list"),
                ("2029-12-31", ("2030-01-10", "2030-01-24"), "2030-01-11", "2030-01-25", "Thursday holiday"),
                ("2030-01-01", ("2030-01-11", "2030-01-25"), "2030-01-14", "2030-01-28", "Friday before a weekend"),
                ("2029-12-31", ("2030-01-10", "2030-01-11", "2030-01-24", "2030-01-25"), "2030-01-14", "2030-01-28",
                 "Thursday and Friday in a row"),
                ("2030-01-01", ("2030-01-14", "2030-01-28"), "2030-01-11", "2030-01-25", "Monday list is not reached")):
            for extension, due in (("No", base), ("Yes", extended)):
                with self.subTest(label=label, extension=extension):
                    source = data()
                    source["requests"] = [request(submitted_at=start)]
                    tracker = [{"agency": "a1", "request_id": "FB-01", "extension": extension,
                                "asked": "Audit logs", "source": {"file": "synthetic.csv", "row": 2}}]
                    kwargs = {"holiday": ("used", frozenset(map(date.fromisoformat, days)), "0123456789ab")} if days else {}
                    states = []
                    for offset in (-1, 0, 1):
                        day = (date.fromisoformat(due) + timedelta(days=offset)).isoformat()
                        out = register.build_register(source, tracker, as_of=day, **kwargs)
                        row = out["requests"][0]
                        states.append(row["deadline"]["state"])
                        self.assertEqual((row["deadline"]["base_due"], row["deadline"]["extended_due"]), (base, extended))
                        self.assertEqual(row["deadline"]["due"], due)
                        self.assertEqual(row["promised"], {"state": "none", "date": None})
                    self.assertEqual(states, ["running", "due_today", "past_due_reminder"])
                    self.assertEqual(("holiday_list" in row, "holiday_list" in out), (bool(days),) * 2)

    def test_receipt_not_send_proxy_and_no_production_deadline(self):
        # Receipt must still drive the clock, but must never supply the submitted date
        # or hide a future submission. The UTC timestamp lands on Jan 1 in Pacific time.
        for sent, expected in (("2030-01-02T01:00:00Z", "2030-01-01"),
                               (None, None), ("2030-02-01", None)):
            with self.subTest(sent=sent):
                self.data["requests"] = [request(received_at="2030-01-03", submitted_at=sent,
                                                 production_at="2030-01-05")]
                row = register.build_register(self.data, as_of=TODAY)["requests"][0]
                self.assertEqual(row["submitted_at"], expected)
                self.assertEqual(row["request_date"], "2030-01-03")
                if sent == "2030-02-01":
                    self.assertEqual(row["next_action"], "clarify")
                    self.assertIsNone(row["deadline"]["due"])
                    continue
                self.assertEqual(row["deadline"]["due"], "2030-01-14")
                self.assertEqual(row["deadline"]["basis"], "recorded_receipt")
                self.assertTrue(row["deadline"]["running"], "production alone never proves determination")
        determined = register.deadline({"submitted_at": "2030-01-01", "determination_at": "2030-01-10"},
                                       register._day(TODAY), [])
        self.assertEqual(determined["state"], "determined")
        self.assertFalse(determined["running"])

    def test_receipt_before_submission_withholds_only_its_determination_clock(self):
        ledger = data()
        ledger["requests"] = []
        tracker = {"agency": "Fable Bay Police", "asked": "Audit logs", "status": "open",
                   "source": {"file": "synthetic.csv", "row": 2}}
        as_of = "2030-01-27"
        settings = followup_clock._off()
        settings["default"]["autonomy"] = "draft"
        # Jan 3 at 07:59 UTC is still Jan 2 in Pacific time; 08:00 is Jan 3.
        for submitted, received, peer in (
                ("2030-01-20", "2030-01-01", "AA"),
                ("2030-01-03", "2030-01-01", "ZZ"),
                ("2030-01-03", "2030-01-03T07:59:00Z", "ZZ")):
            with self.subTest(submitted=submitted, received=received):
                rows = [dict(tracker, request_id="FB", submitted_at=submitted, received_at=received),
                        dict(tracker, request_id=peer, submitted_at="2030-01-03",
                             received_at="2030-01-03T08:00:00Z")]
                before = copy.deepcopy((ledger, rows))
                report = register.build_register(ledger, rows, as_of=as_of)
                self.assertEqual((ledger, rows), before)
                row = next(r for r in report["requests"] if r["request_id"] == "FB")
                self.assertEqual(row["issues"], ["receipt_before_submission"])
                self.assertEqual(row["next_action"], "clarify")
                self.assertEqual(row["submitted_at"], submitted)
                self.assertEqual(row["sources"], [tracker["source"]])
                clock = row["deadline"]
                self.assertEqual((clock["state"], clock["basis"]), ("unknown", "unknown"))
                for field in ("base_due", "extended_due", "due", "running"):
                    self.assertIsNone(clock[field])
                self.assertEqual(clock["legal_timeliness"], "not_assessed")
                history = timeline.build_timeline(report, {"items": []}, [], [], [], run_id="fictional")
                marks = {r["request_id"]: [m["kind"] for m in r["overdue_marks"]] for r in history["requests"]}
                self.assertEqual(marks, {"FB": ["unknown"], peer: ["statutory_date_passed"]})
                proposals = followup_clock.plan(report, settings, [], as_of=as_of)
                self.assertEqual([(p["request_id"], p["kind"]) for p in proposals],
                                 [(peer, "reminder-no-response")])
        clock = register.deadline({**rows[0], "determination_at": "2030-01-05",
                                   "determination_due_at": "2030-01-16"}, date.fromisoformat(as_of), [])
        self.assertEqual((clock["state"], clock["determination_at"], clock["recorded_due"], clock["due"]),
                         ("determined", "2030-01-05", "2030-01-16", None))

    def test_bad_unknown_future_dates_and_extensions_clarify(self):
        for field, value, issue in (("submitted_at", "bad", "invalid_date:submitted_at"),
                                    ("submitted_at", "2030-02-01", "request_date_in_future"),
                                    ("determination_at", "2030-02-01", "determination_date_inconsistent"),
                                    ("extension", "maybe", "extension_unresolved"),
                                    ("determination_due_at", "2030-01-30", "recorded_due_differs_from_computed")):
            with self.subTest(field=field):
                rows = copy.deepcopy(self.rows)
                # Mutate authoritative ledger fields when present; otherwise the tracker field.
                source = copy.deepcopy(self.data)
                if field in source["requests"][0]:
                    source["requests"][0][field] = value
                    rows[0].pop(field, None)
                else:
                    rows[0][field] = value
                result = register.build_register(source, rows, as_of=TODAY)["requests"][0]
                self.assertIn(issue, result["issues"])
                self.assertEqual(result["next_action"], "clarify")
                if field == "submitted_at":
                    self.assertIsNone(result["submitted_at"])
                    # Filtering the new field must not rewrite legacy request_date or its clock.
                    legacy = (None, None, "unknown") if value == "bad" else (
                        "2030-02-01", "2030-02-11", "not_started")
                    self.assertEqual((result["request_date"], result["deadline"]["due"],
                                      result["deadline"]["state"]), legacy)
        self.assertIsNone(register._day("2030-01-01garbage"))
        self.assertEqual(register._day("2030-01-02T01:00:00Z").isoformat(), "2030-01-01")
        self.assertEqual(register._day("1/2/2030").isoformat(), "2030-01-02")

    def test_unknown_scope_is_not_invented_and_conflicts_visible(self):
        no_tracker = register.build_register(self.data, as_of=TODAY)
        self.assertEqual(no_tracker["request_count"], 3)
        for row in no_tracker["requests"]:
            self.assertEqual(row["next_action"], "clarify")
            self.assertIn("Unknown", row["asked"])
            self.assertIn("Unknown", row["withheld"])
            self.assertIn("Unknown", row["missing"])
        self.data["requests"][0]["submitted_at"] = "2029-12-01"
        row = self.report()["requests"][0]
        self.assertIsNone(row["submitted_at"])
        self.assertEqual(row["request_date"], "2029-12-01")
        self.assertEqual(row["deadline"]["base_due"], "2029-12-11")
        self.assertIn("source_conflict:submitted_at", row["issues"])
        self.assertEqual(row["next_action"], "clarify")

    def test_mail_auto_reply_and_attachment_delivery_not_fulfillment(self):
        parent, child = "a" * 64, "b" * 64
        self.data["originals"] = [original(parent, mime_detected="message/rfc822"), original(child)]
        self.data["occurrences"] = [occurrence("mail-1", parent, kind="mail"), occurrence("attachment-1", child, "mail-1")]
        self.data["joins"] = [join(parent)]
        self.data["mail_messages"] = [{"id": "m1", "eml_sha256": parent, "received_at": "2030-01-05T10:00:00-08:00",
                                      "headers": json.dumps({"schema": "verified-eml-headers-v1", "source_original_sha256": parent,
                                                             "parser_defects": [], "fields": [["Subject", "Automatic acknowledgement — request received"]]})}]
        row = self.report()["requests"][0]
        self.assertEqual({d["occurrence_id"] for d in row["arrived"]}, {"mail-1", "attachment-1"})
        mail = next(d for d in row["arrived"] if d["kind"] == "mail")["mail"][0]
        self.assertIn("Automatic", mail["subject"])
        self.assertEqual(row["deadline"]["state"], "past_due_reminder")
        self.assertEqual(row["fulfillment"], "not_assessed")
        # No canonical folder: direction cannot be established, so a person must look.
        self.assertEqual(row["answer_arrived"]["state"], "unknown")
        self.assertIn("arrival_unresolved", row["issues"])
        self.assertEqual(row["next_action"], "clarify")
        self.assertEqual(self.report()["requests"][1]["arrived"], [])

    def arrival_case(self, folder="INBOX", received="2030-01-05T10:00:00-08:00", *, with_attachment=False,
                     determination=None, mail_id="mail-1", **row_values):
        parent, child = "a" * 64, "b" * 64
        self.data["originals"] = [original(parent, mime_detected="message/rfc822"), original(child)]
        self.data["occurrences"] = [occurrence("mail-1", parent, kind="mail")]
        if with_attachment:
            self.data["occurrences"].append(occurrence("attachment-1", child, "mail-1"))
        self.data["joins"] = [join(parent)]
        self.data["mail_messages"] = [{"id": mail_id, "folder": folder, "eml_sha256": parent, "received_at": received,
                                      "headers": "{}"}]
        self.data["requests"][1].update(row_values, determination_at=determination)
        self.data["joins"][0]["request_id"] = "r2"
        return next(r for r in self.report()["requests"] if r["ledger_request_id"] == "r2")

    def test_answer_arrived_states_and_next_action(self):
        none = {"state": "none", "first_arrival": None, "occurrence_ids": []}
        self.data["requests"][1]["determination_at"] = None
        base = [r for r in self.report()["requests"] if r["ledger_request_id"] == "r2"][0]
        self.assertEqual(base["answer_arrived"], none)
        self.assertEqual(base["next_action"], "wait")
        # Delivery before the clock start (2030-01-01 Pacific): ignored.
        row = self.arrival_case(received="2029-12-31T23:00:00-08:00")
        self.assertEqual(row["answer_arrived"], none)
        self.assertEqual(row["next_action"], "wait")
        # On the start day and after it, with offsets and an attachment.
        row = self.arrival_case(received="2030-01-01T23:30:00-08:00", with_attachment=True)
        self.assertEqual(row["answer_arrived"], {"state": "arrived_unrecorded", "first_arrival": "2030-01-02T07:30:00Z",
                                                 "occurrence_ids": ["attachment-1", "mail-1"]})
        self.assertEqual(row["next_action"], "record answer")
        self.assertEqual(row["action_reason"], "An agency reply arrived on 2030-01-01; record the determination, "
                                               "extension or production before any reminder")
        self.assertEqual(row["deadline"]["state"], base["deadline"]["state"])
        self.assertEqual(row["deadline"]["due"], base["deadline"]["due"])
        self.assertEqual(row["promised"], base["promised"])
        self.assertEqual(row["fulfillment"], "not_assessed")
        self.assertEqual(row["issues"], base["issues"])
        row = self.arrival_case("Sandbox.example.invalid/INBOX", received="2030-01-05T10:00:00-08:00")
        self.assertEqual(row["answer_arrived"]["state"], "arrived_unrecorded")
        row = self.arrival_case(received="2030-01-05T10:00:00-08:00")
        self.assertEqual(row["answer_arrived"]["first_arrival"], "2030-01-05T18:00:00Z")
        self.assertIn("2030-01-05;", row["action_reason"])
        # Markdown carries the exact label and date.
        self.assertIn("record answer: An agency reply arrived on 2030-01-05; record the determination",
                      register.markdown(self.report()))

    def test_answer_arrived_recorded_determination_and_sent_copy_do_not_count(self):
        row = self.arrival_case(determination="2030-01-04")
        self.assertEqual(row["answer_arrived"], {"state": "none", "first_arrival": None, "occurrence_ids": []})
        self.assertNotEqual(row["next_action"], "record answer")
        for folder, received in (("[Gmail]/Sent Mail", "2030-01-05T10:00:00-08:00"), ("Sent", None), ("INBOX.Sent Items", "bad")):
            with self.subTest(folder=folder):
                row = self.arrival_case(folder, received, with_attachment=True)
                self.assertEqual(row["answer_arrived"]["state"], "none")
                self.assertNotIn("arrival_unresolved", row["issues"])
                self.assertEqual(row["next_action"], "wait")

    def test_answer_arrived_unresolved_direction_or_time_is_unknown(self):
        cases = {"undated": {"received": None}, "naive time": {"received": "2030-01-05T10:00:00"},
                 "blank folder": {"folder": ""}, "other folder": {"folder": "Archive"},
                 "mail row for another occurrence": {"mail_id": "other"}}
        for name, kwargs in cases.items():
            with self.subTest(name):
                row = self.arrival_case(**kwargs)
                self.assertEqual(row["answer_arrived"], {"state": "unknown", "first_arrival": None, "occurrence_ids": []})
                self.assertEqual(row["issues"].count("arrival_unresolved"), 1)
                self.assertEqual(row["next_action"], "clarify")
        text = register.markdown(self.report())
        self.assertIn("CHECK: arrival_unresolved", text)
        # Equal bytes under a different occurrence cannot supply direction.
        row = self.arrival_case()
        self.data["mail_messages"][0]["id"] = "other"
        self.assertEqual([r for r in self.report()["requests"] if r["ledger_request_id"] == "r2"][0]
                         ["answer_arrived"]["state"], "unknown")
        self.assertEqual(row["answer_arrived"]["state"], "arrived_unrecorded")

    def test_hinted_conflicting_excluded_and_unassigned_delivery_not_used(self):
        sha = "a" * 64
        self.data["originals"] = [original(sha)]
        self.data["occurrences"] = [occurrence("o1", sha)]
        for change in ({"status": "hinted"}, {"agency_id": "a2"}, {"evidence": "null"}):
            with self.subTest(change=change):
                self.data["joins"] = [join(sha, **change)]
                result = self.report()
                self.assertEqual(result["requests"][0]["arrived"], [])
                self.assertEqual(result["unassigned_occurrences"], 1)
                self.assertTrue(result["binding_gaps"])
        self.data["joins"] = [join(sha)]
        self.data["originals"][0]["scope"] = "out_of_scope"
        self.assertEqual(self.report()["requests"][0]["arrived"], [])
        self.data["originals"][0]["scope"] = "in_scope"
        self.data["joins"].append(join(sha, id="j2", request_id="r2"))
        self.assertEqual(self.report()["requests"][0]["arrived"], [])

    def test_tracker_duplicate_conflicts_missing_identity_and_empty(self):
        rows = self.rows + [{**self.rows[0], "asked": "Contradictory scope"}]
        report = register.build_register(self.data, rows, as_of=TODAY)
        self.assertEqual(report["request_count"], 4)
        self.assertIn("source_conflict:asked", report["requests"][0]["issues"])
        self.assertEqual(report["requests"][0]["submitted_at"], "2030-01-01")
        bad = {"agency": "", "request_id": "", "submitted_at": "2030-01-01",
               "source": {"file": "fixture.csv", "row": 99}}
        report = register.build_register(data(), [bad], as_of=TODAY)
        self.assertEqual(report["request_count"], 4)
        self.assertIn("tracker_identity_unresolved", report["requests"][-1]["issues"])
        self.assertIsNone(report["requests"][-1]["submitted_at"])
        empty = {table: [] for table in register.correspondence.TABLES}
        self.assertEqual(register.build_register(empty, as_of=TODAY)["request_count"], 0)

    def test_tracker_closure_wins_over_unclosed_ledger_status_only(self):
        # The ledger keeps the status text copied at import; a later tracker closure must close the request.
        self.data["requests"][1]["status"] = "Awaiting response"
        fb02 = {**self.rows[1], "status": "Closed"}
        rows = {(r["agency"], r["request_id"]): r
                for r in register.build_register(self.data, [self.rows[0], fb02, *self.rows[2:]],
                                                 as_of=TODAY)["requests"]}
        closed = rows[("Fable Bay Police", "FB-02")]
        self.assertEqual(closed["status"], "Closed")
        self.assertNotIn("source_conflict:status", closed["issues"])
        self.assertEqual(closed["next_action"], "nothing")
        # A ledger closure still wins over an open tracker cell, and the conflict stays visible.
        reopened = {**self.rows[2], "status": "open"}
        row = next(r for r in register.build_register(self.data, [reopened], as_of=TODAY)["requests"]
                   if r["agency"] == "Juniper County Sheriff")
        self.assertEqual(row["status"], "complete")
        self.assertIn("source_conflict:status", row["issues"])
        # Tracker rows that disagree cannot close it, in either order; the ledger status stands, conflict visible.
        for order in ([{**fb02, "status": "Awaiting response"}, fb02], [fb02, {**fb02, "status": "open"}]):
            row = next(r for r in register.build_register(self.data, order, as_of=TODAY)["requests"]
                       if r["request_id"] == "FB-02")
            self.assertEqual(row["status"], "Awaiting response")
            self.assertIn("source_conflict:status", row["issues"])
        self.assertEqual(self.data["requests"][1]["status"], "Awaiting response")  # input untouched
        # The disagreement is sticky even when the ledger status is empty: closed, open, closed stays "".
        self.data["requests"][1]["status"] = ""
        row = next(r for r in register.build_register(
            self.data, [fb02, {**fb02, "status": "open"}, fb02], as_of=TODAY)["requests"] if r["request_id"] == "FB-02")
        self.assertEqual(row["status"], "unknown")  # the empty ledger status, as the register shows it
        self.assertIn("source_conflict:status", row["issues"])
        # Without a ledger row a tracker closure is just the tracker's own value (unchanged behaviour).
        only = register.build_register(data(), [{**self.rows[3], "status": "closed"}], as_of=TODAY)
        self.assertEqual(only["requests"][-1]["status"], "closed")

    def test_markdown_escapes_untrusted_text_and_keeps_sources(self):
        self.rows[0]["asked"] = "<script>alert(1)</script>|fake\nrow"
        text = register.markdown(self.report())
        self.assertNotIn("<script>", text)
        self.assertIn("&#124;fake<br>row", text)
        self.assertIn("ledger requests:r1", text)
        self.assertIn("tracker.csv:row 2", text)
        self.assertIn("Unknown", text)
        self.assertIn("not a production deadline", text)

    def test_explicit_clarification_status_and_unknown_clock(self):
        self.data["requests"][1]["status"] = "needs clarification"
        self.rows[1]["status"] = "needs clarification"
        row = self.report()["requests"][1]
        self.assertEqual(row["deadline"]["state"], "running")
        self.assertEqual(row["next_action"], "clarify")
        unknown = register.deadline({}, register._day(TODAY), [])
        self.assertEqual(unknown["state"], "unknown")
        self.assertIsNone(unknown["running"])

    def test_negative_control_detects_broken_deadline_calculation(self):
        # Isolated synthetic mutation of the deciding date arithmetic, not the data.
        with mock.patch.object(register, "timedelta", return_value=timedelta(days=1)):
            wrong = register.deadline({"submitted_at": "2030-01-01"}, register._day(TODAY), [])
            with self.assertRaises(AssertionError):
                self.assertEqual(wrong["base_due"], "2030-01-11")
        good = register.deadline({"submitted_at": "2030-01-01"}, register._day(TODAY), [])
        self.assertEqual(good["base_due"], "2030-01-11")


class PromisedDateTests(unittest.TestCase):
    """REC-AUTO-7: the agency's own promised date, additive to the statutory clock."""

    def build(self, **values):
        tracker = [{"agency": "Fable Bay Police", "request_id": "FB-09", "submitted_at": "2030-01-01",
                    "asked": "Audit logs", "source": {"file": "t.csv", "row": 2}, **values}]
        return register.build_register(data(), tracker, as_of=TODAY)["requests"]

    def promised(self, **values):
        return next(r for r in self.build(**values) if r["request_id"] == "FB-09")

    def test_promise_before_request_start_requires_clarification_not_reminder(self):
        ledger = data()
        ledger["requests"] = [request(submitted_at="2030-01-03")]
        source = {"file": "synthetic.csv", "row": 2}
        tracker = {"agency": "a1", "request_id": "FB-01", "asked": "Audit logs", "source": source,
                   "received_at": "2030-01-04", "determination_at": "2030-01-06"}
        settings = followup_clock._off()
        settings["default"]["autonomy"] = "draft"
        as_of = "2030-01-27"
        for promise, day, early in (("2030-01-02", "2030-01-02", True),
                                    ("2030-01-04T01:00:00Z", "2030-01-03", True),
                                    ("2030-01-05T01:00:00Z", "2030-01-04", False),
                                    ("2030-01-20", "2030-01-20", False)):
            with self.subTest(promise=promise):
                report = register.build_register(ledger, [dict(tracker, promised_at=promise)], as_of=as_of)
                row, = report["requests"]
                self.assertIn(source, row["sources"])
                self.assertEqual(row["request_date"], "2030-01-04")
                self.assertEqual(row["promised"], {"state": "invalid" if early else "passed", "date": day})
                self.assertEqual(row["issues"], ["promised_date_before_request_start"] if early else [])
                self.assertEqual(row["next_action"], "clarify" if early else "follow up")
                self.assertEqual([c["kind"] for c in followup_clock.plan(report, settings, [], as_of=as_of)],
                                 [] if early else ["reminder-promised-date"])

    def test_states_alias_and_markdown_clause(self):
        for text, state in (("2030-01-11", "passed"), ("2030-01-12", "due_today"), ("2030-01-13", "upcoming")):
            self.assertEqual(self.promised(promised_at=text)["promised"], {"state": state, "date": text})
        row = self.promised(promised_at="2030-01-11", production_at="2030-01-11")
        self.assertEqual(row["promised"], {"state": "none", "date": "2030-01-11"})
        self.assertEqual(self.promised()["promised"], {"state": "none", "date": None})
        self.assertEqual(self.promised()["request_date"], "2030-01-01")
        _, tracker_gaps = register.read_tracker(FIXTURE)
        self.assertNotIn("tracker_column_missing:promised_at", tracker_gaps)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.csv"
            path.write_text("Agency,Request ID,Agency Promised Date\nFable Bay Police,FB-09,2030-01-11\n")
            self.assertEqual(register.read_tracker(path)[0][0]["promised_at"], "2030-01-11")
        report = lambda **v: register.build_register(data(), [{"agency": "Fable Bay Police", "request_id": "FB-09",
                                                               "submitted_at": "2030-01-01", "source": {"file": "t", "row": 2}, **v}],
                                                     as_of=TODAY)
        self.assertIn("; promised 2030-01-11 (passed)", register.markdown(report(promised_at="2030-01-11")))
        self.assertNotIn("promised 20", register.markdown(report()))

    def test_determination_date_header_is_the_recorded_determination(self):
        # A tracker that names the column `determination_date` (the SLO pilot's own header) records the agency's
        # determination; it must stop the provisional reminder instead of being dropped as an unmapped column.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.csv"
            path.write_text("request_id,agency,scope,submitted,determination_date,status\r\n"
                            "FB-09,Fable Bay Police,Audit logs,2030-01-01,2030-01-05,Approved\r\n"
                            "FB-10,Fable Bay Police,Audit logs,2030-01-01,see note,Open\r\n")
            rows, gaps = register.read_tracker(path)
        self.assertEqual(gaps, [])
        self.assertEqual([r.get("determination_at") for r in rows], ["2030-01-05", "see note"])
        report = {r["request_id"]: r for r in register.build_register(data(), rows, as_of=TODAY)["requests"]}
        self.assertEqual(report["FB-09"]["deadline"]["state"], "determined")
        self.assertEqual(report["FB-09"]["deadline"]["determination_at"], "2030-01-05")
        # Free text is not a date: the reminder keeps running and the row says why.
        self.assertEqual(report["FB-10"]["deadline"]["state"], "past_due_reminder")
        self.assertIn("invalid_date:determination_at", report["FB-10"]["issues"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.csv"
            path.write_text("Agency,Request ID,Determination Date,determination_date\nA,B,2030-01-05,2030-01-05\n")
            with self.assertRaisesRegex(ValueError, "tracker_column_ambiguous:determination_at"):
                register.read_tracker(path)

    def test_invalid_date_is_a_register_issue(self):
        row = self.promised(promised_at="soon")
        self.assertEqual(row["promised"], {"state": "invalid", "date": None})
        self.assertIn("invalid_date:promised_at", row["issues"])


class ProductionChronologyTests(unittest.TestCase):
    """RF0834-1: a production date is completed-event evidence only when usable and consistent."""

    def one(self, tracker_only=True, **values):
        tracker = [{"agency": "Fable Bay Police", "request_id": "FB-09", "submitted_at": "2030-01-01",
                    "asked": "Audit logs", "source": {"file": "t.csv", "row": 2}, **values}]
        rows = register.build_register(data(), tracker, as_of=TODAY)["requests"]
        return next(r for r in rows if r["request_id"] == "FB-09")

    def test_production_chronology_future_and_before_request_are_issues(self):
        for production in ("2030-01-13", "2029-12-31"):
            for extra in ({}, {"promised_at": "2030-01-05"}, {"promised_at": "2030-01-05", "determination_at": "2030-01-04"}):
                with self.subTest(production=production, extra=extra):
                    row = self.one(production_at=production, **extra)
                    self.assertIn("production_date_inconsistent", row["issues"])
                    self.assertEqual(row["production_at"], production)  # raw assertion retained
                    self.assertEqual(row["next_action"], "clarify")
                    self.assertEqual(row["sources"], [{"file": "t.csv", "row": 2}])
                    if extra.get("promised_at"):
                        self.assertEqual(row["promised"], {"state": "passed", "date": "2030-01-05"})
                    self.assertEqual(row["fulfillment"], "not_assessed")
        report = register.build_register(data(), [{"agency": "Fable Bay Police", "request_id": "FB-09",
                                                   "submitted_at": "2030-01-01", "production_at": "2030-01-13",
                                                   "source": {"file": "t.csv", "row": 2}}], as_of=TODAY)
        text = register.markdown(report)
        self.assertIn("recorded production: 2030-01-13", text)
        self.assertIn("CHECK: production_date_inconsistent", text)
        # The ledger-backed request is checked the same way.
        for production in ("2030-01-13", "2029-12-31"):
            ledger = data()
            ledger["requests"] = [request(production_at=production, promised_at=None)]
            out = register.build_register(ledger, (), as_of=TODAY)["requests"][0]
            self.assertIn("production_date_inconsistent", out["issues"])
            self.assertEqual(out["production_at"], production)

    def test_production_chronology_inclusive_boundaries_and_unknown_start(self):
        for production in ("2030-01-01", "2030-01-12", "2030-01-03", "2030-01-05", "2030-01-11T20:00:00-08:00"):
            with self.subTest(production=production):
                row = self.one(production_at=production, promised_at="2030-01-05")
                self.assertNotIn("production_date_inconsistent", row["issues"])
                self.assertFalse([i for i in row["issues"] if i.startswith("invalid_date")])
        self.assertEqual(self.one(production_at="2030-01-05", promised_at="2030-01-05")["promised"],
                         {"state": "none", "date": "2030-01-05"})
        # Valid production before the promised date does not satisfy it.
        self.assertEqual(self.one(production_at="2030-01-03", promised_at="2030-01-05")["promised"],
                         {"state": "passed", "date": "2030-01-05"})
        # An aware timestamp crosses into the next Pacific day only in UTC: Jan 13 04:00Z is Jan 12 Pacific.
        self.assertNotIn("production_date_inconsistent",
                         self.one(production_at="2030-01-13T04:00:00Z")["issues"])
        self.assertIn("production_date_inconsistent", self.one(production_at="2030-01-13T09:00:00Z")["issues"])
        self.assertIn("invalid_date:production_at", self.one(production_at="2030-02-30")["issues"])
        self.assertIn("invalid_date:production_at", self.one(production_at="soon")["issues"])
        self.assertEqual(register.production_admission("", date(2030, 1, 12), None), (None, None))
        self.assertEqual(register.production_admission(None, date(2030, 1, 12), None), (None, None))
        self.assertEqual(register.production_admission("2024-02-29", date(2030, 1, 12), None),
                         (date(2024, 2, 29), None))
        self.assertEqual(register.production_admission("1999-01-01", date(2030, 1, 12), None),
                         (date(1999, 1, 1), None))  # no start, no invented lower bound
        self.assertEqual(register.production_admission("1999-01-01", date(2030, 1, 12), date(2030, 1, 1)),
                         (None, "production_date_inconsistent"))
        self.assertEqual(register.production_admission("2030-01-12", date(2030, 1, 12), date(2030, 1, 12)),
                         (date(2030, 1, 12), None))
        # Direct calls keep working for the existing helpers.
        issues = []
        self.assertEqual(register.promised({"promised_at": "2030-01-05", "production_at": "2030-01-20"},
                                           date(2030, 1, 12), issues)["state"], "passed")
        self.assertEqual(issues, ["production_date_inconsistent"])


class RegisterIntegrationTests(unittest.TestCase):
    def setUp(self):
        # A normal clone has a .git directory. CI worktrees may use their admitted TMPDIR.
        root = REPO / ".git" / "outcome-register-evidence" / "tests" if (REPO / ".git").is_dir() else Path(tempfile.gettempdir())
        root.mkdir(parents=True, exist_ok=True)
        self.project = Path(tempfile.mkdtemp(prefix="register-", dir=root))
        self.processing = self.project / "processing-v1"
        self.processing.mkdir()
        self.ledger = self.processing / "ledger.sqlite"
        with closing(sqlite3.connect(self.ledger)) as con, con:
            con.executescript(v001.SQL)
            con.execute("INSERT INTO agencies(id,name) VALUES('a1','Fable Bay Police')")
            con.execute("INSERT INTO requests(id,agency_id,external_ref,submitted_at,status) VALUES('r1','a1','FB-01','2030-01-01','open')")
        self.tracker = self.project / "MASTER-REQUEST-TRACKER.csv"
        self.tracker.write_bytes(FIXTURE.read_bytes())
        portal = self.project / "portal-queue-v1"
        portal.mkdir()
        with closing(sqlite3.connect(portal / "portal.sqlite")) as con, con:
            con.execute("CREATE TABLE portal_items(id TEXT)")

    @mock.patch("campaign_tool.records.followup_engine.run", new=lambda *args, **kwargs: None)  # needs full engine inputs; covered in test_outputs_followup_engine
    def test_actual_outputs_stage_writes_both_files_and_preserves_counts(self):
        # The extract stage's per-run list (input to the DOC-2 text-state pair).
        (self.processing / "runs").mkdir(mode=0o700)
        (self.processing / "runs" / "extract-synthetic-run.json").write_text(json.dumps(
            {"schema": "records-extract-outcomes-v1", "run_id": "synthetic-run", "documents": []}))
        before = self.ledger.read_bytes()
        entries = set(self.processing.iterdir())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_stages.main(["outputs", "--project", str(self.project), "--run-id", "synthetic-run"])
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["counts"], {"input": 1, "output": 1, "failed": 0, "skipped": 0})
        self.assertNotIn("Fable", out.getvalue())
        directory = self.project / "run-outputs" / "synthetic-run"
        report = json.loads((directory / "CURRENT-REQUEST-REGISTER.json").read_text())
        self.assertEqual(report["request_count"], 4)
        self.assertEqual((directory / "CURRENT-REQUEST-REGISTER.md").read_text(), register.markdown(report))
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for path in directory.iterdir():
            # REC-AUTO-3: the outcomes directory is 0700; every file stays 0600.
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.name == "outcomes" else 0o600)
        snapshot = json.loads((self.project / "run-outputs" / "synthetic-run.json").read_text())
        self.assertEqual(snapshot["mail_messages"], 0)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(set(self.processing.iterdir()), entries)

    def test_bad_tracker_warns_without_suppressing_existing_snapshot(self):
        for index, text in enumerate((
                "Agency,Request ID,Status,Request Status\nSecret Agency,S-01,open,open\n",
                "Agency,Request ID\nSecret Agency,S-01,extra\n",
                "Agency,Request ID\nSecret Agency\n",
                "Agency,Agency,Request ID\nSecret Agency,A,S-01\n",
                "Agency,Request ID\n\"unclosed",
                "Agency,Request ID\nSecret Agency,\xff\n")):
            with self.subTest(index=index):
                self.tracker.write_bytes(text.encode("latin-1"))
                self.assert_register_warning(f"bad-tracker-{index}")

    def assert_register_warning(self, run_id):
        before = self.ledger.read_bytes()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_stages.main(["outputs", "--project", str(self.project), "--run-id", run_id])
        line = json.loads(out.getvalue())
        snapshot_path = self.project / "run-outputs" / f"{run_id}.json"
        self.assertTrue(snapshot_path.is_file(), "register errors must not suppress the counts snapshot")
        self.assertEqual(json.loads(snapshot_path.read_text()), {
            "snapshot_version": 1, "run_id": run_id, "stage_state": {},
            "mail_messages": 0, "originals": 0, "portal_items": 0, "portal_refusals": 0})
        self.assertEqual(stat.S_IMODE(snapshot_path.stat().st_mode), 0o600)
        self.assertEqual(code, 0)
        self.assertEqual(line["status"], "warn")
        self.assertEqual(line["error_code"], "OUTPUTS_REGISTER_UNAVAILABLE")
        self.assertEqual(line["counts"], {"input": 1, "output": 1, "failed": 0, "skipped": 0})
        self.assertNotIn("Secret", out.getvalue())
        self.assertNotIn(str(self.project), out.getvalue())
        # The per-run directory is shared with fact sheets and comparison; only
        # the register's own pair must be absent after a register failure.
        for name in ("CURRENT-REQUEST-REGISTER.json", "CURRENT-REQUEST-REGISTER.md"):
            self.assertFalse(os.path.lexists(self.project / "run-outputs" / run_id / name))
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_register_read_write_and_unexpected_errors_are_isolated(self):
        for index, error in enumerate((PermissionError("Secret source path"),
                                       ValueError("Secret malformed data"),
                                       RuntimeError("Secret unexpected failure"))):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(register, "read_tracker", side_effect=error):
                    self.assert_register_warning(f"read-error-{index}")
        real_link = os.link

        def register_link(source, target, *args, **kwargs):
            # Fail only the register's own link; comparison also publishes with os.link.
            if "REGISTER" in Path(target).name.upper():
                raise OSError("Secret output path")
            return real_link(source, target, *args, **kwargs)
        with mock.patch.object(register.os, "rename", side_effect=OSError("Secret output path")), \
                mock.patch.object(register.os, "link", side_effect=register_link):
            self.assert_register_warning("write-error")

    def test_register_timeout_preserves_snapshot_but_keeps_timeout_failure(self):
        out = io.StringIO()
        with mock.patch.object(register, "write_for_run", side_effect=run_stages.StageTimeout):
            with contextlib.redirect_stdout(out):
                code = run_stages.main(["outputs", "--project", str(self.project), "--run-id", "timeout"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["error_code"], "STAGE_CONTAINER_TIMEOUT")
        self.assertTrue((self.project / "run-outputs" / "timeout.json").is_file())

    def test_snapshot_write_failure_keeps_original_code_and_skips_register(self):
        out = io.StringIO()
        with mock.patch.object(run_stages.os, "replace", side_effect=OSError("Secret snapshot failure")):
            with mock.patch.object(register, "write_for_run") as write_register:
                with contextlib.redirect_stdout(out):
                    code = run_stages.main(["outputs", "--project", str(self.project), "--run-id", "snapshot-failure"])
                write_register.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["error_code"], "OUTPUTS_WRITE_FAILED")
        self.assertNotIn("Secret", out.getvalue())

    def test_missing_tracker_and_count_only_legacy_schema_are_explicit(self):
        missing, gaps = register.read_tracker(self.project / "absent.csv")
        self.assertEqual((missing, gaps), ([], ["tracker_missing"]))
        other = self.project / "legacy.sqlite"
        with closing(sqlite3.connect(other)) as con, con:
            con.execute("CREATE TABLE mail_messages(id TEXT)")
        metadata, gaps = register.read_ledger(other)
        self.assertIn("ledger_table_missing:requests", gaps)
        self.assertIn("ledger_columns_missing:mail_messages", gaps)
        report = register.build_register(metadata, self.rows() , as_of=TODAY, gaps=gaps)
        self.assertEqual(report["request_count"], 4)

    def rows(self):
        return register.read_tracker(self.tracker)[0]

    def test_bad_csv_and_busy_database_preserve_previous_output(self):
        register.write_for_run(self.project, "good", as_of=TODAY)
        target = self.project / "run-outputs" / "good" / "CURRENT-REQUEST-REGISTER.json"
        before = target.read_bytes()
        self.assertEqual(register.write_for_run(self.project, "good", as_of=TODAY)["request_count"], 4)
        with self.assertRaisesRegex(OSError, "already_exists"):
            register.write_for_run(self.project, "good", as_of="2030-01-13")
        self.tracker.write_text("Agency,Agency,Request ID\nA,B,C\n")
        with self.assertRaises(OSError):
            register.write_for_run(self.project, "bad", as_of=TODAY)
        self.assertFalse((self.project / "run-outputs" / "bad").exists())
        self.assertEqual(target.read_bytes(), before)
        self.tracker.write_bytes(FIXTURE.read_bytes())
        wal = Path(str(self.ledger) + "-wal")
        wal.write_bytes(b"synthetic busy WAL")
        with self.assertRaises(OSError):
            register.write_for_run(self.project, "busy", as_of=TODAY)
        self.assertFalse((self.project / "run-outputs" / "busy").exists())
        self.assertEqual(wal.read_bytes(), b"synthetic busy WAL")
        self.assertEqual(target.read_bytes(), before)

    def test_csv_malformed_alias_conflicts_unknown_columns_and_missing_values(self):
        for text in ("Agency,Request ID\nA,B,extra\n", "Agency,Request ID\nA\n",
                     "Agency,Request ID,Request Number\nA,B,C\n", "", "Agency,Request ID\n\"unclosed"):
            with self.subTest(text=text):
                self.tracker.write_text(text)
                with self.assertRaises((ValueError, csv.Error)):
                    register.read_tracker(self.tracker)
        self.tracker.write_text("Unrecognized\nretained row\n")
        rows, gaps = register.read_tracker(self.tracker)
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(gaps), {"tracker_column_missing:agency", "tracker_column_missing:request_id"})
        self.tracker.write_text("Agency,Request ID\n")
        self.assertEqual(register.read_tracker(self.tracker), ([], []))

    def test_source_and_output_symlink_ancestors_and_invalid_run_ids_refused(self):
        for run_id in ("../escape", "", ".hidden", "a/b"):
            with self.subTest(run_id=run_id), self.assertRaises(OSError):
                register.write_for_run(self.project, run_id, as_of=TODAY)
        alias = self.project.parent / (self.project.name + "-alias")
        alias.symlink_to(self.project, target_is_directory=True)
        with self.assertRaises(OSError):
            register.write_for_run(alias, "unsafe", as_of=TODAY)
        destination = self.project / "run-outputs"
        destination.symlink_to(self.processing, target_is_directory=True)
        with self.assertRaises(OSError):
            register.write_for_run(self.project, "unsafe", as_of=TODAY)
        self.assertFalse((self.processing / "unsafe").exists())

    def test_tracker_nonregular_symlink_and_limits(self):
        alias = self.project / "tracker-alias.csv"
        alias.symlink_to(self.tracker)
        with self.assertRaisesRegex(ValueError, "symlink"):
            register.read_tracker(alias)
        fifo = self.project / "tracker-fifo.csv"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "tracker_not_regular"):
            register.read_tracker(fifo)
        with mock.patch.object(register, "MAX_ROWS", 4):
            self.assertEqual(len(register.read_tracker(self.tracker)[0]), 4)
        with mock.patch.object(register, "MAX_ROWS", 3):
            with self.assertRaisesRegex(ValueError, "tracker_row_limit"):
                register.read_tracker(self.tracker)
        size = self.tracker.stat().st_size
        with mock.patch.object(register, "MAX_CSV_BYTES", size):
            self.assertEqual(len(register.read_tracker(self.tracker)[0]), 4)
        with mock.patch.object(register, "MAX_CSV_BYTES", size - 1):
            with self.assertRaisesRegex(ValueError, "tracker_byte_limit"):
                register.read_tracker(self.tracker)
        with mock.patch.object(register, "MAX_ROWS", 0):
            with self.assertRaisesRegex(ValueError, "ledger_row_limit:agencies"):
                register.read_ledger(self.ledger)

    def test_holiday_file_absent_leaves_register_unchanged(self):
        # Contract: without PROJECT/holidays.csv no holiday key, limit or gap appears (byte-identical output).
        report = register.write_for_run(self.project, "no-list", as_of=TODAY)
        text = (self.project / "run-outputs" / "no-list" / "CURRENT-REQUEST-REGISTER.json").read_text()
        self.assertNotIn("holiday_list", text)
        self.assertEqual(report["limits"], register.LIMITS)
        self.assertNotIn("holiday_list", (self.project / "run-outputs" / "no-list" / "CURRENT-REQUEST-REGISTER.md").read_text())

    def test_holiday_file_used_rolls_both_endpoints_and_records_provenance(self):
        # Believable bug: reading the file but dropping the prefix, leaking names, or ignoring the extension.
        raw = ("\ufeffdate,name,source\n2030-01-11,Synthetic Closure,custodian note\n"
               "2030-01-25,Second Closure,custodian note\n").encode("utf-8")
        (self.project / "holidays.csv").write_bytes(raw)
        report = register.write_for_run(self.project, "listed", as_of=TODAY)
        row = next(r for r in report["requests"] if r["request_id"] == "FB-02")
        self.assertEqual((row["deadline"]["base_due"], row["deadline"]["extended_due"], row["deadline"]["due"]),
                         ("2030-01-14", "2030-01-28", "2030-01-28"))
        self.assertEqual((row["holiday_list"], row["holiday_list_sha256_prefix"]),
                         ("used", hashlib.sha256(raw).hexdigest()[:12]))
        self.assertEqual(report["holiday_list"]["dates"], ["2030-01-11", "2030-01-25"])
        self.assertIn(law.CUSTODIAN_HOLIDAY_NOTE, report["limits"])
        text = (self.project / "run-outputs" / "listed" / "CURRENT-REQUEST-REGISTER.json").read_text()
        self.assertNotIn("Closure", text)
        self.assertNotIn("holiday_list_invalid", text)
        self.assertEqual(register.read_holidays(self.project)[1], {date(2030, 1, 11), date(2030, 1, 25)})

    def test_any_bad_holiday_row_or_unsafe_file_refuses_the_whole_list(self):
        good = "2030-01-11,Closure,custodian note\n"
        header = "date,name,source\n"
        big = header + "".join(f"{date(2031, 1, 1) + timedelta(days=n)},N,S\n" for n in range(1001))
        for label, content in (("valid prefix then bad date", header + good + "2030-02-30,Bad,note\n"),
                               ("wrong header", "day,name,source\n" + good),
                               ("duplicate date", header + good + good),
                               ("blank name", header + good + "2030-01-25, ,note\n"),
                               ("extra column", header + good.rstrip() + ",x\n"),
                               ("blank line", header + good + "\n"),
                               ("not utf-8", header.encode() + b"2030-01-11,\xff,note\n"),
                               ("too many rows", big),
                               ("too large", header + good + "#" * 70000)):
            with self.subTest(label=label):
                path = self.project / "holidays.csv"
                path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
                report = register.write_for_run(self.project, "bad-" + label.replace(" ", "-"), as_of=TODAY)
                row = next(r for r in report["requests"] if r["request_id"] == "FB-02")
                self.assertEqual(row["holiday_list"], "invalid")
                self.assertEqual(row["deadline"]["base_due"], "2030-01-11")  # weekend-only arithmetic, no list date used
                self.assertIn("holiday_list_invalid", row["issues"])
                self.assertEqual(row["next_action"], "clarify")
                self.assertIn("holiday_list_invalid", report["gaps"])
                self.assertNotIn("dates", report["holiday_list"])
                self.assertIn(law.CUSTODIAN_HOLIDAY_INVALID_NOTE, report["limits"])
        alias = self.project / "alias.csv"
        alias.write_text(header + good)
        path.unlink()
        path.symlink_to(alias)
        self.assertEqual(register.read_holidays(self.project), ("invalid", frozenset(), None))
        path.unlink()
        os.mkfifo(path)
        self.assertEqual(register.read_holidays(self.project), ("invalid", frozenset(), None))

    def test_second_file_write_failure_never_publishes_partial_pair(self):
        real_open = os.open

        def failing_open(path, flags, *args, **kwargs):
            if flags & os.O_WRONLY and Path(path).name == "CURRENT-REQUEST-REGISTER.md":
                raise OSError("synthetic second-file failure")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(register.os, "open", side_effect=failing_open):
            with self.assertRaises(OSError):
                register.write_for_run(self.project, "second-file-failure", as_of=TODAY)
        self.assertFalse((self.project / "run-outputs" / "second-file-failure").exists())

    def test_shared_run_directory_publishes_own_pair_only(self):
        # Fact sheets and comparison may already occupy run-outputs/<run>/.
        shared = self.project / "run-outputs" / "shared"
        shared.mkdir(mode=0o700, parents=True)
        (shared / "comparison.json").write_text("sibling writer")
        report = register.write_for_run(self.project, "shared", as_of=TODAY)
        self.assertEqual(report["request_count"], 4)
        target = shared / "CURRENT-REQUEST-REGISTER.json"
        self.assertEqual(json.loads(target.read_text())["request_count"], 4)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual((shared / "comparison.json").read_text(), "sibling writer")
        self.assertEqual([p.name for p in (self.project / "run-outputs").iterdir()
                          if p.name.startswith(".register-")], [])
        before = target.read_bytes()
        self.assertEqual(register.write_for_run(self.project, "shared", as_of=TODAY)["request_count"], 4)
        with self.assertRaisesRegex(OSError, "already_exists"):
            register.write_for_run(self.project, "shared", as_of="2030-01-13")
        self.assertEqual(target.read_bytes(), before)
        partial = self.project / "run-outputs" / "partial"
        partial.mkdir(mode=0o700)
        (partial / "CURRENT-REQUEST-REGISTER.md").write_text("prior half")
        with self.assertRaises(OSError):
            register.write_for_run(self.project, "partial", as_of=TODAY)
        self.assertFalse((partial / "CURRENT-REQUEST-REGISTER.json").exists())
        self.assertEqual((partial / "CURRENT-REQUEST-REGISTER.md").read_text(), "prior half")

    def test_shared_run_directory_second_link_failure_withdraws_first(self):
        shared = self.project / "run-outputs" / "shared-failure"
        shared.mkdir(mode=0o700, parents=True)
        real_link = os.link

        def failing_link(source, destination, *args, **kwargs):
            if Path(destination).name == "CURRENT-REQUEST-REGISTER.md":
                raise OSError("synthetic second-link failure")
            return real_link(source, destination, *args, **kwargs)

        with mock.patch.object(register.os, "link", side_effect=failing_link):
            with self.assertRaises(OSError):
                register.write_for_run(self.project, "shared-failure", as_of=TODAY)
        self.assertEqual(list(shared.iterdir()), [])

    def test_write_failure_never_publishes_partial_pair(self):
        with mock.patch.object(register.os, "rename", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                register.write_for_run(self.project, "failure", as_of=TODAY)
        self.assertFalse((self.project / "run-outputs" / "failure").exists())
        report = register.write_for_run(self.project, "recovered", as_of=TODAY)
        self.assertEqual(report["request_count"], 4)


if __name__ == "__main__":
    unittest.main()
