"""AGE-746: correspondence drafts G approved in one chat message are approved for Drafts placement without a per-item
signature, only when their exact approval payload is pinned (APPROVED_DRAFTS). Placement still never sends."""
import contextlib
import email
import errno
import hashlib
import io
import json
import stat
import sys
from email import policy
from unittest import mock

from campaign_tool.records import approval_queue as aq, draft_import as di, mail_drafts as md
from tests.records.test_draft_import import document
from tests.records.test_mail_drafts import Base

REF = "AGE-2095#315ae184-fe5b-4b06-a294-6fbfb749b5d1"
PISMO_REF = "AGE-2095#f3331f21-9093-4334-a0b0-ddb0f72cec1e"
PARKS_REF = "AGE-746#c13deb44-e67c-4885-ae5d-6eef707181e5"
OTHER_REF = "AGE-2095#892c8261-8bb0-459d-9b62-e5f6fcd2f3da"
ACTOR = "model opus-5.5 DeFlock owner on G delegation"


def digest(project, row):
    return hashlib.sha256(aq.approval_payload(project, row["id"])).hexdigest()


@contextlib.contextmanager
def dir_sync_fails_after_rename(calls, names=None):
    """Fail the one directory fsync that follows each journal rename (the commit point), for the journals in ``names``
    (default: any). Every other fsync, including each session's durability barrier before it reads, is real."""
    real_fsync, real_rename, armed = aq.os.fsync, aq.os.rename, []

    def rename(src, dst, *args, **kwargs):
        result = real_rename(src, dst, *args, **kwargs)
        if names is None or dst in names:
            armed.append(dst)
        return result

    def fsync(fd):
        if armed and stat.S_ISDIR(aq.os.fstat(fd).st_mode):
            armed.clear()
            calls.append("dir")
            raise OSError(errno.EIO, "I/O error")
        return real_fsync(fd)
    with mock.patch.object(aq.os, "rename", rename), mock.patch.object(aq.os, "fsync", fsync):
        yield


@contextlib.contextmanager
def every_dir_sync_fails(calls):
    """A persistent fault: every directory fsync fails (the barrier included)."""
    real_fsync = aq.os.fsync

    def fsync(fd):
        if stat.S_ISDIR(aq.os.fstat(fd).st_mode):
            calls.append("dir")
            raise OSError(errno.EIO, "I/O error")
        return real_fsync(fd)
    with mock.patch.object(aq.os, "fsync", fsync):
        yield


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

    def test_a_failed_write_sync_rename_or_cleanup_leaves_the_journal_whole(self):
        """#2232 RETURN x2: the journal is never written in place. A short write then ENOSPC, a failed sync, a failed
        rename, or a failed rename whose temp-file cleanup also fails leaves the exact old journal (nothing to roll
        back); the retry then commits the whole batch."""
        real_write, real_fsync, real_unlink = aq.os.write, aq.os.fsync, aq.os.unlink

        def short_then_full(fd, data):
            if not calls:
                calls.append("short")
                return real_write(fd, bytes(data[:len(data) // 2 + 7]))
            raise OSError(errno.ENOSPC, "No space left on device")

        def sync_fails_once(fd):
            if not calls:
                calls.append("sync")
                raise OSError(errno.EIO, "I/O error")
            return real_fsync(fd)

        def rename_fails(*args, **kwargs):
            calls.append("rename")
            raise OSError(errno.EIO, "I/O error")

        def cleanup_fails(*args, **kwargs):
            if calls:  # the stale-temp unlink before writing works; the cleanup after the failed rename does not
                calls.append("unlink")
                raise OSError(errno.EROFS, "Read-only file system")
            return real_unlink(*args, **kwargs)

        a, b = self.two()
        faults = ({"write": short_then_full}, {"fsync": sync_fails_once}, {"rename": rename_fails},
                  {"rename": rename_fails, "unlink": cleanup_fails})
        for fault in faults:
            calls = []
            before = self.queue_bytes()
            with self.pin([a, b]), mock.patch.multiple(aq.os, **fault):
                with self.assertRaises(aq.ApprovalQueueError) as caught:
                    aq.delegate_drafts(self.project, REF, ACTOR)
            self.assertEqual(caught.exception.code, "queue_io")
            self.assertEqual(len(calls), len(fault), fault)
            self.assertEqual(self.queue_bytes(), before)  # the exact old journal: nothing approved, no torn line
            self.assertEqual(self.status(), {a["id"]: ("pending", 0), b["id"]: ("pending", 0)})
        self.assertTrue((self.project / "approvals" / ".queue.jsonl.tmp").exists())  # the failed cleanup's leftover
        with self.pin([a, b]):
            self.assertEqual(aq.delegate_drafts(self.project, REF, ACTOR), 2)  # the retry commits the whole batch
            self.assertEqual(self.status(), {a["id"]: ("approved", 1), b["id"]: ("approved", 1)})
        self.assertFalse((self.project / "approvals" / ".queue.jsonl.tmp").exists())

    def dir_sync_fails(self, calls):
        """Fail only the directory fsync after a rename (the step after the rename commits the journal)."""
        return dir_sync_fails_after_rename(calls)

    def test_a_failed_directory_sync_after_the_rename_is_committed_but_unsynced(self):
        """#2232 RETURN x3 + x4: after the rename the batch is committed and visible, so a failed directory fsync is
        neither a no-write refusal (queue_io) nor ordinary success: the shared writer and every caller report
        queue_unsynced / journal_unsynced, and a dependent action (the next Drafts placement) does not run."""
        calls = []
        a, b = self.two()
        before = self.queue_bytes()
        approvals = aq._open_chain(str(self.project / "approvals"))
        try:  # the shared writer itself
            with self.dir_sync_fails(calls), self.assertRaises(aq.ApprovalQueueError) as caught:
                aq._append_atomic(approvals, "probe.jsonl", b"x\n", aq.MAX_JOURNAL)
        finally:
            aq.os.close(approvals)
        self.assertEqual((caught.exception.code, calls), (aq.UNSYNCED, ["dir"]))
        self.assertEqual((self.project / "approvals" / "probe.jsonl").read_bytes(), b"x\n")  # committed, visible
        self.assertEqual(self.queue_bytes(), before)
        calls.clear()
        with self.pin([a, b]):
            with self.dir_sync_fails(calls), self.assertRaises(aq.ApprovalQueueError) as caught:
                aq.delegate_drafts(self.project, REF, ACTOR)
            self.assertEqual((caught.exception.code, calls), (aq.UNSYNCED, ["dir"]))  # not queue_io, not a count
            self.assertEqual(self.status(), {a["id"]: ("approved", 1), b["id"]: ("approved", 1)})  # the visible state
            self.assertFalse((self.project / "approvals" / ".queue.jsonl.tmp").exists())
            self.assertEqual(aq.delegate_drafts(self.project, REF, ACTOR), 0)  # a replay: committed already
            calls.clear()
            with self.dir_sync_fails(calls), self.assertRaises(md.MailDraftError) as caught:
                self.place()  # the first Drafts APPEND is journaled unsynced: placement stops there
            self.assertEqual((caught.exception.code, calls), ("journal_unsynced", ["dir"]))
            self.assertEqual(len(self.fake.messages), 1)  # the second letter was not placed
            self.assertEqual([p["state"] for p in md.placements(self.project)], ["placed"])  # committed, visible
            self.assertEqual(self.place()["placed"], 1)  # the next ordinary run places the other one only
        self.assertEqual(len(self.fake.messages), 2)
        self.assertEqual({p["state"] for p in md.placements(self.project)}, {"placed"})

    def test_after_an_unsynced_commit_no_session_acts_until_the_directory_sync_succeeds(self):
        """#2232 RETURN x5 (1): a batch committed but not confirmed on disk (queue_unsynced) is visible, so every
        later session, in any process, first syncs the approvals directory under its lock (the durability barrier).
        While that sync keeps failing, a retry, an edit or a Drafts placement refuses (queue_io / journal_io) and
        writes, approves and places nothing; once a sync succeeds the committed state is durable and work resumes."""
        calls = []
        a, b = self.two()
        with self.pin([a, b]):
            with self.dir_sync_fails(calls), self.assertRaises(aq.ApprovalQueueError) as caught:
                aq.delegate_drafts(self.project, REF, ACTOR)
            self.assertEqual(caught.exception.code, aq.UNSYNCED)
            before = self.queue_bytes()
            with every_dir_sync_fails(calls):
                with self.assertRaises(aq.ApprovalQueueError) as caught:
                    aq.delegate_drafts(self.project, REF, ACTOR)  # the retry: not a "0, already done" success
                self.assertEqual(caught.exception.code, "queue_io")
                with self.assertRaises(aq.ApprovalQueueError) as caught:
                    aq.edit(self.project, a["id"], "operator", "Corrected letter\n", expected_revision=1)
                self.assertEqual(caught.exception.code, "queue_io")
                with self.assertRaises((aq.ApprovalQueueError, md.MailDraftError)) as caught:
                    self.place()
                self.assertIn(caught.exception.code, ("queue_io", "journal_io"))
                with self.assertRaises(md.MailDraftError) as caught:
                    with md._Journal(self.project, True):
                        pass
                self.assertEqual(caught.exception.code, "journal_io")
            self.assertEqual(self.queue_bytes(), before)  # nothing written while unconfirmed
            self.assertEqual(self.fake.messages, [])  # nothing placed
            self.assertFalse((self.project / "approvals" / md.JOURNAL).exists())
            self.assertEqual(aq.delegate_drafts(self.project, REF, ACTOR), 0)  # the sync succeeds: durable, a replay
            self.assertEqual(self.place()["placed"], 2)
        self.assertEqual(len(self.fake.messages), 2)

    def test_an_edit_of_an_approved_letter_with_a_failed_directory_sync_is_unsynced_and_never_placed(self):
        """#2232 RETURN x4: an edit of an approved letter whose directory sync fails is not acknowledged as success;
        the edit is committed (the row is pending at the new revision), so the old approved text is never placed."""
        calls = []
        a, b = self.two()
        with self.pin([a, b]):
            aq.delegate_drafts(self.project, REF, ACTOR)
            with self.dir_sync_fails(calls), self.assertRaises(aq.ApprovalQueueError) as caught:
                aq.edit(self.project, a["id"], "operator", "Corrected letter\n", expected_revision=1)
            self.assertEqual((caught.exception.code, calls), (aq.UNSYNCED, ["dir"]))
            row = next(r for r in aq.load_queue(self.project) if r["id"] == a["id"])
            self.assertEqual((row["status"], row["revision"], row["body"]), ("pending", 2, "Corrected letter\n"))
            self.assertEqual(self.place()["placed"], 1)  # only b: the edited letter needs a fresh approval
        self.assertEqual(len(self.fake.messages), 1)
        self.assertEqual({p["queue_id"] for p in md.placements(self.project)}, {b["id"]})

    def test_cli_reports_unsynced_distinctly(self):
        a, b = self.two()
        err, calls = io.StringIO(), []
        argv = ["records approvals", "delegate-drafts", "--project", str(self.project), "--reference", REF,
                "--actor", ACTOR]
        with self.pin([a, b]), mock.patch.object(sys, "argv", argv), contextlib.redirect_stderr(err), \
                self.dir_sync_fails(calls):
            self.assertEqual(aq.main(), 1)
        self.assertEqual(err.getvalue().strip(), aq.UNSYNCED)

    def test_a_crash_mid_append_leaves_the_old_journal_and_the_next_append_recovers(self):
        """#2232 RETURN x2: a process killed mid-append (no handler runs) leaves at most a torn temp file beside the
        untouched journal. Readers never read it; the next append replaces it and commits."""
        a, b = self.two()
        before = self.queue_bytes()
        approvals = self.project / "approvals"
        torn = approvals / ".queue.jsonl.tmp"
        torn.write_bytes(before + b'{"type":"approve","id":"' + a["id"].encode() + b'","rev')  # killed mid-write
        torn.chmod(0o600)
        self.assertEqual(self.status(), {a["id"]: ("pending", 0), b["id"]: ("pending", 0)})
        self.assertEqual(self.queue_bytes(), before)
        with self.pin([a, b]):
            self.assertEqual(aq.delegate_drafts(self.project, REF, ACTOR), 2)
            self.assertEqual(self.status(), {a["id"]: ("approved", 1), b["id"]: ("approved", 1)})
        self.assertFalse(torn.exists())
        self.assertTrue(self.queue_bytes().startswith(before))
        self.assertEqual(oct(((approvals / "queue.jsonl").stat().st_mode) & 0o777), "0o600")

    def test_the_placement_journal_appends_whole_or_not_at_all(self):
        row = {"schema": md.SCHEMA, "queue_id": "q1", "revision": 1, "state": "failed", "at": "2026-12-10T00:00:00Z"}
        with md._Journal(self.project, True) as journal:
            journal.append([row])
        path = self.project / "approvals" / md.JOURNAL
        before = path.read_bytes()
        with md._Journal(self.project, True) as journal, mock.patch.object(md.os, "rename",
                                                                             side_effect=OSError(errno.EIO, "I/O")):
            with self.assertRaises(md.MailDraftError) as caught:
                journal.append([dict(row, queue_id="q2"), dict(row, queue_id="q3")])
        self.assertEqual(caught.exception.code, "journal_io")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([r["queue_id"] for r in md.placements(self.project)], ["q1"])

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
        # the re-addressed State Parks letter (G 12-11 card 33): one digest, in no other pin
        self.assertEqual(len(aq.APPROVED_DRAFTS[PARKS_REF]), 1)
        self.assertFalse(aq.APPROVED_DRAFTS[PARKS_REF] & (aq.APPROVED_DRAFTS[REF] | aq.APPROVED_DRAFTS[PISMO_REF]))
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
