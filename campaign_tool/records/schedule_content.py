"""Content-only binding for a displayed draft; no settings or mailbox I/O.

The revision is the pending revision displayed at the click, not the revision
of the subsequently edited and approved queue row. Callers must supply the
exact displayed To, Cc and Subject and the edited body, and must later compare
these same fields with the placed Drafts copy before authorizing any send.
"""
import hashlib
import json

from . import approval_queue, scheduled_recipients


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
