"""First-draft handoff across a synthetic export, decision journal and fake Drafts mailbox."""
import email
import hashlib
import imaplib
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from email import policy
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import approval_queue as aq
from campaign_tool.records import console_apply, draft_residue, draft_templates, followup_clock
from campaign_tool.records import mail_drafts as md
from tests.approval_signing import Signer
from tests.records.test_console_journal import Journal
from tests.records.test_console_model import RUN
from tests.records.test_mail_drafts import USER, FakeIMAP

AGENCY_KEY, AGENCY, REQ, CLOCK_DATE, AS_OF = "ex-pd", "Example Police Department", "PRA-2026-0142", "2026-11-10", "2026-11-29"
SIGNATURE_TEXT = "G Example, Records Coordinator"


def reminder_body(signature):
    return draft_templates.render_followup(
        "reminder-no-response", agency=AGENCY, request_id=REQ, asked="all policies", request_date="2026-10-20",
        clock_kind="determination", clock_date=CLOCK_DATE, deadline={}, limits=[], as_of=AS_OF, signature=signature)


class FirstDraftChain(Journal):
    def setUp(self):
        super().setUp()
        self.item = followup_clock.item_id(AGENCY_KEY, REQ, "determination", CLOCK_DATE)
        self.rid = aq.add_draft(self.live, item_id=self.item, kind="reminder-no-response", agency_id=AGENCY_KEY,
                                request_id=REQ, body=reminder_body(SIGNATURE_TEXT),
                                evidence={"source": "register", "run_id": RUN, "agency_key": AGENCY_KEY, "request_id": REQ,
                                          "clock_kind": "determination", "clock_date": CLOCK_DATE, "register_sources": []},
                                source_run_id=RUN)["id"]
        self.ledger_sha = self.sha(self.live / "processing-v1" / "ledger.sqlite")
        private = self.tmp / "private"
        private.mkdir(mode=0o700)
        pw = private / "pw"
        pw.write_text("synthetic-secret\n")
        pw.chmod(0o600)
        self.pw = pw
        self.config_path = self.write_config(private, "drafts.json")
        self.fake = FakeIMAP()
        self.connect = mock.Mock(side_effect=self.fake.factory)

    def write_config(self, private, name, **override):
        data = {"host": "imap.example.invalid", "port": 993, "user": USER,
                "password_file": str(self.pw), "folder": "Drafts"}
        data.update(override)
        path = private / name
        path.write_text(json.dumps({k: v for k, v in data.items() if v is not None}))
        path.chmod(0o600)
        return path

    @staticmethod
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def exported_payload(self, ident):
        model = json.loads((self.root / "current" / "console-model" / "queue.json").read_text())
        return model["payloads"][ident]

    def apply(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = console_apply.main(["--project", str(self.live), "--from-journal", str(self.j / "decisions.jsonl")])
        self.assertEqual((code, err.getvalue()), (0, ""))
        return [line.split(" ", 3)[3] for line in out.getvalue().splitlines()]

    def row(self):
        return next(r for r in aq.load_queue(self.live) if r["id"] == self.rid)

    def console_approve(self, signature):
        row = self.row()
        return self.decide("/approvals/approve", id=self.rid, signature=signature, body=row["body"],
                           expected_revision=str(row["revision"]))[0]

    def assert_pending_apply(self):
        self.assertIn("pending apply", self.get("/review?id=" + self.rid))

    def place(self, **kw):
        return md.place(self.live, md.load_config(self.config_path), factory=self.connect, **kw)

    # T1: Acknowledging approval must not apply it, and retry must not append another draft.
    def test_t1_chain_pending_row_to_placed_draft_and_idempotent_replay(self):
        self.assertEqual(draft_residue.codes(self.row()["body"]), [])  # NAME wording: placeable body
        self.make_export()
        self.up()
        payload = self.exported_payload(self.rid)
        self.assertIn("\nproject: " + self.pid + "\n", payload)      # bound to THIS project's realpath id
        self.assertEqual(self.console_approve(self.signer.sign(payload.encode())), 303)
        self.assertEqual(self.row()["status"], "pending")
        (event,) = self.lines()
        self.assertEqual((event["action"], event["target_id"], event["revision_seen"]), ("approve", self.rid, 0))
        self.assert_pending_apply()
        self.assertEqual(self.apply(), ["APPLIED"])                      # the records run verifies + approves
        row = self.row()
        self.assertEqual((row["status"], row["revision"], row["approval_evidence"]["signed_revision"]), ("approved", 1, 0))
        self.assertEqual(row["approved_by"], "owner@example.invalid")   # the anchor's principal, not a typed name
        # B3: exact placement uses the POST-approval revision (1), not the signed revision (0)
        summary = self.place(only_id=self.rid, only_revision=1)
        self.assertEqual((summary["placed"], summary["existing"], summary["failed"]), (1, 0, 0))
        self.assertEqual(self.fake.calls, ["select", "search", "append", "logout"])  # IMAP APPEND only, no SMTP
        self.assertEqual(self.fake.folders, ['"Drafts"'])
        msg = email.message_from_bytes(self.fake.messages[0]["raw"], policy=policy.default)
        self.assertIsNone(msg["To"])                                     # reminder item ids never match a ledger thread
        self.assertIsNone(msg["In-Reply-To"])
        self.assertEqual(msg["Subject"], "Records request %s follow-up" % REQ)
        self.assertEqual(msg["From"], USER)
        self.assertEqual((msg["X-Records-Queue-Id"].strip(), msg["X-Records-Revision"].strip()), (self.rid, "1"))
        # The text MIME part normalizes line endings and terminates the last line.
        approved_body = row["body"].replace("\r\n", "\n").replace("\r", "\n")
        if not approved_body.endswith("\n"):
            approved_body += "\n"
        self.assertEqual(msg.get_content().replace("\r\n", "\n"), approved_body)
        (journal_row,) = [r for r in md.placements(self.live) if r["queue_id"] == self.rid]
        self.assertEqual((journal_row["state"], journal_row["threaded"], journal_row["thread_reason"]),
                         ("placed", False, "thread_not_found"))
        again = self.place(only_id=self.rid, only_revision=1)           # replay: nothing appended again
        self.assertEqual((again["placed"], again["skipped"]), (0, 1))
        self.assertEqual(self.fake.calls.count("append"), 1)
        self.assertEqual(self.sha(self.live / "processing-v1" / "ledger.sqlite"), self.ledger_sha)  # ledger untouched
        self.assertEqual(self.apply(), ["ALREADY"])                      # a second records run re-applies nothing

    # T2: An unavailable trust anchor must not authorize placement or consume the decision.
    def test_t2_anchor_unavailable_defers_and_a_later_run_applies(self):
        self.make_export()
        self.up()
        sig = self.signer.sign(self.exported_payload(self.rid).encode())
        self.assertEqual(self.console_approve(sig), 303)
        with mock.patch.object(approval, "TRUSTED_SIGNERS", self.tmp / "missing-anchor"):
            out = self.apply()
        self.assertEqual(out[0], "DEFERRED")                             # receipt-less: retried at every later run
        self.assertIn("unavailable", out[1])                             # "anchor or verifier unavailable" = the mount readback
        self.assertEqual(self.row()["status"], "pending")
        self.assertEqual(console_apply.receipts(self.live), {})
        self.assert_pending_apply()
        with self.assertRaises(md.MailDraftError) as held:
            self.place(only_id=self.rid, only_revision=1)
        self.assertEqual(held.exception.code, "exact_revision_not_current")
        self.connect.assert_not_called()
        self.assertEqual(self.apply(), ["APPLIED"])                      # same journal, anchor back: applied once

    # T3: Trust must bind both the signer and the project of the exported payload.
    def test_t3_untrusted_signature_is_refused_and_placement_stays_impossible(self):
        stranger = Signer(principal="stranger@example.invalid")
        self.addCleanup(stranger.close)
        self.make_export()
        self.up()
        payload = self.exported_payload(self.rid)
        self.assertEqual(self.console_approve(stranger.sign(payload.encode())), 303)
        self.assertEqual(self.apply(), ["SIGNATURE_REFUSED"])
        self.assertEqual(self.row()["status"], "pending")
        for rev, code in ((0, "exact_not_approved"), (1, "exact_revision_not_current")):
            with self.assertRaises(md.MailDraftError) as held:
                self.place(only_id=self.rid, only_revision=rev)
            self.assertEqual(held.exception.code, code)
        self.connect.assert_not_called()
        # a copy-signed payload (other project id) is refused on this project too
        other = payload.replace("\nproject: " + self.pid + "\n", "\nproject: " + aq._project_id(self.tmp / "copy") + "\n")
        self.assertEqual(self.console_approve(self.signer.sign(other.encode())), 303)
        self.assertEqual(self.apply(), ["ALREADY", "SIGNATURE_REFUSED"])
        self.assertEqual((self.row()["status"], self.row()["revision"]), ("pending", 0))

    # T4: Skipping the residue check would connect even for a signed reminder missing its request date.
    def test_t4_signed_reminder_without_request_date_is_refused_before_imap(self):
        req = "PRA-2026-0143"
        body = draft_templates.render_followup(
            "reminder-no-response", agency=AGENCY, request_id=req, asked="all policies",
            request_date=None, clock_kind="determination", clock_date=CLOCK_DATE,
            deadline={}, limits=[], as_of=AS_OF, signature=SIGNATURE_TEXT)
        self.assertEqual(draft_residue.codes(body), ["edit_placeholder"])
        self.assertIn("[EDIT ME: request date not recorded]", body)
        rid = aq.add_draft(self.live, item_id=followup_clock.item_id(AGENCY_KEY, req, "determination", CLOCK_DATE),
                           kind="reminder-no-response", agency_id=AGENCY_KEY, request_id=req, body=body,
                           evidence={"source": "register"}, source_run_id=RUN)["id"]
        aq.approve(self.live, rid, {"kind": "ssh", "signature": self.signer.sign(aq.approval_payload(self.live, rid))})
        summary = self.place(only_id=rid, only_revision=1)
        self.assertEqual((summary["placed"], summary["failed"]), (0, 1))
        (jr,) = [r for r in md.placements(self.live) if r["queue_id"] == rid]
        self.assertEqual((jr["state"], jr["code"]), ("failed", "body_has_draft_residue"))
        self.connect.assert_not_called()

    # T5: A preview must not connect; unsafe configuration must fail closed.
    def test_t5_dry_run_connects_nothing_and_config_without_drafts_folder_is_refused(self):
        aq.approve(self.live, self.rid, {"kind": "ssh", "signature": self.signer.sign(aq.approval_payload(self.live, self.rid))})
        before = sorted(p.name for p in (self.live / "approvals").iterdir())
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(imaplib, "IMAP4_SSL", side_effect=AssertionError("unexpected IMAP connection")) as connect, \
                redirect_stdout(out), redirect_stderr(err):
            code = md.main(["place", "--project", str(self.live), "--config", str(self.config_path),
                            "--queue-id", self.rid, "--revision", "1", "--dry-run"])
        self.assertEqual((code, err.getvalue()), (0, ""))
        summary = json.loads(out.getvalue())
        self.assertEqual((summary["would_place"], summary["placed"]), (1, 0))
        connect.assert_not_called()
        self.assertEqual(sorted(p.name for p in (self.live / "approvals").iterdir()), before)  # no journal file written
        private = self.tmp / "private"
        for name, override in (("nofolder.json", {"folder": None}), ("inbox.json", {"folder": "INBOX"})):
            with self.assertRaises(md.MailDraftError) as held:
                md.load_config(self.write_config(private, name, **override))
            self.assertEqual(held.exception.code, "folder_required")
        loose = self.write_config(private, "loose.json")
        loose.chmod(0o644)
        with self.assertRaises(md.MailDraftError):
            md.load_config(loose)                                        # owner-only or nothing
