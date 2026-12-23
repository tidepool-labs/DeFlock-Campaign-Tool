import json
import os
import re
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import public_packets as pp

T0 = 1_793_000_000
SHA = "a" * 64


def fake_verify(data, signature):
    # stand-in verifier: "SIG:<principal>:<hex of exact payload>" proves a signature over those bytes
    if not signature.startswith("SIG:") or signature.split(":")[2] != data.hex():
        raise approval.ApprovalError("bad")
    return signature.split(":")[1]


def doc(**extra):
    return {"kind": "document", "agency_key": "ex-pd", "request_id": "r1", "source": "doc-1", "title": "Policy released",
            "text": "Example PD released its ALPR policy on 2026-11-03.",
            "documents": [{"sha256": SHA, "date_received": "2026-11-03", "redaction_ids": ["red-1"]}], **extra}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = os.path.join(self.tmp.name, "p")
        patcher = mock.patch.object(pp.approval, "verify", fake_verify)
        patcher.start()
        self.addCleanup(patcher.stop)
        pp.init(self.project)

    def sign(self, data, who="g@x"):
        return f"SIG:{who}:{data.hex()}"

    def turn_on(self):
        pp.enable(self.project, self.sign(pp.switch_payload(self.project)), now=T0)

    def approved(self, packet=None, now=T0):
        got = pp.propose(self.project, packet or doc(), now=now)
        pp.approve(self.project, got["id"], self.sign(pp.payload(self.project, got["id"])), now=now)
        return got["id"]

    def code(self, fn, *a, **k):
        with self.assertRaises(pp.PacketError) as ctx:
            fn(*a, **k)
        return ctx.exception.code


class ProposeTests(Base):
    def test_kinds_and_duplicate(self):
        got = pp.propose(self.project, doc(), now=T0)
        self.assertEqual(got["result"], "proposed")
        self.assertEqual(pp.propose(self.project, doc(), now=T0 + 5)["result"], "duplicate")
        self.assertEqual(len(pp.status(self.project, now=T0)["packets"]), 1)
        summary = {"kind": "summary", "agency_key": "ex-pd", "source": "s1", "title": "Summary", "text": "Plain summary.",
                   "documents": doc()["documents"]}
        finding = {**summary, "kind": "finding", "source": "f1", "finding_state": "approved for public",
                   "citations": [{"ref": "Policy 462.3, page 4", "verified": True}]}
        for p in (summary, finding):
            self.assertEqual(pp.propose(self.project, p, now=T0)["result"], "proposed")
        # AGE-893: a finding's words carry no web address and no long hex id; other kinds may still link a page
        for text in ("See https://records.example.test/log", "See www.example.test", "Id 0123456789abcdef0123456789ABCDEF"):
            with self.subTest(text):
                self.assertEqual(self.code(pp.propose, self.project, {**finding, "text": text}, now=T0), "privacy_lint")
        self.assertEqual(pp.clean(doc(text="Read it at https://example.test/page"))["kind"], "document")

    def test_a_finding_proposed_under_older_rules_is_refused_at_approval(self):  # AGE-893
        base = {**doc(), "kind": "finding", "source": "f-old", "title": "Audit gap", "text": "Claim.",
                "finding_state": "approved for public", "citations": [{"ref": "Policy 462.3, page 4", "verified": True}]}
        for field in ({"title": "See www.example.test"}, {"text": "Id " + "0a" * 16},
                      {"citations": [{"ref": "https://records.example.test/log", "verified": True}]}):
            with self.subTest(field):
                with mock.patch.object(pp, "FINDING_REFUSED", re.compile(r"(?!)")):
                    ident = pp.propose(self.project, {**base, "source": "f-" + next(iter(field)), **field}, now=T0)["id"]
                signature = self.sign(pp.payload(self.project, ident))
                self.assertEqual(self.code(pp.approve, self.project, ident, signature, now=T0), "privacy_lint")
        self.assertEqual({r["status"] for r in pp.status(self.project, T0)["packets"]}, {"proposed"})

    def test_refusals(self):
        bad = {
            "kind_invalid": {**doc(), "kind": "tweet"},
            "redaction_missing": doc(documents=[{"sha256": SHA, "date_received": "2026-11-03", "redaction_ids": []}]),
            "document_required": {**doc(), "documents": []},
            "privacy_lint": doc(text="Call 805-555-1234 about plate 7ABC123."),
            "legal_claim_wording": doc(text="The sheriff is breaking the law and is illegal in this."),
            "unverified_citation": doc(citations=[{"ref": "Gov Code 7922", "verified": False}]),
            "finding_not_public": {**doc(), "kind": "finding", "source": "f", "finding_state": "reviewed",
                                   "citations": [{"ref": "p4", "verified": True}]},
            "agency_invalid": {**doc(), "agency_key": "../x"},
        }
        for code, packet in bad.items():
            with self.subTest(code):
                got = self.code(pp.propose, self.project, packet, now=T0)
                self.assertTrue(got == code or code == "legal_claim_wording", got)
        self.assertEqual(pp.status(self.project, now=T0)["packets"], [])

    def test_queue_row_only_when_approved_site_update(self):
        row = {"id": "q1", "kind": "next-site-update", "status": "approved", "agency_id": "ex-pd", "request_id": "agency-wide",
               "body": "Add a line to the agency page."}
        self.assertEqual(pp.from_queue(self.project, row, now=T0)["result"], "proposed")
        self.assertEqual(self.code(pp.from_queue, self.project, {**row, "status": "pending"}), "queue_row_invalid")


class ApprovalTests(Base):
    def test_unsigned_wrong_and_stale_signatures_refused(self):
        ident = pp.propose(self.project, doc(), now=T0)["id"]
        self.assertEqual(self.code(pp.approve, self.project, ident, "I approve", now=T0), "approval_required")
        self.assertEqual(self.code(pp.approve, self.project, ident, self.sign(b"other"), now=T0), "approval_required")
        old = self.sign(pp.payload(self.project, ident))
        pp.propose(self.project, doc(text="Example PD released a changed ALPR policy."), now=T0)  # revision 1
        self.assertEqual(self.code(pp.approve, self.project, ident, old, now=T0), "approval_required")
        self.assertEqual(pp.status(self.project, now=T0)["packets"][0]["revision"], 1)

    def test_new_revision_voids_approval(self):
        ident = self.approved()
        pp.propose(self.project, doc(text="Example PD released a changed ALPR policy."), now=T0)
        self.turn_on()
        self.assertEqual(self.code(pp.write_change, self.project, ident, now=T0), "packet_not_approved")

    def test_expired_and_cancelled_cannot_be_approved(self):
        ident = pp.propose(self.project, doc(), now=T0)["id"]
        sig = self.sign(pp.payload(self.project, ident))
        self.assertEqual(self.code(pp.approve, self.project, ident, sig, now=T0 + pp.EXPIRY_SECONDS + 1), "packet_expired")
        self.assertEqual(pp.status(self.project, now=T0 + pp.EXPIRY_SECONDS + 1)["packets"][0]["status"], "expired")
        pp.decide(self.project, ident, "cancelled", "g")
        self.assertEqual(self.code(pp.approve, self.project, ident, sig, now=T0), "packet_not_open")


class WriteTests(Base):
    def test_switch_off_kill_and_unsigned_enable(self):
        ident = self.approved()
        self.assertEqual(self.code(pp.write_change, self.project, ident, now=T0), "switch_off")
        self.assertEqual(self.code(pp.enable, self.project, "x", now=T0), "approval_required")
        with open(os.path.join(self.project, pp.SWITCH), "w") as f:  # hand edit alone does not turn it on
            f.write('{"enabled": true}')
        self.assertEqual(pp.switch_state(self.project), "OFF")
        self.turn_on()
        self.assertEqual(pp.switch_state(self.project), "ON")
        open(os.path.join(self.project, pp.KILL), "w").close()
        self.assertEqual(self.code(pp.write_change, self.project, ident, now=T0), "switch_off")
        os.unlink(os.path.join(self.project, pp.KILL))
        pp.turn_off(self.project, "g")
        self.assertEqual(self.code(pp.write_change, self.project, ident, now=T0), "switch_off")

    def test_writes_change_file_once_and_only_when_approved(self):
        open_id = pp.propose(self.project, doc(source="doc-2"), now=T0)["id"]
        ident = self.approved()
        self.turn_on()
        self.assertEqual(self.code(pp.write_change, self.project, open_id, now=T0), "packet_not_approved")
        got = pp.write_change(self.project, ident, now=T0 + 60)
        self.assertEqual(got["result"], "written")
        with open(os.path.join(self.project, got["file"])) as f:
            change = json.load(f)
        self.assertEqual((change["schema"], change["signed_by"], change["agency_key"]), ("records-site-change-v1", "g@x", "ex-pd"))
        self.assertTrue(change["target"].startswith("content/updates/ex-pd/"))
        self.assertEqual(change["documents"][0]["redaction_ids"], ["red-1"])
        self.assertEqual(pp.write_change(self.project, ident, now=T0 + 90)["result"], "existing")
        self.assertEqual(self.code(pp.decide, self.project, ident, "cancelled", "g"), "packet_not_open")
        self.assertEqual(sorted(os.listdir(os.path.join(self.project, pp.OUT))), [os.path.basename(got["file"])])

    def test_expired_or_rejected_approved_packet_not_written(self):
        ident = self.approved()
        self.turn_on()
        self.assertEqual(self.code(pp.write_change, self.project, ident, now=T0 + pp.EXPIRY_SECONDS + 1), "packet_expired")
        pp.decide(self.project, ident, "rejected", "g")
        self.assertEqual(self.code(pp.write_change, self.project, ident, now=T0), "packet_not_approved")
        self.assertFalse(os.path.exists(os.path.join(self.project, pp.OUT)))

    def test_cli_ships_off(self):
        self.assertEqual(pp.main(["status", "--project", self.project]), 0)
        self.assertEqual(pp.switch_state(self.project), "OFF")
        self.assertEqual(pp.main(["write", "--project", self.project, "--id", "0" * 16]), 1)

    def test_cli_cancel_and_reject_decide(self):
        for action in ("cancel", "reject"):
            ident = pp.propose(self.project, doc(source="cli-" + action), now=T0)["id"]
            self.assertEqual(pp.main([action, "--project", self.project, "--id", ident]), 0)
            row = [r for r in pp.status(self.project, now=T0)["packets"] if r["id"] == ident][0]
            self.assertEqual(row["status"], action + ("led" if action == "cancel" else "ed"))
            self.assertEqual(self.code(pp.approve, self.project, ident, self.sign(b"x"), now=T0), "packet_not_open")


class ReadOnlyTests(Base):
    def copy(self, name="copy"):
        copy = os.path.join(self.tmp.name, name)
        shutil.copytree(self.project, copy)
        return copy

    def seal(self, copy):
        """Make the copy 0500/0400: nothing in it can be created, locked for write or changed."""
        for base, dirs, names in os.walk(copy):
            for n in names:
                os.chmod(os.path.join(base, n), 0o400)
        os.chmod(copy, 0o500)
        self.addCleanup(os.chmod, copy, 0o700)

    def listing(self, root):
        return sorted((n, stat.S_IMODE(os.stat(os.path.join(root, n)).st_mode)) for n in os.listdir(root))

    def test_read_only_reads_a_sealed_copy_and_creates_nothing(self):
        ident = pp.propose(self.project, doc(), now=T0)["id"]
        copy = self.copy()  # the payload names the project, so the default answers are taken on the copy itself
        expected = (pp.pending(copy, T0), pp.status(copy, T0), pp.payload(copy, ident))
        self.seal(copy)
        before = self.listing(copy)
        self.assertEqual((pp.pending(copy, T0, read_only=True), pp.status(copy, T0, read_only=True),
                          pp.payload(copy, ident, read_only=True)), expected)
        self.assertEqual(self.listing(copy), before)
        with self.assertRaises(OSError):  # the default still needs a writable lock: unchanged
            pp.pending(copy, T0)

    def test_read_only_with_no_packet_evidence_is_empty_and_creates_no_lock(self):
        bare = os.path.join(self.tmp.name, "bare")
        os.mkdir(bare)
        self.assertEqual(pp.pending(bare, T0, read_only=True), [])
        self.assertEqual(pp.status(bare, T0, read_only=True), {"switch": "OFF", "packets": []})
        self.assertEqual(self.code(pp.payload, bare, "0" * 16, read_only=True), "packet_unknown")
        self.assertEqual(os.listdir(bare), [])
        self.assertEqual(pp.pending(bare, T0), [])  # the default call still creates its lock
        self.assertEqual(os.listdir(bare), [pp.LOCK])

    def test_read_only_with_evidence_but_no_lock_is_unavailable_not_empty(self):
        ident = pp.propose(self.project, doc(), now=T0)["id"]
        os.unlink(os.path.join(self.project, pp.LOCK))
        for call in (lambda: pp.pending(self.project, T0, read_only=True), lambda: pp.status(self.project, T0, read_only=True),
                     lambda: pp.payload(self.project, ident, read_only=True)):
            self.assertEqual(self.code(call), "packets_unavailable")
        self.assertFalse(os.path.lexists(os.path.join(self.project, pp.LOCK)))

    def test_read_only_still_refuses_unknown_and_corrupt(self):
        pp.propose(self.project, doc(), now=T0)
        self.assertEqual(self.code(pp.payload, self.project, "0" * 16, read_only=True), "packet_unknown")
        with open(os.path.join(self.project, pp.JOURNAL), "ab") as journal:
            journal.write(b"not json\n")
        self.assertEqual(self.code(pp.status, self.project, T0, read_only=True), "journal_invalid")


class CreateOnlyTests(Base):
    def journal(self):
        from pathlib import Path
        path = Path(self.project) / pp.JOURNAL
        return path.read_bytes() if path.exists() else b""

    def test_create_only_absent_and_exact_recovery(self):
        first = pp.propose(self.project, doc(), now=T0, create_only=True)
        before = self.journal()
        self.assertEqual(pp.propose(self.project, doc(), now=T0 + 1, create_only=True),
                         dict(first, result="duplicate"))
        self.assertEqual(self.journal(), before)

    def test_create_only_cancel_after_preflight_changes_no_journal(self):
        ident = pp.propose(self.project, doc(), now=T0)["id"]
        self.assertEqual(pp.status(self.project, now=T0)["packets"][0]["status"], "proposed")
        pp.decide(self.project, ident, "cancelled", "tester", now=T0 + 1)
        before = self.journal()
        self.assertEqual(self.code(pp.propose, self.project, doc(), now=T0 + 2, create_only=True), "packet_conflict")
        self.assertEqual(self.journal(), before)
        self.assertEqual(pp.propose(self.project, doc(), now=T0 + 3, only_new=True)["revision"], 1)

    def test_create_only_refuses_changed_and_conflicting_revision(self):
        pp.propose(self.project, doc(), now=T0)
        before = self.journal()
        self.assertEqual(self.code(pp.propose, self.project, doc(text="Other wording."), now=T0, create_only=True), "packet_conflict")
        self.assertEqual(self.journal(), before)
        pp.propose(self.project, doc(text="Other wording."), now=T0)
        before = self.journal()
        self.assertEqual(self.code(pp.propose, self.project, doc(text="Other wording."), now=T0, create_only=True), "packet_conflict")
        self.assertEqual(self.journal(), before)

    def test_create_only_refuses_all_terminal_and_expired_states(self):
        for status in ("rejected", "approved", "written", "expired"):
            with self.subTest(status=status):
                packet = doc(source="case-" + status)
                ident = pp.propose(self.project, packet, now=T0)["id"]
                if status == "rejected":
                    pp.decide(self.project, ident, status, "tester", now=T0)
                elif status in ("approved", "written"):
                    pp.approve(self.project, ident, self.sign(pp.payload(self.project, ident)), now=T0)
                    if status == "written":
                        self.turn_on()
                        pp.write_change(self.project, ident, now=T0)
                before = self.journal()
                now = T0 + pp.EXPIRY_SECONDS + 1 if status == "expired" else T0
                self.assertEqual(self.code(pp.propose, self.project, packet, now=now, create_only=True), "packet_conflict")
                self.assertEqual(self.journal(), before)


class ProvenanceTests(Base):
    def packet(self):
        import hashlib
        queue = "b" * 64
        packet = doc(kind="summary", source="queue-" + queue)
        packet["draft_provenance"] = {
            "schema": "records-draft-promotion-provenance-v1", "source_project_id": "a" * 16,
            "queue_id": queue, "queue_revision": 2,
            "body_sha256": hashlib.sha256(packet["text"].encode()).hexdigest(), "evidence_sha256": "c" * 64,
            "approval_signature_sha256": "d" * 64, "reviewed_sources_sha256": "e" * 64,
            "source_attachment_sha256": "f" * 64, "source_section": "section", "source_run_id": "run-1",
            "target": {"website": "example.invalid", "page": "agency", "section": "records"},
            "citations": [{"source_type": "original", "source_id": SHA, "locator": "page 1",
                           "as_of": "2026-11-03", "verification": "verified"}], "correction": None}
        return packet

    def test_legacy_payload_bytes_unchanged_without_draft_provenance(self):
        packet = pp.clean(doc())
        row = {"id": pp.packet_id(packet), "revision": 0, "packet": packet}
        expected = "\n".join([f"project: {pp.project_id(self.project)}", f"id: {row['id']}", "kind: document",
                              "agency: ex-pd", "request: r1", "title: Policy released", "text:", doc()["text"],
                              "documents:", pp._canon(packet["documents"]), "citations:", "[]"])
        self.assertEqual(pp.review_text(self.project, row).encode(), expected.encode())
        self.assertEqual(pp._payload(self.project, row), approval.payload(pp.SCOPE, row["id"], expected, round_=0))
        self.assertNotIn("draft_provenance", packet)

    def test_provenance_retained_and_bound_to_packet_signature(self):
        packet = self.packet()
        clean = pp.clean(packet)
        self.assertEqual(clean["draft_provenance"], packet["draft_provenance"])
        ident = pp.propose(self.project, packet, now=T0)["id"]
        signature = self.sign(pp.payload(self.project, ident))
        packet["draft_provenance"]["target"]["section"] = "changed"
        self.assertEqual(self.code(pp.propose, self.project, packet, now=T0, create_only=True), "packet_conflict")
        pp.propose(self.project, packet, now=T0)
        self.assertEqual(self.code(pp.approve, self.project, ident, signature, now=T0), "approval_required")

    def test_closed_provenance_digest_kind_size_and_types(self):
        for key, value in (("extra", True), ("body_sha256", "0" * 64), ("queue_revision", True),
                           ("source_project_id", "bad"), ("correction", {}), ("target", {"website": "only"}),
                           ("citations", []), ("source_section", "x" * 129)):
            packet = self.packet()
            packet["draft_provenance"][key] = value
            self.assertEqual(self.code(pp.clean, packet), "draft_provenance_invalid")
        packet = self.packet()
        packet["kind"] = "document"
        self.assertEqual(self.code(pp.clean, packet), "draft_provenance_invalid")
        packet = self.packet()
        packet["draft_provenance"]["target"]["section"] = "x" * (128 * 1024)
        self.assertEqual(self.code(pp.clean, packet), "draft_provenance_invalid")


if __name__ == "__main__":
    unittest.main()
