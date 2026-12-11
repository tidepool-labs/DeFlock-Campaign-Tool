"""Validate recipient headers for the delayed-send path, without mailbox I/O.

The caller must verify the Drafts fingerprint before using this function, and
must supply independently verified agency/thread addresses, never a threaded
boolean. These checks do not authenticate a click or authorize a send.
"""
import hashlib
import json

from . import mail_drafts


class RecipientError(ValueError):
    """Content-free code, with an optional address for the private review UI."""

    def __init__(self, code, *, address=None):
        super().__init__(code)
        self.address = address


def binding(to, cc):
    """Hash the ordered To and Cc addresses displayed at the click.

    The caller must first parse and validate both lists. Including the two
    separate lists prevents moving an address between To and Cc unnoticed.
    """
    if (not isinstance(to, (tuple, list)) or not isinstance(cc, (tuple, list)) or not to
            or any(not isinstance(a, str) or not mail_drafts._ADDR.fullmatch(a)
                   or mail_drafts._CTRL.search(a) for a in (*to, *cc))):
        raise RecipientError('recipient_invalid')
    folded = [address.lower() for address in (*to, *cc)]
    if len(folded) != len(set(folded)):
        raise RecipientError('recipient_invalid')
    raw = json.dumps([list(to), list(cc)], ensure_ascii=True, separators=(',', ':')).encode('ascii')
    return hashlib.sha256(raw).hexdigest()


def validate(message, known_addresses, *, live, test_recipient=None):
    """Return ordered (To, Cc) address tuples, or refuse every unsafe header.

    The caller must explicitly pass a boolean live mode. In test mode it must
    also pass the configured nonempty test address.
    """
    if (type(live) is not bool or not isinstance(known_addresses, (list, tuple, set, frozenset))
            or any(not isinstance(a, str) or not mail_drafts._ADDR.fullmatch(a) or mail_drafts._CTRL.search(a)
                   for a in known_addresses)
            or message.defects or message.get_all('Bcc') or message.get_all('Resent-To')
            or message.get_all('Resent-Cc') or message.get_all('Resent-Bcc')):
        raise RecipientError('recipient_invalid')
    known = {x.lower() for x in known_addresses}
    groups = []
    for name in ('To', 'Cc'):
        fields = message.get_all(name, [])
        if len(fields) > 1:
            raise RecipientError('recipient_invalid')
        if not fields:
            groups.append(())
            continue
        header = fields[0]
        if not hasattr(header, 'addresses') or header.defects or any(group.display_name is not None for group in header.groups):
            raise RecipientError('recipient_invalid')
        addresses = tuple(address.addr_spec for address in header.addresses)
        if not addresses or any(not mail_drafts._ADDR.fullmatch(address) or mail_drafts._CTRL.search(address)
                                for address in addresses):
            raise RecipientError('recipient_invalid')
        groups.append(addresses)
    to, cc = groups
    if not to:
        raise RecipientError('recipient_missing')
    # Never rely on the SMTP server to deduplicate the envelope; the approved
    # click authorizes one delivery to each displayed address, not repeated RCPTs.
    folded = [address.lower() for address in to + cc]
    if len(folded) != len(set(folded)):
        raise RecipientError('recipient_invalid')
    for address in to + cc:
        if address.lower() not in known:
            raise RecipientError('recipient_unknown', address=address)
    if not live:
        if not isinstance(test_recipient, str) or not test_recipient:
            raise RecipientError('test_recipient_missing')
        if any(address.lower() != test_recipient.lower() for address in to + cc):
            raise RecipientError('test_mode_recipient')
    return to, cc
