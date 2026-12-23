"""Drafting evidence, overlap candidates and the decision to offer a mail draft for approval.

No model invocation, queue mutation or default approval. Only a custodian-admitted,
independent review can clear a specific revision against the current private evidence.
"""
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import approval_queue as aq, ask_ledger as ledger, camera_vendor, draft_templates, meeting_claims
from .outcomes.response_items import content_words

MAIL = frozenset(draft_templates.KINDS) - frozenset(draft_templates.NON_MAIL_KINDS)
QUESTION = re.compile(r"^- \x60([a-z0-9-]+)/([a-z0-9-]+)\x60 ([^\n?]+\?)([^\n]*)", re.M)
LESSON = re.compile(r"^- \x60([a-z0-9-]+)@(INBOX:\d+)\x60 (.+)$", re.M)
SUPERSEDED = re.compile(r"^- \[SUPERSEDED\] `([a-f0-9]{64}@r(?:0|[1-9]\d*))`(?: |$)", re.M)
EXCEPTION = "[FIRST-CONTACT EXCEPTION] "
# The operator's dated reason to ask a closed question again in a new request (the office closed the earlier file
# and said more scope needs a new request). Never inferred from the letter.
RENEWAL = "[NEW REQUEST] "
WEEK = re.compile(r"\[FIRST-CONTACT WEEK (\d{4}-\d\d-\d\d)\] (.+)")
COMMON = set("existing please supply provided provide copy produced responsive electronic dated date dates "
             "city police county department office search original period available maintained sufficient "
             "showing each following information alpr include limited only identify".split())
WORDS = {"revisions": "amendment", "revision": "amendment", "adjustment": "amendment",
         "authorizations": "approval", "authorization": "approval", "permissions": "approval",
         "sharing": "share", "shared": "share", "inspected": "inspection", "inspections": "inspection",
         "procedures": "procedure", "agreements": "contract", "agreement": "contract",
         "policies": "policy", "queries": "query", "accessing": "access", "searches": "search",
         "logs": "log", "mous": "mou"}
SHORT = re.compile(r"\b(?:log|mou|cad|csv|rfp|sow|rfq)\b", re.I)
CLOSING = re.compile(r"^(?:(?:thank you|sincerely)[,.!]?\s*(?:\n[^\n]{1,60})?$|"
                     r"please omit personal contact|please (?:release|provide) "
                     r"(?:the records electronically|reasonably segregable portions)|this request does not presume|"
                     r"the original scope is unchanged|if the department withholds|please confirm receipt|"
                     r"electronic production in\b)", re.I)
MORE = re.compile(r"\b(?:also|additionally|and|please)\s+(?:include|supply|send|provide|produce|enclose)\b", re.I)
ADVOCACY = re.compile(r"\b(?:our campaign|campaign (?:goal|purpose|strategy)|build (?:public|local) support|"
                      r"we (?:want|aim|hope|intend) to (?:ban|end|remove)|join us|take action|"
                      r"convince (?:residents|voters)|practice (?:vs\.?|versus) policy)\b", re.I)
GENERIC = re.compile(r"\b(?:any and all|all (?:your |available )?(?:documents|information|records) "
                     r"(?:concerning|relating to|about)|anything (?:on|about|related to)|"
                     r"(?:please |tell us )?(?:explain why|justify|create a new report)|for all time)\b", re.I)
RECORD = re.compile(r"\b(?:records?|information|documents?|materials?|items?|data|files?)\b", re.I)


def strategy(text):
    """Read questions, meeting comparisons and reply lessons from one private strategy page."""
    questions, holds, lessons, exceptions, weeks, renewals = {}, {}, {}, {}, {}, {}
    for key, name, question, note in QUESTION.findall(text):
        active, paused = questions.setdefault(key, {}), holds.setdefault(key, {})
        ledger.require(name not in active and name not in paused)
        # Keep the operator's explicit hold, without publishing the private notes
        # following the question or deriving instructions from free-form prose.
        target = paused if "[hold]" in note.casefold() else active
        target[name] = question
        # The digest binds the private reason. Only a question ID and any permitted date leave the page.
        if target is active and note.strip().startswith(EXCEPTION) and _meaningful(note.strip()[len(EXCEPTION):]):
            exceptions.setdefault(key, []).append(name)
        if target is active and note.strip().startswith(RENEWAL) and _meaningful(note.strip()[len(RENEWAL):]):
            renewals.setdefault(key, []).append(name)
        week = WEEK.fullmatch(note.strip())
        if target is active and week and _meaningful(week[2]):
            weeks.setdefault(key, {})[name] = week[1]
    for key, cite, entry in LESSON.findall(text):
        parts = entry.split(" | ")
        ledger.require(len(parts) == 3 and all(p.strip() for p in parts)
                       and cite not in lessons.setdefault(key, {}))
        lessons[key][cite] = parts
    superseded = SUPERSEDED.findall(text)
    ledger.require(questions and len(superseded) == len(re.findall(r"(?im)^\s*-\s*\[superseded\]", text)))
    claims, searched = meeting_claims.index(text, questions, holds)
    return {"sha256": ledger.digest(text), "questions": questions, "holds": holds,
            "claims": claims, "searched": searched, "vendors": camera_vendor.index(text),
            "lessons": lessons, "superseded": superseded, "exceptions": exceptions, "weeks": weeks,
            "renewals": renewals, "office_sha256": _office_digests(text)}


def _office_digests(text):
    # Keep the complete entries (including private reasons and sources) bound, but carry
    # only their digests into the export, which deliberately drops some of those fields.
    entries = {}
    for pattern in (QUESTION, LESSON, camera_vendor.LINE):
        for match in pattern.finditer(text):
            entries.setdefault(match[1], []).append(match[0])
    for line in text.splitlines():
        for pattern in (meeting_claims.MEETING, meeting_claims.ROW, meeting_claims.SEARCHED):
            if match := pattern.fullmatch(line):
                entries.setdefault(match[1], []).append(line)
                break
    return {key: ledger.digest(lines) for key, lines in entries.items()}


def terms(text):
    tokens = content_words(text) | {w.casefold() for w in SHORT.findall(text)}
    return {WORDS.get(word, word.removesuffix("s") if len(word) > 4 and not word.endswith("ss") else word)
            for word in tokens - COMMON}


def matches(text, candidates, *, office_terms=frozenset()):
    """Return evidence locators, never a claim that a similar record answers the question."""
    def keywords(value):
        # Candidates already belong to this custodian. Its name in a file
        # title and an unrelated request is not evidence of a common subject.
        return terms(" ".join(p for p in re.split(r"\n\s*\n", value)
                              if not CLOSING.match(p.strip()) or MORE.search(p))) - office_terms
    words = keywords(text)
    found = []
    for candidate in candidates:
        other = keywords(candidate["text"])
        count = len(words & other)
        size = min(len(words), len(other))
        exact = " ".join(text.casefold().split()) == " ".join(candidate["text"].casefold().split())
        if (exact or (words and words == other) or (size == 1 and words & other & {"mou", "sow", "rfp", "rfq"})
                or count >= 4 or (count >= 2 and 2 * count >= size)
                or (count >= 3 and 3 * count >= size)):
            found.append((exact, count, candidate.get("id") or candidate["cite"]))
    return [ref for _, _, ref in sorted(found, reverse=True)]


def basis(data, row, key, revision=False, *, whole_page=False):
    """Bind a reading to the letter's bytes and sources, so a Save that changes nothing keeps it.
    revision=True is the form receipts were recorded in before 12-15 (see _read_before)."""
    fields = ("id", "kind", "agency_id", "request_id", "body", "evidence") + (("revision",) if revision else ())
    subject = {k: row[k] for k in fields}
    page = data["strategy"]
    scope = page["sha256"] if revision or whole_page else [
        page["office_sha256"].get(key),
        [ref for ref in page["superseded"] if ref.partition("@")[0] == row["id"]],
    ]
    return ledger.digest([data["agencies"][key]["coverage"], scope, key, subject])


def _read_before(data, row, key, value):
    """Older receipts bind the whole page; the earliest also name the revision read."""
    return (value == basis(data, row, key, whole_page=True)
            or any(value == basis(data, {**row, "revision": r}, key, revision=True)
                   for r in range(row["revision"], -1, -1)))


def _superseded(data, row):
    """The campaign notes mark this exact revision replaced, even if an earlier reading of its bytes said SEND."""
    return (["A later letter replaced this draft. Keep it in history."]
            if f"{row['id']}@r{row['revision']}" in data["strategy"].get("superseded", ()) else [])


def prior_asks(agency):
    """Compare unnumbered letters too, without assigning invented item numbers or dispositions."""
    numbered = {a["cite"] for a in agency["asks"]}
    prior = list(agency["asks"])
    for msg in agency["messages"]:
        if msg["type"] not in ("received", "sent context") and msg["cite"] not in numbered:
            original = ledger.QUOTE.split(msg["text"], 1)[0].strip()
            if original:
                prior.append({"id": msg["cite"], "status": "unknown", "text": original})
    return prior


def _items(body):
    return ledger.numbered(body) or [{"number": "letter", "text": body}]


def _topics(data, key, group):
    return [{"id": name, "text": text} for name, text in data["strategy"].get(group, {}).get(key, {}).items()]


def _compare(data, key, items):
    agency = data["agencies"][key]
    paused = _topics(data, key, "holds")
    correspondence = prior_asks(agency)
    office = terms(agency["name"])
    for item in items:
        text = item["text"]
        prior = matches(text, correspondence, office_terms=office)
        held = matches(text, agency["held"], office_terms=office)
        related = matches(text, agency["subjects"], office_terms=office)
        yield {"number": item["number"], "prior": prior, "held": held, "answers": related,
               "paused": matches(text, paused, office_terms=office) if paused else []}


def automatic(data, key, body, *, topics=()):
    """Select only unasked, on-strategy proposals. Exceptions need a specific, authored follow-up."""
    if data is None:  # Offline template
        return True
    if gaps(data, key) or GENERIC.search(body) or ADVOCACY.search(body) or camera_vendor.misnamed(data["strategy"], key, body):
        return False
    try:
        items = _items(body)
    except ValueError:
        return False
    agency = data["agencies"][key]
    if not agency["messages"] and not ([i["number"] for i in items] == ["1", "2"]
                                       and _log_request(items[0]["text"]) and _review_request(items[1]["text"])):
        return False
    # A playbook letter can refer to its actual missing records above the numbered questions.
    items.extend({"number": "subject", "text": topic} for topic in topics)
    office = terms(agency["name"])
    covered = {q for entry in meeting_claims.registry(data["strategy"], key).values() for q in entry["questions"]}
    questions = [q for q in _topics(data, key, "questions") if q["id"] in covered]
    return (all(matches(item["text"], questions, office_terms=office) for item in items)
            and not any(hit["prior"] or hit["held"] or hit["answers"] or hit["paused"]
                        for hit in _compare(data, key, items)))


def packet(data, row):
    """Derive the review subject from the exact letter, envelope, evidence, history and strategy."""
    key = ledger.custodian(data, row)
    items = _items(row["body"])
    review = {"basis": basis(data, row, key), "agency": key, "items": list(_compare(data, key, items))}
    if not data["agencies"][key]["messages"]:
        review["first_contact"] = first_contact(data, key, row, items)
    return review


def first_contact(data, key, row, items=None, details=None):
    """The first letter to the office needs two lead records or a documented reason for departing."""
    from . import draft_import
    if items is None:
        items = _items(row["body"])
    problems, exceptions = [], {}
    try:
        env = row["evidence"]["envelope"]
        draft_import.validate_envelope(env)
        ledger.require(row["kind"] == draft_import.KIND and isinstance(env["to"], str)
                       and env["thread_item_id"] is None)
    except ledger.ERRORS:
        problems.append("Use one verified records desk and cite its source.")
    allowed = data["strategy"].get("exceptions", {}).get(key, ())
    weeks = data["strategy"].get("weeks", {}).get(key, {})
    reasons = [q for q in _topics(data, key, "questions") if q["id"] in allowed or q["id"] in weeks]
    standard = [item["number"] for item in items] == ["1", "2"]
    office = terms(data["agencies"][key]["name"])
    for index, item in enumerate(items):
        detail = details[index] if details is not None else None
        options = matches(item["text"], reasons, office_terms=office)
        if detail is not None:
            options = [name for name in options if detail.get("question") == name]
        if different := [name for name in options if name in allowed]:
            exceptions[item["number"]] = different
        elif not standard:
            problems.append("Start with two numbered items, a recent log with private details removed and a completed review.")
            break
        elif index == 0:
            if not _log_request(item["text"]):
                problems.append("Ask first for an existing copy of the access or search log with private details removed.")
            if not _log_period(data, row["body"], item["text"], detail):
                earlier = [q for q in options if q in weeks and
                           _log_period(data, row["body"], item["text"], detail, weeks[q])]
                if earlier:
                    exceptions[item["number"]] = earlier
                else:
                    problems.append("Choose a complete week within the past month or document the earlier week.")
        elif not _review_request(item["text"]):
            problems.append("Ask second for a completed audit or review report or a signed checklist.")
    return {"problems": problems, "exceptions": exceptions}


def recent_weeks(data):
    """Seven complete, inclusive days in the 31 days before the checked mailbox date."""
    cutoff = ledger.mailbox_time(data["synced"]).date()
    for days in range(7, 32):
        start = cutoff - timedelta(days=days)
        yield start, start + timedelta(days=6)


def _log_period(data, body, text, detail, earlier=None):
    try:
        windows = recent_weeks(data)
        if earlier:
            start = date.fromisoformat(earlier)
            end = start + timedelta(days=6)
            if end >= ledger.mailbox_time(data["synced"]).date():
                return False
            windows = [(start, end)]
        if detail is not None:  # _item checks this exact range against the letter.
            return (date.fromisoformat(detail["from"]), date.fromisoformat(detail["through"])) in windows
        scope = body[:ledger.NUMBER.search(body).start()] + text
        return any(_period(start, end, scope) for start, end in windows)
    except ledger.ERRORS:
        return False


def _log_request(text):
    text = " ".join(text.casefold().split())
    return (re.search(r"\b(?:access|search)[ -]logs?\b", text)
            and re.search(r"\bexports?\b", text)
            and re.search(r"\b(?:redact(?:ed)?|omit (?:or redact )?(?:the )?plate)\b", text)
            and not re.search(r"\b(?:utc|unredacted|(?:create|generate) (?:a |an )?new\b|"
                              r"(?:all|every) (?:recorded )?fields?|sharing[ -]list|"
                              r"(?:only administrative fields|administrative fields only)|"
                              r"(?:no|not|exclude|excluding|omit|without)\b[^.!?]{0,80}\b(?:access|search)[ -]logs?)\b", text))


def _review_request(text):
    text = " ".join(text.casefold().split())
    return (re.search(r"\b(?:completed|signed)\b[^.!?]{0,72}\b(?:audit|review)\b[^.!?]{0,35}"
                      r"\b(?:report|record|checklist)\b", text)
            and not re.search(r"\b(?:no|not|exclude|excluding|omit|without)\b[^.!?]{0,80}"
                              r"\b(?:completed|signed)\b", text))


def _meaningful(value):
    return isinstance(value, str) and len(terms(value)) >= 2 and len(value) <= 1200


def _date(day, optional_year=False):
    year = rf"(?:,?\s+{day.year})"
    if optional_year:
        year = rf"(?:{year}|(?!\s*,?\s*\d{{4}}\b))"
    return rf"\b(?:{day.isoformat()}|{day.strftime('%B')}\s+0?{day.day}{year})\b"


def _period(start, end, scope):
    # A common year may qualify shorter periods within the letter, including
    # one dated release. Never infer the year from the clock or a different item.
    year = start.year == end.year and set(re.findall(r"\b(?:19|20)\d\d\b", scope)) == {str(end.year)}
    dates = _date(start, year)
    if start != end:
        dates = (_date(start, start.year == end.year)
                 + r"(?:\s+(?:through|to|until)\s+|\s*[-–—]\s*)" + _date(end, year))
    return start <= end and re.search(dates, scope, re.I)


def _item(item, detail, agency, questions, text, scope, body, renewal=False):
    problems = []
    question = detail.get("question")
    if not isinstance(question, str) or question not in questions:
        problems.append("missing open strategy question")
    if detail.get("custodian") != agency["name"]:
        problems.append("wrong or missing custodian")
    record = detail.get("record")
    if (not isinstance(record, str) or not terms(RECORD.sub("", record))
            or record.casefold() not in text.casefold()):
        problems.append("name a record in this item")
    try:
        start, end = date.fromisoformat(detail["from"]), date.fromisoformat(detail["through"])
        ledger.require(_period(start, end, scope))
    except (TypeError, ValueError, KeyError):
        problems.append("missing or invalid period")
    item["specificity"] = 4 - len(problems)
    if GENERIC.search(text):
        problems.append("narrow the scope")
    if ADVOCACY.search(body):
        problems.append("keep the campaign purpose in the private brief")
    verdict = detail.get("verdict")
    exclusion = detail.get("exclude")
    excludes = (_meaningful(exclusion) and exclusion in text and set(detail.get("held", [])) == set(item["held"])
                and re.search(r"\b(after|exclude|excluding|except|beyond|later than|omit|only subsequent)\b",
                              exclusion, re.I))
    if verdict == "NEW":
        # A subject such as "contract cost" can describe an older agreement
        # expressly excluded from the request. Require the exact answer IDs
        # and a reason. A prior ask still requires a cited follow-up.
        distinct = (excludes and _meaningful(detail.get("reason"))
                    and set(detail.get("answers", [])) == set(item["answers"]))
        # A renewal may overlap closed asks of the earlier request, with the drafter's reason for asking again.
        prior = item["prior"] and not (renewal and _meaningful(detail.get("reason")))
        if prior or (item["answers"] and not distinct) or (item["held"] and not excludes):
            problems.append("overlaps earlier evidence")
    elif verdict == "FOLLOW-UP":
        earlier = next((a for a in prior_asks(agency) if a["id"] == detail.get("prior")), None)
        if not earlier or not _meaningful(detail.get("reason")):
            problems.append("cite the earlier item and explain the remaining gap")
        elif earlier["status"] in ("closed", "denied", "no-records", "produced", "answered"):
            problems.append("earlier item has a disposition")
        elif item["prior"] and earlier["id"] not in item["prior"]:
            problems.append("cited item differs from the overlap")
        elif terms(text) == terms(earlier["text"]):
            problems.append("unchanged repeat")
        if item["held"] and not excludes:
            problems.append("exclude the records already held")
    else:
        problems.append("missing NEW or FOLLOW-UP verdict")
    return problems


def screen(data, row, review, details):
    """Text assessment, separate from clearance. Never use this alone for a decision."""
    key = review["agency"]
    agency = data["agencies"][key]
    holds = data["strategy"].get("holds", {}).get(key, {})
    questions = {**holds, **data["strategy"]["questions"].get(key, {})}
    texts = _items(row["body"])
    ledger.require(isinstance(details, list) and [d["number"] for d in details] ==
                   [i["number"] for i in review["items"]])
    if not agency["messages"]:
        review["first_contact"] = first_contact(data, key, row, texts, details)
    closed = {a["id"] for a in agency["asks"] if a["status"] == "closed"}
    # The operator marked these questions for a new request after the office closed the earlier one. Only a NEW
    # item under a different request id whose every overlap is such a closed ask may ask again.
    renewed = set(data["strategy"].get("renewals", {}).get(key, ()))
    reopened = {a["id"] for a in agency["asks"] if a["status"] == "closed" and a["request"] != row["request_id"]}
    renewals = set()
    body = row["body"]
    first = ledger.NUMBER.search(body)
    common = body[:first.start()] if first else ""
    common += "\n" + "\n".join(re.findall(
        r"(?im)^(?:the original scope is unchanged|for all items|for each of these items)[^\n]*", body))
    previous = ""
    for item, detail, ask in zip(review["items"], details, texts):
        text = ask["text"]
        scope = common + "\n" + text
        if re.search(r"\b(?:same|that) (?:period|interval|date range)\b", text, re.I):
            scope += "\n" + previous
        previous = text
        renewal = (detail.get("question") in renewed and detail.get("verdict") == "NEW"
                   and bool(item["prior"]) and set(item["prior"]) <= reopened)
        if renewal:
            renewals.add(item["number"])
        item["problems"] = _item(item, detail, agency, questions, text, scope, body, renewal)
        item["purpose"] = questions.get(detail.get("question"))
        if detail.get("question") in holds and detail["question"] not in item["paused"]:
            item["paused"].append(detail["question"])
        if item["paused"]:
            item["problems"].append("strategy question is on hold")
        for name in ("question", "custodian", "record", "from", "through", "verdict", "reason", "prior", "exclude"):
            if name in detail:
                ledger.require(isinstance(detail[name], str) and len(detail[name]) <= 1200)
                item["earlier" if name == "prior" else name] = detail[name]
    review["vendor"] = camera_vendor.problems(data, key, row["body"])
    if row["status"] != "pending" or any(i["paused"] or (closed.intersection(i["prior"]) and i["number"] not in renewals)
                                         for i in review["items"]):
        return "HOLD"
    if (review.get("first_contact", {}).get("problems") or review["vendor"]
            or any(item["problems"] for item in review["items"])):
        return "FIX"
    return "SEND"


def _independent(receipt):
    """Use the records owner's review, never assertions in the draft or the request."""
    def identity(role, field):
        value = receipt[role][field].strip().casefold()
        ledger.require(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,95}", value) and value not in ("unknown", "unset"))
        return value
    ledger.require(re.fullmatch(r"[\w.#:-]{1,120}", receipt["review_ref"])
                   and identity("reviewer", "family") != identity("approver", "family")
                   and identity("reviewer", "agent") != identity("drafter", "agent")
                   and identity("reviewer", "model") != identity("drafter", "model"))


def gaps(data, key, now=None):
    problems = ledger.gaps(data, key, now)
    if not data or key not in data["agencies"]:
        return problems
    page = data.get("strategy", {})
    if not page.get("questions", {}).get(key):
        problems.append("All questions for this office are on hold." if page.get("holds", {}).get(key)
                        else "Identify an open question for this office in the campaign notes.")
    elif not meeting_claims.ready(data, key):
        problems.append("Compare this office’s meeting claims with the records before drafting.")
    # A delayed or forwarded message can sort before a previously checked
    # message by its authored date. Use the inbox arrival order for lessons.
    inbound = sorted((m["cite"] for m in data["agencies"][key]["messages"] if m["type"] == "received"),
                     key=lambda cite: int(cite.removeprefix("INBOX:")))
    lessons = page.get("lessons", {}).get(key, {})
    first = next((i for i, cite in enumerate(inbound) if cite in lessons), 0)
    if any(cite not in lessons for cite in inbound[first:]):
        problems.append("Record what each new reply settled and what to ask next.")
    return problems


def drafting_data(project):
    """Load the office histories and strategy before composing connected campaign letters.

    None is for standalone templates with neither source. A connected but incomplete
    project gets an empty mapping. Neither case can satisfy an approval check.
    """
    for marker in (ledger.directory(project), Path(project) / "mail-history" / "SYNC-STATUS.json"):
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return {}
        try:
            return evaluated(project, [])
        except ledger.ERRORS:
            return {}
    return None


def check(data, row, receipt, now=None):
    """Record SEND/FIX/HOLD separately from whether this revision can be acted on now."""
    review = packet(data, row)
    key = review["agency"]
    problems = gaps(data, key, now) + _superseded(data, row)
    if row["status"] != "pending" or row.get("edit_pending") or row.get("approval_unverified"):
        problems.append("Check the earlier decision or the edit in progress.")
    review.update(verdict="HOLD", gaps=problems)
    try:
        ledger.require((receipt["basis"] == review["basis"] or _read_before(data, row, key, receipt["basis"]))
                       and receipt["verdict"] in ("SEND", "FIX", "HOLD"))
        _independent(receipt)
        reading = screen(data, row, review, receipt["asks"])
        from . import draft_import
        page = data["strategy"]
        # Earlier letters and edits get their own per-revision notes. An imported
        # original also has the drafter's citations, which the reader must confirm.
        authored = (meeting_claims.references(page, key, row)
                    if row["kind"] == draft_import.KIND and row["revision"] == 0 else {})
        private = any(ref.casefold() in row["body"].casefold() for ref in meeting_claims.registry(page, key))
        for item, detail in zip(review["items"], receipt["asks"]):
            if (meeting_claims.cites(page, key, item.get("question"), detail.get("claims"))
                    and (not authored or set(authored.get(item["number"], [])) == set(detail["claims"]))):
                item["claims"] = detail["claims"]
            else:
                item["problems"].append("Cite the meeting claims this item tests for the open question.")
            if private:
                item["problems"].append("Keep internal claim references out of the letter.")
            if item["problems"] and reading == "SEND":
                reading = "FIX"
    except ledger.ERRORS:
        problems.append("An independent reader needs to check this draft and its sources.")
        return review
    review.update(reviewer=receipt["review_ref"], recommendation=receipt["verdict"])
    if not problems:
        review["verdict"] = max((reading, receipt["verdict"]), key=("SEND", "FIX", "HOLD").index)
    return review


def attach(project, data, rows, now=None):
    """Evaluate the same private inputs at export and under the writer's existing queue lock."""
    folder = ledger.directory(project)
    if isinstance(now, (int, float)):
        now = ledger.judged_at(data["synced"], datetime.fromtimestamp(now, timezone.utc))
    data["reviews"] = {}
    try:
        data["strategy"] = strategy(ledger.read(folder / "SOURCE-OF-TRUTH.md").decode("utf-8"))
    except ledger.ERRORS:
        return  # Keep the available history readable. No strategy means no clearance.
    if not rows:
        return  # A drafter needs the brief, never an earlier review.
    try:
        reviews = aq._strict_load(ledger.read(folder / "draft-reviews.json"), "ask_review_invalid")
        ledger.require(isinstance(reviews, dict))
    except ledger.ERRORS:
        reviews = {}
    for row in rows:
        if row["kind"] in MAIL and row["status"] == "pending":
            try:
                data["reviews"][row["id"]] = check(data, row, reviews.get(row["id"]), now)
            except ledger.ERRORS:
                continue  # Ambiguous numbering or custody cannot yield a decision.


def result(data, row, now=None):
    """Recheck the office basis, exact queue row and clock in the pinned export."""
    try:
        key = ledger.custodian(data, row)
        review = data["reviews"][row["id"]]
        ledger.require(row["status"] == "pending" and not row.get("edit_pending")
                       and not row.get("approval_unverified") and review["agency"] == key
                       and review["basis"] == basis(data, row, key))
        gaps = list(dict.fromkeys(review["gaps"] + ledger.gaps(data, key, now) + _superseded(data, row)))
        if review["verdict"] == "SEND":
            if not data["agencies"][key]["messages"]:
                ledger.require(not review["first_contact"]["problems"])
            ledger.require(review["recommendation"] == "SEND" and review["reviewer"] and review["items"]
                           and not camera_vendor.problems(data, key, row["body"])
                           and all(not i["problems"] and not i["paused"] and i["specificity"] == 4
                                   and meeting_claims.cites(data["strategy"], key, i["question"], i["claims"])
                                   for i in review["items"]))
        return {**review, "gaps": gaps, "verdict": "HOLD" if gaps else review["verdict"]}
    except ledger.ERRORS:
        return {"verdict": "HOLD", "items": [], "gaps": [
            "Check past messages, item numbers and the independent review of this draft."]}


def eligible(data, row):
    return row["kind"] not in MAIL or result(data, row)["verdict"] == "SEND"


def evaluated(project, rows=None, now=None):
    data = ledger.load(project)
    if rows is None:  # Export only. A writer supplies its locked rows and never reacquires the queue.
        try:
            rows = aq.load_queue(project)
        except (aq.ApprovalQueueError, OSError):
            rows = []
    attach(project, data, rows, now)
    return data


def require_clear(project, rows):
    pending = [row for row in rows if row["kind"] in MAIL]
    if not pending:
        return
    try:
        data = evaluated(project, pending)
        if all(eligible(data, row) for row in pending):
            return
    except ledger.ERRORS:
        pass
    raise aq.ApprovalQueueError("ask_review_required")


def main():
    """Local review input. Print only locators and digests, never transcripts, envelope or records."""
    import argparse
    import json
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project", required=True)
    p.add_argument("--agency", required=True)
    p.add_argument("--id", help="show overlap candidates and the basis for a specific pending draft")
    args = p.parse_args()
    try:
        data = ledger.load(args.project)
        agency = data["agencies"][args.agency]
        row = None
        if args.id:
            row = next((r for r in aq.load_queue(args.project) if r["id"] == args.id), None)
            ledger.require(row and row["status"] == "pending" and row["kind"] in MAIL
                           and ledger.custodian(data, row) == args.agency)
        attach(args.project, data, [row] if row else [])
        doc = {"agency": args.agency, "synced": data["synced"], "coverage": agency["coverage"],
               "strategy": data["strategy"]["sha256"], "gaps": gaps(data, args.agency),
               "questions": list(data["strategy"]["questions"].get(args.agency, {})),
               "claims": {ref: c["questions"] for ref, c in meeting_claims.registry(data["strategy"], args.agency).items()},
               "vendors": [v["name"] for v in data["strategy"]["vendors"].get(args.agency, [])],
               "holds": list(data["strategy"]["holds"].get(args.agency, {})),
               "messages": [m["cite"] for m in agency["messages"]],
               "asks": [[a["id"], a["status"], a["refs"]] for a in agency["asks"]]}
        if row:
            reading = result(data, row)
            doc.update(packet(data, row), verdict=reading["verdict"], gaps=reading["gaps"])
            if "first_contact" in reading:
                doc["first_contact"] = reading["first_contact"]
        print(json.dumps(doc, indent=2))
    except ledger.ERRORS:
        p.exit(1, "HOLD. Check agency, evidence, strategy and numbering.\n")


if __name__ == "__main__":
    main()
