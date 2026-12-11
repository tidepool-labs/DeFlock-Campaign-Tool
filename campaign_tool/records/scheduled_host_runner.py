"""Host timer bridge for the owner-only decisions journal.

The host's decisions lock serializes cancel/claim. A separate nonblocking lock
prevents overlapping timer runs without waiting on the records-run lock. Only
the validated snapshot is streamed to the existing container sender. This
module does not enable a sender or install/start a timer.
"""
import argparse
import fcntl
import os
import subprocess
import sys
from datetime import datetime, timezone

from . import approval_queue as aq, console_journal as journal, host_send_claim

LOCK = 'scheduled-send-runner.lock'


def run(*, decisions_dir, export_root, docker, container, user, engine, python, project):
    journal.check_dir(decisions_dir, export_root)
    root = aq._open_chain(decisions_dir)
    lock = None
    try:
        lock = aq._open_file(root, LOCK, os.O_RDWR)
        if lock is None:
            try:
                lock = aq._open_file(root, LOCK, os.O_RDWR, create=True, write=True)
            except aq.ApprovalQueueError as error:
                if not isinstance(error.__cause__, FileExistsError):
                    raise
                lock = aq._open_file(root, LOCK, os.O_RDWR)
        if lock is None:
            raise ValueError('lock_unavailable')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        pin = journal.snap.Pinner(export_root).pin()
        snapshot = host_send_claim.claim_and_snapshot(decisions_dir, pin, datetime.now(timezone.utc))
        command = [docker, 'exec', '-i', '-u', user, '-w', engine, container, python, '-B', '-m',
                   'campaign_tool.records', 'scheduled-send', '--project', project,
                   '--config', os.path.join(project, 'approvals', 'send.json')]
        result = subprocess.run(command, input=snapshot, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=120, check=False)
        return 0 if result.returncode == 0 else 1
    finally:
        if lock is not None:
            os.close(lock)
        os.close(root)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='records scheduled-host-runner')
    for name in ('decisions-dir', 'export-root', 'docker', 'container', 'user', 'engine', 'python', 'project'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args(argv)
    try:
        result = run(**vars(args))
    except Exception:  # No private journal content or transport details in logs.
        print('scheduled-host-runner: refused or incomplete', file=sys.stderr)
        return 1
    if result:
        print('scheduled-host-runner: busy or sender incomplete', file=sys.stderr)
    return result
