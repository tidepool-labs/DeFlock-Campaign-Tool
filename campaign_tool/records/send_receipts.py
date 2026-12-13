"""Crash-safe receipts for host-claimed sends; this module does not send mail.

The host journal is the sole cancel/claim authority. This in-project lock only
prevents two consumers from invoking a claimed schedule concurrently. A durable
sending receipt is written before the callback, and is never retried if the
callback or process fails. The caller must authenticate and validate the host
journal stream and recheck the draft, recipients and approval before SMTP.
"""
import argparse
import fcntl
import os
import re
import sys
from datetime import datetime, timezone

from . import approval_queue as aq, host_send_claim, mail_drafts

FILE = 'claimed-send-receipts.jsonl'
LOCK = 'claimed-send-receipts.lock'
MAX_BYTES = 16 * 1024 * 1024
_HEX = re.compile(r'[0-9a-f]{64}\Z')


class ReceiptError(Exception):
    pass


def _stamp(clock):
    now = clock()
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ReceiptError('invalid_clock')
    return now.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _fold(data):
    if len(data) > MAX_BYTES or (data and not data.endswith(b'\n')):
        raise ReceiptError('invalid_receipts')
    rows = {}
    for line in data.splitlines():
        try:
            event = aq._strict_load(line, 'invalid_receipts')
            if not isinstance(event, dict):
                raise ValueError()
            ident, state, at = event['schedule_id'], event['state'], event['at']
            if not isinstance(ident, str) or not _HEX.fullmatch(ident) or not isinstance(at, str):
                raise ValueError()
            parsed = datetime.fromisoformat(at.replace('Z', '+00:00'))
            if not at.endswith('Z') or parsed.tzinfo is None:
                raise ValueError()
            if state == 'sending':
                if set(event) != {'schedule_id', 'state', 'at'} or ident in rows:
                    raise ValueError()
            elif state == 'sent':
                mid = event.get('message_id')
                if (set(event) != {'schedule_id', 'state', 'at', 'message_id'}
                        or rows.get(ident, {}).get('state') != 'sending'
                        or not isinstance(mid, str) or not mid or len(mid) > 998
                        or any(ord(c) < 32 or ord(c) == 127 for c in mid)):
                    raise ValueError()
            elif state == 'refused':
                reason, address = event.get('reason'), event.get('address')
                if (ident in rows or reason not in ('changed_since_approval', 'recipient_unknown')
                        or set(event) != ({'schedule_id', 'state', 'at', 'reason', 'address'}
                                          if reason == 'recipient_unknown'
                                          else {'schedule_id', 'state', 'at', 'reason'})
                        or (reason == 'recipient_unknown' and
                            (not isinstance(address, str) or not mail_drafts._ADDR.fullmatch(address)
                             or mail_drafts._CTRL.search(address)))):
                    raise ValueError()
            else:
                raise ValueError()
            rows[ident] = event
        except (aq.ApprovalQueueError, KeyError, TypeError, ValueError):
            raise ReceiptError('invalid_receipts') from None
    return rows


def _append(directory, event):
    data = (aq._canon(event) + '\n').encode()
    fd = aq._open_file(directory, FILE, os.O_WRONLY | os.O_APPEND, write=True)
    if fd is None:
        fd = aq._open_file(directory, FILE, os.O_WRONLY | os.O_APPEND, create=True, write=True)
    if fd is None:
        raise ReceiptError('receipts_unavailable')
    try:
        if os.fstat(fd).st_size + len(data) > MAX_BYTES:
            raise ReceiptError('receipts_full')
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise ReceiptError('receipts_write')
            view = view[n:]
        os.fsync(fd)
        os.fsync(directory)
    finally:
        os.close(fd)


def _lock(directory, mode):
    fd = aq._open_file(directory, LOCK, os.O_RDWR)
    if fd is None:
        try:
            fd = aq._open_file(directory, LOCK, os.O_RDWR, create=True, write=True)
        except aq.ApprovalQueueError as exc:
            if not isinstance(exc.__cause__, FileExistsError):
                raise
            fd = aq._open_file(directory, LOCK, os.O_RDWR)
    if fd is None:
        raise ReceiptError('lock_unavailable')
    try:
        fcntl.flock(fd, mode)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_locked(directory):
    fd = aq._open_file(directory, FILE, os.O_RDONLY)
    if fd is None:
        return {}
    try:
        return _fold(aq._read_capped(fd, MAX_BYTES))
    finally:
        os.close(fd)


def read(project):
    """Read validated receipt states under the sender's lock; never send mail."""
    root = directory = lock = None
    try:
        root = aq._open_chain(project)
        directory = aq._open_approvals(root, False)
        if directory is None:
            raise ReceiptError('approvals_missing')
        lock = _lock(directory, fcntl.LOCK_SH)
        return _read_locked(directory)
    except (aq.ApprovalQueueError, OSError) as exc:
        raise ReceiptError('receipts_io') from exc
    finally:
        for fd in (lock, directory, root):
            if fd is not None:
                os.close(fd)


def main(argv=None):
    """Export only locked, validated terminal refusals for the host bridge."""
    parser = argparse.ArgumentParser(prog='records scheduled-refusals')
    parser.add_argument('--project', required=True)
    args = parser.parse_args(argv)
    try:
        rows = read(args.project)
        values = [row for row in rows.values() if row['state'] == 'refused']
        output = aq._canon(values)
        if len(output.encode('utf-8')) > MAX_BYTES:
            raise ReceiptError('receipts_full')
        print(output)
        return 0
    except Exception:
        print('scheduled-refusals: refused or incomplete', file=sys.stderr)
        return 1


def consume(project, entries, pin, callback, *, clock=None, prepare=None, deferred_errors=(), terminal_refusal=None,
            boundary=None):
    """Consume claimed schedules once; return receipt states, not mail content.

    If supplied, prepare(schedule) runs under the same lock before the sending
    receipt and returns a zero-argument send operation. It must perform all
    fail-closed preflight checks without sending. A refused preflight leaves no
    sending receipt, so a later tick can retry after configuration is fixed.
    Once the receipt is written, even an exception is never retried.

    Specified preflight exceptions are deferred until every other claim has
    had its chance; the first is then re-raised so the timer reports failure.
    I/O, unexpected exceptions and failures after the receipt are never deferred.
    terminal_refusal may classify a deferred exception as a permanent refusal;
    its validated receipt prevents a later tick from silently sending that click.

    callback(schedule) (or the prepared operation) must return a result dict with state='sent' and a
    message_id to add a sent receipt. Every other result leaves sending as an
    ambiguous state for manual reconciliation. Exceptions likewise never retry.
    """
    clock = clock or (lambda: datetime.now(timezone.utc))
    schedules = host_send_claim.claimed_schedules(entries, pin, boundary=boundary)
    root = directory = lock = None
    try:
        root = aq._open_chain(project)
        directory = aq._open_approvals(root, False)
        if directory is None:
            raise ReceiptError('approvals_missing')
        lock = _lock(directory, fcntl.LOCK_EX)
        rows = _read_locked(directory)
        deferred = None
        for schedule in schedules:
            ident = schedule.get('entry_id')
            if not isinstance(ident, str) or not _HEX.fullmatch(ident):
                raise ReceiptError('invalid_schedule_id')
            if ident in rows:
                continue
            try:
                operation = None if prepare is None else prepare(schedule)
            except deferred_errors as exc:
                refusal = terminal_refusal(exc) if terminal_refusal is not None else None
                if refusal is not None:
                    if not isinstance(refusal, dict) or set(refusal) not in ({'reason'}, {'reason', 'address'}):
                        raise ReceiptError('invalid_refusal')
                    event = {'schedule_id': ident, 'state': 'refused', 'at': _stamp(clock), **refusal}
                    _fold((aq._canon(event) + '\n').encode())
                    _append(directory, event)
                    rows[ident] = event
                    continue
                if deferred is None:
                    deferred = exc
                continue
            if prepare is not None and not callable(operation):
                raise ReceiptError('invalid_preflight')
            event = {'schedule_id': ident, 'state': 'sending', 'at': _stamp(clock)}
            _append(directory, event)
            rows[ident] = event
            result = callback(schedule) if operation is None else operation()
            if isinstance(result, dict) and result.get('state') == 'sent':
                sent = {'schedule_id': ident, 'state': 'sent', 'at': _stamp(clock),
                        'message_id': result.get('message_id')}
                # Validate before appending; an invalid response stays ambiguous.
                _fold((aq._canon(event) + '\n' + aq._canon(sent) + '\n').encode())
                _append(directory, sent)
                rows[ident] = sent
        if deferred is not None:
            raise deferred
        return rows
    except (aq.ApprovalQueueError, OSError) as exc:
        raise ReceiptError('receipts_io') from exc
    finally:
        for fd in (lock, directory, root):
            if fd is not None:
                os.close(fd)
