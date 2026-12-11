"""Pure message preview for the delayed-send click; no I/O or authorization.

The pinned export must provide the same resolved placement inputs that the
container will recheck. A changed/missing basis is a refusal, never a guessed
From, thread or recipient. The prospective revision assumes the queue applier
writes one edit and one approval event; that applier must enforce this contract.
"""
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser

from . import approval_queue as aq, draft_residue, draft_templates, mail_drafts, scheduled_recipients


class PreviewError(ValueError):
    pass


def prospective(row, thread, from_addr, body, clicked_at, *, known_addresses):
    """Build the exact bytes whose recipients must be displayed at the click.

    No mailbox, configuration, credential or network is accessed. The result is
    advisory until the caller binds it to a verified Access request and the live
    queue/placement applier rechecks its inputs and final revision. The caller
    must obtain known_addresses independently of the draft's own headers.
    """
    try:
        if (not isinstance(row, dict) or row.get('status') != 'pending' or row.get('approval_unverified')
                or row.get('kind') in draft_templates.NON_MAIL_KINDS
                or type(row.get('revision')) is not int or row['revision'] < 0
                or not isinstance(body, str) or not body.strip() or len(body.encode('utf-8')) > aq.MAX_BODY
                or not isinstance(clicked_at, datetime) or clicked_at.tzinfo is None
                or clicked_at.utcoffset() is None
                or not isinstance(known_addresses, (set, frozenset, list, tuple))
                or not all(isinstance(a, str) for a in known_addresses)):
            raise ValueError()
        if draft_residue.codes(body):
            raise PreviewError('body_has_draft_residue')
        date = clicked_at.astimezone(timezone.utc).replace(microsecond=0)
        final = {**row, 'body': body, 'revision': row['revision'] + 2,
                 'status': 'approved', 'updated_at': date.strftime('%Y-%m-%dT%H:%M:%SZ')}
        raw = mail_drafts.build_message(final, thread, from_addr, now=date)
        message = BytesParser(policy=policy.default).parsebytes(raw)
        to, cc = scheduled_recipients.validate(message, known_addresses, live=True)
        return {'fingerprint': mail_drafts.fingerprint(raw), 'to': to, 'cc': cc,
                'recipients_sha256': scheduled_recipients.binding(to, cc),
                'revision': final['revision'], 'date': final['updated_at']}
    except scheduled_recipients.RecipientError as error:
        raise PreviewError(str(error)) from None
    except PreviewError:
        raise
    except (ValueError, TypeError, KeyError, UnicodeError, OverflowError, mail_drafts.MailDraftError):
        raise PreviewError('preview_unavailable') from None
