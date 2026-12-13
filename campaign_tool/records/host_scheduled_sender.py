"""Consume host-claimed schedules through the existing outbox sender.

The caller supplies the validated host journal stream and project pin. Nothing
here claims a host schedule, starts a timer, or supplies production settings.
"""
import argparse
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

from .. import outbox
from . import approval_queue, console_journal, host_send_claim, mail_drafts, mail_poll, mail_send, schedule_content, scheduled_recipients, send_receipts


class PreflightError(Exception):
    def __init__(self, code, *, address=None):
        super().__init__(code)
        self.address = address


def apply_claimed_edit(project, entry):
    """Replay one already-selected claim using the queue's atomic, idempotent operation.

    The caller must first select a valid host claim; this helper alone does not
    establish that a claim exists or authorize placement or sending.
    """
    from . import console_review, console_snapshot
    value = host_send_claim.schedule_value(entry)
    with mail_send._Dir(project, lock=True):
        row = next((item for item in approval_queue.load_queue(project) if item['id'] == entry['target_id']), None)
        if row is not None and row['status'] == 'approved':
            if not console_review.delivery_context(console_snapshot.LiveSource(project), row)[0]:
                raise approval_queue.ApprovalQueueError('delivery_unresolved')
        date = host_send_claim._instant(value['clicked_at']).strftime('%Y-%m-%dT%H:%M:%SZ')
        return approval_queue.edit_and_click_approve(
            project, entry['target_id'], entry['actor'], value['body'], value['provenance'],
            expected_revision=entry['revision_seen'], placement_date=date)


def place_claimed_draft(project, entry, config, *, factory=mail_poll.default_connect, now=None):
    """Apply a selected claim, then place only its exact approved revision.

    The existing Drafts placer derives the sender and thread from its own
    config and records the full fingerprint. This does not authorize a send.
    """
    row = apply_claimed_edit(project, entry)
    return mail_drafts.place(project, config, factory=factory, now=now,
                             only_id=entry['target_id'], only_revision=row['revision'])


def consume_stream(project, config_path, stream, *, clock=None, imap_factory=mail_poll.default_connect,
                   smtp_factory=None, boundary=None):
    """Consume a complete snapshot supplied by the trusted host runner on stdin.

    The caller must restrict this stream to the owner-only host journal; hashes
    in a journal are integrity checks, not authentication. Bind its schedules to
    the container's actual project rather than accepting a project id from stdin.
    """
    try:
        raw = stream.read(console_journal.MAX_JOURNAL + 1)
        if (not isinstance(raw, bytes) or len(raw) > console_journal.MAX_JOURNAL
                or (raw and not raw.endswith(b'\n'))):
            raise ValueError()
        entries = console_journal.parse(raw)
        pin = SimpleNamespace(source_project_id=approval_queue._project_id(project))
    except (OSError, TypeError, ValueError, console_journal.JournalError,
            approval_queue.ApprovalQueueError):
        raise PreflightError('journal_invalid') from None
    return consume(project, config_path, entries, pin, clock=clock, imap_factory=imap_factory,
                   smtp_factory=smtp_factory, boundary=boundary)


def consume_envelope(project, config_path, stream, **kwargs):
    """Require a validated activation prefix for the host timer's replay."""
    from io import BytesIO
    try:
        raw = stream.read(6 * console_journal.MAX_JOURNAL + 4097)
        if not isinstance(raw, bytes) or len(raw) > 6 * console_journal.MAX_JOURNAL + 4096:
            raise ValueError()
        envelope = approval_queue._strict_load(raw, 'activation_invalid')
        if (not isinstance(envelope, dict) or set(envelope) != {'boundary', 'journal'}
                or not isinstance(envelope['boundary'], dict) or not isinstance(envelope['journal'], str)):
            raise ValueError()
        journal_bytes = envelope['journal'].encode('utf-8')
        entries = console_journal.parse(journal_bytes)
        pin = SimpleNamespace(source_project_id=approval_queue._project_id(project))
        host_send_claim.post_activation_ids(entries, pin, envelope['boundary'])
    except (OSError, TypeError, ValueError, UnicodeError, KeyError,
            approval_queue.ApprovalQueueError, console_journal.JournalError):
        raise PreflightError('activation_invalid') from None
    return consume_stream(project, config_path, BytesIO(journal_bytes), boundary=envelope['boundary'], **kwargs)


def consume(project, config_path, entries, pin, *, clock=None, imap_factory=mail_poll.default_connect,
            smtp_factory=None, boundary=None):
    """Preflight and consume only host-claimed entries, at most once per entry.

    The in-project receipt lock covers both the preflight and the send. The
    existing sender repeats its own switches and mailbox checks. The attestor
    independently re-reads the verified Drafts copy at outbox approval time.
    """
    if getattr(pin, 'source_project_id', None) != approval_queue._project_id(project):
        raise PreflightError('project_mismatch')
    clock = clock or (lambda: datetime.now(timezone.utc))

    def prepare(entry):
        value = host_send_claim.schedule_value(entry)
        schedule_id, queue_id = entry['entry_id'], entry['target_id']
        revision = entry['revision_seen'] + 2
        content_bound = 'content_sha256' in value
        actor, fingerprint = entry['actor'], value.get('fingerprint')
        placed = False

        def context():
            nonlocal placed
            now = clock()
            if (not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None
                    or now.astimezone(timezone.utc) < host_send_claim._instant(value['due_at'])):
                raise PreflightError('not_due')
            switch = mail_send.switch_state(project, config_path, now=now)
            if not switch['can_send']:
                reason = switch['reason']
                if reason in ('send_config_unavailable', 'send_disabled', 'kill_switch'):
                    reason = 'not_configured'
                raise PreflightError(reason)
            try:
                config = mail_send.load_config(config_path)
                if content_bound and not placed:
                    drafts_config = mail_drafts.load_config(config['imap_config'])
                    summary = place_claimed_draft(project, entry, drafts_config, factory=imap_factory, now=now)
                    if summary['failed']:
                        raise PreflightError('draft_unavailable')
                    placed = True
                ctx = mail_send._context(project, config, queue_id, page_fingerprint=fingerprint,
                                         form_to='', imap_factory=imap_factory, scheduled=True)
                if (ctx['row']['revision'] != revision
                        or ctx['row'].get('approved_by', '').casefold() != actor.casefold()
                        or ctx['row']['body'] != value['body']):
                    raise PreflightError('changed_since_approval' if content_bound else 'draft_changed')
                if content_bound:
                    try:
                        schedule_content.verify_message(
                            ctx['scheduled_message'], queue_id, entry['revision_seen'], value['body'],
                            value['content_sha256'], config['agency_addresses'], live=config['live'],
                            test_recipient=config['test_recipient'])
                    except scheduled_recipients.RecipientError as exc:
                        raise PreflightError(str(exc), address=exc.address) from None
                    except ValueError:
                        raise PreflightError('changed_since_approval') from None
                elif (ctx['fingerprint'] != fingerprint
                      or scheduled_recipients.binding(*ctx['scheduled_recipients']) != value['recipients_sha256']):
                    raise PreflightError('draft_changed')
                return ctx
            except mail_send.MailSendError as exc:
                if exc.code == 'recipient_unknown':
                    raise PreflightError('recipient_unknown', address=exc.address) from None
                if exc.code in ('draft_changed_in_mailbox', 'fingerprint_stale'):
                    raise PreflightError('changed_since_approval') from None
                raise PreflightError('draft_unavailable') from None
            except mail_drafts.MailDraftError:
                raise PreflightError('draft_unavailable') from None
            except approval_queue.ApprovalQueueError as exc:
                if content_bound and exc.code in ('stale_revision', 'delivery_unresolved'):
                    raise PreflightError('changed_since_approval') from None
                raise PreflightError('draft_unavailable') from exc
            except (KeyError, TypeError, ValueError) as exc:
                raise PreflightError('draft_unavailable') from exc

        prepared = context()  # fail before the sending receipt, never touch SMTP
        fingerprint = prepared['fingerprint']  # bind subsequent reads to the placed copy

        def attest(row, evidence):
            if (not isinstance(evidence, dict) or evidence != {'kind': 'gateway', 'schedule_id': schedule_id}
                    or not isinstance(row, dict) or row.get('state') not in ('proposed', 'approved')):
                raise outbox.OutboxError('schedule evidence refused')
            try:
                current = context()
                if row.get('draft_json') != current['draft'].to_json():
                    raise PreflightError('draft_changed')
            except PreflightError:
                raise outbox.OutboxError('schedule evidence refused') from None
            return actor

        def send():
            return mail_send.send_one(project, config_path, queue_id, actor=actor,
                                      page_fingerprint=fingerprint, signature='',
                                      evidence={'kind': 'gateway', 'schedule_id': schedule_id},
                                      attestor=attest, imap_factory=imap_factory,
                                      smtp_factory=smtp_factory, now=clock())
        return send

    def terminal_refusal(exc):
        reason = str(exc)
        if reason == 'changed_since_approval':
            return {'reason': reason}
        if reason == 'recipient_unknown':
            return {'reason': reason, 'address': exc.address}
        return None

    return send_receipts.consume(project, entries, pin, None, clock=clock, prepare=prepare, boundary=boundary,
                                 deferred_errors=(PreflightError,), terminal_refusal=terminal_refusal)


def main(argv=None):
    """Read the trusted host snapshot from stdin; never print journal contents."""
    parser = argparse.ArgumentParser(prog='records scheduled-send')
    parser.add_argument('--project', required=True)
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)
    try:
        consume_envelope(args.project, args.config, sys.stdin.buffer)
    except Exception:  # fail closed without leaking journal, addresses or transport details
        print('scheduled-send: refused or incomplete; inspect owner receipts', file=sys.stderr)
        return 1
    return 0
