"""The step that saves mail and dropped documents (``Store`` in campaign_tool/records/original_store.py) when it is stopped or
meets something wrong.

What a save leaves when all goes well is compared with a stored result in test_mail_path_parity. Synthetic mail only.
"""
import contextlib
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from campaign_tool.records import document_import, mail_adoption
from campaign_tool.records.intake import document_drop, folder, mail_delta
from campaign_tool.records.ledger import stages, store
from campaign_tool.records.original_store import Store, load_item
from campaign_tool.records.run import Pipeline
from tests.records.private_fixture import private_fixture_parent
from tests.records.test_mail_path_parity import Project, mail, pdf, text
from tests.records.test_original_store import adopt, copy, occurrences

SEAL, RECEIPT, ROW, STAGE = (folder, "seal_blob"), (Store, "_keep_receipt"), (Store, "_add"), (Store, "_preserve")
EVIDENCE, CLAIM, PROMOTE = ((stages.StageRunner, name) for name in ("set_preservation_evidence", "claim", "promote"))
# Each step of a save: its name, the call at which the process dies, before or after that call. The number counts the
# calls of one run: message one has two files and two originals; message two has a file of its own and one of message one.
MAIL_MOMENTS = (
    ("message one, before its first file", SEAL, 1, "before"), ("message one, after its first file", SEAL, 1, "after"),
    ("message one, before its receipt", RECEIPT, 1, "before"), ("message one, after its receipt", RECEIPT, 1, "after"),
    ("message one, in the transaction", ROW, 2, "after"), ("message one, after the transaction", STAGE, 1, "before"),
    ("message one, evidence of the first original", EVIDENCE, 1, "after"), ("message one, claim of the first original", CLAIM, 1, "after"),
    ("message one, between its originals", PROMOTE, 1, "after"), ("message one, claim of the second original", CLAIM, 2, "after"),
    ("between message one and two", (Store, "save"), 1, "after"),
    ("message two, after its first file", SEAL, 3, "after"), ("message two, before its receipt", RECEIPT, 2, "before"),
    ("message two, in the transaction", ROW, 4, "after"), ("message two, after the transaction", STAGE, 3, "before"),
    ("message two, evidence", EVIDENCE, 3, "after"), ("message two, claim", CLAIM, 3, "after"), ("message two, done", PROMOTE, 3, "after"),
    ("after the last message, before the run ends", (Store, "finish_run"), 1, "before"))
DOCUMENT_MOMENTS = (
    ("before the file", SEAL, 1, "before"), ("after the file", SEAL, 1, "after"), ("after the receipt", (document_drop, "capture"), 1, "after"),
    ("in the transaction", ROW, 1, "after"), ("after the transaction", STAGE, 1, "before"), ("evidence", EVIDENCE, 1, "after"),
    ("claim", CLAIM, 1, "after"), ("done, progress not saved", PROMOTE, 1, "after"))


def killed(action, target, nth, when):
    """Run ``action`` in a child process that gets SIGKILL at the nth call of ``target``; the signal that ended it."""
    child = os.fork()
    if not child:
        with contextlib.suppress(BaseException):
            real, calls = getattr(*target), []

            def fatal(*args, **kwargs):
                calls.append(1)
                last = len(calls) == nth
                if last and when == "before":
                    os.kill(os.getpid(), signal.SIGKILL)
                value = real(*args, **kwargs)
                if last:
                    os.kill(os.getpid(), signal.SIGKILL)
                return value
            setattr(*target, fatal)
            action()
        os._exit(1)
    return os.WTERMSIG(os.waitpid(child, 0)[1])


def expire_leases(root):
    """Five minutes later: the lease that the dead process held has run out."""
    with contextlib.closing(sqlite3.connect(root / "ledger.sqlite")) as con, con:
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='work_leases'").fetchone():
            con.execute("UPDATE work_leases SET expires_at='2000-01-01T00:00:00+00:00'")


def saved(root):
    """What may not depend on how often a save was started: the rows without times and run ids, and every stored file."""
    with store.ledger(root / "ledger.sqlite", readonly=True) as con:
        found = {name: sorted(tuple(row) for row in con.execute("SELECT " + sql)) for name, sql in {
            "messages": "* FROM mail_messages",
            "occurrences": "id,original_sha256,kind,source_ref,parent_occurrence_id,acquisition_method,evidence FROM occurrences",
            "originals": "sha256,bytes,mime_detected,role,scope,storage_path,preservation_status,provenance_json FROM originals",
            "stages": "original_sha256,stage,status FROM stage_state",
            "accepted": "subject_sha256,stage,revision,status FROM stage_transitions"}.items()}
    found["files"] = sorted((str(path.relative_to(root)), oct(path.stat().st_mode), path.read_bytes()) for path in (root / "intake").rglob("*")
                            if path.is_file() and ".sqlite" not in path.name and not path.name.startswith((".pending-", ".receipt-", ".document-")))
    return found


class Case(unittest.TestCase):
    maxDiff = 2000

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=private_fixture_parent())
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()

    def each_moment(self, root, moments, action, finish):
        """Kill ``action`` at each moment, let ``finish`` run after it: it must leave what one whole run leaves."""
        shutil.copytree(root, self.base / "before")
        action()
        whole = saved(root)
        for name, target, nth, when in moments:
            with self.subTest(name):
                shutil.rmtree(root)
                shutil.copytree(self.base / "before", root)
                self.assertEqual(killed(action, target, nth, when), signal.SIGKILL)
                expire_leases(root)
                finish()
                self.assertEqual(saved(root), whole)

    def documents(self, name):
        root, drop = self.base / name, self.base / (name + " drop")
        drop.mkdir(mode=0o700)
        (drop / "table.csv").write_bytes(b"Item,Count\nExample,3\n")
        (drop / "table.csv").chmod(0o600)
        Pipeline(root)
        manifest = document_drop.snapshot(str(drop))

        def import_it():
            with mock.patch.object(document_drop.os, "fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
                return document_import.run_import(str(root), str(drop), manifest["sha256"])
        return root, manifest["entries"][0], import_it


class KilledTests(Case):
    def test_a_killed_mail_run_is_finished_by_the_next(self):
        project = Project(self.base, "mail")
        for name, letter in (("one", "A"), ("two", "A"), ("three", "B")):
            project.receive(name, mail(name, text("Text of %s." % name), pdf(letter, letter + ".pdf")))

        def finish():
            report = adopt(project, apply=True)
            self.assertEqual((report["failures"], report["recovered_runs"], report["after"]["already_adopted"]), ({}, {"finalized": 1}, 3))
            self.assertFalse(mail_adoption.blocking(report))
            before = project.state()
            self.assertEqual(adopt(project, apply=True)["pending_messages"], 0)
            self.assertEqual(project.state(), before)
        self.each_moment(project.root, MAIL_MOMENTS, lambda: adopt(project, apply=True), finish)

    def test_a_killed_document_import_is_finished_by_the_next(self):
        root, _, import_it = self.documents("records")
        self.each_moment(root, DOCUMENT_MOMENTS, import_it, lambda: self.assertEqual(import_it()["status"], "completed"))

    def test_a_killed_import_that_settles_a_declared_original_is_finished_by_the_next(self):
        """Also when the old import gave no time for it: then the document's own time is used."""
        for seen in ("2026-01-01T00:00:00+00:00", None):
            root, entry, import_it = self.documents("declared %s" % bool(seen))
            with store.ledger(root / "ledger.sqlite") as con:
                con.execute("INSERT INTO runs(run_id,kind,started_at,engine_version,status,summary) VALUES('old','legacy_import','2026-01-01','x','complete','{}')")
                con.execute("INSERT INTO originals VALUES(?,?,NULL,?,'unresolved','unresolved',NULL,'receipt_validation_pending',NULL,'{}')",
                            (entry["sha256"], entry["bytes"], seen))
                for stage in store.STAGES:
                    con.execute("INSERT INTO stage_state VALUES(?,?,'pending',NULL,'x','2026-01-01T00:00:00+00:00','old','old')", (entry["sha256"], stage))
                con.commit()

            def finish():
                self.assertEqual(import_it()["status"], "completed")
                with store.ledger(root / "ledger.sqlite", readonly=True) as con:
                    self.assertEqual(con.execute("SELECT count(*) FROM original_resolutions").fetchone()[0], 1)
                    self.assertEqual(tuple(con.execute("SELECT first_seen_at,role,storage_path FROM originals").fetchone()), (seen, "unresolved", None))
            self.each_moment(root, DOCUMENT_MOMENTS if seen else DOCUMENT_MOMENTS[-2:], import_it, finish)
            shutil.rmtree(self.base / "before")


class RefusedTests(Case):
    def setUp(self):
        super().setUp()
        self.project = Project(self.base, "mail")
        for name, letter, words in (("one", "A", "Short."), ("two", "B", "Text of the one message with this size."), ("three", "C", "Short.")):
            self.project.receive(name, mail(name, text(words), pdf(letter, letter + ".pdf")))
        self.blobs = self.project.root / "intake/blobs"

    def item(self, name):
        return load_item(self.project.messages[name][3])

    def refuses(self, name, code):
        """The next save of this message is refused with this code and leaves no row, no file and no receipt copy."""
        step = Store(self.project.export, self.project.root / "intake", self.project.root / "ledger.sqlite")
        step.start_run(mail_adoption._identity(None))
        (self.project.root / "intake/writer.lock").touch(0o600)
        before = self.project.state()
        with self.assertRaisesRegex(mail_delta.Rejected, "^%s$" % code):
            step.save(self.item(name))
        with store.ledger(self.project.root / "ledger.sqlite"):
            pass  # closed by a writer, as at the end of every run: SQLite takes its own files away
        self.assertEqual(self.project.state(), before)

    def fails_alone(self, code):
        """In a run message two fails with this code, the others are saved; the run after it saves message two."""
        report = adopt(self.project, apply=True)
        self.assertEqual((report["failures"], report["adopted_messages"], report["after"]["pending_messages"]), ({code: 1}, 2, 1))
        self.assertTrue(mail_adoption.blocking(report))
        self.assertEqual(sorted(path.name for path in self.blobs.iterdir()),
                         sorted(sha for name in ("one", "three") for sha in dict(self.item(name)["originals"])))

    def test_quarantined_mail_is_refused_before_anything_is_written(self):
        """The list may have grown since the dry run looked. Not even a temporary copy is made."""
        receipt = self.project.messages["two"][4]
        for entry in ({"sha": receipt["original_eml"]["sha256"]}, {"sha": receipt["attachments"][0]["sha256"]},
                      {"path": self.project.export / receipt["original_eml"]["path"]}, {"path": receipt["attachments"][0]["path"]}):
            with self.subTest(entry=list(entry)), mock.patch.object(mail_delta, "stage_source", side_effect=AssertionError("a file was copied")):
                self.project.quarantine(**entry)
                self.refuses("two", "quarantined_hash" if "sha" in entry else "quarantined_path")
            with contextlib.closing(sqlite3.connect(self.project.root / "intake/intake.sqlite")) as con, con:
                con.execute("DELETE FROM scope_exclusions")

    def test_a_full_disk_stops_one_message_and_not_the_run(self):
        """While the export is copied, and while the second file is put in place: the first one is taken back."""
        message, attachment = self.item("two")["items"]
        real_space, real_link = folder.check_space, os.link

        def space(out, size):
            return real_space(out, 2 ** 62 if size == message["size"] else size)

        def link(source, target, **options):
            if Path(target).name == attachment["sha"]:
                raise OSError(errno.ENOSPC, "synthetic full disk")
            return real_link(source, target, **options)
        shutil.copytree(self.project.root, self.base / "before")
        for patched in (mock.patch.object(folder, "check_space", space), mock.patch.object(folder.os, "link", link)):
            with self.subTest(patched.attribute):
                with patched:
                    self.fails_alone("mail_delta_io_or_ledger_error")
                self.assertEqual(adopt(self.project, apply=True)["after"]["already_adopted"], 3)
            shutil.rmtree(self.project.root)
            shutil.copytree(self.base / "before", self.project.root)

    def test_a_damaged_file_of_the_same_name_is_not_taken_for_the_original(self):
        path = self.blobs / self.item("two")["items"][1]["sha"]
        path.write_bytes(b"synthetic damage")
        path.chmod(0o400)
        self.refuses("two", "existing_blob_invalid")
        path.unlink()
        self.assertEqual(adopt(self.project, apply=True)["adopted_messages"], 3)

    def test_a_saved_message_gets_no_lost_file_back(self):
        """A second save of the same message says that the file is gone; it does not repair in silence."""
        adopt(self.project, apply=True)
        path = self.blobs / self.item("two")["items"][1]["sha"]
        path.unlink()
        self.refuses("two", "existing_blob_invalid")
        self.assertFalse(path.exists())

    def test_rows_that_differ_are_refused(self):
        """A second save of a saved message meets an edited row, or a new message meets a row with its id or its place."""
        adopt(self.project, apply=True)
        row = occurrences(self.project, 2)["1.2"]
        shutil.copytree(self.project.root, self.base / "before")
        for name, code, statement in (
                ("headers", "canonical_mail_identity_conflict", ("UPDATE mail_messages SET headers='{}' WHERE uid=2", ())),
                ("its id at another place", "canonical_mail_identity_conflict", ("UPDATE mail_messages SET uid=99 WHERE uid=2", ())),
                ("position", "canonical_occurrence_conflict", ("UPDATE occurrences SET parent_occurrence_id=NULL WHERE id=?", (row["id"],))),
                ("one more", "canonical_occurrence_conflict", copy(row, id="d" * 64)),
                ("message gone, row left", "canonical_occurrence_conflict", ("UPDATE occurrences SET parent_occurrence_id=NULL WHERE id=?", (row["id"],))),
                ("new, named by an old import", "canonical_occurrence_conflict",
                 copy(row, id="d" * 64, parent_occurrence_id=None, acquisition_method="captured_legacy_mail"))):
            with self.subTest(name):
                shutil.rmtree(self.project.root)
                shutil.copytree(self.base / "before", self.project.root)
                with contextlib.closing(sqlite3.connect(self.project.root / "ledger.sqlite")) as con, con:
                    self.assertEqual(con.execute(*statement).rowcount, 1)
                    if name.startswith(("message gone", "new")):
                        con.execute("DELETE FROM mail_messages WHERE uid=2")
                    if name.startswith("new"):
                        con.executemany("DELETE FROM occurrences WHERE id=?", [(old["id"],) for old in occurrences(self.project, 2).values() if old["id"] != "d" * 64])
                self.refuses("two", code)
                if name.startswith(("message gone", "new")):  # the dry run knows it, so no run is started for it
                    report = adopt(self.project)
                    self.assertEqual((report["coded_gaps"], report["eligible_new_messages"]), ({code: 1}, 0))

    def test_a_run_that_has_ended_saves_nothing(self):
        step = Store(self.project.export, self.project.root / "intake", self.project.root / "ledger.sqlite")
        identity = mail_adoption._identity(None)
        step.start_run(identity)
        step.finish_run(identity, "failed", {})
        with self.assertRaisesRegex(mail_delta.Rejected, "^canonical_enrollment_run_not_live$"):
            step.save(self.item("one"))
        with store.ledger(self.project.root / "ledger.sqlite", readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM originals").fetchone()[0], 0)


class RunRowTests(Case):
    def setUp(self):
        super().setUp()
        root = Pipeline(self.base / "records").root.path
        self.ledger = root / "ledger.sqlite"
        self.step = Store(self.base, root / "intake", self.ledger)
        # No engine makes such a proof any more; a run that an earlier one left open is still closed by its own identity.
        self.proof = {"cutoff": "2026-01-05T12:00:00+00:00", "coverage_verified": True, "proof_sha256": "d" * 64}
        self.identity = dict(mail_adoption._identity(None), export_proof=self.proof)

    def run_rows(self):
        with store.ledger(self.ledger, readonly=True) as con:
            return [dict(row) for row in con.execute("SELECT * FROM runs")]

    def refused(self, code, call, *args):
        before = self.run_rows()
        with self.assertRaisesRegex(mail_delta.Rejected, "^%s$" % code):
            call(*args)
        self.assertEqual(self.run_rows(), before)

    def test_a_run_is_closed_once_with_one_result(self):
        self.step.start_run(self.identity)
        row, = self.run_rows()
        self.step.start_run(self.identity)  # the answer to the first call may have been lost
        self.assertEqual(self.run_rows(), [row])
        self.assertEqual((row["status"], row["ended_at"], row["coverage_cutoff"]), ("running", None, self.proof["cutoff"]))
        self.assertEqual(json.loads(row["summary"])["runner_binding"]["export_proof_sha256"], self.proof["proof_sha256"])
        self.refused("canonical_final_status_invalid", self.step.finish_run, self.identity, "running", {})
        self.assertEqual(self.step.finish_run(self.identity, "completed_with_gaps", {"adopted": 1}), "finalized")
        done, = self.run_rows()
        self.assertEqual((done["status"], bool(done["ended_at"]), json.loads(done["summary"])["runner_summary"]), ("completed_with_gaps", True, {"adopted": 1}))
        self.assertEqual(self.step.finish_run(self.identity, "completed_with_gaps", {"adopted": 1}), "already_finalized")
        self.assertEqual(self.step.recover_run(self.identity), "already_finalized")
        self.assertEqual(self.run_rows(), [done])
        self.refused("canonical_finalization_conflict", self.step.finish_run, self.identity, "completed_with_gaps", {"adopted": 2})
        self.refused("canonical_finalization_conflict", self.step.finish_run, self.identity, "failed", {"adopted": 1})
        self.refused("canonical_run_binding_conflict", self.step.start_run, self.identity)

    def test_the_run_of_a_dead_process_is_marked_interrupted(self):
        self.assertEqual(self.step.recover_run(self.identity), "absent")
        self.refused("canonical_started_run_missing", self.step.finish_run, self.identity, "failed", {})
        self.step.start_run(self.identity)
        self.assertEqual(self.step.recover_run(self.identity), "finalized")
        row, = self.run_rows()
        self.assertEqual((row["status"], bool(row["ended_at"])), ("interrupted", True))

    def test_a_run_is_not_touched_under_another_identity(self):
        self.step.start_run(self.identity)
        others = [dict(self.identity, config_sha256="f" * 64), dict(self.identity, runtime=dict(self.identity["runtime"], version="0")),
                  dict(self.identity, export_proof=dict(self.proof, coverage_verified=False)),
                  dict(self.identity, export_proof=dict(self.proof, proof_sha256="e" * 64))]
        for other in others:
            for call in ((self.step.start_run, other), (self.step.recover_run, other), (self.step.finish_run, other, "failed", {})):
                self.refused("canonical_run_binding_conflict", *call)
        with contextlib.closing(sqlite3.connect(self.ledger)) as con, con:
            con.execute("UPDATE runs SET engine_version='changed'")
        self.refused("canonical_run_binding_conflict", self.step.finish_run, self.identity, "failed", {})


class QuarantinedDocumentTests(Case):
    """A dropped document on the quarantine list: no file, no receipt and no row, as for mail."""

    def make(self, name):
        self.root, self.entry, self.import_it = self.documents(name)
        self.source, self.lock = self.base / (name + " drop") / "table.csv", self.root / "intake/writer.lock"
        self.lock.touch(0o600)

    def list_it(self, path="", sha=""):
        with contextlib.closing(sqlite3.connect(self.root / "intake/intake.sqlite")) as con, con:
            con.execute("INSERT INTO scope_exclusions VALUES(?,?,'unrelated_personal_record','2026-01-01T00:00:00+00:00')", (str(path), sha))

    def state(self):
        with store.ledger(self.root / "ledger.sqlite", readonly=True) as con:
            rows = [con.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in ("originals", "occurrences", "stage_state")]
        return rows, {str(path): path.read_bytes() for path in (self.root / "intake").rglob("*") if path.is_file() and ".sqlite" not in path.name}

    def refused(self):
        before = self.state()
        report = self.import_it()
        self.assertEqual((report["status"], len(report["failures"]), report["preserved"], report["replayed"], report["cursor_next"]), ("incomplete", 1, [], [], 0))
        self.assertEqual(self.state(), before)

    def test_by_hash_and_by_path(self):
        self.make("another one is listed")
        self.list_it(self.source.with_name("other.csv"), "0" * 64)
        self.assertEqual(self.import_it()["status"], "completed")
        for name in ("hash", "path"):
            with self.subTest(name), mock.patch.object(document_drop, "capture", wraps=document_drop.capture) as capture:
                self.make(name)
                self.list_it(**({"sha": self.entry["sha256"]} if name == "hash" else {"path": self.source}))
                self.refused()
                capture.assert_not_called()

    def test_a_saved_document_that_was_quarantined_does_not_come_back(self):
        self.make("saved")
        self.assertEqual(self.import_it()["status"], "completed")
        (self.root / "intake/blobs" / self.entry["sha256"]).unlink()  # the quarantine command has moved it away
        self.list_it(sha=self.entry["sha256"])
        self.refused()

    def test_no_quarantine_fits_between_the_question_and_the_rows(self):
        """The list is asked under the lock of the quarantine command, and the lock is held until the rows are there."""
        real_lock, real_add, seen = fcntl.flock, Store._add, []

        def lock_just_after_a_quarantine(fd, how):
            real_lock(fd, how)
            if isinstance(fd, int) and os.readlink("/proc/self/fd/%d" % fd) == str(self.lock):
                self.list_it(sha=self.entry["sha256"])

        def add(*args, **kwargs):
            with self.lock.open("a") as other:
                try:
                    real_lock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("free")
                except BlockingIOError:
                    seen.append("held")
            return real_add(*args, **kwargs)
        self.make("listed a moment before")
        with mock.patch.object(fcntl, "flock", lock_just_after_a_quarantine):
            self.refused()
        self.make("a quarantine is running")
        with self.lock.open("a") as other:
            real_lock(other, fcntl.LOCK_EX)
            self.refused()
        with mock.patch.object(Store, "_add", add):
            self.assertEqual(self.import_it()["status"], "completed")
        self.assertEqual(seen, ["held"])


class SharedFileTests(Case):
    def test_a_damaged_message_does_not_stop_a_new_one_with_the_same_file(self):
        for number, statement in enumerate((
                "UPDATE mail_messages SET headers='{}'",
                "UPDATE occurrences SET parent_occurrence_id=NULL WHERE source_ref LIKE '%\"1.3\"%'")):
            with self.subTest(statement):
                project = Project(self.base, "damaged%d" % number)
                project.receive("one", mail("one", text("One."), pdf("A", "a.pdf"), pdf("B", "b.pdf")))
                adopt(project, apply=True)
                with contextlib.closing(sqlite3.connect(project.root / "ledger.sqlite")) as con, con:
                    self.assertEqual(con.execute(statement).rowcount, 1)
                project.receive("two", mail("two", text("Two."), pdf("A", "a.pdf")))
                report = adopt(project, apply=True)
                self.assertEqual((report["failures"], report["adopted_messages"], report["after"]["incomplete_messages"]), ({}, 1, 0))
                self.assertEqual(sum(report["after"]["identity_conflicts"].values()), 1)  # the damaged one is still reported

    def test_an_original_whose_stage_was_cut_off_can_come_again_in_other_mail(self):
        """The preserve stage takes one evidence. A second message with the same file arrives before the first is finished."""
        project = Project(self.base, "mail")
        project.receive("first", mail("first", text("First."), pdf("A", "a.pdf")), folder="Z last")
        self.assertEqual(killed(lambda: adopt(project, apply=True), CLAIM, 2, "before"), signal.SIGKILL)
        expire_leases(project.root)
        project.receive("second", mail("second", text("Second."), pdf("A", "a.pdf")), folder="A first")
        path = project.messages["second"][3]
        path.rename(path.with_name("0-comes-first.json"))
        report = adopt(project, apply=True)
        self.assertEqual((report["failures"], report["after"]["already_adopted"]), ({}, 2))
        shared = json.loads(path.with_name("0-comes-first.json").read_bytes())["attachments"][0]["sha256"]
        with store.ledger(project.root / "ledger.sqlite", readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM occurrences WHERE original_sha256=?", (shared,)).fetchone()[0], 2)


class AcceptedTests(Case):
    def test_only_what_was_accepted_is_accepted_again(self):
        """Also in a store that was moved since: its evidence names the old place, and no other one is taken."""
        project = Project(self.base, "mail")
        project.receive("one", mail("one", text("One."), pdf("A", "a.pdf")))
        adopt(project, apply=True)
        ledger, old = project.root / "ledger.sqlite", project.root / "intake"
        row, new = occurrences(project, 1)["1.2"], old.rename(project.root / "moved")
        with contextlib.closing(sqlite3.connect(ledger)) as con, con:
            trigger = con.execute("SELECT sql FROM sqlite_master WHERE name='immutable_originals_update'").fetchone()[0]
            con.execute("DROP TRIGGER immutable_originals_update")
            con.execute("UPDATE originals SET storage_path=replace(storage_path,?,?)", (str(old), str(new)))
            con.execute("UPDATE occurrences SET evidence=replace(evidence,?,?)", (str(old), str(new)))
            con.execute(trigger)
        step = Store(project.export, new, ledger)
        with store.ledger(ledger, readonly=True) as con:
            context = step._registered_evidence(con, store.effective_original(con, row["original_sha256"]))
        self.assertTrue(step._validator(context))
        forged = dict(context["preservation_evidence"], storage_ref="/synthetic/blobs/" + row["original_sha256"])
        self.assertFalse(step._validator(dict(context, preservation_evidence=forged, content=json.dumps(forged).encode())))
        with contextlib.closing(sqlite3.connect(ledger)) as con, con:
            con.execute("UPDATE occurrences SET parent_occurrence_id=NULL WHERE id=?", (row["id"],))
        self.assertFalse(step._validator(context))


if __name__ == "__main__":
    unittest.main()
