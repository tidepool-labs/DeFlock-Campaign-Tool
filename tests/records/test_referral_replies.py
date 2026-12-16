"""Exercise the owner reading, normal stage writer and one-manifest reply join. All mail here is synthetic."""
import copy
import json
import unittest

from campaign_tool.records import approval_queue as aq, ask_gate, console_page_approve, draft_import, golive_draft_join
from campaign_tool.records import referral_replies as rr
from campaign_tool.records.outcomes import received_items as ri
from tests.records import test_ask_gate as checks, test_ask_ledger as ledger, test_draft_import as letters
from tests.records import test_golive_draft_join as join

SHA = "c" * 64
ITEM = ri.item_id(SHA)
KEY = aq.draft_id(ITEM, draft_import.KIND)
STAMP = "2026-03-12T18:00:00Z"


def source():
    letter = dict(letters.document(), agency_id="city", request_id="A", body=checks.BODY,
                  source_attachment_sha256=SHA, source_section="received-item-referral")
    letter["citations"] = [
        dict(source_type="timeline", source_id="INBOX:8", locator="Part 1", original_sha256=SHA,
             as_of="2026-03-12", verification="verified"), checks.claim("city#retention", "1")]
    return letter


def received(run):
    item = dict(item_id=ITEM, original_sha256=SHA, kind="other", received_at=STAMP, agency_id="city", request_id="A",
                kind_basis=dict(page=None, quote=None), extraction_status="current", findings=[],
                mail_basis=dict(part="1", page=None, quote="Information available on the city website."),
                filing=dict(agency_id="city", request_id="A", basis="reviewed", at=STAMP, kind="deflection"))
    return dict(run_id=run, schema=ri.SCHEMA, items=[item],
                mail_filing=dict(inbound=[dict(item_id=ITEM, received_at=STAMP, basis="reviewed",
                                               agency_id="city", request_id="A")]))


class Review(unittest.TestCase):
    csv = ledger.Ledger.csv
    save = ledger.Ledger.save
    make_receipt = checks.Review.make_receipt
    file = checks.Review.file

    def setUp(self):
        checks.Review.setUp(self)
        self.input = self.root / "referral-replies.json"
        self.write(source())
        self.doc = received("run")
        self.row = dict(rr.candidate(source(), "run"), id=KEY, revision=0, status="pending")
        self.make_receipt()
        self.file()

    def write(self, *inputs):
        ledger.write(self.input, {"schema": "records-referral-replies-v1", "inputs": list(inputs)})

    def test_go_live_links_only_to_a_decidable_reply_and_keeps_placement_open(self):
        from unittest.mock import Mock
        from campaign_tool.records import console_page_golive as live
        window = Mock()
        window.ask_history.return_value = ask_gate.evaluated(self.project, [self.row])
        window.queue_rows.return_value = [self.row]
        self.assertEqual(live._reply_to_review(window), KEY)
        rows = [dict(stage="13", pipeline=True, state="BUILT", next="live", label="Reply drafts")]
        page = live._plain(rows, reply_id=KEY)
        self.assertIn("0 of 1 records steps", page)
        self.assertNotIn("Nothing needs you", page)
        self.assertIn("/approve?id=" + KEY, page)
        self.assertIn("placement in Drafts still needs verification", page)
        rows.append(dict(stage="A4", pipeline=False, state="BUILT", next="gate", label="Sign-in"))
        page = live._plain(rows, reply_id=KEY)
        self.assertIn("2 steps wait for you", page)
        self.assertIn("console sign-in", page)
        self.assertIn("/approve?id=" + KEY, page)
        for change in (dict(status="approved"), dict(body="other"), dict(approval_unverified=True)):
            window.queue_rows.return_value = [dict(self.row, **change)]
            self.assertIsNone(live._reply_to_review(window))

    def test_needs_review_and_queue_writer_is_idempotent_for_current_inbound(self):
        self.assertTrue(ask_gate.eligible(ask_gate.evaluated(self.project, [self.row]), self.row))
        plan = aq._received_summary
        for change in ("missing", "same agent", "changed copy", "changed office"):
            with self.subTest(change=change):
                self.write(source())
                altered = copy.deepcopy(self.receipt)
                if change == "same agent":
                    altered["reviewer"]["agent"] = altered["drafter"]["agent"]
                if change == "changed copy":
                    self.write(dict(source(), body=checks.BODY + "\nExtra text"))
                if change == "changed office":
                    self.write(dict(source(), request_id="B"))
                ledger.write(self.root / "draft-reviews.json", {} if change == "missing" else {KEY: altered})
                self.assertEqual(plan(self.project, self.doc, "run", write=True)[0], 0)
        self.file()
        self.write(source())
        self.assertEqual(plan(self.project, self.doc, "run", write=False), (1, 0, 0))
        path = self.project / "received-items.json"
        ledger.write(path, self.doc)
        self.assertEqual(aq.queue_received_items(self.project, "run", path), dict(created=1, existing=0, skipped=0))
        self.assertEqual(plan(self.project, received("next"), "next", write=True), (0, 1, 0))
        queued, = [r for r in aq.load_queue(self.project) if r["id"] == KEY]
        self.assertEqual((queued["item_id"], queued["source_run_id"], queued["status"], queued["revision"]),
                         (ITEM, "run", "pending", 0))
        self.assertEqual(queued["evidence"], self.row["evidence"])
        self.assertFalse((self.project / "approvals" / "mail-drafts.jsonl").exists())
        text = console_page_approve.inbound(queued, {"received": {"doc": self.doc}})
        self.assertIn("They wrote", text)
        self.assertIn("city website", text)
        self.assertNotIn("could not be loaded", text)
        self.assertIn("/asks?agency=city", text)
        self.doc["items"][0]["mail_basis"]["quote"] = "<a>try</a>" + "z"*300
        text = console_page_approve.inbound(queued, {"received": {"doc": self.doc}})
        self.assertNotIn("<a>try", text)
        self.assertIn("&lt;a&gt;try", text)
        self.assertNotIn("z"*241, text)

    def test_never_turn_arbitrary_correspondence_or_a_hint_into_a_reply(self):
        self.assertTrue(rr.bound(self.row, self.doc))
        for mutate in (lambda d: d["mail_filing"]["inbound"].clear(),
                       lambda d: d["items"][0]["filing"].update(kind="auto_reply"),
                       lambda d: d["items"][0]["filing"].update(basis="thread"),
                       lambda d: d["items"][0].update(agency_id="park"),
                       lambda d: d["items"][0].update(extraction_status="unavailable"),
                       lambda d: d["items"][0].update(original_sha256="b" * 64),
                       lambda d: d["items"].append(d["items"][0])):
            bad = copy.deepcopy(self.doc)
            mutate(bad)
            self.assertFalse(rr.bound(self.row, bad))
        original = dict(letters.document()["citations"][0], original_sha256="d" * 64)
        updated = dict(source(), citations=[*source()["citations"], original])
        row = dict(rr.candidate(updated, "run"), id=KEY)
        self.assertFalse(rr.bound(row, self.doc))
        self.doc["items"].append(dict(item_id=ri.item_id("d"*64), original_sha256="d"*64))
        self.assertFalse(rr.bound(row, self.doc))
        original["verification"] = "verified"
        row = dict(rr.candidate(updated, "run"), id=KEY)
        self.assertTrue(rr.bound(row, self.doc))
        self.assertFalse(rr.bound(dict(row, evidence=dict(row["evidence"], source="terra-import")), self.doc))
        self.assertFalse(rr.bound(dict(row, body="edited"), self.doc))
        with self.assertRaises(aq.ApprovalQueueError):
            rr.candidate(dict(source(), followup_kind="reminder-no-response"), "run")

    def test_the_inbound_locator_must_name_the_reviewed_bytes_and_office(self):
        from campaign_tool.records import ask_ledger
        data = ask_ledger.load(self.project, mail=True)
        self.assertTrue(rr.same_mail(data, self.row))
        for folder, uid, sha in (("Sent", 5, SHA), ("INBOX", 8, "f" * 64)):
            row = copy.deepcopy(self.row)
            row["evidence"]["citations"][0].update(source_id=f"{folder}:{uid}", original_sha256=sha)
            self.assertFalse(rr.same_mail(data, row))
        data["active"]["INBOX", "92", "8"] = SHA
        self.assertFalse(rr.same_mail(data, self.row))
        self.doc["mail_filing"]["inbound"][0]["request_id"] = "B"
        self.assertFalse(rr.bound(self.row, self.doc))

    def template(self, simultaneous=False):
        from unittest.mock import patch
        from tests.records import test_approval_drafts as drafts
        # Enable the standalone template policy. Keep the renderer, independent referral review,
        # both plans, locks and real journal writer intact.
        standalone = patch.object(ask_gate, "drafting_data", return_value=None)
        standalone.start()
        self.addCleanup(standalone.stop)
        doc = copy.deepcopy(self.doc)
        doc["run_id"] = "gap"
        doc["items"][0].update(kind="response", kind_basis=dict(page=1, quote="Here are the records."),
                               findings=[drafts.finding(1)])
        if not simultaneous:
            doc["items"][0]["filing"]["kind"] = "records"
        return doc

    def submit(self, doc, write=True):
        return aq._received_summary(self.project, doc, doc["run_id"], write=write)

    def the_only_reply(self):
        row, = [r for r in aq.load_queue(self.project) if r["item_id"] == ITEM]
        return row

    def competing(self, first, second, kind):
        self.assertEqual(self.submit(first), (1, 0, 0))
        row = self.the_only_reply()
        self.assertEqual(row["kind"], kind)
        journal = self.project / "approvals" / "queue.jsonl"
        before = journal.read_bytes()
        for write in (False, True):
            with self.assertRaisesRegex(aq.ApprovalQueueError, "source_conflict"):
                self.submit(second, write)
            self.assertEqual(self.submit(first, write), (0, 1, 0))
        self.assertEqual(self.the_only_reply(), row)
        self.assertEqual(journal.read_bytes(), before)

    def test_template_already_queued_blocks_a_later_referral(self):
        self.competing(self.template(), self.doc, "followup-missing-records")

    def test_referral_already_queued_blocks_a_later_template(self):
        self.competing(self.doc, self.template(), draft_import.KIND)

    def test_different_inbound_and_nonmail_decision_are_not_competing_replies(self):
        from campaign_tool.records import draft_templates
        wanted = {KEY: rr.candidate(source(), "run")}
        rows = {"another": dict(item_id="other", kind="fee-reply"),
                "decision": dict(item_id=ITEM, kind=draft_templates.MESSAGE_LINK)}
        self.assertEqual(aq._match_received_items(wanted, rows), (wanted, 0))
        rows["another"].update(item_id=ITEM, status="approved")
        with self.assertRaisesRegex(aq.ApprovalQueueError, "source_conflict"):
            aq._match_received_items(wanted, rows)

    def test_two_plans_in_one_run_do_not_enter_the_queue(self):
        with self.assertRaisesRegex(aq.ApprovalQueueError, "source_conflict"):
            self.submit(self.template(simultaneous=True))
        self.assertFalse(any(r["item_id"] == ITEM for r in aq.load_queue(self.project)))

    def test_concurrent_writers_with_different_plans_claim_the_inbound_only_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from unittest.mock import patch
        ready, plan = Barrier(2), rr.plan

        def together(*args):
            result = plan(*args)
            ready.wait(timeout=10)
            return result

        def writer(doc):
            try:
                return self.submit(doc)
            except aq.ApprovalQueueError as error:
                return error.code

        with patch.object(rr, "plan", together), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(writer, [self.doc, self.template()]))
        self.assertCountEqual(results, [(1, 0, 0), "source_conflict"])
        self.assertIn(self.the_only_reply()["kind"], (draft_import.KIND, "followup-missing-records"))

    def test_duplicate_proposals_cannot_choose_by_order(self):
        self.write(source(), source())
        with self.assertRaisesRegex(aq.ApprovalQueueError, "source_conflict"):
            aq._received_summary(self.project, self.doc, "run", write=True)
        self.assertNotIn(KEY, {r["id"] for r in aq.load_queue(self.project)})


class Sealed(join.Join):
    def test_exact_join_requires_the_original_and_same_approved_revision(self):
        def edit(dest):
            def replace(path, rows):
                doc = json.loads(path.read_bytes())
                doc["rows"] += rows
                path.write_text(json.dumps(doc))

            candidate = dict(rr.candidate(source(), run), id=KEY, revision=0, status="approved")
            replace(dest / "console-model/queue.json", [candidate])
            replace(dest / "console-model/mail-drafts.json", [dict(queue_id=KEY, revision=0, state="placed")])
            path = dest / "run-outputs" / run / "outcomes" / "received-items.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(doc))

        for valid, run in ((False, join.RUN), (True, join.tcs.RUN2)):
            doc = received(run)
            if not valid:
                doc["mail_filing"]["inbound"].clear()
            name = self.make_export(run=run, mutate=edit)
            report = golive_draft_join.check(str(self.root), name, KEY, 0)
            self.assertEqual(report["code"], None if valid else "REPLY_NOT_REPLY_KIND")
        draft = dict(rr.candidate(source(), "run"), id=KEY, revision=0, status="pending")
        for placements in ([], [dict(queue_id=KEY, revision=0, state="placed")]):
            code = golive_draft_join._decide([draft], placements, KEY, 0, received=received("run"))[0]
            self.assertEqual(code, "REPLY_NOT_PLACED")
