"""The console on an export of a made-up project, with a journal for decisions: the way the live console runs."""
import io
import os
import tempfile
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel, console_apply, console_export, console_journal, console_snapshot
from tests.records.test_console_export import tree_state

# An export copies the ledger, and SQLite waits for the disk: in memory it takes about half to two thirds of the time.
MEMORY = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None


def install_export(project, run_id, dest, root, mutate=lambda dest: None):
    """Export one run of the project into the empty folder dest and install that under root. -> the export's name"""
    console_export.build(str(project), run_id, str(dest))
    mutate(dest)
    buf = io.BytesIO()
    console_export.write_tar(str(dest), buf)
    buf.seek(0)
    return console_export.install(str(root), buf)


def decisions_apply(project, journal):
    """The engine's next run over a console's decision journal. -> exit code, how each line ended, what it said"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = console_apply.main(["--project", str(project), "--from-journal", os.path.join(journal, console_journal.FILE)])
    return code, [line.split(" ", 3)[3] for line in out.getvalue().splitlines()], err.getvalue()


class _Fresh(console_snapshot.Pinner):
    """Exports the project at the start, and again before a request if a file or folder in it has changed since."""

    def __init__(self, project, run_id, base):
        super().__init__(None)
        self.project, self.run_id, self.base, self.exported = project, run_id, base, None
        self.pin()

    def state(self):
        return [(path, os.lstat(path).st_ctime_ns) for folder, _, names in os.walk(self.project)
                for path in (folder, *(os.path.join(folder, name) for name in names))]

    def pin(self):
        if self.state() != self.exported:
            dest, root = (tempfile.mkdtemp(dir=self.base) for _ in range(2))  # two exports in one second need two roots
            install_export(self.project, self.run_id, dest, root)
            self.root, self.good, self.exported = root, None, self.state()
        return super().pin()


def serve_export(project, run_id, **options):
    """admin_panel.build_server, but on an export of the project."""
    base = tempfile.TemporaryDirectory(prefix="export-console-", dir=MEMORY)
    root, journal = (tempfile.mkdtemp(dir=Path(base.name).resolve()) for _ in range(2))
    try:
        server = admin_panel.build_server(export_root=root, run_id="auto", **{"decisions_dir": journal, **options})
        server.pinner = _Fresh(project, run_id, root)
    except BaseException:
        base.cleanup()
        raise

    def kept():
        """All a page could have written to: the exports, made anew first if the project has changed, with the journal;
        then each folder the case itself gave the console, such as the one for notes."""
        server.pinner.pin()
        return [tree_state(base.name), *(tree_state(path) for name, path in options.items() if name.endswith("_dir") and path)]

    def saved():
        """The decision journal, line by line: action, item, revision seen, who, the text as typed (and the chosen request)."""
        names = ("action", "target_id", "revision_seen", "actor", "value", "choice")
        return [tuple(line[name] for name in names if name in line) for line in console_journal.read(server.decisions_dir)]

    def apply():
        """The engine's next run uses the saved lines. -> how each one ended"""
        code, ended, said = decisions_apply(project, server.decisions_dir)
        assert (code, said) == (0, ""), said
        return ended

    server.kept, server.saved, server.apply, close = kept, saved, apply, server.server_close
    server.server_close = lambda: (close(), base.cleanup())
    return server


def exported(case, project, run_id, now=None):
    """What a page gets to read on the live console, on a new export of the project, made at that time: load(**exported(...))."""
    base = tempfile.TemporaryDirectory(prefix="export-console-", dir=MEMORY)
    case.addCleanup(base.cleanup)
    with mock.patch.object(console_export.time, "time", return_value=now.timestamp()) if now else nullcontext():
        pin = _Fresh(project, run_id, Path(base.name).resolve()).pin()
    return {"project": pin.path, "run_id": pin.run_id, "source": console_snapshot.SnapshotSource(pin), **({"now": now} if now else {})}


def console_for(case):
    """serve_export. But admin_panel.build_server, on the project itself, for a case that still needs that:
    its class says in on_project how the names of those cases begin."""
    return admin_panel.build_server if case._testMethodName.startswith(getattr(case, "on_project", ())) else serve_export
