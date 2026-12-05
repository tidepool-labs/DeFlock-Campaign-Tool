"""REC-LINT-CITE-1: lint a draft for loose citations, unsourced facts and bare overdue wording.

Read-only: reads the draft and the law package, prints "draft line N: RULE" and never the
quoted text. A clean result is NOT legal or semantic acceptance, and VERIFIED-IN-PACKAGE only
means a section number appears in the package file (which may still be status draft with no
human reviewer). Limit: sections compare as the dotted number only (1798.90.51(a) -> 1798.90.51),
ignoring the code name; the package's section numbers do not collide across codes today.
"""
import argparse
from bisect import bisect_right
import json
import os
import re
import stat
import sys
from unicodedata import decimal

RULES_VERSION = "5"  # bump on any rule change: agency lint receipts bind it
DRAFT_MAX, PACKAGE_MAX = 512 * 1024, 2 * 1024 * 1024
NUM = r"[0-9]+(?:\.[0-9]+)*"
CODE = (r"(?:Gov\.?|Government|Civ\.?|Civil|Penal|Veh\.?|Vehicle|Sts\.? & Hy\.?|"
        r"Streets and Highways) Code")
CITATION = re.compile(rf"{CODE}\s+(?:§§?\s*|[Ss]ections?\s+)?({NUM})(?:\([a-z0-9]+\))*|§§?\s*({NUM})(?:\([a-z0-9]+\))*")
LABEL = re.compile(r"(?<![\w-])(?:VERIFIED-IN-PACKAGE|UNVERIFIED)(?![\w-])")
ET_SEQ = re.compile(r"(?i:\bet\s+seq\b)|\bff\.")
ORDERED_MARKER = r"\d+[.)]"
# Inline ordered items must have text; whitespace alone is not boundary evidence.
LIST_PREFIX = re.compile(rf"^\s*(?:[-+*]\s+|{ORDERED_MARKER}\s+(?=\S))")
ORDERED_PREFIX = re.compile(rf"^[^\S\n]*{ORDERED_MARKER}(?=\s|\Z)")
# A line holding only an ordered marker starts an item only with boundary evidence:
# paragraph start, a previous line that ends a sentence, or the next ordinal (same
# delimiter) followed by a line beginning with an uppercase letter in the same
# paragraph. Otherwise the successor is ambiguous and stays a possible fact,
# as does a number after a month name (the day of "March\n12.").
MARKER_ONLY = re.compile(r"^\s*(\d+)([.)])\s*$")
ORDERED_ITEM = re.compile(r"^\s*(\d+)([.)])(?:\s|$)")
SENTENCE_TAIL = r"[\"'\u201d\u2019)\]]*\s*$"
SENTENCE_END = re.compile(r"[.!?]" + SENTENCE_TAIL)
CONTINUING_ABBREVIATION_END = re.compile(r"\b(?:No|pp?|e\.g|i\.e|(?i:approx))\." + SENTENCE_TAIL)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])(?<!\bpp\.)(?<!\bp\.)(?<!\bNo\.)(?<!\be\.g\.)(?<!\bi\.e\.)\s+")
MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
NUMWORD = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty)"
MONTH_END = re.compile(rf"\b{MONTH}\s*$", re.I)


def _ordinal_digits(digits):
    if not digits.isascii():
        digits = "".join(str(decimal(char)) for char in digits)
    return digits.lstrip("0") or "0"


def _is_next_ordinal(previous, candidate):
    # Carry in decimal text: no int() size limit or global interpreter change.
    previous = _ordinal_digits(previous)
    prefix = previous.rstrip("9")
    zeros = "0" * (len(previous) - len(prefix))
    successor = prefix[:-1] + str(int(prefix[-1]) + 1) if prefix else "1"
    return _ordinal_digits(candidate) == successor + zeros


def _lone_marker_starts_item(raw, span, following):
    """True when a marker-only line has list-boundary evidence (see MARKER_ONLY)."""
    marker = MARKER_ONLY.match(raw)
    if not marker or not span:
        return False
    previous = span[-1][1]
    # Like a wrapped day, a number after a continuing abbreviation stays in
    # the span even if it looks like the next ordinal. Do not mask it for C4.
    if MONTH_END.search(previous) or CONTINUING_ABBREVIATION_END.search(previous):
        return False
    if SENTENCE_END.search(previous):
        return True
    # Sequence alone cannot distinguish a new item from a wrapped count.
    if not following.lstrip()[:1].isupper():
        return False
    item = ORDERED_ITEM.match(span[0][1])
    return bool(item) and item.group(2) == marker.group(2) and _is_next_ordinal(item.group(1), marker.group(1))
FACT = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b" + MONTH + r"\s+\d{1,2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    r"|\b\d{2,}\b|\b" + NUMWORD + r"\s+(?:documents|pages|requests|records|cameras|days|files|messages)\b"
    r"|\b\d{2}-\d{2,5}\b|\bD[0-9]+\b", re.I)
SOURCE_TOKEN = re.compile(
    r"\bD[0-9]+\b|\bM[0-9]+\b|\b(?:INBOX|Sent):[0-9]+|\bpp?\.\s*[0-9]+|Message-ID"
    r"|\S\.(?:tsv|md|csv|json|pdf|txt)\b|\b[A-Z]{2,6}-[0-9]{3}\b|\bUNVERIFIED\b|\bINFERRED\b")
OVERDUE = re.compile(r"\boverdue\b|\blate\b|\bpast\s+due\b", re.I)


class Refusal(Exception):
    pass


def _read(path, limit, code):
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise Refusal(code)
        with open(path, "rb") as handle:
            return handle.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise Refusal(code)


def package_sections(path):
    if os.path.isdir(path) and not os.path.islink(path):
        path = os.path.join(path, "package.json")
    try:
        data = json.loads(_read(path, PACKAGE_MAX, "package_invalid"))
    except ValueError:
        raise Refusal("package_invalid")
    if not isinstance(data, dict) or "records_law" not in data:
        raise Refusal("package_invalid")
    sections, stack = set(), [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            sections.update(re.findall(rf"§+\s*({NUM})", item))
            for pair in re.findall(rf"§§\s*({NUM})\s*[-–]\s*({NUM})", item):
                sections.update(pair)
    return sections


def lint(text, sections):
    hits = []
    lines, fenced, paragraphs, current = text.splitlines(), None, [], []
    for number, raw in enumerate(lines, 1):
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", raw)
        if fenced:
            if fence and fence.group(1)[0] == fenced[0] and len(fence.group(1)) >= len(fenced) and not fence.group(2).strip():
                fenced = None
            continue
        if fence and (fence.group(1)[0] != "`" or "`" not in fence.group(2)):
            fenced = fence.group(1)
            current = _flush(paragraphs, current)
            continue
        if not raw.strip():
            current = _flush(paragraphs, current)
            continue
        current.append((number, raw))
        hits += [(number, "C3_et_seq") for _ in ET_SEQ.finditer(raw)]
    _flush(paragraphs, current)
    for paragraph in paragraphs:
        # List items delimit C4 sentence spans even without terminal punctuation.
        spans, span = [], []
        for index, (number, raw) in enumerate(paragraph):
            following = paragraph[index + 1][1] if index + 1 < len(paragraph) else ""
            starts_item = bool(LIST_PREFIX.match(raw)) or _lone_marker_starts_item(raw, span, following)
            if starts_item and span:
                spans.append(span)
                span = []
            span.append((number, raw))
        if span:
            spans.append(span)
        for span in spans:
            joined = "\n".join(row for _, row in span)
            offsets = [0]
            for _, row in span[:-1]:
                offsets.append(offsets[-1] + len(row) + 1)
            found = list(CITATION.finditer(joined))
            for index, match in enumerate(found):
                end = min(match.end() + 80, found[index + 1].start() if index + 1 < len(found) else len(joined))
                rest = joined[match.end():end]
                newline = rest.find("\n")
                boundary = SENTENCE_SPLIT.search(rest)
                if newline >= 0 and boundary:
                    # Same-line labels remain admissible; continuation must be in
                    # the citation's sentence, not a later sentence.
                    end = match.end() + max(newline, boundary.start())
                label = LABEL.search(joined, match.end(), end)
                section = match.group(1) or match.group(2)
                number = span[bisect_right(offsets, match.start()) - 1][0]
                if not label:
                    hits.append((number, "C1_label_missing"))
                elif (label.group() == "UNVERIFIED") != (section not in sections):
                    hits.append((number, "C2_label_mismatch"))
            # Mask only for C4, after finding item boundaries and citation labels.
            # Preserve the newline and character offsets for diagnostics.
            blanked = ORDERED_PREFIX.sub(lambda m: " " * len(m.group()), joined)
            blanked = CITATION.sub(lambda m: " " * len(m.group()), blanked)
            joined = ET_SEQ.sub(lambda m: " " * len(m.group()), blanked)
            start = 0
            for boundary in list(SENTENCE_SPLIT.finditer(joined)) + [None]:
                end = boundary.start() if boundary else len(joined)
                sentence = joined[start:end]
                fact = FACT.search(sentence)
                if fact and not SOURCE_TOKEN.search(sentence):
                    line_index = bisect_right(offsets, start + fact.start()) - 1
                    hits.append((span[line_index][0], "C4_unsourced_fact"))
                if boundary:
                    start = boundary.end()
        flat = " ".join(" ".join(row for _, row in paragraph).lower().split())
        first = next((n for n, row in paragraph if OVERDUE.search(row)), None)
        if first and not ("on our records" in flat and "not a legal finding" in flat):
            hits.append((first, "C5_overdue_wording"))
    return sorted(hits)


def _flush(paragraphs, current):
    if current:
        paragraphs.append(current)
    return []


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agency-lint-cites", description=__doc__)
    parser.add_argument("--draft", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        sections = package_sections(args.package)
        hits = lint(_read(args.draft, DRAFT_MAX, "draft_invalid"), sections)
    except Refusal as refusal:
        print(f"agency-lint-cites: {refusal}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"ok": not hits, "hits": [{"line": n, "code": c} for n, c in hits]}))
    else:
        for number, code in hits:
            print(f"draft line {number}: {code}")
        if not hits:
            print("agency-lint-cites: no hits (not legal or semantic acceptance)")
    return 1 if hits else 0
