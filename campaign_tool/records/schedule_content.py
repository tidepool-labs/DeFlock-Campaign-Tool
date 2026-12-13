"""Content-only binding for a displayed draft; no settings or mailbox I/O.

The revision is the pending revision displayed at the click, not the revision
of the subsequently edited and approved queue row. Callers must supply the
exact displayed To, Cc and Subject and the edited body, and must later compare
these same fields with the placed Drafts copy before authorizing any send.
"""
import hashlib
import hmac
import json
from email.message import EmailMessage

from . import approval_queue, scheduled_recipients


def displayed_recipients(to, cc):
    """Parse the visible headers without a mailbox or configuration lookup."""
    if not isinstance(to, str) or not isinstance(cc, str):
        raise ValueError('recipient_invalid')
    groups = []
    for name, text in (('To', to), ('Cc', cc)):
        if not text:
            groups.append(())
            continue
        if '\r' in text or '\n' in text or text.rstrip().endswith(','):
            raise ValueError('recipient_invalid')
        try:
            message = EmailMessage()
            message[name] = text
            header = message[name]
            if header.defects or any(group.display_name is not None for group in header.groups):
                raise ValueError('recipient_invalid')
            groups.append(tuple(address.addr_spec for address in header.addresses))
        except (AttributeError, TypeError, ValueError):
            raise ValueError('recipient_invalid') from None
    scheduled_recipients.binding(*groups)
    return tuple(groups)


def digest(draft_id, revision, to, cc, subject, body):
    """Hash a versioned, unambiguously encoded tuple of click-visible fields."""
    if (not isinstance(draft_id, str) or not draft_id or type(revision) is not int or revision < 0
            or not isinstance(subject, str) or not subject.strip()
            or not isinstance(body, str) or not body.strip()
            or len(body.encode('utf-8')) > approval_queue.MAX_BODY):
        raise ValueError('content_invalid')
    # The existing recipient validator checks list types, nonempty To, and
    # address syntax without consulting a sender or an agency allowlist.
    scheduled_recipients.binding(to, cc)
    value = ['draft-content-v1', draft_id, revision, list(to), list(cc), subject, body]
    raw = json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('ascii')
    return hashlib.sha256(raw).hexdigest()


def verify_message(message, draft_id, revision, approved_body, expected, known_addresses,
                   *, live=True, test_recipient=None):
    """Refuse a changed placed copy or unrecognized recipient before sending.

    The caller separately verifies the Drafts placement fingerprint. Compare
    plain-text MIME against the same stdlib serializer used by build_message;
    its canonical trailing newline must not erase distinctions in the digest.
    """
    to, cc = scheduled_recipients.validate(message, known_addresses, live=live,
                                            test_recipient=test_recipient)
    try:
        if (message.defects or message.is_multipart() or message.get_content_type() != 'text/plain'
                or len(message.get_all('Subject', [])) != 1):
            raise ValueError()
        expected_part = EmailMessage()
        expected_part.set_content(approved_body)
        actual_body = message.get_content().replace('\r\n', '\n')
        if actual_body != expected_part.get_content().replace('\r\n', '\n'):
            raise ValueError()
        current = digest(draft_id, revision, to, cc, str(message['Subject']), approved_body)
        if not isinstance(expected, str) or not hmac.compare_digest(current, expected):
            raise ValueError()
    except (AttributeError, KeyError, LookupError, TypeError, UnicodeError, ValueError):
        raise ValueError('changed_since_approval') from None
