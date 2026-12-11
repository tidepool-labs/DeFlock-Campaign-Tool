"""Host timer bridge for the owner-only decisions journal.

The host's decisions lock serializes cancel/claim. A separate nonblocking lock
prevents overlapping timer runs without waiting on the records-run lock. Only
the validated snapshot is streamed to the existing container sender. This
module does not enable a sender or install/start a timer.
"""
import argparse
import fcntl
import json
import os
import select
import subprocess
import sys
import time
from datetime import datetime, timezone

from . import approval_queue as aq, console_journal as journal, host_send_claim, send_receipts

LOCK = 'scheduled-send-runner.lock'


def _parse_refusals(data):
    try:
        values = aq._strict_load(data, 'invalid_refusals')
        if not isinstance(values, list):
            raise ValueError()
        seen = set()
        for value in values:
            rows = send_receipts._fold((aq._canon(value) + '\n').encode('utf-8'))
            if len(rows) != 1 or value['state'] != 'refused' or value['schedule_id'] in seen:
                raise ValueError()
            seen.add(value['schedule_id'])
        return values
    except (aq.ApprovalQueueError, send_receipts.ReceiptError, KeyError, TypeError, ValueError):
        raise ValueError('invalid_refusals') from None


def _read_refusals(command):
    """Read a bounded container response without retaining private stderr."""
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    assert process.stdout is not None
    output = process.stdout
    deadline = time.monotonic() + 120
    data = bytearray()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([output], [], [], remaining)[0]:
                raise ValueError('refusals_timeout')
            chunk = os.read(output.fileno(), min(65536, send_receipts.MAX_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > send_receipts.MAX_BYTES:
                raise ValueError('refusals_full')
        if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
            raise ValueError('refusals_unavailable')
        return _parse_refusals(bytes(data))
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        output.close()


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
        boundary = host_send_claim.read_activation(decisions_dir, pin)
        snapshot = host_send_claim.claim_and_snapshot(decisions_dir, pin, datetime.now(timezone.utc),
                                                      boundary=boundary)
        command = [docker, 'exec', '-i', '-u', user, '-w', engine, container, python, '-B', '-m',
                   'campaign_tool.records', 'scheduled-send', '--project', project,
                   '--config', os.path.join(project, 'approvals', 'send.json')]
        payload = json.dumps({'boundary': boundary, 'journal': snapshot.decode('utf-8')},
                             separators=(',', ':')).encode('utf-8')
        result = subprocess.run(command, input=payload, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=120, check=False)
        read_command = [docker, 'exec', '-i', '-u', user, '-w', engine, container, python, '-B', '-m',
                        'campaign_tool.records', 'scheduled-refusals', '--project', project]
        for receipt in _read_refusals(read_command):
            host_send_claim.record_refusal(decisions_dir, pin, receipt)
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
