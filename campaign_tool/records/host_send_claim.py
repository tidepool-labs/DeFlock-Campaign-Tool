"""Host journal arbitration for delayed draft sends; does not send mail.

Callers authenticate and validate the click before creating a schedule.  Every
cancel and claim is checked and appended while holding the existing decisions
journal lock, not a container-local lock.
"""
import argparse
import fcntl
import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone

from . import approval_queue as aq, console_journal as journal, schedule_content, send_schedule

SCHEDULE = 'draft_schedule'
CANCEL = 'draft_schedule_cancel'
CLAIM = 'send_claim'
REFUSAL = 'send_refusal'
ACTIVATION = 'scheduled-send-activation.json'


def _activation_io(directory, pin, *, capture):
    """Read or create a one-time boundary while holding the decisions lock.

    This primitive does not authorize, enable, claim, or send. Its caller must
    be the separately attended activation workflow, not the timer.
    """
    root = aq._open_chain(directory)
    lock = None
    try:
        if not aq._private(os.fstat(root), True):
            raise journal.JournalError('activation_invalid')
        lock = os.open(journal.LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=root)
        if not aq._private(os.fstat(lock), False):
            raise journal.JournalError('activation_invalid')
        fcntl.flock(lock, fcntl.LOCK_EX)
        raw = journal.snap._read_file(root, journal.FILE, journal.MAX_JOURNAL) or b''
        if raw and not raw.endswith(b'\n'):
            raise journal.JournalError('journal_unfinished')
        entries = journal.parse(raw)
        if capture:
            boundary = activation_boundary(entries, pin)
            try:
                fd = aq._open_file(root, ACTIVATION, os.O_WRONLY, create=True, write=True)
            except aq.ApprovalQueueError as error:
                if isinstance(error.__cause__, FileExistsError):
                    raise journal.JournalError('activation_exists') from None
                raise
            if fd is None:
                raise journal.JournalError('activation_invalid')
            try:
                data = (journal._canon(boundary) + '\n').encode('utf-8')
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
                os.fsync(root)
            finally:
                os.close(fd)
            return boundary
        fd = aq._open_file(root, ACTIVATION, os.O_RDONLY)
        if fd is None:
            raise journal.JournalError('activation_invalid')
        try:
            data = aq._read_capped(fd, 4096)
            boundary = aq._strict_load(data, 'activation_invalid')
        finally:
            os.close(fd)
        post_activation_ids(entries, pin, boundary)
        return boundary
    except (OSError, aq.ApprovalQueueError, TypeError, ValueError):
        raise journal.JournalError('activation_invalid') from None
    finally:
        if lock is not None:
            os.close(lock)
        os.close(root)


def capture_activation(directory, pin):
    return _activation_io(directory, pin, capture=True)


def read_activation(directory, pin):
    return _activation_io(directory, pin, capture=False)


def activation_boundary(entries, pin):
    """Capture a journal prefix for a separately attended activation.

    This is only a value-building primitive: the caller must capture the
    entries while holding the decisions lock and durably store the boundary.
    A journal hash is not proof of who wrote any journal entry.
    """
    if not isinstance(entries, list) or not isinstance(pin.source_project_id, str) or not pin.source_project_id:
        raise journal.JournalError('activation_invalid')
    try:
        prefix = journal._canon(entries).encode('utf-8')
    except (TypeError, ValueError):
        raise journal.JournalError('activation_invalid') from None
    return {'project': pin.source_project_id, 'count': len(entries),
            'prefix_sha256': hashlib.sha256(prefix).hexdigest()}


def post_activation_ids(entries, pin, boundary):
    """Select new schedules only when the captured prefix still matches.

    This alone neither authorizes activation nor filters the sender; callers
    must enforce it at both claim and replay and handle old queue guards.
    """
    if (not isinstance(boundary, dict) or set(boundary) != {'project', 'count', 'prefix_sha256'}
            or boundary['project'] != pin.source_project_id or type(boundary['count']) is not int
            or boundary['count'] < 0 or not isinstance(entries, list) or boundary['count'] > len(entries)):
        raise journal.JournalError('activation_invalid')
    expected = activation_boundary(entries[:boundary['count']], pin)
    if boundary != expected:
        raise journal.JournalError('activation_invalid')
    ids = [entry['entry_id'] for entry in entries if entry.get('action') == SCHEDULE
           and entry.get('source_project_id') == pin.source_project_id]
    if len(ids) != len(set(ids)):
        raise journal.JournalError('schedule_duplicate')
    return {entry['entry_id'] for entry in entries[boundary['count']:]
            if entry.get('action') == SCHEDULE and entry.get('source_project_id') == pin.source_project_id}


def _instant(text):
    try:
        if not isinstance(text, str) or not text.endswith('Z'):
            raise ValueError()
        value = datetime.fromisoformat(text[:-1] + '+00:00')
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise journal.JournalError('schedule_time_invalid') from None


def _schedule(entries, schedule_id, pin):
    matches = [e for e in entries if e['entry_id'] == schedule_id and e['action'] == SCHEDULE
               and e['source_project_id'] == pin.source_project_id]
    if len(matches) != 1:
        raise journal.JournalError('schedule_not_found')
    return matches[0]


def _has(entries, action, schedule_id):
    return any(e['action'] == action and e['target_id'] == schedule_id for e in entries)


def guard_queue(entries, pin, queue_id):
    """Prevent another decision from racing an outstanding scheduled send."""
    for entry in entries:
        if (entry['source_project_id'] == pin.source_project_id and entry['target_id'] == queue_id
                and entry['action'] == SCHEDULE and not _resolved(entries, pin, entry['entry_id'])):
            raise journal.JournalError('schedule_already_active')


def _resolved(entries, pin, ident):
    if _has(entries, CANCEL, ident):
        return True
    for entry in entries:
        if (entry.get('source_project_id') == pin.source_project_id and entry.get('action') == REFUSAL
                and entry.get('target_id') == ident):
            refusal_value(entry)
            if not _has(entries, CLAIM, ident):
                raise journal.JournalError('refusal_unclaimed')
            return True
    return False


def refusal_value(entry):
    """Validate a projected terminal receipt before releasing a queue guard."""
    from . import send_receipts
    try:
        value = aq._strict_load(entry['value'].encode('utf-8'), 'refusal_invalid')
        if (entry['actor'] != 'due-sender' or entry['route'] != 'timer'
                or entry['revision_seen'] is not None or value.get('schedule_id') != entry['target_id']
                or value.get('state') != 'refused'):
            raise ValueError()
        send_receipts._fold((aq._canon(value) + '\n').encode())
        return value
    except (aq.ApprovalQueueError, send_receipts.ReceiptError, KeyError, TypeError, ValueError, AttributeError):
        raise journal.JournalError('refusal_invalid') from None


def latest_refusal(entries, pin, queue_id):
    """Return only the latest schedule's validated, claimed refusal."""
    schedules = [entry for entry in entries if entry.get('source_project_id') == pin.source_project_id
                 and entry.get('action') == SCHEDULE and entry.get('target_id') == queue_id]
    if not schedules:
        return None
    ident = schedules[-1]['entry_id']
    refusals = [entry for entry in entries if entry.get('source_project_id') == pin.source_project_id
                and entry.get('action') == REFUSAL and entry.get('target_id') == ident]
    if not refusals:
        return None
    if len(refusals) != 1 or not _has(entries, CLAIM, ident) or _has(entries, CANCEL, ident):
        raise journal.JournalError('refusal_invalid')
    return refusal_value(refusals[0])


def refused_revision(entries, pin, row):
    """Allow the refused revision past cancelled, unclaimed replacement intents."""
    if row.get('status') != 'approved' or type(row.get('revision')) is not int:
        return False
    candidates = [entry for entry in entries if entry.get('source_project_id') == pin.source_project_id
                  and entry.get('action') == SCHEDULE and entry.get('target_id') == row['id']]
    while candidates and _has(entries, CANCEL, candidates[-1]['entry_id']):
        if _has(entries, CLAIM, candidates[-1]['entry_id']):
            raise journal.JournalError('schedule_invalid')
        candidates.pop()
    if not candidates:
        return False
    ident = candidates[-1]['entry_id']
    relevant = [entry for entry in entries if entry.get('action') != SCHEDULE
                or entry.get('source_project_id') != pin.source_project_id
                or entry.get('target_id') != row['id'] or entry['entry_id'] == ident]
    refusal = latest_refusal(relevant, pin, row['id'])
    previous = _schedule(entries, refusal['schedule_id'], pin) if refusal else None
    return bool(previous and previous['target_id'] == row['id']
                and previous['revision_seen'] + 2 == row['revision'])


def review_schedule(entries, pin, queue_id):
    """Return the latest host-known state, never infer delivery from a claim."""
    schedules = [entry for entry in entries if entry.get('source_project_id') == pin.source_project_id
                 and entry.get('action') == SCHEDULE and entry.get('target_id') == queue_id]
    if not schedules:
        return None
    entry = schedules[-1]
    ident = entry['entry_id']
    value = schedule_value(entry)
    cancelled = _has(entries, CANCEL, ident)
    claimed = _has(entries, CLAIM, ident)
    refusal = latest_refusal(entries, pin, queue_id)
    if cancelled and claimed:
        raise journal.JournalError('schedule_invalid')
    state = ('refused' if refusal else 'cancelled' if cancelled else 'claimed' if claimed else 'scheduled')
    return {'state': state, 'schedule_id': ident, 'due_at': value['due_at']}


def record_refusal(directory, pin, receipt):
    """Project a validated terminal receipt under the host decision lock.

    The caller must obtain the receipt from the locked in-project reader, not
    from an untrusted request. A claim remains replayable and the in-project
    terminal receipt continues to prevent the old click from sending.
    """
    try:
        ident = receipt['schedule_id']
        value = journal._canon(receipt)
        refusal_value({'actor': 'due-sender', 'route': 'timer', 'revision_seen': None,
                       'target_id': ident, 'value': value})
    except (KeyError, TypeError, ValueError):
        raise journal.JournalError('refusal_invalid') from None

    def guard(entries):
        _schedule(entries, ident, pin)
        if not _has(entries, CLAIM, ident) or _has(entries, CANCEL, ident):
            raise journal.JournalError('refusal_unclaimed')
        for previous in entries:
            if (previous.get('source_project_id') == pin.source_project_id
                    and previous.get('action') == REFUSAL and previous.get('target_id') == ident):
                if refusal_value(previous) != receipt:
                    raise journal.JournalError('refusal_conflict')
                raise _AlreadyCancelled(previous['entry_id'])
    try:
        return journal.append(directory, pin, 'due-sender', 'timer', REFUSAL, ident, None, value, guard=guard)
    except _AlreadyCancelled as exc:
        return exc.args[0]


def schedule_value(entry):
    """Decode and revalidate a schedule at both claim and replay boundaries."""
    try:
        value = aq._strict_load(entry['value'].encode('utf-8'), 'schedule_invalid')
        common = {'body', 'clicked_at', 'due_at', 'provenance'}
        legacy = {'fingerprint', 'recipients_sha256'}
        content = {'content_sha256'}
        if (not isinstance(value, dict) or set(value) not in (common | legacy, common | content)
                or not isinstance(value['body'], str) or not value['body'].strip()
                or len(value['body'].encode('utf-8')) > aq.MAX_BODY
                or any(not isinstance(value[key], str) or not send_schedule.HEX.fullmatch(value[key])
                       for key in (legacy if 'fingerprint' in value else content))
                or not send_schedule._provenance(value['provenance'], entry['actor'])
                or _instant(value['due_at']) != _instant(value['clicked_at']) + timedelta(minutes=30)
                or type(entry['revision_seen']) is not int or entry['revision_seen'] < 0
                or not isinstance(entry['target_id'], str) or not entry['target_id']
                or entry['route'] != '/review/schedule'):
            raise ValueError()
        return value
    except (aq.ApprovalQueueError, KeyError, TypeError, ValueError, AttributeError, journal.JournalError):
        raise journal.JournalError('schedule_invalid') from None


class _AlreadyCancelled(Exception):
    pass


def schedule(directory, pin, row, actor, body, fingerprint, recipients_sha256, provenance,
             clicked_at, now, *, applied_ids=(), content_sha256=None):
    """Append one Access-authenticated edit/approve/schedule intent.

    The caller must verify the JWT, compare actor to the configured console
    actor, and bind fingerprint/recipients to the displayed draft. The live
    applier must independently recheck revision, contents and placement before
    any send. The host lock makes outstanding decisions and duplicate clicks
    mutually exclusive even when the pinned export has not yet refreshed.
    """
    if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
            or row.get('status') not in ('pending', 'approved') or row.get('approval_unverified')
            or type(row.get('revision')) is not int or row['revision'] < 0
            or not isinstance(body, str) or not body.strip() or len(body.encode('utf-8')) > aq.MAX_BODY
            or not ((content_sha256 is None and isinstance(fingerprint, str)
                     and send_schedule.HEX.fullmatch(fingerprint) and isinstance(recipients_sha256, str)
                     and send_schedule.HEX.fullmatch(recipients_sha256))
                    or (fingerprint is None and recipients_sha256 is None and isinstance(content_sha256, str)
                        and send_schedule.HEX.fullmatch(content_sha256)))
            or not send_schedule._text(actor) or not send_schedule._provenance(provenance, actor)):
        raise journal.JournalError('schedule_invalid')
    try:
        clicked = send_schedule._time(clicked_at)
        current = send_schedule._time(now)
    except send_schedule.ScheduleError:
        raise journal.JournalError('schedule_time_invalid') from None
    if clicked > current or current >= clicked + timedelta(minutes=30):
        raise journal.JournalError('schedule_time_invalid')
    if not isinstance(applied_ids, (list, tuple, set, frozenset)) or not all(isinstance(i, str) for i in applied_ids):
        raise journal.JournalError('schedule_invalid')
    binding = ({'fingerprint': fingerprint, 'recipients_sha256': recipients_sha256}
               if content_sha256 is None else {'content_sha256': content_sha256})
    value = journal._canon({'body': body, 'clicked_at': send_schedule._stamp(clicked),
                            'due_at': send_schedule._stamp(clicked + timedelta(minutes=30)),
                            **binding, 'provenance': dict(provenance)})
    applied = set(applied_ids)

    def guard(entries):
        if row['status'] == 'approved' and not refused_revision(entries, pin, row):
            raise journal.JournalError('schedule_refusal_required')
        for entry in entries:
            if entry['source_project_id'] != pin.source_project_id or entry['target_id'] != row['id']:
                continue
            if entry['action'] == SCHEDULE:
                if not _resolved(entries, pin, entry['entry_id']):
                    raise journal.JournalError('schedule_already_active')
                # The journal ID uses second-resolution append time. Replaying
                # an identical click after cancellation could otherwise append
                # the same ID and make all subsequent sender replays invalid.
                if (entry['actor'] == actor and entry['revision_seen'] == row['revision']
                        and entry['value'] == value):
                    raise journal.JournalError('schedule_duplicate')
            elif entry['action'] in ('edit', 'approve', 'reject', 'phone_approve', 'edit_click_approve') and entry['entry_id'] not in applied:
                raise journal.JournalError('schedule_decision_pending')
    return journal.append(directory, pin, actor, '/review/schedule', SCHEDULE, row['id'], row['revision'],
                          value, guard=guard)


def schedule_displayed_content(directory, pin, row, actor, body, to, cc, subject, provenance,
                               clicked_at, now, *, applied_ids=()):
    """Bind only displayed content; placement and recipient checks happen later."""
    try:
        digest = schedule_content.digest(row['id'], row['revision'], to, cc, subject, body)
    except (KeyError, TypeError, ValueError):
        raise journal.JournalError('schedule_invalid') from None
    return schedule(directory, pin, row, actor, body, None, None, provenance, clicked_at, now,
                    applied_ids=applied_ids, content_sha256=digest)


def schedule_displayed_headers(directory, pin, row, actor, body, to_header, cc_header, subject,
                               provenance, clicked_at, now, *, applied_ids=()):
    """Bind visible headers to a schedule without consulting sender settings."""
    try:
        to, cc = schedule_content.displayed_recipients(to_header, cc_header)
    except (TypeError, ValueError):
        raise journal.JournalError('schedule_invalid') from None
    return schedule_displayed_content(directory, pin, row, actor, body, to, cc, subject,
                                      provenance, clicked_at, now, applied_ids=applied_ids)


def cancel(directory, pin, schedule_id, actor):
    def guard(entries):
        row = _schedule(entries, schedule_id, pin)
        if row['actor'].casefold() != actor.casefold():
            raise journal.JournalError('schedule_actor_mismatch')
        if _has(entries, CLAIM, schedule_id):
            raise journal.JournalError('send_already_claimed')
        previous = next((e for e in entries if e['action'] == CANCEL and e['target_id'] == schedule_id), None)
        if previous is not None:
            raise _AlreadyCancelled(previous['entry_id'])
    try:
        return journal.append(directory, pin, actor, '/cancel-send', CANCEL, schedule_id, None, '', guard=guard)
    except _AlreadyCancelled as exc:
        return exc.args[0]


def claim(directory, pin, schedule_id, now, *, boundary=None):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise journal.JournalError('schedule_time_invalid')
    def guard(entries):
        if boundary is not None and schedule_id not in post_activation_ids(entries, pin, boundary):
            raise journal.JournalError('schedule_before_activation')
        row = _schedule(entries, schedule_id, pin)
        if _has(entries, CANCEL, schedule_id):
            raise journal.JournalError('schedule_cancelled')
        if _has(entries, CLAIM, schedule_id):
            raise journal.JournalError('send_already_claimed')
        due = _instant(schedule_value(row)['due_at'])
        if now.astimezone(timezone.utc) < due:
            raise journal.JournalError('not_due')
    claimed_at = now.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    return journal.append(directory, pin, 'due-sender', 'timer', CLAIM, schedule_id, None, claimed_at, guard=guard)


def claim_due(directory, pin, now, *, boundary=None):
    """Try all schedules; lock-protected claim decides each cancel/claim race.

    The initial read is only a candidate list. A concurrent cancel, claim or
    append is settled by claim's second read under the journal lock. Existing
    claims are deliberately replayed separately by claimed_schedules.
    """
    entries = journal.read(directory)
    permitted = post_activation_ids(entries, pin, boundary) if boundary is not None else None
    ids = [e['entry_id'] for e in entries if e.get('action') == SCHEDULE
           and e.get('source_project_id') == pin.source_project_id
           and (permitted is None or e['entry_id'] in permitted)]
    claimed = []
    for ident in ids:
        try:
            claimed.append(claim(directory, pin, ident, now, boundary=boundary))
        except journal.JournalError as exc:
            if str(exc) not in ('not_due', 'schedule_cancelled', 'send_already_claimed'):
                raise
    return claimed


def claim_and_snapshot(directory, pin, now, *, boundary=None):
    """Claim due rows, then return a complete, validated host journal stream.

    The snapshot is taken under the same lock as all writers. A caller may
    stream these bytes after releasing the lock; later clicks wait for the next
    tick, while a cancellation of an included claim is already impossible.
    No container, mailer or settings are accessed here.
    """
    claim_due(directory, pin, now, boundary=boundary)
    flags = os.O_NOFOLLOW | os.O_CLOEXEC
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | flags)
    try:
        lock = os.open(journal.LOCK, os.O_RDWR | os.O_CREAT | flags, 0o600, dir_fd=root)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            raw = journal.snap._read_file(root, journal.FILE, journal.MAX_JOURNAL) or b''
            if raw and not raw.endswith(b'\n'):
                raise journal.JournalError('journal_unfinished')
            entries = journal.parse(raw)
            eligible = claimed_schedules(entries, pin, boundary=boundary)
            if boundary is not None and len(eligible) != len(claimed_schedules(entries, pin)):
                # The container currently receives the entire journal, not the
                # boundary. Never dispatch a stream containing an old claim.
                raise journal.JournalError('pre_activation_claim_present')
            return raw
        finally:
            os.close(lock)
    finally:
        os.close(root)


def claimed_schedules(entries, pin, *, boundary=None):
    """Select host-claimed schedules in journal order for container replay.

    A claim is durable even when the host crashed before invoking the container.
    Replaying the stream must therefore include already claimed entries. This
    selector does not authorize SMTP; the container must still take its own lock,
    validate the schedule and persist its sending receipt before calling a mailer.
    """
    permitted = post_activation_ids(entries, pin, boundary) if boundary is not None else None
    schedules, terminal, claimed = {}, {}, []
    for entry in entries:
        if entry.get('source_project_id') != pin.source_project_id:
            continue
        action = entry.get('action')
        if action == SCHEDULE:
            ident = entry['entry_id']
            if ident in schedules:
                raise journal.JournalError('schedule_duplicate')
            schedules[ident] = entry
        elif action in (CANCEL, CLAIM):
            ident = entry.get('target_id')
            if ident not in schedules or ident in terminal:
                raise journal.JournalError('schedule_transition_invalid')
            terminal[ident] = action
            if action == CLAIM:
                try:
                    due = _instant(schedule_value(schedules[ident])['due_at'])
                    if (_instant(entry['value']) < due or entry['actor'] != 'due-sender'
                            or entry['route'] != 'timer'):
                        raise ValueError()
                except (KeyError, TypeError, ValueError, journal.JournalError):
                    raise journal.JournalError('schedule_claim_invalid') from None
                if permitted is None or ident in permitted:
                    claimed.append(schedules[ident])
    return claimed


def _now():
    return datetime.now(timezone.utc)


def main(argv=None):
    """Stream a validated host snapshot to the owner-controlled container runner."""
    parser = argparse.ArgumentParser(prog='records scheduled-claim')
    parser.add_argument('--decisions-dir', required=True)
    parser.add_argument('--export-root', required=True)
    args = parser.parse_args(argv)
    try:
        journal.check_dir(args.decisions_dir, args.export_root)
        pin = journal.snap.Pinner(args.export_root).pin()
        snapshot = claim_and_snapshot(args.decisions_dir, pin, _now())
        sys.stdout.buffer.write(snapshot)
        sys.stdout.buffer.flush()
    except Exception:  # fail closed; never print journal contents or path details
        print('scheduled-claim: refused or incomplete', file=sys.stderr)
        return 1
    return 0
