"""No-response follow-ups (REC-AUTO-7): clocks to pending drafts. Synthetic data only; nothing is sent."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
from tests.records.reviewed_mail import reviewed_mail
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq
from campaign_tool.records import followup_clock as fc
from campaign_tool.records import run_stages, run_orchestrator, run_report, draft_residue, draft_templates
from campaign_tool.records.ledger.migrations import v001
from campaign_tool.records.outcomes import received_items, register
from campaign_tool.records.outcomes import timeline as tl
from tests.approval_signing import Signer

AS_OF = "2030-02-01"
BANNED = ("violat", "unlawful", "penalt", "lawsuit", "sue")


def row(agency="ag1", request="req-1", state="past_due_reminder", due="2030-01-12", promised=None,
        status="open", issues=(), extension=False, name="Fable Bay Police"):
    return {"agency": name, "agency_key": agency, "request_id": request, "status": status,
            "asked": "Camera audit logs for 2029", "request_date": "2030-01-01",
            "deadline": {"state": state, "due": due, "basis": "recorded_receipt", "extension_recorded": extension},
            "promised": promised or {"state": "none", "date": None}, "issues": list(issues),
            "sources": [{"table": "requests", "id": "r1"}]}


def doc(rows, as_of=AS_OF):
    return {"schema": register.SCHEMA, "as_of": as_of, "requests": rows, "limits": register.LIMITS}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "project"
        reviewed_mail(self, tmp.name)
        self.root.mkdir(mode=0o700)

    def put_register(self, rows, run="run-1", as_of=AS_OF):
        directory = self.root / "run-outputs" / run
        directory.mkdir(parents=True, exist_ok=True)
        (directory / fc.REGISTER_NAME).write_text(json.dumps(doc(rows, as_of)), encoding="utf-8")

    def settings(self, body, mode=0o600):
        path = self.root / fc.SETTINGS_FILE
        path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
        os.chmod(path, mode)
        return path

    def enable(self, agency="ag1", **extra):
        self.settings({"schema": fc.SETTINGS_SCHEMA, "agencies": {agency: {"autonomy": "draft", **extra}}})

    def queued(self):
        return aq.load_queue(self.root)


class SettingsAndStates(Base):
    def test_identical_register_rows_hold_before_queue_write(self):
        self.enable()
        entries = [row(), row(), row(request="unrelated")]
        self.put_register(entries)
        result = fc.queue_followups(self.root, "run-1")
        self.assertEqual((result["created"], result["skipped_issue"],
                          [r["request_id"] for r in self.queued()]), (1, 2, ["unrelated"]))

    def test_off_by_default(self):
        self.put_register([row(), row("ag2", "req-2")])
        self.assertEqual(fc.queue_followups(self.root, "run-1")["skipped_off"], 2)
        self.assertEqual(self.queued(), [])
        self.assertFalse((self.root / "approvals").exists())
        self.enable("ag2")
        out = fc.queue_followups(self.root, "run-1")
        self.assertEqual((out["created"], out["skipped_off"]), (1, 1))
        self.assertEqual([r["agency_id"] for r in self.queued()], ["ag2"])

    def test_autonomy_send_refused(self):
        self.put_register([row()])
        for bad in ("send", "auto", "on", True, 1, None, ["draft"]):
            with self.subTest(value=bad):
                self.settings({"schema": fc.SETTINGS_SCHEMA, "default": {"autonomy": "off"},
                               "agencies": {"ag1": {"autonomy": bad}}})
                out = fc.queue_followups(self.root, "run-1")
                self.assertTrue(out["settings_invalid"])
                self.assertEqual(out["created"], 0)
        for text in ('{"schema":"records-followup-settings-v1","agencies":{"ag1":{"autonomy":"draft","send":true}}}',
                     '{"schema":"records-followup-settings-v1","agencies":{"ag1":{"autonomy":"draft","autonomy":"draft"}}}',
                     '{"schema":"records-followup-settings-v1","agencies":{"ag1":{"autonomy":"draft","notice_after_days":0}}}',
                     '{"schema":"records-followup-settings-v1","agencies":{"ag1":{"autonomy":"draft","notice_after_days":true}}}',
                     '{"schema":"other","agencies":{}}', "not json"):
            with self.subTest(text=text[:60]):
                self.settings(text)
                self.assertTrue(fc.queue_followups(self.root, "run-1")["settings_invalid"])
        self.assertEqual(self.queued(), [])

    def test_unsafe_settings_files_refused(self):
        self.put_register([row()])
        good = json.dumps({"schema": fc.SETTINGS_SCHEMA, "agencies": {"ag1": {"autonomy": "draft"}}})
        self.settings(good, mode=0o640)
        self.assertTrue(fc.queue_followups(self.root, "run-1")["settings_invalid"])
        self.settings(good + " " * fc.MAX_SETTINGS)
        self.assertTrue(fc.queue_followups(self.root, "run-1")["settings_invalid"])
        target = self.root / "real.json"
        target.write_text(good)
        os.chmod(target, 0o600)
        (self.root / fc.SETTINGS_FILE).unlink()
        (self.root / fc.SETTINGS_FILE).symlink_to(target)
        self.assertTrue(fc.queue_followups(self.root, "run-1")["settings_invalid"])
        self.assertEqual(self.queued(), [])

    def test_statutory_states(self):
        self.enable()
        self.put_register([row(request="past"), row(request="today", state="due_today"),
                           row(request="run", state="running"), row(request="ns", state="not_started"),
                           row(request="unk", state="unknown", due=None), row(request="det", state="determined"),
                           row(request="iss", issues=["invalid_date:submitted_at"]),
                           row(request="closed", status="Closed")])
        out = fc.queue_followups(self.root, "run-1")
        self.assertEqual((out["created"], out["skipped_issue"], out["not_due"]), (1, 1, 6))
        self.assertEqual([(r["request_id"], r["kind"], r["status"]) for r in self.queued()],
                         [("past", "reminder-no-response", "pending")])

    def test_recorded_production_holds_only_no_response_drafts(self):
        self.enable()
        rows = [row(request="silent"),
                dict(row(request="produced"), production_at=AS_OF),
                dict(row(request="earlier", promised={"state": "passed", "date": "2030-01-25"}),
                     production_at="2030-01-20")]
        self.put_register(rows)
        out = fc.queue_followups(self.root, "run-1")
        queued = self.queued()
        self.assertEqual(sorted((r["request_id"], r["kind"]) for r in queued),
                         [("earlier", "reminder-promised-date"), ("silent", "reminder-no-response")])
        self.assertEqual(out["created"], 2)
        status = fc.reminder_status(doc(rows), fc.load_settings(self.root), queued, as_of=AS_OF)
        held = next(r for r in status if r["request_id"] == "produced")
        self.assertEqual(held["reason"], fc.PRODUCTION_RECORDED)
        self.assertNotIn("queue_id", held)

    def test_promised_date(self):
        self.enable()
        past = {"state": "passed", "date": "2030-01-20"}
        self.put_register([
            row(request="p", state="running", promised=past),
            row(request="today", state="running", promised={"state": "due_today", "date": AS_OF}),
            row(request="soon", state="running", promised={"state": "upcoming", "date": "2030-03-01"}),
            row(request="bad", state="running", promised={"state": "invalid", "date": None},
                issues=["invalid_date:promised_at"]),
            row(request="done", state="running", promised={"state": "none", "date": "2030-01-20"})])
        out = fc.queue_followups(self.root, "run-1")
        self.assertEqual(out["created"], 1)
        draft = self.queued()[0]
        self.assertEqual((draft["request_id"], draft["kind"]), ("p", "reminder-promised-date"))
        self.assertIn("The date you gave, 2030-01-20, has passed", draft["body"])

    def test_missing_register_never_reads_older_run_or_queue(self):
        self.enable()
        self.put_register([row()], run="run-old")
        out = fc.queue_followups(self.root, "run-new")
        self.assertEqual((out["created"], out["existing"]), (0, 0))
        self.assertIs(out.get("register_missing"), True)
        self.assertFalse((self.root / "approvals").exists())
        with self.assertRaises(ValueError):
            fc.queue_followups(self.root, "../run-old")


class Queueing(Base):
    def test_rerun_idempotent_and_new_date(self):
        self.enable()
        self.put_register([row()])
        self.assertEqual(fc.queue_followups(self.root, "run-1")["created"], 1)
        self.put_register([row()], run="run-2")  # a later run: run provenance is not evidence identity
        again = fc.queue_followups(self.root, "run-2")
        self.assertEqual((again["created"], again["existing"]), (0, 1))
        self.assertEqual(len(self.queued()), 1)
        self.put_register([row(due="2030-01-26", extension=True)], run="run-3")  # extension: new due, new item
        self.assertEqual(fc.queue_followups(self.root, "run-3")["created"], 1)
        self.assertEqual(len(self.queued()), 2)

    def test_edited_or_rejected_reminder_never_overwritten(self):
        self.enable()
        self.put_register([row(), row(request="req-2")])
        fc.queue_followups(self.root, "run-1")
        first, second = self.queued()
        aq.edit(self.root, first["id"], "G", "My own wording")
        aq.reject(self.root, second["id"], "G", "not wanted")
        again = fc.queue_followups(self.root, "run-1")
        self.assertEqual((again["created"], again["existing"]), (0, 2))
        rows = {r["id"]: r for r in self.queued()}
        self.assertEqual(rows[first["id"]]["body"], "My own wording")
        self.assertEqual(rows[second["id"]]["status"], "rejected")

    def test_formal_notice_ladder_pure(self):
        ident = fc.item_id("ag1", "req-1", "determination", "2030-01-12")
        settings = fc.load_settings(self.root)
        settings["agencies"] = {"ag1": {"autonomy": "draft", "notice_after_days": 10}}

        def reminder(status, updated="2030-01-22T10:00:00Z"):
            return [{"item_id": ident, "kind": "reminder-no-response", "status": status, "updated_at": updated}]
        kinds = lambda queue, as_of: [c["kind"] for c in fc.plan(doc([row()]), settings, queue, as_of=as_of)]
        self.assertEqual(kinds(reminder("approved"), "2030-01-31"), ["reminder-no-response"])
        self.assertEqual(kinds(reminder("approved"), "2030-02-01"), ["reminder-no-response", fc.NOTICE])
        produced = doc([dict(row(), production_at="2030-01-31")])
        self.assertEqual([c["kind"] for c in fc.plan(produced, settings, reminder("approved"), as_of=AS_OF)], [])
        for status in ("pending", "rejected", "cancelled", "expired"):
            self.assertEqual(kinds(reminder(status), "2030-03-01"), ["reminder-no-response"])
        # the clock moved on (extension recorded): the old reminder does not escalate the new clock
        moved = fc.plan(doc([row(due="2030-01-26", extension=True)]), settings, reminder("approved"), as_of="2030-03-01")
        self.assertEqual([c["kind"] for c in moved], ["reminder-no-response"])

    def test_formal_notice_after_signed_approval_once(self):
        self.enable()
        self.put_register([row()])
        fc.queue_followups(self.root, "run-1")
        ident = self.queued()[0]["id"]
        signer = Signer()
        self.addCleanup(signer.close)
        with signer.trust():
            aq.approve(self.root, ident, {"kind": "ssh", "signature": signer.sign(aq.approval_payload(self.root, ident))})
            approved = self.queued()
            self.assertEqual([(r["id"], r["status"]) for r in approved], [(ident, "approved")])
            as_of = "2031-01-01"
            self.put_register([dict(row(), production_at="2030-12-31")], run="run-2", as_of=as_of)
            held = fc.queue_followups(self.root, "run-2")
            after_hold = self.queued()
            self.assertEqual([r["kind"] for r in after_hold], ["reminder-no-response"])
            self.assertEqual(after_hold, approved)
            self.assertEqual((held["created"], held["existing"]), (0, 0))

            # With the same approved reminder and as-of date, silence still escalates.
            self.put_register([row()], run="run-3", as_of=as_of)
            out = fc.queue_followups(self.root, "run-3")
            self.assertEqual((out["created"], out["existing"]), (1, 1))
            twice = fc.queue_followups(self.root, "run-3")
            self.assertEqual((twice["created"], twice["existing"]), (0, 2))
            kinds = sorted(r["kind"] for r in self.queued())
        self.assertEqual(kinds, ["formal-notice-no-response", "reminder-no-response"])
        notice = next(r for r in self.queued() if r["kind"] == fc.NOTICE)
        self.assertEqual(notice["status"], "pending")

    def test_body_contents(self):
        self.enable()
        self.put_register([row(), row(request="req-2", state="running", promised={"state": "passed", "date": "2030-01-20"})])
        fc.queue_followups(self.root, "run-1")
        ident = fc.item_id("ag1", "req-1", "determination", "2030-01-12")
        notice_body = fc_render(self, "formal-notice-no-response")
        bodies = {r["kind"]: r for r in self.queued()}
        statutory, promised = bodies["reminder-no-response"], bodies["reminder-promised-date"]
        self.assertEqual(statutory["evidence"]["source"], "register")
        self.assertEqual(statutory["item_id"], ident)
        for text in (statutory["body"], promised["body"], notice_body):
            self.assertNotIn("DRAFT — NOT SENT. Review before sending it yourself.", text)
            self.assertNotIn("Provenance", text)
            for word in BANNED:
                self.assertNotIn(word, text.casefold())
        self.assertIn("req-1", statutory["body"])
        self.assertIn("sent on 2030-01-01", statutory["body"])
        for removed in ("Camera audit logs for 2029", register.LIMITS[1], register.LIMITS[2]):
            self.assertNotIn(removed, statutory["body"])
        self.assertIn("The date you gave, 2030-01-20, has passed", promised["body"])
        self.assertIn("public records request req-1, sent on 2030-01-01.", notice_body)
        self.assertNotIn("reminder", notice_body.casefold())
        self.assertIn("Please reply in writing.", notice_body)



def fc_render(case, kind):
    from campaign_tool.records import draft_templates
    return draft_templates.render_followup(
        kind, agency="Fable Bay Police", request_id="req-1", asked="Camera audit logs for 2029",
        request_date="2030-01-01", clock_kind="determination", clock_date="2030-01-12",
        deadline={"basis": "recorded_receipt", "extension_recorded": False}, limits=register.LIMITS, as_of=AS_OF)


class LetterText(Base):
    signature = "Synthetic Records Project\nrecords@example.test"

    def configure(self, signature):
        self.settings({"schema": fc.SETTINGS_SCHEMA, "default": {"autonomy": "draft", "signature": signature}})
        return fc.load_settings(self.root)

    def test_promised_date_letters_ask_for_outstanding_records(self):
        settings = self.configure(self.signature)
        promise = "2030-01-12"
        ordinary = row(state="determined", promised={"state": "passed", "date": promise})
        partial = dict(ordinary, status="partial", production_at="2030-01-09")
        prior = {"item_id": fc.item_id("ag1", "req-1", "promised", promise),
                 "kind": fc.REMINDERS[1], "status": "approved", "updated_at": "2030-01-20"}
        for request in (partial, ordinary):
            with self.subTest(status=request["status"]):
                report = doc([request])
                reminder, = fc.plan(report, settings, [], as_of=AS_OF)
                self.assertEqual(reminder["item_id"], prior["item_id"])
                self.assertEqual(reminder["kind"], fc.REMINDERS[1])
                followup, notice = fc.plan(report, settings, [prior], as_of=AS_OF)
                self.assertEqual(followup, dict(reminder, reminder_date=prior["updated_at"]))
                self.assertEqual(notice["kind"], fc.NOTICE)
                for candidate in (followup, notice):
                    body, evidence = fc._render(candidate, report, "run-1")
                    self.assertIn(f"The date you gave, {promise}, has passed.", body)
                    self.assertIn("public records request req-1, sent on 2030-01-01", body)
                    self.assertIn("send any outstanding records you described, or tell us a new date", body)
                    self.assertNotIn("not received the records", body)
                    self.assertNotIn(prior["updated_at"], body)
                    self.assertEqual("Please reply in writing." in body, candidate == notice)
                    self.assertEqual((evidence["clock_kind"], evidence["clock_date"]), ("promised", promise))

    def test_three_letters_signature_and_missing_signature(self):
        requests = [row(), row(request="req-2", state="determined",
                              promised={"state": "passed", "date": "2030-01-20"})]
        settings = self.configure(self.signature)
        prior = {"item_id": fc.item_id("ag1", "req-1", "determination", "2030-01-12"),
                 "kind": fc.REMINDERS[0], "status": "approved", "updated_at": "2030-01-20T10:00:00Z"}
        candidates = fc.plan(doc(requests), settings, [prior], as_of=AS_OF)
        self.assertEqual({c["kind"] for c in candidates}, set(draft_templates.FOLLOWUP_KINDS))
        for candidate in candidates:
            with self.subTest(kind=candidate["kind"]):
                body, evidence = fc._render(candidate, doc(requests), "run-1")
                self.assertEqual(draft_residue.codes(body), [])
                self.assertLessEqual(len(body), 1200)
                self.assertTrue(body.startswith("Hello,\n\nI am writing about public records request "))
                self.assertTrue(body.endswith("Thank you,\n\n" + self.signature + "\n"))
                for banned in ("DRAFT", "# Draft", "To:", "Subject:", "[EDIT ME", "Draft only", "Ladder:",
                               "Gov. Code", "§", "Camera audit logs", "Clock:"):
                    self.assertNotIn(banned, body)
                missing, _ = fc._render(dict(candidate, signature=None), doc(requests), "run-1")
                # AGE-2087: no project signature -> the campaign sign-off (neutral default here); never an edit slot
                self.assertEqual(missing, body.removesuffix(self.signature + "\n") + draft_templates.SIGNOFF + "\n")
                self.assertEqual(draft_residue.codes(missing), [])
                self.assertNotIn("[EDIT ME", missing)
                if candidate["kind"] == fc.NOTICE:
                    self.assertEqual(candidate["reminder_date"], "2030-01-20")
                    self.assertNotIn("2030-01-20", body)
                self.assertEqual(fc._render(dict(candidate, signature=None), doc(requests), "run-1", "Cedar Civic")[0],
                                 body.removesuffix(self.signature + "\n") + "Cedar Civic\n")
        notice = next(c for c in candidates if c["kind"] == fc.NOTICE)
        missing_date = dict(notice, row=dict(notice["row"], request_date=None))
        body, _ = fc._render(missing_date, doc(requests), "run-1")
        self.assertIn("[EDIT ME: request date not recorded]", body)
        self.assertEqual(draft_residue.codes(body), ["edit_placeholder"])

    def test_signature_validation_all_off_and_boundary(self):
        self.put_register([row()])
        for bad in ("a\nb\nc\nd", "a\tb", "a\rb", "a\x00b", "a\x7fb", "a\x85b", "x" * 201,
                    "", "   ", None, 1, ["name"]):
            with self.subTest(signature=bad):
                self.assertTrue(self.configure(bad)["invalid"])
                self.assertEqual(fc.queue_followups(self.root, "run-1")["created"], 0)
                self.assertEqual(self.queued(), [])
        for good in ("x" * 200, "Project\nPublic contact\nrecords@example.test"):
            self.assertFalse(self.configure(good)["invalid"])
        self.enable(signature=self.signature)  # only the project default owns the signature
        self.assertTrue(fc.load_settings(self.root)["invalid"])

    def test_golden_evidence_old_body_duplicate_and_signature_change(self):
        settings = self.configure(self.signature)
        self.put_register([row()])
        candidate = fc.plan(doc([row()]), settings, [], as_of=AS_OF)[0]
        body, evidence = fc._render(candidate, doc([row()]), "run-1")
        golden = {"source": "register", "run_id": "run-1", "agency_key": "ag1", "request_id": "req-1",
                  "clock_kind": "determination", "clock_date": "2030-01-12",
                  "register_sources": [{"table": "requests", "id": "r1"}]}
        self.assertEqual(evidence, golden)
        old_body = '# Draft (reminder-no-response): Fable Bay Police / req-1\n\nDRAFT — NOT SENT. Review before sending it yourself.\n\nTarget agency: Fable Bay Police\nBelongs to request: req-1\nState: pending-approval\nTo: [EDIT ME: recipient and contact; not taken from the record]\nSubject: Reminder: no written determination recorded for public records request req-1\n\nHello,\n\nI am writing about public records request req-1, dated 2030-01-01 in our records. The request asked for: Camera audit logs for 2029\n\nClock: the determination reminder date in our register was 2030-01-12, counted from the recorded receipt date.\nGov. Code 7922.535: provisional determination reminder, not a production deadline.\n10 calendar days from recorded receipt (otherwise submission proxy); an explicitly recorded extension adds 14 days. Weekend last days roll forward to Monday (CCP 12a/12b). Receipt, holiday rules and lawful written extension require human verification.\n\nThis is a courtesy reminder. Our register shows no written determination recorded as of 2030-02-01.\n\nPlease send your written determination on this request, or tell us the date by which you expect to send it.\n\nThank you,\n\n[EDIT ME: name]\n\nNotes for the reviewer (remove before sending):\n  Ladder: 1 reminder, 2 formal notice (only after this reminder is approved and the wait has passed), 3 supervisor or records-office head, 4 any appeal or legal route the law package lists for this jurisdiction; check each by hand.\n\n---\nDraft only. Not legal advice. Review required. Dates come from the request register, which marks them provisional; check receipt dates and holidays by hand.\n'
        aq.add_draft(self.root, item_id=candidate["item_id"], kind=candidate["kind"], agency_id="ag1",
                     request_id="req-1", body=old_body, evidence=golden, source_run_id="run-1")
        before = self.queued()
        self.configure("Changed project signature")
        for run in ("run-1", "run-2"):
            self.put_register([row()], run=run)  # Replay a uniquely identified request, not two register rows.
            result = fc.queue_followups(self.root, run)
            self.assertEqual((result["created"], result["existing"]), (0, 1))
            self.assertEqual(self.queued(), before)
        self.assertNotEqual(body, old_body)


class ProductionChronology(Base):
    """RF0834-1: real register -> timeline -> planner; an impossible production never satisfies a promise."""

    LEDGER = {"agencies": [{"id": "a1", "name": "Fable Bay Police"}], "requests": []}

    def real_register(self, productions):
        data = {table: [] for table in register.correspondence.TABLES}
        data["agencies"] = list(self.LEDGER["agencies"])
        tracker = []
        for number, (rid, production) in enumerate(productions.items()):
            tracker.append({"agency": "Fable Bay Police", "request_id": rid, "submitted_at": "2030-01-01",
                            "determination_at": "2030-01-10", "promised_at": "2030-01-18",
                            "asked": "Audit logs", "production_at": production,
                            "source": {"file": "t.csv", "row": number + 2}})
        return register.build_register(data, tracker, as_of=AS_OF)

    def run_plan(self, report):
        directory = self.root / "run-outputs" / "run-1"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / fc.REGISTER_NAME).write_text(json.dumps(report), encoding="utf-8")
        self.enable("a1")
        return fc.queue_followups(self.root, "run-1")

    def test_impossible_production_blocks_drafting_for_check_not_satisfaction(self):
        report = self.real_register({"future": "2030-02-15", "early": "2029-12-01", "valid": "2030-01-19",
                                     "none": None})
        rows = {r["request_id"]: r for r in report["requests"]}
        for rid in ("future", "early"):
            self.assertEqual(rows[rid]["promised"], {"state": "passed", "date": "2030-01-18"})
            self.assertEqual(rows[rid]["issues"], ["production_date_inconsistent"])
            self.assertEqual(rows[rid]["next_action"], "clarify")
        self.assertEqual(rows["future"]["production_at"], "2030-02-15")  # raw assertion kept
        self.assertEqual(rows["valid"]["promised"], {"state": "none", "date": "2030-01-18"})
        self.assertEqual(rows["valid"]["issues"], [])
        timeline = tl.build_timeline(report, None, [], [], [], run_id="run-1")
        stages = {r["request_id"]: r for r in timeline["requests"]}
        for rid in ("future", "early"):
            self.assertNotEqual(stages[rid]["stage"], "produced")
            self.assertEqual([m["kind"] for m in stages[rid]["overdue_marks"]], ["promised_date_passed"])
            self.assertEqual(stages[rid]["issues"], ["production_date_inconsistent"])
        self.assertEqual(stages["valid"]["stage"], "produced")
        self.assertEqual(stages["valid"]["overdue_marks"], [])
        out = self.run_plan(report)
        # future + early are held for checking; valid is satisfied (not_due); no-production still drafts.
        self.assertEqual((out["created"], out["skipped_issue"], out["not_due"]), (1, 2, 1))
        self.assertEqual([(r["request_id"], r["kind"], r["status"]) for r in self.queued()],
                         [("none", "reminder-promised-date", "pending")])
        self.assertFalse(list(self.root.rglob("outbox.sqlite")))

    def test_impossible_production_is_per_campaign_and_replay_is_stable(self):
        before = {}
        for name in ("one", "two"):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.root = Path(tmp.name) / name
            self.root.mkdir(mode=0o700)
            out = self.run_plan(self.real_register({"same-id": "2030-02-15"}))
            self.assertEqual((out["created"], out["skipped_issue"]), (0, 1))
            self.assertEqual(self.queued(), [])
            source = self.root / "run-outputs" / "run-1" / fc.REGISTER_NAME
            before[name] = (source.read_bytes(), os.stat(source).st_mode)
            self.assertEqual(fc.queue_followups(self.root, "run-1")["skipped_issue"], 1)
            self.assertEqual((source.read_bytes(), os.stat(source).st_mode), before[name])
        self.assertEqual(before["one"][0], before["two"][0])


def fee_item():
    sha = lambda n: f"{n:064x}"  # noqa: E731
    return {"item_id": sha(1), "original_sha256": sha(1001), "occurrence_ids": [], "agency_id": "a1",
            "request_id": "FB-01", "received_at": "2026-11-02T18:59:00Z", "kind": "fee",
            "kind_basis": {"page": 1, "quote": "A fee applies to this request."}, "findings": [],
            "deadlines": [], "review_required": True}


def write_fee_received(project, run_id):
    out = Path(project) / "run-outputs" / run_id / "outcomes"
    out.mkdir(parents=True, exist_ok=True)
    (out / "received-items.json").write_text(json.dumps({
        "schema": "records-received-item-v1", "run_id": run_id, "review_required": True, "legal_conclusion": False,
        "law_package_status": "draft", "disclaimer": "d", "comparison_sha256": None,
        "items": [fee_item()], "diagnostics": []}), encoding="utf-8")


class Seam(Base):
    def setUp(self):
        super().setUp()
        processing = self.root / "processing-v1"
        processing.mkdir()
        self.ledger = processing / "ledger.sqlite"
        with closing(sqlite3.connect(self.ledger)) as con, con:
            con.executescript(v001.SQL)
            con.execute("INSERT INTO agencies(id,name) VALUES('a1','Fable Bay Police')")
            con.execute("INSERT INTO requests(id,agency_id,external_ref,submitted_at,status) "
                        "VALUES('r1','a1','FB-01','2020-01-01','open')")
        (self.root / "portal-queue-v1").mkdir()
        with closing(sqlite3.connect(self.root / "portal-queue-v1" / "portal.sqlite")) as con, con:
            con.execute("CREATE TABLE portal_items(id TEXT)")
        (processing / "runs").mkdir(mode=0o700)
        self.run_no = 0

    def outputs(self, run=None, **patches):
        self.run_no += 1
        run = run or f"seam-{self.run_no}"
        (self.root / "processing-v1" / "runs" / f"extract-{run}.json").write_text(
            json.dumps({"schema": "records-extract-outcomes-v1", "run_id": run, "documents": []}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_stages.main(["outputs", "--project", str(self.root), "--run-id", run])
        return code, json.loads(out.getvalue()), run

    def test_outputs_seam_queues_pending_and_sends_nothing(self):
        self.enable("a1")
        code, result, run = self.outputs()
        self.assertEqual((code, result["status"]), (0, "ok"))
        draft = self.queued()
        self.assertEqual([(r["kind"], r["status"], r["agency_id"], r["request_id"]) for r in draft],
                         [("reminder-no-response", "pending", "a1", "FB-01")])
        self.assertTrue((self.root / "run-outputs" / run / fc.REGISTER_NAME).is_file())
        for name in ("outbox.sqlite", "EMAIL-APPROVAL.json"):
            self.assertFalse(list(self.root.rglob(name)))
        self.assertFalse(list(self.root.rglob("*receipt*")))
        self.assertEqual(self.outputs()[0], 0)
        self.assertEqual(len(self.queued()), 1)

    def counts_run(self, **patches):
        with mock.patch.object(received_items, "write_run_received_items", write_fee_received):
            return self.outputs()

    def test_outputs_draft_counts_first_run_rerun_and_round_trip(self):
        self.enable("a1")
        code, first, _ = self.counts_run()
        self.assertEqual(code, 0)
        self.assertEqual({k: first["draft_queue_counts"][k] for k in ("received_items", "followup_clock")},
                         {"received_items": 1, "followup_clock": 1})
        self.assertEqual(sorted(first["draft_queue_counts"]), sorted(run_stages.DRAFT_QUEUE_PRODUCERS))
        self.assertEqual(sorted(r["kind"] for r in self.queued()), ["fee-reply", "reminder-no-response"])
        rows = self.queued()
        _, again, _ = self.counts_run()
        self.assertEqual({k: again["draft_queue_counts"][k] for k in ("received_items", "followup_clock")},
                         {"received_items": 0, "followup_clock": 0})
        self.assertEqual(self.queued(), rows)
        # The orchestrator carries the outputs block (only) into the report, apart from new_data.
        schema = run_orchestrator.load_stage_result_schema()
        stage_line = run_orchestrator.parse_stage_result(json.dumps(first).encode(), schema)
        self.assertEqual(stage_line["draft_queue_counts"], first["draft_queue_counts"])
        old = run_stages.result("ok", {})
        stray = dict(old, draft_queue_counts=dict.fromkeys(run_stages.DRAFT_QUEUE_PRODUCERS, 5))

        def report_for(outputs, other):
            def fake_run_stage(argv, timeout, schema, work_dir, env):
                line = outputs if "outputs" in argv else other
                return line["status"], dict(line["counts"]), line["error_code"], line, 1.0
            stages = [{"name": n, "argv": [sys.executable, "stub", n], "timeout_seconds": 60, "on_fail": "stop"}
                      for n in run_orchestrator.WORK_STAGES]
            config = run_orchestrator.validate_target_config(
                {"target_config_version": 1, "target": "TEST", "mode": "test", "stages": stages})
            with tempfile.TemporaryDirectory() as work, \
                    mock.patch.object(run_orchestrator, "run_stage", side_effect=fake_run_stage):
                path = Path(work) / "report.json"
                run_orchestrator.execute(config, "run_20261019T120000Z_0123abcd", "test", run_orchestrator.utc_now(),
                                         time.time() + 600, path, work)
                report = json.loads(path.read_text(encoding="utf-8"))
            run_report.validate_run_report(report)
            return report
        report = report_for(stage_line, stray)  # a non-outputs stage bearing the field supplies nothing
        self.assertEqual(report["draft_queue_counts"], first["draft_queue_counts"])
        self.assertFalse(set(run_stages.DRAFT_QUEUE_PRODUCERS) & set(report["new_data"]))
        self.assertNotIn("draft_queue_counts", report_for(old, stray))  # an old outputs result: no block, no zeros

    def test_outputs_draft_counts_preserve_unknown_and_warnings(self):
        self.enable("a1")
        err = aq.ApprovalQueueError("queue_unwritable")
        # The clock draft is created on the first run and is an existing row (0 new) on the second.
        for label, error, code, clock in (("generic", RuntimeError("Canary"), "OUTPUTS_APPROVAL_QUEUE_UNAVAILABLE", 1),
                                          ("unwritable", err, "OUTPUTS_APPROVAL_QUEUE_UNWRITABLE", 0)):
            with self.subTest(label), mock.patch.object(aq, "queue_received_items", side_effect=error):
                _, result, _ = self.counts_run()
            counts = result["draft_queue_counts"]
            self.assertIsNone(counts["received_items"])
            self.assertEqual(counts["followup_clock"], clock)
            self.assertEqual((result["error_code"], [i["code"] for i in result["needs_g"]][:1]), (code, [code]))
            self.assertNotIn("Canary", json.dumps(result))

    def test_outputs_draft_counts_unknown_when_producer_did_not_run(self):
        self.enable("a1")
        with mock.patch.object(fc, "queue_followups", return_value={"created": 0, "register_missing": True}):
            self.assertIsNone(self.counts_run()[1]["draft_queue_counts"]["followup_clock"])
        with mock.patch.object(fc, "queue_followups", return_value={"created": 0, "settings_invalid": True}):
            self.assertIsNone(self.counts_run()[1]["draft_queue_counts"]["followup_clock"])
        with mock.patch.object(fc, "queue_followups", side_effect=RuntimeError("x")):
            self.assertIsNone(self.counts_run()[1]["draft_queue_counts"]["followup_clock"])
        from campaign_tool.records import next_steps
        for returned, expected in (({"queued": 0, "skipped": "proposals_missing"}, None),
                                   ({"queued": 2, "existing": 1}, 2)):
            with self.subTest(returned), mock.patch.object(run_stages, "next_steps_campaign_root", return_value="/x"), \
                    mock.patch.object(next_steps, "queue_run_next_steps", return_value=returned):
                self.assertEqual(self.counts_run()[1]["draft_queue_counts"]["next_steps"], expected)
        with mock.patch.object(run_stages, "next_steps_campaign_root", return_value=None):
            self.assertIsNone(self.counts_run()[1]["draft_queue_counts"]["next_steps"])

    def test_register_failure_means_no_followup_call(self):
        self.enable("a1")
        with mock.patch.object(register, "write_for_run", side_effect=OSError("Secret")), \
                mock.patch.object(fc, "queue_followups") as called:
            code, result, _ = self.outputs()
        called.assert_not_called()
        self.assertEqual(result["error_code"], "OUTPUTS_REGISTER_UNAVAILABLE")
        self.assertEqual(self.queued(), [])

    def test_followup_failure_is_isolated_and_timeout_propagates(self):
        self.enable("a1")
        with mock.patch.object(fc, "queue_followups", side_effect=RuntimeError("Secret")):
            code, result, run = self.outputs()
        self.assertEqual((code, result["status"], result["error_code"]), (0, "warn", "OUTPUTS_FOLLOWUP_CLOCK_UNAVAILABLE"))
        self.assertNotIn("Secret", json.dumps(result))
        self.assertTrue((self.root / "run-outputs" / f"{run}.json").is_file())
        self.assertTrue((self.root / "run-outputs" / run / fc.REGISTER_NAME).is_file())
        with mock.patch.object(fc, "queue_followups", side_effect=run_stages.StageTimeout):
            code, result, _ = self.outputs()
        self.assertEqual((code, result["error_code"]), (1, "STAGE_CONTAINER_TIMEOUT"))

    def test_invalid_settings_warn_and_queue_nothing(self):
        self.settings({"schema": fc.SETTINGS_SCHEMA, "agencies": {"a1": {"autonomy": "send"}}})
        code, result, _ = self.outputs()
        self.assertEqual((code, result["error_code"]), (0, "OUTPUTS_FOLLOWUP_SETTINGS_INVALID"))
        self.assertEqual(self.queued(), [])


class Cli(Base):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.argv", ["records followups", *argv]), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = fc.main()
        return code, out.getvalue(), err.getvalue()

    def snapshot(self):
        return sorted((str(p.relative_to(self.root)), p.read_bytes() if p.is_file() else b"") for p in self.root.rglob("*"))

    def test_plan_and_rows_are_read_only(self):
        self.enable()
        self.put_register([row(), row(request="soon", state="running", due="2030-02-10"),
                           row(request="prom", state="running", promised={"state": "passed", "date": "2030-01-20"})])
        before = self.snapshot()
        code, out, _ = self.run_cli("plan", "--project", str(self.root), "--run-id", "run-1")
        plan = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual([(c["kind"], c["request_id"], c["queued"]) for c in plan["candidates"]],
                         [("reminder-no-response", "req-1", False), ("reminder-promised-date", "prom", False)])
        code, out, _ = self.run_cli("rows", "--project", str(self.root), "--run-id", "run-1")
        rows = json.loads(out)
        self.assertEqual([(r["request_id"], r["clock_kind"]) for r in rows["overdue"]],
                         [("req-1", "determination"), ("prom", "promised")])
        self.assertEqual([(r["request_id"], r["state"]) for r in rows["deadlines"]], [("prom", "running"), ("soon", "running")])
        self.assertEqual(self.snapshot(), before)
        code, _, err = self.run_cli("plan", "--project", str(self.root), "--run-id", "run-missing")
        self.assertEqual((code, err.strip()), (1, "register_missing"))

    def test_unreadable_manual_journal_refuses_plan_and_drafting(self):
        from campaign_tool.records import ask_gate

        self.enable()
        self.put_register([row()])
        journal = self.root / "manual-events.jsonl"
        journal.write_text('{"incomplete":', encoding="utf-8")
        before = self.snapshot()
        with mock.patch.object(ask_gate, "drafting_data") as prepare, mock.patch.object(aq, "_add") as add:
            with self.assertRaisesRegex(ValueError, "timeline_input_json"):
                fc.queue_followups(self.root, "run-1")
            prepare.assert_not_called()
            add.assert_not_called()
        for command in ("plan", "clocks"):
            result = self.run_cli(command, "--project", str(self.root), "--run-id", "run-1")
            self.assertEqual(result, (1, "", "manual_events_unreadable\n"))
        self.assertEqual(self.snapshot(), before)

    def test_clocks_uses_journal_before_timeline_and_over_stale_timeline(self):
        from campaign_tool.records.console_manual_events import append_events

        today = "2030-01-27"
        entry = dict(row(), ledger_request_id="ledger-1")
        self.enable()
        self.put_register([entry], as_of=today)
        old_queue = [dict(item_id=fc.item_id("ag1", "req-1", "determination", "2030-01-12"),
                          status="approved", kind=fc.REMINDERS[0], updated_at="2030-01-16")]
        event = dict(agency_id="ag1", request_id="ledger-1", actor="test", event_id="one",
                     type="closed", date=today)
        path = self.root / "run-outputs/run-1/outcomes/timeline.json"

        def check(expected):
            before = self.snapshot()
            with mock.patch.object(aq, "load_queue", return_value=old_queue):
                code, out, err = self.run_cli("clocks", "--project", str(self.root), "--run-id", "run-1")
            self.assertEqual((code, err), (0, ""))
            clock, = json.loads(out)
            self.assertIs(clock["closed"], expected)
            self.assertEqual(len(clock["followup_due"]), 0 if expected else 1)
            self.assertEqual(clock["notice_due"], None if expected else "2030-01-26")
            self.assertEqual(self.snapshot(), before)

        append_events(self.root, [event])
        check(True)
        path.parent.mkdir()
        reg = doc([entry], as_of=today)
        path.write_text(json.dumps(tl.build_timeline(reg, None, [], [], [], run_id="run-1")), encoding="utf-8")
        check(True)
        path.write_text(json.dumps(tl.build_timeline(reg, None, [], [], [event], run_id="run-1")), encoding="utf-8")
        append_events(self.root, [dict(event, event_id="two", type="determination", corrects="one")])
        check(False)


class ManualClosure(Base):
    def test_closure_committed_during_preparation_prevents_queue_write(self):
        from campaign_tool.records.console_manual_events import append_events

        today = "2030-01-27"
        self.enable()
        self.put_register([dict(row(promised={"state": "passed", "date": "2030-01-17"}), ledger_request_id="ledger-1"),
                           row(request="unrelated")], as_of=today)
        prior = dict(item_id=fc.item_id("ag1", "req-1", "determination", "2030-01-12"),
                     kind=fc.REMINDERS[0], status="approved", updated_at="2030-01-16", id="prior")
        closed = dict(agency_id="ag1", request_id="ledger-1", actor="test", event_id="close",
                      type="closed", date=today)
        rendered, real_render = [], fc._render

        def append_while_preparing(candidate, *args):
            if candidate["request_id"] == "req-1":
                if not rendered:
                    self.assertEqual(append_events(self.root, [closed])["added"], 1)
                rendered.append(candidate["kind"])
            return real_render(candidate, *args)

        # Feed the planner an approved reminder so the same interleaving also reaches a formal notice.
        with mock.patch.object(aq, "load_queue", return_value=[prior]), \
                mock.patch.object(fc, "_render", side_effect=append_while_preparing):
            result = fc.queue_followups(self.root, "run-1")
        self.assertCountEqual(rendered, [*fc.REMINDERS, fc.NOTICE])
        self.assertEqual(result["created"], 1)
        self.assertEqual([draft["request_id"] for draft in self.queued()], ["unrelated"])
        self.assertEqual(tl.read_manual_events(self.root / "manual-events.jsonl"), [closed])

    def test_clock_view_does_not_require_source_on_older_events(self):
        reg = doc([row()])
        settings = fc.load_settings(self.root)
        older = {"type": "closed", "date": "2030-01-22", "superseded": False}
        for events, expected in (([older], False), ([older, dict(older, source={"kind": "manual"})], True)):
            history = {"requests": [dict(reg["requests"][0], closed=True, events=events)]}
            clock, = fc.clock_table(reg, settings, [], history, as_of=AS_OF)
            self.assertIs(clock["closed"], expected)
            self.assertEqual(len(clock["followup_due"]), 0 if expected else 1)

    def test_manual_closure_stops_dates_and_drafting_before_timeline_write(self):
        from campaign_tool.records import ask_gate

        today = "2030-01-27"
        self.enable()
        settings = fc.load_settings(self.root)
        journal = self.root / "manual-events.jsonl"
        closed = dict(agency_id="ag1", request_id="ledger-1", actor="test", event_id="close",
                      type="closed", date="2030-01-22")
        corrected = dict(closed, request_id="req-1", event_id="correction", type="determination",
                         date="2030-01-23", corrects="close")
        old_queue = [dict(id="old", request_id="req-1", status="approved", kind=fc.REMINDERS[0],
                          item_id=fc.item_id("ag1", "req-1", "determination", "2030-01-12"),
                          updated_at="2030-01-16")]
        cases = (
            ("open", [], "open", False),
            ("register", [], "closed", True),
            ("internal", [closed], "open", True),
            ("external", [dict(closed, request_id="req-1")], "open", True),
            ("another request", [dict(closed, request_id="other")], "open", False),
            ("another agency", [dict(closed, agency_id="ag2")], "open", False),
            ("corrected across aliases", [closed, corrected], "open", False),
            ("today", [dict(closed, date=today)], "open", True),
            ("future", [dict(closed, date="2030-02-01")], "open", False),
        )

        class BeforeDraft(Exception):
            pass

        for name, events, status, is_closed in cases:
            with self.subTest(name=name):
                journal.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
                reg = doc([dict(row(status=status), ledger_request_id="ledger-1")], as_of=today)
                history = tl.build_timeline(reg, None, [], [], events, run_id="run-1")
                before = json.dumps([reg, history, events, settings, old_queue], sort_keys=True)
                files_before = Cli.snapshot(self)
                clock, = fc.clock_table(reg, settings, old_queue, history, as_of=today)
                self.assertIs(clock["closed"], is_closed)
                self.assertEqual(len(clock["followup_due"]), 0 if is_closed else 1)
                self.assertEqual(clock["notice_due"], None if is_closed else "2030-01-26")
                with mock.patch.object(fc, "read_register", return_value=reg), \
                        mock.patch.object(aq, "load_queue", return_value=old_queue), \
                        mock.patch.object(ask_gate, "drafting_data", side_effect=BeforeDraft) as prepare, \
                        mock.patch.object(aq, "_add") as add:
                    if is_closed:
                        self.assertEqual(fc.queue_followups(self.root, "run-1")["created"], 0)
                        prepare.assert_not_called()
                    else:
                        with self.assertRaises(BeforeDraft):
                            fc.queue_followups(self.root, "run-1")
                    add.assert_not_called()
                self.assertEqual(json.dumps([reg, history, events, settings, old_queue], sort_keys=True), before)
                self.assertEqual(Cli.snapshot(self), files_before)


class ManualProduction(Base):
    def test_promise_plan_uses_effective_manual_delivery_without_changing_history(self):
        from campaign_tool.records import ask_gate

        today, promised = "2030-01-27", "2030-01-17"
        self.enable()
        entry = dict(row(state="determined", promised={"state": "passed", "date": promised}),
                     ledger_request_id="ledger-1")
        self.put_register([entry], as_of=today)
        reg = doc([entry], as_of=today)
        delivery = dict(agency_id="ag1", request_id="ledger-1", actor="test", event_id="delivery",
                        type="production", date=promised)
        correction = dict(delivery, event_id="correction", request_id="req-1", type="determination",
                          date="2030-01-20", corrects="delivery")
        approved = [dict(id="prior", status="approved", kind=fc.REMINDERS[1], updated_at=promised,
                         item_id=fc.item_id("ag1", "req-1", "promised", promised))]
        cases = (
            ("none", [], False),
            ("internal", [delivery], True),
            ("external", [dict(delivery, request_id="req-1")], True),
            ("after promise", [dict(delivery, date="2030-01-18")], True),
            ("on run day", [dict(delivery, date=today)], True),
            ("other request", [dict(delivery, request_id="other")], False),
            ("other agency", [dict(delivery, agency_id="ag2")], False),
            ("corrected", [delivery, correction], False),
            ("future correction", [delivery, dict(correction, date="2030-01-28")], True),
            ("future delivery", [dict(delivery, date="2030-01-28")], False),
            ("earlier installment", [dict(delivery, date="2030-01-15")], False),
        )
        for name, manual, held in cases:
            with self.subTest(name=name), mock.patch.object(tl, "read_manual_events", return_value=manual), \
                    mock.patch.object(fc, "read_register", return_value=reg), \
                    mock.patch.object(aq, "load_queue", return_value=approved), \
                    mock.patch.object(ask_gate, "drafting_data", return_value=None) as prepare, \
                    mock.patch.object(fc, "_add_open_draft", return_value=({"id": "fake"}, True)) as add:
                before = json.dumps([reg, manual, approved], sort_keys=True)
                files_before = Cli.snapshot(self)
                code, out, err = Cli.run_cli(self, "plan", "--project", str(self.root), "--run-id", "run-1")
                self.assertEqual((code, err), (0, ""))
                planned = json.loads(out)
                kinds = [] if held else [fc.REMINDERS[1], fc.NOTICE]
                self.assertEqual([c["kind"] for c in planned["candidates"]], kinds)
                self.assertEqual(fc.queue_followups(self.root, "run-1")["created"], len(kinds))
                self.assertEqual([call.args[3]["kind"] for call in add.call_args_list], kinds)
                self.assertEqual(prepare.called, not held)
                self.assertEqual(json.dumps([reg, manual, approved], sort_keys=True), before)
                self.assertEqual(Cli.snapshot(self), files_before)

    def test_delivery_committed_after_planning_holds_only_promised_draft(self):
        from campaign_tool.records.console_manual_events import append_events

        today, promised = "2030-01-27", "2030-01-17"
        self.enable()
        self.put_register([dict(row(promised={"state": "passed", "date": promised}), ledger_request_id="ledger-1")],
                          as_of=today)
        delivery = dict(agency_id="ag1", request_id="ledger-1", actor="test", event_id="delivery",
                        type="production", date=today)
        rendered, real_render = [], fc._render

        def append_while_preparing(candidate, *args):
            if not rendered:
                self.assertEqual(append_events(self.root, [delivery])["added"], 1)
            rendered.append(candidate["kind"])
            return real_render(candidate, *args)

        with mock.patch.object(fc, "_render", side_effect=append_while_preparing):
            result = fc.queue_followups(self.root, "run-1")
        self.assertEqual(rendered, list(fc.REMINDERS))
        self.assertEqual(result["created"], 1)
        self.assertEqual([draft["kind"] for draft in self.queued()], [fc.REMINDERS[0]])
        self.assertEqual(tl.read_manual_events(self.root / "manual-events.jsonl"), [delivery])
        self.assertFalse((self.root / "run-outputs/run-1/outcomes/timeline.json").exists())


class DueClocks(Base):
    run_cli = Cli.run_cli
    snapshot = Cli.snapshot

    def test_silence_validation_and_override(self):
        self.assertEqual(fc.load_settings(self.root)["default"]["silence_after_days"], 0)
        for scope in ("default", "agencies"):
            for bad in (31, -1, "3", True):
                with self.subTest(scope=scope, bad=bad):
                    entry = {"autonomy": "draft", "silence_after_days": bad}
                    self.settings({"schema": fc.SETTINGS_SCHEMA,
                                   scope: entry if scope == "default" else {"ag1": entry}})
                    settings = fc.load_settings(self.root)
                    self.assertTrue(settings["invalid"])
                    self.assertEqual(fc.plan(doc([row()]), settings, [], as_of=AS_OF), [])
        self.settings({"schema": fc.SETTINGS_SCHEMA,
                       "default": {"autonomy": "draft", "silence_after_days": 3},
                       "agencies": {"ag1": {"silence_after_days": 30}, "ag2": {"silence_after_days": 0}}})
        settings = fc.load_settings(self.root)
        self.assertFalse(settings["invalid"])
        self.assertEqual([fc._setting(settings, a)["silence_after_days"] for a in ("ag1", "ag2", "ag3")], [30, 0, 3])

    def test_grace_boundary_and_notice_unchanged(self):
        from datetime import date, timedelta
        self.enable(silence_after_days=5)
        settings = fc.load_settings(self.root)
        for kind in ("determination", "promised"):
            r = row(state="determined" if kind == "promised" else "past_due_reminder",
                    due="2030-01-12", promised={"state": "passed", "date": "2030-01-12"} if kind == "promised" else None)
            expected = [(kind, "2030-01-12", "2030-01-18")]
            self.assertEqual(fc.followup_due(r, fc._setting(settings, "ag1")), expected)
            for offset in range(1, 6):
                day = (date(2030, 1, 12) + timedelta(days=offset)).isoformat()
                self.assertEqual(fc.plan(doc([r]), settings, [], as_of=day), [])
            found = fc.plan(doc([r]), settings, [], as_of="2030-01-18")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["item_id"], fc.item_id("ag1", "req-1", kind, "2030-01-12"))
            approved = [{**found[0], "status": "approved", "updated_at": "2030-01-18T12:00:00Z"}]
            self.assertNotIn(fc.NOTICE, [c["kind"] for c in fc.plan(doc([r]), settings, approved, as_of="2030-01-27")])
            self.assertIn(fc.NOTICE, [c["kind"] for c in fc.plan(doc([r]), settings, approved, as_of="2030-01-28")])

    def test_first_plan_date_equivalence(self):
        from datetime import date, timedelta
        anchor = date(2030, 1, 12)
        for n in (0, 3):
            self.enable(silence_after_days=n)
            settings = fc.load_settings(self.root)
            for case in ("running", "due_today", "past_due_reminder", "upcoming", "passed", "determined", "unknown", "closed"):
                with self.subTest(n=n, case=case):
                    promised = case in ("upcoming", "passed")
                    base = anchor + timedelta(days={"running": 2, "past_due_reminder": -1, "upcoming": 2, "passed": -1}.get(case, 0))
                    r = row(state="determined" if promised else case if case != "closed" else "running",
                            due=None if case == "unknown" else base.isoformat(),
                            promised={"state": case, "date": base.isoformat()} if promised else None,
                            status="closed" if case == "closed" else "open")
                    expected = fc.followup_due(r, fc._setting(settings, "ag1"))
                    first = None
                    for offset in range(-2, 41):
                        day = anchor + timedelta(days=offset)
                        current = json.loads(json.dumps(r))
                        if promised:
                            current["promised"]["state"] = "passed" if day > base else "due_today" if day == base else "upcoming"
                        elif case not in ("determined", "unknown"):
                            current["deadline"]["state"] = "past_due_reminder" if day > base else "due_today" if day == base else "running"
                        if fc.plan(doc([current], day.isoformat()), settings, [], as_of=day.isoformat()):
                            first = day.isoformat()
                            break
                    self.assertEqual(first, expected[0][2] if expected else None)

    def test_clock_table_golden_and_identity(self):
        self.enable(silence_after_days=3)
        settings = fc.load_settings(self.root)
        rows = [row(request="overdue"), row(request="future", state="running", due="2030-02-08"),
                row(request="closed", status="closed"), row(request="unknown", state="unknown", due=None),
                row(request="promise", state="determined", promised={"state": "upcoming", "date": "2030-02-03"})]
        rows[0]["deadline"].update(base_due="2030-01-12", extended_due="2030-01-26")
        rows[3]["issues"] = ["missing_receipt"]
        timeline = {"requests": [{"agency_key": "ag1", "request_id": "overdue", "extension_chain": {"exceeds_14_days": True}},
                                 {"agency_key": "other", "request_id": "future", "extension_chain": {"exceeds_14_days": True}}]}
        approved = {"item_id": fc.item_id("ag1", "overdue", "determination", "2030-01-12"),
                    "kind": "reminder-no-response", "status": "approved", "updated_at": "2030-01-23T12:00:00Z"}
        inputs = json.dumps([rows, settings, timeline, approved], sort_keys=True)
        result = fc.clock_table(doc(rows), settings, [approved], timeline, as_of=AS_OF)
        self.assertEqual([r["request_id"] for r in result], ["overdue", "promise", "future", "closed", "unknown"])
        self.assertEqual(result[0], {"agency_key": "ag1", "request_id": "overdue", "basis": "recorded_receipt",
                         "base_due": "2030-01-12", "extended_due": "2030-01-26", "due": "2030-01-12",
                         "state": "past_due_reminder", "promised": {"state": "none", "date": None},
                         "followup_due": [{"clock_kind": "determination", "clock_date": "2030-01-12", "due_date": "2030-01-16"}],
                         "notice_due": "2030-02-02", "extension_limit_exceeded": True, "autonomy": "draft", "issues": [], "closed": False})
        self.assertTrue(result[3]["closed"])
        self.assertEqual(result[3]["followup_due"], [])
        self.assertEqual(result[4]["issues"], ["missing_receipt"])
        self.assertIsNone(result[2]["extension_limit_exceeded"])
        self.assertEqual(json.dumps([rows, settings, timeline, approved], sort_keys=True), inputs)
        for status in ("pending", "rejected", "cancelled", "expired"):
            queue = [{**approved, "status": status}]
            self.assertTrue(all(r["notice_due"] is None for r in fc.clock_table(doc(rows), settings, queue, as_of=AS_OF)))
        stale = {**approved, "item_id": fc.item_id("ag1", "overdue", "determination", "2030-01-01")}
        self.assertTrue(all(r["notice_due"] is None for r in fc.clock_table(doc(rows), settings, [stale], as_of=AS_OF)))
        self.assertEqual(fc.clock_table(doc(rows), settings, [approved, approved], timeline, as_of=AS_OF), result)

    def test_clocks_cli_optional_timeline_and_failures(self):
        from campaign_tool.records.outcomes.timeline import SCHEMA
        self.enable(silence_after_days=3)
        self.put_register([row()])
        argv = ("clocks", "--project", str(self.root), "--run-id", "run-1")
        before = self.snapshot()
        code, out, _ = self.run_cli(*argv)
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(out)[0]["extension_limit_exceeded"])
        self.assertEqual(self.snapshot(), before)
        path = self.root / "run-outputs/run-1/outcomes/timeline.json"
        path.parent.mkdir()
        timeline = {"schema": SCHEMA, "run_id": "run-1", "requests": [
            {"agency_key": "ag1", "request_id": "req-1", "extension_chain": {"exceeds_14_days": True}}]}
        path.write_text(json.dumps(timeline))
        before = self.snapshot()
        code, out, _ = self.run_cli(*argv)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)[0]["extension_limit_exceeded"])
        self.assertEqual(self.snapshot(), before)
        for bad in ("not json", json.dumps({**timeline, "run_id": "stale"}), json.dumps({**timeline, "requests": [None]})):
            path.write_text(bad)
            code, _, err = self.run_cli(*argv)
            self.assertEqual((code, err.strip()), (1, "timeline_unreadable"))
        path.unlink()
        path.symlink_to(self.root / "run-outputs/run-1" / fc.REGISTER_NAME)
        code, _, err = self.run_cli(*argv)
        self.assertEqual((code, err.strip()), (1, "timeline_unreadable"))
        self.assertEqual(self.run_cli("clocks", "--project", str(self.root), "--run-id", "missing")[0], 1)


class ReminderStatus(Base):
    def test_agency_clarification_holds_reminder_and_approved_escalation(self):
        self.enable()
        settings = fc.load_settings(self.root)
        overdue = row()
        reminder = fc.plan(doc([overdue]), settings, [], as_of=AS_OF)[0]
        approved = {"id": "approved-reminder", "item_id": reminder["item_id"],
                    "kind": reminder["kind"], "status": "approved", "updated_at": "2030-01-15"}
        queue = [approved.copy()]
        self.assertEqual([c["kind"] for c in fc.plan(doc([overdue]), settings, queue, as_of=AS_OF)],
                         ["reminder-no-response", "formal-notice-no-response"])
        control = row(request="ordinary-open")
        for status in ("clarification requested", "needs clarification", "clarify"):
            with self.subTest(status=status):
                report = doc([overdue | {"status": status}, control])
                for existing in ([], queue):
                    expected = [("ordinary-open", "reminder-no-response")]
                    planned = fc.plan(report, settings, existing, as_of=AS_OF)
                    self.assertEqual([(c["request_id"], c["kind"]) for c in planned], expected)
                    held = []
                    fc._plan(report, settings, existing, AS_OF, held=held)
                    status_row = fc.reminder_status(report, settings, existing, as_of=AS_OF)[0]
                    self.assertEqual(held, [{"agency_key": "ag1", "request_id": "req-1",
                                             "reason": status_row["reason"]}])
                    self.assertIn("reply", status_row["reason"].lower())
                    self.assertIsNone(status_row["state"])
                    self.assertNotIn("queue_id", status_row)
                    self.assertEqual((status_row["clock_date"], status_row["due"]), ("2030-01-12", "2030-01-13"))
        self.assertEqual(queue, [approved])

    def test_explicit_denial_holds_the_promised_reminder_without_changing_history(self):
        self.enable()
        settings = fc.load_settings(self.root)
        promise = {"state": "passed", "date": "2030-01-20"}
        before = dict(row(state="determined", status="partial", promised=promise),
                      ledger_request_id="ledger-1", production_at="2030-01-09")
        unrelated = row(request="unrelated", state="determined", promised=promise)
        reminder = fc.plan(doc([before]), settings, [], as_of=AS_OF)[0]
        prior = {"id": "prior-reminder", "item_id": reminder["item_id"],
                 "kind": fc.REMINDERS[1], "status": "approved", "updated_at": "2030-01-21"}
        queue = [prior.copy()]
        self.assertEqual([c["kind"] for c in fc.plan(doc([before]), settings, queue, as_of=AS_OF)],
                         [fc.REMINDERS[1], fc.NOTICE])

        for status in ("denied", "  DeNiEd  "):
            with self.subTest(status=status):
                denied = before | {"status": status}
                report = doc([denied, unrelated])
                held = []
                planned, _ = fc._plan(report, settings, queue, AS_OF, held=held)
                self.assertEqual([(c["request_id"], c["kind"]) for c in planned],
                                 [("unrelated", fc.REMINDERS[1])])
                result = fc.reminder_status(report, settings, queue, as_of=AS_OF)[0]
                self.assertEqual(held, [{"agency_key": "ag1", "request_id": "req-1", "reason": result["reason"]}])
                self.assertIn("review the denial", result["reason"].casefold())
                self.assertIsNone(result["state"])
                self.assertNotIn("queue_id", result)
                self.assertEqual((result["clock_date"], result["due"]), ("2030-01-20", "2030-01-21"))
                tied = fc.reminder_status(report, settings, queue, as_of=AS_OF, waiting={("ag1", "ledger-1")})[0]
                self.assertEqual(tied["reason"], fc.TIE_PENDING)
                unrecorded = denied | {"answer_arrived": {"state": "arrived_unrecorded"}}
                self.assertEqual(fc.reminder_status(doc([unrecorded]), settings, queue, as_of=AS_OF)[0]["reason"],
                                 fc.RECORD_FIRST)
        self.assertEqual(queue, [prior])

    def test_six_states_identity_and_purity(self):
        self.enable()
        settings = fc.load_settings(self.root)
        settings["agencies"].update({"off": {"autonomy": "off"},
                                      "wait": {"autonomy": "draft", "silence_after_days": 30}})
        rows = [row(request=s) for s in ("drafted", "approved", "rejected")]
        rows += [row("off", "off"), row("wait", "not_yet"), row(request="closed", status="closed")]
        queue = [{"id": s, "item_id": fc.item_id("ag1", s, "determination", "2030-01-12"),
                  "kind": fc.REMINDERS[0], "status": q, "updated_at": AS_OF}
                 for s, q in (("drafted", "pending"), ("approved", "approved"), ("rejected", "rejected"))]
        inputs = json.dumps([rows, settings, queue], sort_keys=True)
        with mock.patch("builtins.open", side_effect=AssertionError("IO")), mock.patch.object(os, "open", side_effect=AssertionError("IO")):
            result = fc.reminder_status(doc(rows), settings, queue, as_of=AS_OF)
            self.assertEqual(fc.reminder_status(doc(rows), settings, queue, as_of=AS_OF), result)
        self.assertEqual([r["state"] for r in result], ["drafted", "approved", "rejected", "off", "not_yet", "closed"])
        self.assertEqual(result[4]["due"], "2030-02-12")
        candidates = {c["item_id"] for c in fc.plan(doc(rows), settings, queue, as_of=AS_OF)}
        for r in result:
            ident = fc.item_id(*(r[k] for k in ("agency_key", "request_id", "clock_kind", "clock_date")))
            self.assertEqual(r["state"] in ("drafted", "approved", "rejected"),
                             ident in candidates and ident in {q["item_id"] for q in queue})
        self.assertEqual(json.dumps([rows, settings, queue], sort_keys=True), inputs)

    def test_no_false_ready_cancelled_expired_stale_duplicate_and_unqueued(self):
        self.enable()
        settings = fc.load_settings(self.root)
        request = row(state="determined", promised={"state": "passed", "date": "2030-01-20"})
        q = {"id": "draft", "item_id": fc.item_id("ag1", "req-1", "promised", "2030-01-20"),
             "kind": fc.REMINDERS[1], "status": "pending"}
        status = lambda rows, queue: fc.reminder_status(doc(rows), settings, queue, as_of=AS_OF)
        ready = status([request], [q])
        self.assertEqual(ready[0]["state"], "drafted")
        self.assertEqual(status([request], [q, q]), ready)
        held, = status([request, request.copy()], [q])
        self.assertEqual((held["state"], held["reason"]), (None, tl.AMBIGUOUS_IDENTITY))
        self.assertNotIn("queue_id", held)
        for state in ("cancelled", "expired"):
            result = status([request], [q | {"status": state}])[0]
            self.assertIsNone(result["state"])
            self.assertIn(state, result["reason"])
        for stale in (q | {"item_id": fc.item_id("ag1", "req-1", "promised", "2030-01-19")},
                      q | {"kind": fc.NOTICE}):
            self.assertNotIn("queue_id", status([request], [stale])[0])
        self.assertEqual(status([request], [])[0]["reason"], "No reminder draft queued")
        self.assertIn("needs checking", status([request | {"issues": ["bad_date"]}], [q])[0]["reason"])
        self.assertEqual(status([row(state="running", due="2030-03-01")], []), [])
        with self.assertRaisesRegex(ValueError, "as_of_invalid"):
            fc.reminder_status(doc([request]), settings, [], as_of="bad")


if __name__ == "__main__":
    unittest.main()


class Advisories(Base):
    MIXED = "The agency secretly shared data. Please respond under §6253."

    def render(self, text):
        def render(candidate, register, run_id, signoff=draft_templates.SIGNOFF):
            body, evidence = real(candidate, register, run_id, signoff)
            return body + "\n" + text, evidence
        real = fc._render
        return mock.patch.object(fc, "_render", render)

    def test_each_kind_gets_notes_body_unchanged_and_clean_gets_none(self):
        self.enable()
        self.put_register([row(), row(request="req-2", state="running", promised={"state": "passed", "date": "2030-01-20"})])
        with self.render("Thanks."):
            fc.queue_followups(self.root, "run-1")
        clean = self.queued()
        self.assertTrue(clean and all("limits" not in r["evidence"] for r in clean))
        self.put_register([row(), row(request="req-2", state="running", promised={"state": "passed", "date": "2030-01-20"})],
                          run="run-2")
        other = Path(tempfile.mkdtemp(dir=self.root.parent))
        other.chmod(0o700)
        self.assertEqual(len(clean), 2)
        # A fresh project: same registers, mixed wording.
        self.root = other / "p"
        self.root.mkdir(mode=0o700)
        self.enable()
        self.put_register([row(), row(request="req-2", state="running", promised={"state": "passed", "date": "2030-01-20"})])
        with self.render(self.MIXED):
            self.assertEqual(fc.queue_followups(self.root, "run-1")["created"], 2)
        rows = self.queued()
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertTrue(r["body"].endswith("\n" + self.MIXED))
            self.assertEqual(r["status"], "pending")
            self.assertTrue("(intent)" in r["evidence"]["limits"][0] and "former_cpra_citation" in r["evidence"]["limits"][-1])

    def test_existing_rows_never_rewritten_and_no_source_conflict(self):
        self.enable()
        self.put_register([row(), row(request="req-2")])
        fc.queue_followups(self.root, "run-1")  # pre-feature style rows: no limits
        first, second = self.queued()
        aq.edit(self.root, first["id"], "G", "My own wording")
        aq.reject(self.root, second["id"], "G", "not wanted")
        before = self.queued()
        self.put_register([row(), row(request="req-2")], run="run-2")
        with self.render(self.MIXED):
            again = fc.queue_followups(self.root, "run-2")
        self.assertEqual((again["created"], again["existing"]), (0, 2))
        self.assertEqual(self.queued(), before)
        self.assertTrue(all("limits" not in r["evidence"] for r in self.queued()))

    def test_new_row_limits_preserved_on_replay_even_if_scanner_differs(self):
        self.enable()
        self.put_register([row()])
        with self.render(self.MIXED):
            fc.queue_followups(self.root, "run-1")
        before = self.queued()
        self.put_register([row()], run="run-2")
        with self.render("Thanks."), mock.patch("campaign_tool.records.followup_advisories.notes",
                                                  side_effect=RuntimeError("PRIVATE")):
            again = fc.queue_followups(self.root, "run-2")
        self.assertEqual((again["created"], again["existing"]), (0, 1))
        self.assertEqual(self.queued(), before)

    def test_real_source_change_still_conflicts(self):
        self.enable()
        self.put_register([row()])
        with self.render(self.MIXED):
            fc.queue_followups(self.root, "run-1")
        real = fc._render

        def changed(candidate, register, run_id, signoff=draft_templates.SIGNOFF):
            body, evidence = real(candidate, register, run_id, signoff)
            return body, dict(evidence, clock_date="2030-01-13")
        self.put_register([row()], run="run-2")
        with mock.patch.object(fc, "_render", changed), self.assertRaises(aq.ApprovalQueueError):
            fc.queue_followups(self.root, "run-2")


def arrived(answer, *issues, **kw):
    r = row(issues=issues, **kw)
    r["answer_arrived"] = {"state": answer, "first_arrival": "2030-01-20T10:00:00Z", "occurrence_ids": ["o1"]}
    return r


class AnswerUnrecorded(Base):
    """DF2307-02: a reply that arrived (or may have) and is not recorded holds the reminder drafts."""

    def settings_for(self, **extra):
        settings = fc.load_settings(self.root)
        settings["agencies"] = {"ag1": dict({"autonomy": "draft", "notice_after_days": 10}, **extra)}
        return settings

    def test_unrecorded_and_unknown_skipped_once_and_counted(self):
        settings = self.settings_for()
        ident = fc.item_id("ag1", "req-1", "determination", "2030-01-12")
        prior = [{"item_id": ident, "kind": "reminder-no-response", "status": "approved",
                  "updated_at": "2030-01-10T10:00:00Z"}]  # old enough for the formal-notice ladder
        promised = {"state": "passed", "date": "2030-01-15"}  # a second overdue clock on the same row
        for state, issues in (("arrived_unrecorded", ()), ("unknown", ("arrival_unresolved",))):
            rows = [arrived(state, *issues, promised=promised)]
            found, counts = fc._plan(doc(rows), settings, prior, AS_OF)
            self.assertEqual(found, [])
            self.assertEqual(counts, {"skipped_off": 0, "skipped_issue": 0, "not_due": 0, "skipped_answer_unrecorded": 1,
                                  "skipped_tie_pending": 0})
        # none and the absent key behave as before: both clocks and the notice ladder draft
        for legacy in (arrived("none", promised=promised), row(promised=promised)):
            found, counts = fc._plan(doc([legacy]), settings, prior, AS_OF)
            self.assertEqual(sorted(c["kind"] for c in found),
                             sorted(["reminder-no-response", fc.NOTICE, "reminder-promised-date"]))
            self.assertEqual(counts["skipped_answer_unrecorded"], 0)
        # the held row is not also counted as off, issue or not due
        off = fc.load_settings(self.root)
        self.assertEqual(fc._plan(doc([arrived("arrived_unrecorded")]), off, [], AS_OF)[1],
                         {"skipped_off": 0, "skipped_issue": 0, "not_due": 0, "skipped_answer_unrecorded": 1,
                          "skipped_tie_pending": 0})

    def test_queue_summary_counts_and_existing_drafts_untouched(self):
        self.enable()
        self.put_register([row(request="old")])
        self.assertEqual(fc.queue_followups(self.root, "run-1")["created"], 1)
        before = json.dumps(self.queued(), sort_keys=True)
        self.put_register([arrived("arrived_unrecorded", request="old"), arrived("unknown", "arrival_unresolved", request="b"),
                           arrived("none", request="c")], run="run-2")
        out = fc.queue_followups(self.root, "run-2")
        self.assertEqual((out["created"], out["existing"], out["skipped_answer_unrecorded"]), (1, 0, 2))
        self.assertEqual([r["request_id"] for r in self.queued()], ["old", "c"])
        self.assertEqual(json.dumps([r for r in self.queued() if r["request_id"] == "old"], sort_keys=True),
                         json.dumps(json.loads(before), sort_keys=True))
        self.assertEqual(fc.queue_followups(self.root, "run-missing")["skipped_answer_unrecorded"], 0)

    def test_none_is_byte_identical_to_no_key(self):
        self.enable()
        self.put_register([row(request="a"), row(request="b", state="running")])
        fc.queue_followups(self.root, "run-1")
        plain = [(r["id"], r["body"], r["status"]) for r in self.queued()]
        self.put_register([arrived("none", request="a"), arrived("none", request="b", state="running")], run="run-2")
        out = fc.queue_followups(self.root, "run-2")
        self.assertEqual((out["created"], out["existing"], out["skipped_answer_unrecorded"]), (0, 1, 0))
        self.assertEqual([(r["id"], r["body"], r["status"]) for r in self.queued()], plain)

    def test_reminder_status_distinguishes_confirmed_and_unknown_arrival(self):
        settings = self.settings_for()
        rows = [arrived("arrived_unrecorded", request="u"), arrived("unknown", "arrival_unresolved", request="k"),
                arrived("none", request="n")]
        queue = [{"id": "q", "item_id": fc.item_id("ag1", "u", "determination", "2030-01-12"),
                  "kind": fc.REMINDERS[0], "status": "pending", "updated_at": AS_OF}]
        before = json.dumps([rows, settings, queue], sort_keys=True)
        result = fc.reminder_status(doc(rows), settings, queue, as_of=AS_OF)
        self.assertEqual([(r["request_id"], r["reason"]) for r in result],
                         [("u", "reply arrived; record it first"), ("k", "Reply status unclear; check the source"),
                          ("n", "No reminder draft queued")])
        for r in result[:2]:
            self.assertIsNone(r["state"])
            self.assertNotIn("queue_id", r)
        self.assertEqual(json.dumps([rows, settings, queue], sort_keys=True), before)

    def test_stage_output_carries_count(self):
        seam = Seam("test_outputs_seam_queues_pending_and_sends_nothing")
        seam.setUp()
        self.addCleanup(seam.doCleanups)
        seam.enable("a1")

        def write(project, run_id):
            seam.put_register([arrived("arrived_unrecorded", agency="a1", request="x"),
                               arrived("unknown", "arrival_unresolved", agency="a1", request="y"),
                               arrived("none", agency="a1", request="FB-01")], run=run_id)
        with mock.patch.object(register, "write_for_run", side_effect=write):
            code, result, run = seam.outputs(run="held-1")
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertEqual(result["counts"], {"input": 1, "output": 1, "failed": 0, "skipped": 2})
        self.assertEqual([r["request_id"] for r in seam.queued()], ["FB-01"])
        code, result, _ = seam.outputs()
        self.assertEqual(result["counts"]["skipped"], 0)
