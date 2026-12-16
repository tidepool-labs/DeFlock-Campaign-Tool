"""Private, reversible routing. Only established offices and request identities are eligible.

An office filing is an association, never proof of fulfillment, approval or authority to send.
No header or mailbox text is copied to the routing report.
"""
from collections import defaultdict
from email.utils import getaddresses
import json
import re

from .. import correspondence
from . import unmatched

# Multi-tenant portals and hosted personal mail cannot establish an office by domain alone.
PORTALS = ("nextrequest.com", "mycusthelp.net", "govqa.us", "govqa.com")
SHARED = PORTALS + ("gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com")
REF = re.compile(r"(?<![\w-])(?:[A-Z]\d{6}-\d{6}|\d{2,4}-\d{2,8}|[A-Z]{2,8}\d{3,10})(?![\w-])", re.I)
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}")
NUMBER = re.compile(r"(?:" + REF.pattern + r"|[A-Z]{2,8}-\d{2,10})", re.I)
AMBIGUOUS = {"ambiguous_request_attribution", "ambiguous_agency_attribution", "typed_join_request_mismatch",
             "message_link_request_missing"}


def addresses(value):
    if not value:
        return set()
    try:
        parsed = getaddresses([value])
    except ValueError:
        return set()
    if not all(re.fullmatch(r"[^@\s]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", a, re.I | re.ASCII) for _, a in parsed):
        return set()
    return {a.casefold() for _, a in parsed}


def headers(message):
    """Only unique fields from a digest-bound projection. No reply association from body text."""
    raw, sha = message["headers"], message["eml_sha256"]
    if not isinstance(raw, str) or len(raw.encode()) > correspondence.MAX_HEADER_BYTES:
        return {}
    try:
        obj = json.loads(raw, object_pairs_hook=correspondence._reject_duplicate_members)
        if (type(obj) is not dict or obj.get("schema") != "verified-eml-headers-v1"
                or obj.get("source_original_sha256") != sha or type(obj.get("fields")) is not list):
            return {}
        if obj.get("parser_defects") != [] and unmatched._subject(sha, raw, multipart_projection=True) is None:
            return {}
        out = {}
        for pair in obj["fields"]:
            if type(pair) is not list or len(pair) != 2 or not all(isinstance(x, str) for x in pair):
                return {}
            key, value = pair[0].lower(), pair[1].strip()
            if key in ("from", "to", "subject", "message-id", "in-reply-to", "references", "auto-submitted"):
                if key in out:
                    return {}
                out[key] = value
        mid = out.get("message-id")
        if not mid or mid != message["message_id"] or not correspondence.MESSAGE_ID.fullmatch(mid):
            return {}
        parents = []
        for key in ("in-reply-to", "references"):
            if key in out:
                values = correspondence.MESSAGE_ID.findall(out[key])
                if (not values or len(values) > 100 or correspondence.MESSAGE_ID.sub("", out[key]).strip()
                        or (key == "in-reply-to" and len(values) != 1)):
                    return {}
                parents.extend(values)
        out["parents"] = set(parents)
        return out
    except (ValueError, TypeError, KeyError, RecursionError):
        return {}


def _hosted(domain, group):
    return any(domain == d or domain.endswith("." + d) for d in group)


def _one(choices):
    return next(iter(choices)) if len(choices) == 1 else None


class Index:
    """Ambiguity is preserved, including collisions between offices and repeated Message-IDs."""
    def __init__(self, known):
        self.by_id = defaultdict(set)
        self.by_domain = defaultdict(set)
        self.by_reference = defaultdict(set)
        self.by_office = defaultdict(set)
        self.portal_cases = defaultdict(set)
        for case in known:
            self.by_office[case[0]].add(case)
            self.by_reference[case[1].casefold()].add(case)

    def remember(self, mail, case):
        head = mail["headers"]
        if not head:
            return
        self.by_id[mail["account"], head["message-id"]].add((mail["sha"], case))
        if case is None:
            return
        for address in addresses(head.get("to" if mail["sent"] else "from")):
            domain = address.rsplit("@", 1)[1]
            if not _hosted(domain, SHARED) and (mail["sent"] or mail["reviewed"]):
                self.by_domain[domain].add(case[0])

    def resolve(self, mail, office=None):
        head = mail["headers"]
        sender = _one(addresses(head.get("from")))
        if not sender:
            return None, "unverified_headers"
        domain = sender.rsplit("@", 1)[1]
        owners = self.by_domain.get(domain, set())
        if office and owners and office not in owners:
            return None, "conflicting_office"
        constraint = {office} if office else owners
        linked = set()
        for parent in head["parents"]:
            matches = self.by_id.get((mail["account"], parent), set())
            if len(matches) > 1:
                return None, "ambiguous_parent"
            linked.update(case for _, case in matches if case)
        subject = head.get("subject", "")
        numbers = {r.casefold() for r in REF.findall(subject)}
        # Treat other exact registered identifiers as references only at token boundaries.
        for token in re.findall(r"[\w:./-]+", subject):
            token = token.strip(".:")
            if token.casefold() in self.by_reference:
                numbers.add(token.casefold())
        candidates = set()
        for number in numbers:
            found = self.by_reference.get(number, set())
            if not found:
                return None, "unregistered_reference"
            eligible = {c for c in found if not constraint or c[0] in constraint}
            if not eligible:
                return None, "conflicting_evidence"
            candidates.update(eligible)
        if (len(linked) > 1 or len(candidates) > 1 or (numbers and not candidates)
                or (linked and candidates and linked != candidates)
                or (linked and constraint and _one(linked)[0] not in constraint)):
            return None, "conflicting_evidence"
        if linked:
            return _one(linked), "thread"
        if candidates:
            case = _one(candidates)
            # A shared portal can use the same short number for two cities.
            if _hosted(domain, PORTALS):
                if not office and not self._portal_tenant(case, sender, subject):
                    return None, "shared_portal"
                return case, "portal_reference"
            if constraint:
                return case, "request_reference"
            return None, "unverified_office"
        if not head["parents"] and not _hosted(domain, SHARED) and len(constraint) == 1:
            case = _one(self.by_office[_one(constraint)])
            if case:
                return case, "unique_office"
        return None, "no_unique_request"

    def _portal_tenant(self, case, sender, subject):
        """Require a filed notice for this provider, tenant and number, or this exact GovQA sender and full ID."""
        key = self._portal_key(sender, subject, case[1])
        return key is not None and self.portal_cases.get(key) == {case}

    @classmethod
    def _portal_key(cls, sender, subject, ref):
        domain = sender.rsplit("@", 1)[1]
        if not _hosted(domain, PORTALS):
            return None
        tenant = cls.tenant(subject)
        if tenant:
            return domain, tenant, ref.casefold()
        if not _hosted(domain, ("nextrequest.com",)) and re.fullmatch(r"[A-Z]\d{6}-\d{6}", ref, re.I):
            return sender, None, ref.casefold()

    @staticmethod
    def tenant(subject):
        subject = " ".join(subject.casefold().split())
        match = re.match(r"^(?:\[[^]]{1,64}\] )?(?:your )?([^\[\]]{3,100}?) public records request #", subject)
        return match[1] if match else None

    def portals(self, filed):
        self.portal_cases = defaultdict(set)
        for mail, case in filed:
            subject = mail["headers"].get("subject", "")
            sender = _one(addresses(mail["headers"].get("from")))
            key = sender and self._portal_key(sender, subject, case[1])
            if key and {case[1].casefold()} == {n.casefold() for n in REF.findall(subject)}:
                self.portal_cases[key].add(case)
