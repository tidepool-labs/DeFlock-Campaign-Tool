"""The adoption step of a run: one start, one lock, one look at all saved mail, and the backup before the first write.

The real stage runs the real command on a made-up project, here inside this process (``started``) or in a forked one that is
killed (``killed_child``). Every case looks at what the stage says, what is in the two databases and what is in backups/.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

from campaign_tool.records import mail_adoption, original_store, run, run_stages
from campaign_tool.records.original_store import Store
from tests.records.private_fixture import private_fixture_parent
from tests.records.test_mail_path_parity import Project, mail, pdf, text

SKIPPED = {"code": "ADOPT_BACKUP_SKIPPED", "severity": "info", "count": 1}
FAILED = {"stage_result_version": 1, "status": "fail", "counts": {"input": 0, "output": 0, "failed": 1, "skipped": 0},
          "error_code": "ADOPT_BACKUP_FAILED"}


def command(argv):
    """``records adopt-mail`` in this process: (exit code, what it prints)."""
    out = io.StringIO()
    with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
        return mail_adoption.main(), out.getvalue().encode()


def killed_child(target, nth=1, late=False):
    """A ``run_child`` whose child gets SIGKILL at the nth call of ``target``; ``late``: the stage killed it, the time was over."""
    def child(argv, timeout):
        pid = os.fork()
        if not pid:
            with contextlib.suppress(BaseException):
                real, calls = getattr(*target), []

                def fatal(*args, **kwargs):
                    calls.append(1)
                    if len(calls) == nth:
                        os.kill(os.getpid(), signal.SIGKILL)
                    return real(*args, **kwargs)
                setattr(*target, fatal)
                command(argv[4:])
            os._exit(1)
        if os.WTERMSIG(os.waitpid(pid, 0)[1]) != signal.SIGKILL:
            raise AssertionError("the child was not killed")
        if late:
            raise run_stages.StageTimeout()
        return -signal.SIGKILL, b""
    return child


class Case(unittest.TestCase):
    maxDiff = 2000

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=private_fixture_parent())
        self.addCleanup(temporary.cleanup)
        self.base, self.made = Path(temporary.name), 0

    def project(self, *names):
        """A records project with one saved message, and the mail ``names`` that waits."""
        self.made += 1
        project = Project(self.base, "p%d" % self.made)
        project.root.rename(project.base / "processing-v1")
        project.export.rename(project.base / "mail-history")
        project.root, project.export = project.base / "processing-v1", project.base / "mail-history"
        project.receive("saved", mail("saved", text("Saved."), pdf("A", "saved.pdf")))
        mail_adoption.adopt(project.root, project.export, config_path=project.setting, apply=True, run_id="before")
        run_stages._remove_backup_dir(project.root / "backups/before", project.root / "backups")
        (project.root / "backups").rmdir()
        for name in names:
            project.receive(name, mail(name, text("New."), pdf("B", name + ".pdf")))
        return project

    def stage(self, project, run_id="run-1", child=None):
        """(the stage result, the argument lists that it started)"""
        starts, out = [], io.StringIO()

        def started(argv, timeout):
            starts.append(argv)
            return (child or (lambda argv, timeout: command(argv[4:])))(argv, timeout)
        with mock.patch.object(run_stages, "run_child", started), contextlib.redirect_stdout(out):
            code = run_stages.main(["adoption", "--project", str(project.base), "--config", str(project.setting), "--run-id", run_id])
        line = json.loads(out.getvalue())
        self.assertEqual(code, 1 if line["status"] == "fail" else 0)
        return line, starts

    @staticmethod
    def dead_run(project):
        Store(project.export, project.root / "intake", project.root / "ledger.sqlite").start_run(mail_adoption._identity(None))

    def left_wal(self, project, name):
        """A writer that died after its commit: the row is in the WAL and not yet in the file."""
        path = project.root / name
        if not os.fork():
            con = sqlite3.connect(path)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("CREATE TABLE left_behind(x)")
            con.commit()
            os._exit(0)
        os.wait()
        self.assertGreater(os.path.getsize(str(path) + "-wal"), 0)

    @staticmethod
    def files(project):
        """Both databases with their WAL, byte for byte."""
        paths = [project.root / (name + end) for name in ("ledger.sqlite", "intake/intake.sqlite") for end in ("", "-wal", "-journal")]
        return {path.name: path.read_bytes() for path in paths if path.exists()}

    def rows(self, path):
        """Every row of a database."""
        with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
            tables = [name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {name: con.execute('SELECT * FROM "%s"' % name).fetchall() for name in tables}

    def assertWhole(self, folder):
        """This backup is complete and is what its manifest says."""
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual((manifest["run_id"], [entry["name"] for entry in manifest["files"]]), (folder.name, ["ledger.sqlite", "intake.sqlite"]))
        for entry in manifest["files"]:
            raw = (folder / entry["name"]).read_bytes()
            self.assertEqual((len(raw), hashlib.sha256(raw).hexdigest()), (entry["bytes"], entry["sha256"]))
            with contextlib.closing(sqlite3.connect((folder / entry["name"]).as_uri() + "?mode=ro", uri=True)) as con:
                self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])


class BackupTests(Case):
    def writes(self):
        """The cases in which an apply writes: what waits, and how the project gets there."""
        def unfinished(project):
            mail_adoption.adopt(project.root, project.export, config_path=project.setting, apply=True, run_id="x",
                                backend_factory=lambda *a: Store(*a, installed_preservation=False))
            run_stages._remove_backup_dir(project.root / "backups/x", project.root / "backups")
        return (("new mail", ("new",), lambda project: None), ("a dead run and nothing new", (), self.dead_run),
                ("a dead run and new mail", ("new",), self.dead_run), ("an unfinished message", ("new",), unfinished),
                ("a WAL of the ledger", ("new",), lambda project: self.left_wal(project, "ledger.sqlite")),
                ("a WAL of the ledger and nothing new", (), lambda project: self.left_wal(project, "ledger.sqlite")),
                ("a WAL of the intake catalog", (), lambda project: self.left_wal(project, "intake/intake.sqlite")))

    def test_the_backup_is_whole_before_the_first_write_and_the_lock_is_never_let_go(self):
        for label, names, prepare in self.writes():
            with self.subTest(label):
                project = self.project(*names)
                prepare(project)
                before, checked, locks, real_lock = self.files(project), [], [], run.root_lock
                rows = {"ledger.sqlite": self.rows(project.root / "ledger.sqlite"), "intake.sqlite": self.rows(project.root / "intake/intake.sqlite")}

                def first_write(real):
                    def ask(*args, **kwargs):
                        if not checked:
                            self.assertWhole(project.root / "backups/run-1")
                            self.assertEqual(self.files(project), before)
                            checked.append(1)
                        with self.assertRaisesRegex(run.RunError, "root_locked"), real_lock(project.root):
                            pass
                        return real(*args, **kwargs)
                    return ask

                def lock(root):
                    locks.append(root)
                    return real_lock(root)
                with mock.patch.object(run, "root_lock", lock), \
                        mock.patch.object(mail_adoption, "_settle_ledger", first_write(mail_adoption._settle_ledger)
                                          if "WAL" in label else mail_adoption._settle_ledger), \
                        mock.patch.object(Store, "_transaction", first_write(Store._transaction)):
                    line, starts = self.stage(project)
                self.assertEqual((line["status"], line["error_code"], checked, len(locks), len(starts)), ("ok", None, [1], 1, 1))
                self.assertNotIn(SKIPPED, line.get("needs_g", []))
                self.assertEqual(line["new_data"]["backup_bytes"], sum((project.root / "backups/run-1" / name).stat().st_size for name in rows))
                self.assertEqual({name: self.rows(project.root / "backups/run-1" / name) for name in rows}, rows)
                with project.connect("ledger.sqlite") as con:
                    self.assertEqual(con.execute("SELECT count(*) FROM runs WHERE status='running'").fetchone()[0], 0)

    def test_a_backup_that_fails_changes_nothing(self):
        real = run_stages._backup_database

        def fails(error):
            def ask(source, target):
                if Path(target).name == "intake.sqlite":
                    raise error
                return real(source, target)
            return ask
        errors = (run_stages.BackupFailure("integrity_check_failed"), OSError(28, "No space left on device"), sqlite3.OperationalError("disk I/O error"))
        for number, (label, names, prepare) in enumerate(self.writes()):
            with self.subTest(label):
                project = self.project(*names)
                prepare(project)
                before = self.files(project)
                with mock.patch.object(run_stages, "_backup_database", fails(errors[number % 3])):
                    line, _ = self.stage(project)
                    code, out = command(["adopt-mail", "--root", str(project.root), "--mail-history", str(project.export),
                                         "--config", str(project.setting), "--apply"])
                self.assertEqual(line, FAILED)
                self.assertEqual((code, json.loads(out)), (2, {"source": "mail-history", "status": "refused", "code": "adoption_backup_failed"}))
                self.assertEqual(self.files(project), before)
                self.assertEqual(list((project.root / "backups").iterdir()), [])
                self.assertEqual(self.stage(project)[0]["status"], "ok")

    def test_a_backup_that_is_cut_off_changes_nothing_and_leaves_nothing(self):
        for number, (label, names, prepare) in enumerate(self.writes()):
            with self.subTest(label):
                project = self.project(*names)
                prepare(project)
                before = self.files(project)
                line, _ = self.stage(project, child=killed_child((run_stages, "_backup_database"), 2, late=number % 2 == 0))
                self.assertEqual(line, FAILED)
                self.assertEqual(self.files(project), before)
                self.assertEqual(list((project.root / "backups").iterdir()), [])
                self.assertEqual(self.stage(project)[0]["status"], "ok")  # the lock is free
                self.assertWhole(project.root / "backups/run-1")

    def test_a_cut_off_backup_is_said_by_the_attempt_itself(self):
        """Also when nothing of it is on the disk yet, or another run has cleared it away before this stage looks."""
        for late in (True, False):
            with self.subTest("before its folder is made", late=late):
                project = self.project("new")
                before = self.files(project)
                self.assertEqual(self.stage(project, child=killed_child((run_stages, "_prepare_backups_dir"), late=late))[0], FAILED)
                self.assertEqual(self.files(project), before)
            for retry in ("run-1", "run-2"):
                with self.subTest("another run was faster", late=late, retry=retry):
                    project = self.project("new")
                    dies = killed_child((run_stages, "_backup_database"), 2, late=late)

                    def child(argv, timeout):
                        try:
                            return dies(argv, timeout)
                        finally:
                            self.assertEqual(self.stage(project, retry)[0]["status"], "ok")
                    self.assertEqual(self.stage(project, child=child)[0], FAILED)
                    self.assertEqual([path.name for path in (project.root / "backups").iterdir()], [retry])
                    self.assertWhole(project.root / "backups" / retry)

    def test_the_note_of_a_backup_never_touches_a_file_that_is_there(self):
        project = self.project("new")
        mine, link = project.base / "mine.txt", project.base / "link"
        mine.write_text("mine")
        link.symlink_to(project.base / "nowhere")
        for note in (mine, link, project.root / "ledger.sqlite", project.root / "intake/intake.sqlite"):
            with self.subTest(note.name):
                before = self.files(project)
                code, out = command(["adopt-mail", "--root", str(project.root), "--mail-history", str(project.export), "--config",
                                     str(project.setting), "--apply", "--backup-note", str(note)])
                self.assertEqual((code, json.loads(out)["code"]), (2, "adoption_backup_failed"))
                self.assertEqual((self.files(project), mine.read_text(), link.is_symlink(), link.exists()), (before, "mine", True, False))
                self.assertFalse((project.root / "backups").exists())

    def test_a_transaction_of_the_intake_that_was_cut_off_is_no_dead_end(self):
        """Its journal keeps every reader out. The backup rolls it back, as it always did, and the run goes on."""
        project = self.project("new")
        intake = project.root / "intake/intake.sqlite"
        rows = self.rows(intake)
        if not os.fork():
            con = sqlite3.connect(intake)
            con.execute("PRAGMA cache_size=2")
            con.execute("BEGIN")
            con.execute("CREATE TABLE cut_off(x)")
            con.executemany("INSERT INTO cut_off VALUES(?)", [("x" * 3000,)] * 200)
            os._exit(0)
        os.wait()
        self.assertGreater(os.path.getsize(str(intake) + "-journal"), 0)
        line, _ = self.stage(project)
        self.assertEqual((line["status"], line["counts"]["output"]), ("ok", 1))
        self.assertWhole(project.root / "backups/run-1")
        self.assertEqual([self.rows(project.root / "backups/run-1/intake.sqlite"), self.rows(intake)], [rows, rows])

    def test_what_nobody_could_remove_goes_with_the_next_backup(self):
        project = self.project("new")
        with contextlib.ExitStack() as stack:  # the whole stage dies with its child
            stack.enter_context(mock.patch.object(run_stages, "_drop_half_backup", side_effect=run_stages.StageTimeout()))
            self.stage(project, "run-0", killed_child((run_stages, "_backup_database"), 2))
        self.assertEqual([path.name for path in (project.root / "backups").iterdir()], [".half-run-0"])
        self.assertEqual(self.stage(project)[0]["status"], "ok")
        self.assertEqual([path.name for path in (project.root / "backups").iterdir()], ["run-1"])

    def test_a_child_that_dies_outside_the_backup_is_not_a_failed_backup(self):
        for late, code in ((True, "STAGE_CONTAINER_TIMEOUT"), (False, "ADOPTION_REFUSED")):
            for target, kept in (((mail_adoption, "discover"), []), ((Store, "_preserve"), ["run-1"])):
                with self.subTest(code, target=target[1]):
                    project = self.project("new")
                    self.assertEqual(self.stage(project, child=killed_child(target, late=late))[0]["error_code"], code)
                    self.assertEqual([path.name for path in (project.root / "backups").glob("*")], kept)

    def test_a_backup_that_cannot_be_made(self):
        def link(project):
            (project.base / "elsewhere").mkdir()
            (project.root / "backups").symlink_to(project.base / "elsewhere")

        def damage(project):
            (project.root / "backups").mkdir()
            (project.root / "backups/run-1").write_bytes(b"a file has the name")
        for label, run_id, prepare in (("a run id that is a path", "..", None), ("an empty run id", "", None), ("backups is a link", "run-1", link),
                                       ("the name is taken", "run-1", damage)):
            with self.subTest(label):
                project = self.project("new")
                if prepare:
                    prepare(project)
                before = self.files(project)
                self.assertEqual(self.stage(project, run_id)[0], FAILED)
                self.assertEqual(self.files(project), before)
                self.assertFalse((project.base / "elsewhere").exists() and list((project.base / "elsewhere").iterdir()))

    def test_no_backup_when_nothing_will_be_written(self):
        def gap(project):
            project.quarantine(sha=project.messages["new"][4]["original_eml"]["sha256"])
        closed, wrong = '"enabled"', '"disabled"'
        for label, names, prepare, status, code, items in (
                ("nothing new", (), None, "ok", None, [SKIPPED]),
                ("a blocking gap", ("new",), gap, "fail", "ADOPTION_BLOCKED", [{"code": "ADOPTION_CODED_GAPS", "severity": "info", "count": 1},
                 {"code": "ADOPTION_UNACCEPTED_GAP", "severity": "blocking", "count": 1}, SKIPPED]),
                ("an identity conflict", (), lambda project: project.rewrite("saved", internaldate="2026-03-03T04:05:06Z"), "fail", "ADOPTION_BLOCKED",
                 [{"code": "ADOPTION_IDENTITY_CONFLICT", "severity": "blocking", "count": 1}, SKIPPED]),
                ("the gate is closed", ("new",), lambda project: project.setting.write_text(project.setting.read_text().replace(closed, wrong)),
                 "fail", "ADOPTION_REFUSED", [SKIPPED]),
                ("a refused config", ("new",), lambda project: project.setting.write_text("{}"), "fail", "ADOPTION_REFUSED", [])):
            with self.subTest(label):
                project = self.project(*names)
                if prepare:
                    prepare(project)
                before = self.files(project)
                line, starts = self.stage(project)
                self.assertEqual((line["status"], line["error_code"], line.get("needs_g", []), len(starts)), (status, code, items, 1))
                self.assertNotIn("new_data", line)
                self.assertEqual(self.files(project), before)
                self.assertFalse((project.root / "backups").exists())

    def test_another_writer_has_the_root(self):
        for names in ((), ("new",)):
            project = self.project(*names)
            before = self.files(project)
            with run.root_lock(project.root):
                self.assertEqual(self.stage(project)[0], FAILED)
                code, out = command(["adopt-mail", "--root", str(project.root), "--mail-history", str(project.export),
                                     "--config", str(project.setting), "--apply"])
            self.assertEqual((code, json.loads(out)["code"]), (2, "root_locked"))
            self.assertEqual(self.files(project), before)
            self.assertFalse((project.root / "backups").exists())

    def test_an_apply_by_hand(self):
        """It gets a backup too, named like its run in the ledger. Its backups and those of the runs do not push each other out."""
        project = self.project("new")
        (project.root / "backups").mkdir(mode=0o700)
        old = ["run-%d" % number for number in range(9)] + ["mail-history-%d" % number for number in range(9)]
        for number, name in enumerate(old, 1):
            (project.root / "backups" / name).mkdir()
            os.utime(project.root / "backups" / name, ns=(number, number))
        report = mail_adoption.adopt(project.root, project.export, config_path=project.setting, apply=True)
        self.assertWhole(project.root / "backups" / report["run_id"])
        self.assertGreater(report["backup_bytes"], 0)
        now = {path.name for path in (project.root / "backups").iterdir()}
        self.assertEqual(now, {*old, report["run_id"]} - {"mail-history-0"})
        project.receive("one more", mail("one more", text("More.")))
        self.assertEqual(self.stage(project, "run-9")[0]["status"], "ok")
        self.assertEqual({path.name for path in (project.root / "backups").iterdir()}, {*now, "run-9"} - {"run-0"})


class OnePassTests(Case):
    def test_all_saved_mail_is_hashed_once_and_the_new_message_again(self):
        project, asked, real = self.project("new"), [], original_store.verify_original_bytes

        def ask(blobs, sha, size):
            asked.append(sha)
            return real(blobs, sha, size)
        looks = []
        real_check = mail_adoption.check

        def look(con, blobs, item, *rest):
            looks.append(item["identity"][3])
            return real_check(con, blobs, item, *rest)
        with mock.patch.object(original_store, "verify_original_bytes", ask), mock.patch.object(mail_adoption, "check", look):
            self.assertEqual(self.stage(project)[0]["status"], "ok")
        old = {project.messages["saved"][4]["original_eml"]["sha256"], *(entry["sha256"] for entry in project.messages["saved"][4]["attachments"])}
        self.assertEqual({sha: asked.count(sha) for sha in old}, dict.fromkeys(old, 1))
        self.assertEqual(looks, ["1", "2"])  # the saved one before the save, the new one after it

    def test_damage_to_an_old_message_blocks_with_its_code(self):
        def file(project):
            return project.root / "intake/blobs" / project.messages["saved"][4]["attachments"][0]["sha256"]

        def edit(project):
            with contextlib.closing(sqlite3.connect(project.root / "ledger.sqlite")) as con, con:
                con.execute("UPDATE mail_messages SET message_id='another'")
        for label, damage, code in (("flipped byte", lambda project: project.spoil(file(project)), "identity_original_blob_changed"),
                                    ("deleted file", lambda project: file(project).unlink(), "identity_original_blob_missing"),
                                    ("edited row", edit, "identity_mail_row_changed")):
            for names in ((), ("new",)):
                with self.subTest(label, new=names):
                    project, reports = self.project(*names), []
                    damage(project)
                    if label == "flipped byte":
                        self.assertNotEqual(hashlib.sha256(file(project).read_bytes()).hexdigest(), file(project).name)

                    def child(argv, timeout):
                        code_, out = command(argv[4:])
                        reports.append(json.loads(out))
                        return code_, out
                    line, _ = self.stage(project, child=child)
                    self.assertEqual((line["error_code"], line["counts"]["output"]), ("ADOPTION_BLOCKED", len(names)))
                    self.assertEqual((reports[0]["identity_conflicts"], reports[0]["after"]["identity_conflicts"]), ({code: 1}, {code: 1}))

    def test_a_message_that_is_damaged_right_after_its_save_is_found_in_the_same_run(self):
        project, real = self.project("new"), Store.save
        project.receive("other", mail("other", text("Other.")))

        def save(store, item):
            found = real(store, item)
            if item["identity"][3] == "2":
                (store.output / "blobs" / item["items"][0]["sha"]).unlink()
            return found
        with mock.patch.object(Store, "save", save):
            report = mail_adoption.adopt(project.root, project.export, config_path=project.setting, apply=True)
        self.assertEqual((report["adopted_messages"], report["failures"], report["identity_conflicts"]), (2, {}, {}))
        self.assertEqual((report["after"]["identity_conflicts"], report["after"]["already_adopted"]), ({"identity_original_blob_missing": 1}, 2))
        self.assertTrue(mail_adoption.blocking(report))

    def test_mail_that_comes_during_the_save_waits_for_the_next_run(self):
        """A third pass over the export used to find it, and the run that had saved all its mail ended as blocked."""
        project, real = self.project("new"), Store.save

        def save(store, item):
            project.receive("late", mail("late", text("Late.")))
            return real(store, item)
        with mock.patch.object(Store, "save", save):
            line, _ = self.stage(project)
        self.assertEqual((line["status"], line["counts"]["output"]), ("ok", 1))
        self.assertEqual(self.stage(project, "run-2")[0]["counts"], {"input": 3, "output": 1, "failed": 0, "skipped": 2})


if __name__ == "__main__":
    unittest.main()
