"""Private meeting comparisons. A custodian and reader verify meaning, the gate verifies the links."""
from collections import Counter
from datetime import date
import re

from . import ask_ledger as ledger

MEETING = re.compile(r"^- \[MEETING\] `([a-z0-9-]+)/([^`]+)` (.*)$")
ROW = re.compile(r"^\|\s*`([a-z0-9-]+)#([a-zA-Z0-9-]{1,64})`\s*\|(.*)\|$")
TIME = re.compile(r"\d{1,2}:[0-5]\d:[0-5]\d")
PAGE = re.compile(r"(?:p\. ?|page |slide )[1-9]\d{0,4}", re.I)
FINDINGS = ("SUPPORTED", "CONTRADICTED", "UNSUPPORTED")


def _sources(line):
    fields = [f.strip() for f in line.split("|")]
    ledger.require(len(fields) == 5 and not fields[0] and re.fullmatch(r"[1-9]\d{0,3}", fields[-1]))
    for label, source in zip(("Transcript ", "Minutes ", "Staff report "), fields[1:4]):
        ref = source.removeprefix(label).strip()
        ledger.require(source.startswith(label) and re.search(r"\d", ref)
                       and not re.search(r"\b(?:missing|pending|unknown|unavailable|tbd)\b", ref, re.I))
    return int(fields[-1])


def _row(line, topics):
    names, day, source, locator, speaker, statement, finding, evidence, comparison = (
        f.strip() for f in line.split("|"))
    questions = [name.strip() for name in names.split(",")]
    ledger.require(len(set(questions)) == len(questions) and set(questions) <= topics
                   and day == date.fromisoformat(day).isoformat() and finding in FINDINGS
                   and source in ("transcript", "minutes", "staff report", "slides")
                   and (TIME if source == "transcript" else PAGE).fullmatch(locator)
                   and speaker and len(statement.split()) >= 3 and len(comparison.split()) >= 3 and evidence)
    # Keep the source text, attribution and comparison on the private page.
    return dict(questions=questions, date=day, source=source, locator=locator, finding=finding,
                evidence=evidence.split(" + "))


def index(text, questions, holds):
    """A missing or extra comparison invalidates the affected office, including partial meetings."""
    expected, observed, claims, invalid = {}, Counter(), {}, set()
    for line in text.splitlines():
        meeting = MEETING.fullmatch(line)
        row = ROW.fullmatch(line)
        if not (meeting or row):
            continue
        key, name, fields = (meeting or row).groups()
        try:
            if meeting:
                ledger.require((key, name) not in expected)
                expected[key, name] = _sources(fields)
            else:
                ref = key + "#" + name
                office = claims.setdefault(key, {})
                ledger.require(ref not in office)
                office[ref] = _row(fields, set(questions.get(key, {})) | set(holds.get(key, {})))
                observed[key, office[ref]["date"]] += 1
        except ValueError:
            invalid.add(key)
    invalid.update(key for key, day in expected.keys() | observed.keys()
                   if expected.get((key, day)) != observed[key, day])
    return {key: rows for key, rows in claims.items() if key not in invalid}


def ready(data, key):
    """Require records for the same office. An empty history can only support a stated gap."""
    page, agency = data.get("strategy", {}), data["agencies"][key]
    claims = page.get("claims", {}).get(key, {})
    if not claims or "held" not in agency:
        return False
    records = {r["cite"] for r in agency["held"]}
    records.update(m["cite"] for m in agency["messages"] if m["type"] == "received")
    try:
        cutoff = ledger.mailbox_time(data["synced"]).date().isoformat()
    except ledger.ERRORS:
        return False
    for claim in claims.values():
        empty = not records and claim["finding"] == "UNSUPPORTED" and claim["evidence"] == ["NO RECORDS"]
        if claim["date"] > cutoff or not (empty or set(claim["evidence"]) <= records):
            return False
    return any(q in page["questions"].get(key, {}) for c in claims.values() for q in c["questions"])


def references(page, key, row):
    """Resolve only the private claim citations in a correspondence import, never words in the body."""
    registry = page.get("claims", {}).get(key, {})
    active = page["questions"].get(key, {})
    by_item = {}
    for cite in row["evidence"].get("citations", ()):
        if not cite["source_id"].startswith("claim:"):
            continue
        ref = cite["source_id"].removeprefix("claim:")
        claim = registry.get(ref)
        ledger.require(claim and cite["source_type"] == "public" and cite["verification"] == "verified"
                       and cite["as_of"] == claim["date"] and any(q in active for q in claim["questions"])
                       and cite["locator"].startswith("item "))
        refs = by_item.setdefault(cite["locator"].removeprefix("item "), [])
        ledger.require(ref not in refs)
        refs.append(ref)
    return by_item


def cites(page, key, question, refs):
    """Check every item again when opening a pinned decision, including pre-claims snapshots."""
    claims = page.get("claims", {}).get(key, {})
    return (isinstance(refs, list) and bool(refs) and question in page["questions"][key]
            and all(isinstance(ref, str) and ref in claims and question in claims[ref]["questions"]
                    and claims[ref]["finding"] in FINDINGS for ref in refs)
            and len(set(refs)) == len(refs))
