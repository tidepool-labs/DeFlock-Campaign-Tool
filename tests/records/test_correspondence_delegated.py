"""AGE-746: correspondence drafts G approved in one chat message are approved for Drafts placement without a per-item
signature, only when their exact approval payload is pinned (APPROVED_DRAFTS). Placement still never sends."""
import contextlib
import email
import errno
import hashlib
import io
import json
import sys
from email import policy
from unittest import mock

from campaign_tool.records import approval_queue as aq, draft_import as di, mail_drafts as md
from tests.records.test_draft_import import document
from tests.records.test_mail_drafts import Base

REF = "AGE-2095#315ae184-fe5b-4b06-a294-6fbfb749b5d1"
PISMO_REF = "AGE-2095#f3331f21-9093-4334-a0b0-ddb0f72cec1e"
OTHER_REF = "AGE-2095#892c8261-8bb0-459d-9b62-e5f6fcd2f3da"
ACTOR = "model opus-5.5 DeFlock owner on G delegation"


def digest(project, row):
    return hashlib.sha256(aq.approval_payload(project, row["id"])).hexdigest()


class DelegatedDraftTests(Base):
    def imported(self, key, to=None):
        doc = document()
        doc["draft_key"] = key
        if to is not None:
            doc["envelope"]["to"] = to
        path = self.root / ("%s.json" % key)
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(di.main(["--project", str(self.project), "--file", str(path), "--apply"]), 0)
        ident = json.loads(out.getvalue())["id"]
        return next(r for r in aq.load_queue(self.project) if r["id"] == ident)

    def two(self):
        return [self.imported("letter-1"), self.imported("letter-2")]

    def pin(self, rows, ref=REF):
        return mock.patch.object(aq, "APPROVED_DRAFTS", {ref: frozenset(digest(self.project, r) for r in rows)})

    def status(self):
        return {r["id"]: (r["status"], r["revision"]) for r in aq.load_queue(self.project)}

    def queue_bytes(self):
        return (self.project / "approvals" / "queue.jsonl").read_bytes()

    def test_approves_exactly_the_pinned_drafts_once_and_places_them_unsent(self):
        a, b = self.two()
        approved = {r["id"]: digest(self.project, r) for r in (a, b)}  # what G approved, before any write
        with self.pin([a, b]):
            self.assertEqual(aq.delegate_drafts(self.project, REF, ACTOR), 2)
            before = self.queue_bytes()
            self.assertEqual(aq.delegate_drafts(self.project, REF, ACTOR), 0)  # exact replay writes nothing
            self.assertEqual(self.queue_bytes(), before)
            rows = {r["id"]: r for r in aq.load_queue(self.project)}
            for row in (a, b):
                got = rows[row["id"]]
                self.assertEqual((got["status"], got["revision"], got["approved_by"]), ("approved", 1, ACTOR))
                self.assertEqual(got["approval_evidence"], {"signed_revision": 0, "project": aq._project_id(self.project),
                                                            "delegation": REF, "payload_sha256": approved[row["id"]]})
            self.assertEqual(self.place()["placed"], 2)  # Drafts APPEND only (Base trips on SMTP, sockets and HTTP)
        self.assertEqual(len(self.fake.messages), 2)
        self.assertEqual({p["state"] for p in md.placements(self.project)}, {"placed"})

    def test_an_edited_rejected_missing_or_extra_pinned_draft_refuses_the_whole_batch(self):
        a, b = self.two()
        with self.pin([a, b]):
            aq.edit(self.project, b["id"], "operator", "Changed letter\n")  # another payload: not what G approved
            before = self.queue_bytes()
            with self.assertRaises(aq.ApprovalQueueError) as caught:
                aq.delegate_drafts(self.project, REF, ACTOR)
            self.assertEqual(caught.exception.code, "stale_revision")
            self.assertEqual(self.queue_bytes(), before)
            self.assertEqual(self.status()[a["id"]], ("pending", 0))
        self.tearDown_project()
        a, b = self.two()
        pin = self.pin([a, b])  # G approved both at revision 0; one is rejected afterwards
        aq.reject(self.project, b["id"], "operator", "superseded")
        with pin, self.assertRaises(aq.ApprovalQueueError) as caught:
            aq.delegate_drafts(self.project, REF, ACTOR)
        self.assertEqual(caught.exception.code, "stale_revision")
        self.assertEqual(self.status()[a["id"]], ("pending", 0))
        with mock.patch.object(aq, "APPROVED_DRAFTS", {REF: frozenset((digest(self.project, a), "f" * 64))}):
            with self.assertRaises(aq.ApprovalQueueError):  # a pinned draft that is not in the queue
                aq.delegate_drafts(self.project, REF, ACTOR)
        self.assertEqual(self.status()[a["id"]], ("pending", 0))

    def test_a_batch_refused_for_capacity_leaves_the_queue_unchanged(self):
        a, b = self.two()
        before = self.queue_bytes()
        one = aq._batch_append_bytes([aq._event("approve", a["id"], 1, ACTOR, approval={
            "signed_revision": 0, "project": aq._project_id(self.project), "principal": ACTOR, "signature": "",
            aq.DELEGATION: {"reference": REF, "payload_sha256": digest(self.project, a)}})])
        with self.pin([a, b]), mock.patch.object(aq, "MAX_JOURNAL", len(before) + len(one) + 16):  # room for one, not two
            with self.assertRaises(aq.ApprovalQueueError) as caught:
                aq.delegate_drafts(self.project, REF, ACTOR)
            self.assertEqual(caught.exception.code, "queue_invalid")
            self.assertEqual(self.queue_bytes(), before)
            self.assertEqual(self.status(), {a["id"]: ("pending", 0), b["id"]: ("pending", 0)})
            self.assertEqual(self.place()["placed"], 0)

    def test_a_partial_write_or_failed_sync_leaves_no_partial_batch(self):
        """#2232 RETURN: a short write followed by ENOSPC, or a failed fsync, must not keep the first approval or a torn
        line; the journal is truncated back to its last committed size."""
        real_write, real_fsync = aq.os.write, aq.os.fsync

        def short_then_full(fd, data):
            if not calls:
                calls.append("short")
                return real_write(fd, bytes(data[:len(data) // 2 + 7]))  # past the first line, inside the second
            raise OSError(errno.ENOSPC, "No space left on device")

        def sync_fails_once(fd):
            if not calls:
                calls.append("sync")
                raise OSError(errno.EIO, "I/O error")
            return real_fsync(fd)

        a, b = self.two()
        for fault in ({"write": short_then_full}, {"fsync": sync_fails_once}):
            calls = []
            before = self.queue_bytes()
            with self.pin([a, b]), mock.patch.multiple(aq.os, **fault):
                with self.assertRaises(aq.ApprovalQueueError) as caught:
                    aq.delegate_drafts(self.project, REF, ACTOR)
            self.assertEqual(caught.exception.code, "queue_io")
            self.assertTrue(calls, fault)
            self.assertEqual(self.queue_bytes(), before)  # readable, nothing approved, no torn line
            self.assertEqual(self.status(), {a["id"]: ("pending", 0), b["id"]: ("pending", 0)})
        with self.pin([a, b]):
            self.assertEqual(aq.delegate_drafts(self.project, REF, ACTOR), 2)  # the retry then commits the batch

    def test_unpinned_reference_or_kind_is_refused_and_outbound_keeps_the_signature(self):
        a, _ = self.two()
        for pinned in ({}, {OTHER_REF: frozenset((digest(self.project, a),))}):
            with mock.patch.object(aq, "APPROVED_DRAFTS", pinned), self.assertRaises(aq.ApprovalQueueError) as caught:
                aq.delegate_drafts(self.project, REF, ACTOR)
            self.assertEqual(caught.exception.code, "delegation_unapproved")
        self.assertEqual(self.status()[a["id"]], ("pending", 0))
        with self.assertRaises(aq.ApprovalQueueError) as caught:  # the ordinary approve still needs a signature
            aq.approve(self.project, a["id"], {"kind": "ssh", "signature": ""})
        self.assertEqual(caught.exception.code, "approval_required")

    def test_a_forged_or_unpinned_delegated_approval_never_materializes(self):
        a, b = self.two()
        project = aq._project_id(self.project)
        forged = [
            {"reference": REF, "payload_sha256": digest(self.project, a)},  # not pinned (empty pin)
            {"reference": REF, "payload_sha256": "f" * 64},
        ]
        with mock.patch.object(aq, "APPROVED_DRAFTS", {REF: frozenset(("f" * 64,))}):
            for row, grant in zip((a, b), forged):
                with aq._Store(self.project, True) as store:
                    store.append([aq._event("approve", row["id"], 1, ACTOR, approval={
                        "signed_revision": 0, "project": project, "principal": ACTOR, "signature": "",
                        aq.DELEGATION: grant})])
            rows = {r["id"]: r for r in aq.load_queue(self.project)}
            for row in (a, b):
                self.assertEqual(rows[row["id"]]["status"], "pending")
                self.assertEqual(rows[row["id"]]["approval_unverified"], "untrusted")
            self.assertEqual(self.place()["placed"], 0)

    def test_pin_removed_reads_unverified_and_queue_stays_readable(self):
        a, b = self.two()
        with self.pin([a, b]):
            aq.delegate_drafts(self.project, REF, ACTOR)
        with mock.patch.object(aq, "APPROVED_DRAFTS", {}):
            rows = aq.load_queue(self.project)
        self.assertEqual({r["status"] for r in rows}, {"pending"})
        self.assertEqual({r.get("approval_unverified") for r in rows}, {"untrusted"})

    def test_the_pin_is_well_formed(self):
        for reference, digests in aq.APPROVED_DRAFTS.items():
            self.assertRegex(reference, aq.DELEGATION_REF)
            self.assertIsInstance(digests, frozenset)
            self.assertTrue(digests)
            for value in digests:
                self.assertRegex(value, aq.HEX64)
        self.assertEqual(len(aq.APPROVED_DRAFTS[REF]), 5)
        self.assertEqual(len(aq.APPROVED_DRAFTS[PISMO_REF]), 1)  # the both-recipient Pismo letter (G 12-10 09:2x)
        self.assertFalse(aq.APPROVED_DRAFTS[REF] & aq.APPROVED_DRAFTS[PISMO_REF])
        self.assertFalse(set(aq.APPROVED_DRAFTS[REF]) & set(aq.APPROVED_TIE_BATCHES.values()))

    def test_a_pinned_two_recipient_letter_is_placed_unsent_to_both(self):
        both = ["clerk@agency.example", "records@agency.example"]
        row = self.imported("letter-both", to=both)
        with self.pin([row], ref=PISMO_REF):
            self.assertEqual(aq.delegate_drafts(self.project, PISMO_REF, ACTOR), 1)
            self.assertEqual(self.place()["placed"], 1)
        msg = email.message_from_bytes(self.fake.messages[0]["raw"], policy=policy.default)
        self.assertEqual([a.addr_spec for a in msg["To"].addresses], both)
        self.assertIsNone(msg["Cc"])

    def test_cli_delegate_drafts(self):
        a, b = self.two()
        out = io.StringIO()
        argv = ["records approvals", "delegate-drafts", "--project", str(self.project), "--reference", REF,
                "--actor", ACTOR]
        with self.pin([a, b]), mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            self.assertEqual(aq.main(), 0)
        self.assertEqual(out.getvalue().strip(), '{"approved": 2}')
