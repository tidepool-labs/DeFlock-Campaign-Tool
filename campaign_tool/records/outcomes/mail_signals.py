"""Recognize administrative correspondence without deriving any legal event from a quoted history."""
import re

from . import received_items

# Positive phrases are metadata labels. They cannot create a request, set a legal date or close one.
_PATTERNS = {
    "deflection": r"\b(?:all\s+)?(?:this|the requested) information (?:can be found|is available) "
                  r"(?:at|on) (?:our |the )?(?:city |department |agency )?(?:web ?site|portal)\b",
    "status": r"\bwe are (?:looking into|checking) the status of your request\b",
    "records": r"\b(?:see |find )?(?:the )?attached records responsive to your request\b",
    "acknowledgement": r"\b(?:your request (?:was|has been) received|serves only to acknowledge that "
                       r"your request has been received)\b",
    "submission": r"\brecords? request #[\w-]{2,32} has been submitted(?: successfully)?\b",
    "duplicate_closed": r"\b(?:(?:added|entered|submitted) (?:this |the )?request (?:2|two) times"
                        r"|closed as (?:a )?duplicate)\b",
}
PATTERNS = [(key, re.compile(pattern, re.I)) for key, pattern in _PATTERNS.items()]


def signal(units):
    """Return only the matched phrase and the actual locator, never an entire signature, URL or quoted body."""
    found = {}
    for unit in units:
        if "part" not in unit:
            continue
        for raw in unit["text"].splitlines():
            # Some portal exports flatten an entire notice and the quoted request onto one line.
            # Never inspect that quoted request, even when it lacks a conventional mail header.
            line = raw.strip()[:received_items.MAX_LINE]
            if received_items.HISTORY.match(line):
                break
            line = re.split(r"\bDear (?:Records|Public Records|Custodian)\b", line, maxsplit=1, flags=re.I)[0]
            if not line or line.startswith(">") or "?" in line:
                continue
            for kind, pattern in PATTERNS:
                match = pattern.search(line)
                if match and not received_items._quoted(line, match.start()):
                    found.setdefault(kind, {"page": None, "part": unit["part"], "quote": match[0]})
    return next(iter(found.items())) if len(found) == 1 else None


def classify(item, headers, hint):
    """Summarize an INBOX message only. Existing substantive kinds take precedence."""
    if item["kind"] in received_items.SPECIFIC:
        return item["kind"]
    subject = headers.get("subject", "")
    if (headers.get("auto-submitted", "").casefold().split(";")[0].strip() == "auto-replied"
            or re.match(r"^(?:automatic reply|auto.?reply|out of office)\s*:", subject, re.I)):
        return "auto_reply"
    if hint and "mixed_kind_candidates" not in item.get("diagnostics", ()):
        kind, basis = hint
        item["mail_basis"] = basis
        return kind
    return "reply"
