"""The console on an export of a made-up project, with a journal for decisions: the way the live console runs."""
import io
import os
import tempfile
from pathlib import Path

from campaign_tool.records import admin_panel, console_export, console_snapshot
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
        """What a page could have written to: the exports, made anew first if the project has changed, and the journal."""
        server.pinner.pin()
        return tree_state(base.name)

    server.kept, close = kept, server.server_close
    server.server_close = lambda: (close(), base.cleanup())
    return server


def console_for(case):
    """serve_export. But admin_panel.build_server, on the project itself, for a case that still needs that:
    its class says in on_project how the names of those cases begin."""
    return admin_panel.build_server if case._testMethodName.startswith(getattr(case, "on_project", ())) else serve_export
