"""Private synthetic review receipts. These exercises never send, sign for an owner, or place anything."""
from datetime import timedelta
import io
import json
import sys
import unittest
from unittest import mock

from campaign_tool.records import approval_queue as aq, ask_gate as gate, ask_ledger as ledger
from campaign_tool.records import case_builder, console_export, console_snapshot
from campaign_tool.records.console_page_asks import assessment
from tests.records import test_ask_ledger as fixture

STRATEGY = """- \x60city/timing\x60 Does the retention schedule match actual removals?
- \x60city@INBOX:8\x60 Plans arrived. | Final inventory unknown. | Ask for the dated register.
- \x60park/timing\x60 Which maintenance dates are missing?
"""
BODY = "For January 1 through March 31, 2026, please provide\n1. The signed disposal register for district notebooks."


class Review(unittest.TestCase):
    save = fixture.Ledger.save
    csv = fixture.Ledger.csv

    def setUp(self):
        fixture.Ledger.setUp(self)
        self.path = self.root / "SOURCE-OF-TRUTH.md"
        self.path.write_text(STRATEGY, encoding="utf-8")
        self.path.chmod(0o600)
        self.row = aq.add_draft(self.project, item_id="example", agency_id="city", request_id="A",
                                kind=aq.CORRESPONDENCE, source_run_id="example-run", body=BODY, evidence={})
        self.data = ledger.load(self.project)
        self.data["strategy"] = gate.strategy(STRATEGY)
        self.detail = {"number": "1", "custodian": "City", "from": "2026-01-01", "through": "2026-03-31",
                       "question": "timing", "record": "disposal register", "verdict": "NEW"}
        self.make_receipt()

    def make_receipt(self, verdict="SEND"):
        self.packet = gate.packet(self.data, self.row)
        self.receipt = dict(basis=self.packet["basis"], verdict=verdict, review_ref="test-1",
                            drafter=dict(agent="d", model="one"), approver=dict(family="x"),
                            reviewer=dict(agent="r", model="two", family="y"), asks=[self.detail])

    def file(self):
        fixture.write(self.root / "draft-reviews.json", {self.row["id"]: self.receipt})

    def outcome(self):
        return gate.check(self.data, self.row, self.receipt, self.now)["verdict"]

    def test_independence_and_exact_binding(self):
        self.assertEqual(self.outcome(), "SEND")
        for field, value in (("family", " X "), ("model", "One"), ("agent", "d"), ("model", "unknown")):
            with self.subTest(field=field), mock.patch.dict(self.receipt["reviewer"], {field: value}):
                self.assertEqual(self.outcome(), "HOLD")
        for change in ({"review_ref": ""}, {"reviewer": "d"}, {"basis": "other"}, {"asks": []}):
            with mock.patch.dict(self.receipt, change):
                self.assertEqual(self.outcome(), "HOLD")
        for change in ({"body": BODY + "!"}, {"revision": 1}, {"evidence": {"envelope": {"subject": "other"}}},
                       {"status": "approved"}, {"edit_pending": True}, {"approval_unverified": "failed"}):
            with mock.patch.dict(self.row, change):
                self.assertEqual(self.outcome(), "HOLD")
        for verdict in ("FIX", "HOLD"):
            self.make_receipt(verdict)
            self.assertEqual(self.outcome(), verdict)

    def test_coverage_must_still_be_current_when_viewed(self):
        self.file()
        dest = self.project.parent / "export"
        dest.mkdir(mode=0o700)
        console_export.write_model(self.project, dest, self.now.timestamp(), {ledger.MODEL: ledger.model})
        pin = console_snapshot.Pin(dest, "sample", aq._project_id(self.project), "test", self.now.isoformat())
        source = console_snapshot.SnapshotSource(pin)
        doc = source.ask_history()
        self.assertTrue(gate.eligible(doc, self.row))
        self.assertIn("specificity 4/4", assessment(doc, self.row))
        self.assertNotIn("drafter", json.dumps(doc))
        self.assertEqual(gate.result(doc, self.row, self.now + timedelta(hours=24))["verdict"], "HOLD")
        self.assertFalse(gate.eligible(doc, dict(self.row, revision=5)))
        source.ask_fallback = True
        self.assertFalse(gate.eligible(source.ask_history(), self.row))
        self.assertFalse(gate.eligible(None, self.row))
        self.assertTrue(gate.eligible(None, {"kind": "message_link"}))

    def test_follow_up_needs_a_real_outstanding_ask_and_residual_reason(self):
        self.row["body"] = BODY.replace("disposal register", "permit history disposition")
        self.detail.update(record="permit history")
        self.make_receipt()
        self.assertIn("Sent:5#5", self.packet["items"][0]["prior"])
        self.assertEqual(self.outcome(), "FIX")
        self.detail.update(verdict="FOLLOW-UP", prior="Sent:5#5", reason="The release omitted the permit history")
        self.make_receipt()
        self.assertEqual(self.outcome(), "SEND")
        for change in (dict(reason=""), dict(prior="Other#5"), dict(prior="Sent:5#4")):
            with mock.patch.dict(self.detail, change):
                self.make_receipt()
                self.assertEqual(self.outcome(), "FIX")
        self.data["agencies"]["city"]["asks"][1]["status"] = "closed"
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")

    def test_already_held_scope_and_substantive_second_paragraph(self):
        self.row["body"] += "\n\nAlso include the internal page fact from the inspection register."
        self.make_receipt()
        self.assertIn("F1 p.2", self.packet["items"][0]["held"])
        self.assertEqual(self.outcome(), "FIX")
        self.detail.update(exclude="only later invoices", held=["F1 p.2"])
        self.make_receipt()
        self.assertEqual(self.outcome(), "FIX")
        self.row["body"] = BODY + " Exclude the internal page fact from the inspection register."
        self.detail["exclude"] = "Exclude the internal page fact from the inspection register"
        self.make_receipt()
        self.assertEqual(self.outcome(), "SEND")

    def test_date_question_custodian_record_and_neutrality(self):
        for change in ({"from": ""}, {"through": "2025-03-31"}, {"from": "2026-02-01"},
                       {"custodian": "Other"}, {"question": "settled"}, {"record": "documents"},
                       {"verdict": "unknown"}, {"record": "a different report"}):
            with self.subTest(change=change), mock.patch.dict(self.detail, change):
                self.make_receipt()
                self.assertEqual(self.outcome(), "FIX")
        for extra in ("We aim to remove the devices.", "Any and all information please."):
            self.row["body"] = BODY + "\n\n" + extra
            self.make_receipt()
            self.assertEqual(self.outcome(), "FIX")

    def test_ambiguous_or_unaccounted_item_blocks(self):
        for value in ("1. Log\n1. Next", "1. Log\n3. Third", "1. First. 2. Next", "• 1. Item", "1. "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ledger.numbered(value)
        self.row["body"] = BODY + "\n2. Inspection log"
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")
        self.row["body"] = BODY.replace("1. ", "")
        self.make_receipt()
        self.assertEqual(self.outcome(), "HOLD")

    def test_changed_coverage_or_unread_strategy_withholds_approval(self):
        self.file()
        gate.require_clear(self.project, [self.row])
        self.path.write_text(STRATEGY + "\nNew scope\n", encoding="utf-8")
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            gate.require_clear(self.project, [self.row])
        self.path.write_text(STRATEGY, encoding="utf-8")
        self.catalog["mail"]["c" * 64][0]["text"] += " Correction."
        self.save()
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            gate.require_clear(self.project, [self.row])
        self.data["strategy"]["lessons"].clear()
        self.assertEqual(self.outcome(), "HOLD")

    def test_partial_receipt_affects_only_its_office_and_unclassified_mail_blocks(self):
        self.file()
        self.receipts.append(dict(self.receipts[-1], uid=12, sha256="e" * 64))
        self.sync["messages"] += 1
        self.sync["folders"][1]["messages"] += 1
        self.save()
        self.assertFalse(gate.eligible(ledger.model(self.project), self.row))
        self.catalog["unresolved"] = {"e" * 64: ["park"]}
        self.save()
        data = ledger.model(self.project)
        self.assertTrue(gate.eligible(data, self.row))
        self.assertTrue(ledger.gaps(data, "park"))
        self.assertFalse(ledger.gaps(data, "city"))

    def test_writer_rechecks_without_touching_history_or_loading_the_queue_under_lock(self):
        claims = {"sub": "example", "email": "reader@example.test", "iat": 123, "token_sha256": "a" * 64}
        def click(body):
            return aq.edit_and_click_approve(self.project, self.row["id"], "Reader", body, claims, expected_revision=0)
        with self.assertRaisesRegex(aq.ApprovalQueueError, "ask_review_required"):
            click(BODY)
        self.file()
        with self.assertRaisesRegex(aq.ApprovalQueueError, "approve_unsaved_text"):
            click(BODY + ".")
        self.assertEqual(aq.load_queue(self.project), [self.row])
        with mock.patch.object(aq, "load_queue", side_effect=AssertionError):
            self.assertEqual(click(BODY)["status"], "approved")
        self.assertEqual(click(BODY)["status"], "approved")  # replay

    def test_review_packet_has_only_local_locators_and_digests(self):
        sink = io.StringIO()
        with mock.patch.object(sys, "argv", ["gate", "--project", str(self.project), "--agency", "city",
                                            "--id", self.row["id"]]), mock.patch("sys.stdout", sink):
            gate.main()
        doc = json.loads(sink.getvalue())
        self.assertEqual(doc["basis"], self.packet["basis"])
        self.assertEqual(doc["verdict"], "HOLD")
        self.assertNotIn("internal page fact", sink.getvalue())
        self.assertNotIn("notebooks", sink.getvalue())

    def test_connected_drafter_requires_coverage_and_strategy_first(self):
        self.assertIn({"item_text": "Inspection log\nand photographs", "state": "produced"},
                      case_builder._asks(self.project, "city"))
        self.path.write_text("- \x60city/timing\x60 Is this still open?\n")
        with self.assertRaisesRegex(case_builder.CaseError, "ask_history_incomplete"):
            case_builder._asks(self.project, "city")  # unassessed reply
        with self.assertRaisesRegex(case_builder.CaseError, "ask_history_incomplete"):
            case_builder._asks(self.project, "park")  # no open question
