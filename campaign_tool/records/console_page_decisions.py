"""Read-only history of journaled decisions and receipts from the request's pinned export.

AGE-3184: the page speaks plain words. One task box says what needs G (a refused decision), else what is
waiting; each decision is one line (when, what, which item, did it take effect). Journal codes and the
model's actor/job sit in collapsed Technical details. The join (_status, _read_outcomes) is unchanged.
"""
import os
import re
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import approval_queue as aq, console_export, console_journal, console_layout, console_snapshot, letter_send
from .console_layout import esc

PACIFIC = ZoneInfo("America/Los_Angeles")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
WAITING = "Waiting for the next records update"
UNAVAILABLE = "Not known yet"
REPLACED = "A later choice counts now"
APPLIED = "Done"
# A refused decision's status starts with this; the checks below key on it (AGE-3184: G reads "Not used.", not
# "Refused.").
NOT_USED = "Not used."
REFUSALS = {
    "DEFERRED": "Not done yet. The records update left it for later.",
    "STALE_REVISION": "Not used. It changed after you decided.",
    "SIGNATURE_REFUSED": "Not used. Your approval signature could not be checked.",
    "INVALID_TRANSITION": "Not used. It was no longer at a step where this choice could be used.",
    "REFUSED phone_expired": "Not used. The phone approval ran out before the update. Tap again.",
    "REFUSED phone_replay": "Not used. This phone approval was already used. Tap again.",
}
GENERIC_REFUSAL = re.compile(r"REFUSED [a-z_]{1,64}")  # console_apply.outcome's generic refusal envelope
ACTIONS = {
    "approve": ("Approve draft", "Draft", "/review"),
    "phone_approve": ("Approve draft (phone)", "Draft", "/review"),
    "reject": ("Reject draft", "Draft", "/review"),
    "edit": ("Edit draft", "Draft", "/review"),
    "edit_click_approve": ("Edit and approve draft", "Draft", "/review"),
    console_journal.DRAFTS_EDIT: ("Save and approve for Drafts", "Draft", "/review"),
    "packet_approve": ("Approve packet", "Packet", "/packets"),
    "packet_reject": ("Reject packet", "Packet", "/packets"),
    "finding_approve": ("Approve finding", "Finding review", "/findings/review"),
    "finding_reject": ("Reject finding", "Finding review", "/findings/review"),
    "off": ("Turn off public updates", "Public-update switch", "/public-updates"),
    "kill": ("Stop public updates immediately", "Public-update switch", "/public-updates"),
    "retract": ("Take back a public update", "Public update", "/public-updates"),
    console_journal.LINE_APPROVAL_ACTION: ("Approve public update", "Public update", "/public-updates"),
    "message_link_relink": ("Move an email to another request", "Email", "/board"),
    aq.TIE_BATCH: ("Match emails to requests (all at once)", "Emails", "/board"),
    "ocr_confirm": ("Confirm a scanned page", "Scanned page", "/ocr-review"),
    "ocr_reject": ("Reject a scanned page", "Scanned page", "/ocr-review"),
    "ocr_correct": ("Correct a scanned page", "Scanned page", "/ocr-review"),
    letter_send.SEND: ("Send a letter", "Letter", "/review"),
    letter_send.END: ("Cancel sending", "Letter", "/review"),
    console_journal.REDACTION_ACTION: ("Sign off on hidden text", "Hidden text", "/redactions"),
}
# An action this page has no words for yet: never shown by its code (the journal's action is not echoed).
UNNAMED = ("A decision this page cannot name yet", "No page to open", None)
# The OCR model check journals its confirm/correct under a "model:" actor (ocr_model_check): G did not make these.
COMPUTER_WORDS = {"ocr_confirm": "The computer confirmed a scanned page",
                  "ocr_correct": "The computer corrected a scanned page"}
# A model LINK verdict is only a suggestion until its applied receipt (RETURN #2287); the matched words need that receipt.
MODEL_WORDS = {"LINK": "The computer suggested a request for an email",
               "NONE": "The computer found no request for an email"}
MATCHED = "The computer matched an email to a request"
# AGE-3184: a row that stands for several decisions (see _grouped) names its items in the plural and drops "a".
PLURAL = {"Draft": "drafts", "Letter": "letters", "Packet": "packets", "Finding review": "finding reviews", "Public update": "public updates",
          "Email": "emails", "Scanned page": "scanned pages"}
GROUP_WHAT = {"The computer confirmed a scanned page": "The computer confirmed scanned pages",
              "The computer corrected a scanned page": "The computer corrected scanned pages",
              "Confirm a scanned page": "Confirm scanned pages", "Reject a scanned page": "Reject scanned pages",
              "Correct a scanned page": "Correct scanned pages", "Take back a public update": "Take back public updates",
              "Move an email to another request": "Move emails to other requests"}
STYLE = """
.decisions{list-style:none;padding:0;margin:.5rem 0}.decisions li{display:grid;gap:.1rem;padding:.7rem 0;
    border-bottom:1px solid var(--line)}
.decisions .when{font-size:.9rem;color:var(--muted)}.decisions .what{font-weight:650}
.decisions .refused{color:var(--coral);font-weight:650}
"""
PURPOSE = ("Each decision you made here, newest first, and whether it took effect. A waiting decision is tried at the "
           "next records update.")
OPEN = 20  # decisions listed open; older ones sit under one closed "Show N older decisions"
# A refused decision no longer needs G once a newer decision that does the same thing to the same item took effect
# (G decided again). An edit and approve also carries out an edit or an approval. Any other later decision does not.
SATISFIED_BY = {"edit": ("edit", "edit_click_approve"),
                "approve": ("approve", "phone_approve", "edit_click_approve"),
                "phone_approve": ("approve", "phone_approve", "edit_click_approve")}
# A refused decision on a draft also no longer needs G once the records copy has that draft turned down or replaced:
# there is nothing left to decide (AGE-3184 live census 12-18). An approved draft does not settle it: the refused
# decision may have been an edit that never made it in.
CLOSED = {"rejected": "turned down", "superseded": "replaced by a newer draft"}
DRAFT_ACTIONS = frozenset(a for a, (_, kind, _) in ACTIONS.items() if kind == "Draft")


def _timestamp(value):
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise ValueError("invalid decision timestamp")
    return datetime.fromisoformat(value)


def _entry_id(value):
    return isinstance(value, str) and console_export.HEX.fullmatch(value) is not None


def _read_outcomes(pin):
    """None if the pinned manifest or its outcome collection is unavailable, not an empty collection."""
    try:
        directory = os.open(pin.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            raw = console_snapshot._read_file(directory, console_export.MANIFEST, console_snapshot.MAX_MANIFEST)
        finally:
            os.close(directory)
        manifest = aq._strict_load(raw or b"", "invalid decision outcomes")
        if not isinstance(manifest, dict) or manifest.get("schema") != console_export.SCHEMA:
            return None
        if (manifest.get("run_id"), manifest.get("source_project_id"), manifest.get("exported_at")) != (
                pin.run_id, pin.source_project_id, pin.exported_at):
            return None
        applied, outcomes = manifest.get("applied_journal_ids"), manifest.get("apply_outcomes")
        if (isinstance(applied, list) and all(_entry_id(ident) for ident in applied)
                and isinstance(outcomes, dict) and all(_entry_id(ident) for ident in outcomes)):
            ids = set(applied)
            if len(ids) == len(applied):
                return ids, outcomes
    except (OSError, aq.ApprovalQueueError, console_snapshot.SnapshotError):
        pass
    return None


def _status(at, cutoff, ident, evidence):
    # A newer entry is waiting even if an older export claims to know its outcome.
    if cutoff is not None and at > cutoff:
        return WAITING
    if evidence is None or cutoff is None:
        return UNAVAILABLE
    applied, outcomes = evidence
    if ident in applied:
        return APPLIED if outcomes.get(ident) == {"outcome": "APPLIED"} else UNAVAILABLE
    if ident not in outcomes:
        return WAITING
    receipt = outcomes[ident]
    if not isinstance(receipt, dict):
        return UNAVAILABLE
    code = receipt.get("outcome")
    if not isinstance(code, str) or receipt != {"outcome": code, "refusal": code}:
        return UNAVAILABLE
    if code in REFUSALS:
        return REFUSALS[code]
    if GENERIC_REFUSAL.fullmatch(code):
        return "Not used. The records update did not apply it."
    return UNAVAILABLE


def _item(entry):
    """(what, item html, link or None, technical text or "", item word). Model entries name their actor/job only in
    the details."""
    if entry.get("kind") == console_journal.MODEL_LINK_KIND:
        verdict = entry["value"] if entry["value"] in ("LINK", "NONE") else "Unknown"
        return (MODEL_WORDS.get(verdict, "The computer checked an email"), "Email", None,
                "Model verdict: %s (recorded actor/job: %s)" % (verdict, entry["actor"]), "Email")
    action = entry.get("action")
    label, kind, link = ACTIONS.get(action if isinstance(action, str) else "", UNNAMED)
    if str(entry.get("actor", "")).startswith("model:") and action in COMPUTER_WORDS:
        label = COMPUTER_WORDS[action]
    if link == "/review":
        target = entry.get("target_id")
        link = link + "?" + urlencode({"id": target}) if _entry_id(target) else None
    return label, '<a href="%s">%s</a>' % (esc(link), esc(kind)) if link else esc(kind), link, "", kind


def _when(local):
    # AGE-3184: "Dec 9, 2026", never the zero-padded "Dec 09, 2026" (live census 12-15: 51 rows), as console_layout.day
    return "%s at %d:%s %s" % (console_layout.day(local), local.hour % 12 or 12, local.strftime("%M"),
                               local.strftime("%p"))


def _line(local, what, item, status, technical):
    refused = status.startswith(NOT_USED)
    return ('<li class="decision"><span class="when">%s</span><span class="what">%s</span><span>%s</span>'
            '<span class="%s">%s</span>%s</li>' % (
                esc(_when(local)), esc(what), item, "refused" if refused else "outcome", esc(status),
                '<details class="tech"><summary>Technical details</summary><p>%s</p></details>' % esc(technical)
                if technical else ""))


def _grouped(rows):
    """Rows of the list, newest first. AGE-3184 (live census 12-15: 191 rows, 43 of them "Reject draft · Draft · Done"
    in one minute, 74 "The computer confirmed a scanned page"): a run of decisions that took effect, made in the same
    minute, doing the same thing to the same kind of item, reads as one row with its count. Each item's own link
    stays, in a closed box when they differ. A refused, waiting or not-known decision, or one with technical details,
    always keeps its own row. Each row is (local, what, item html, status, technical, link, kind, target). Returns
    (html, decisions in that row) pairs."""
    out, run = [], []

    def flush():
        if len(run) == 1:
            out.append((_line(*run[0][:5]), 1))
        elif run:
            local, what, _, status, _, _, kind, target = run[0]
            items = len({row[7] for row in run}) if target is not None else 0
            if items and kind in PLURAL:
                count = "%d %s" % (items, PLURAL[kind] if items > 1 else kind.lower())
                count += ", %d times" % len(run) if items != len(run) else ""
            else:
                count = "%s, %d times" % (kind, len(run))
            links = list(dict.fromkeys(row[5] for row in run if row[5]))
            if len(links) == 1:
                item = '<a href="%s">%s</a>' % (esc(links[0]), esc(count))
            elif links:
                item = '<details class="each"><summary>%s</summary><p>%s</p></details>' % (esc(count), " · ".join(
                    '<a href="%s">%s %d</a>' % (esc(link), esc(kind), number) for number, link in enumerate(links, 1)))
            else:
                item = esc(count)
            out.append((_line(local, GROUP_WHAT.get(what, what), item, status, ""), len(run)))
        run.clear()

    def key(row):
        return _when(row[0]), row[1], row[6], row[5] is None, row[7] is None

    for row in rows:
        alone = row[3] != APPLIED or bool(row[4])
        if run and (alone or key(row) != key(run[0])):
            flush()
        run.append(row)
        if alone:
            flush()
    flush()
    return out


def _closed_drafts(pin):
    """{draft id: plain words} for drafts the pinned records copy has turned down or replaced. Read from the copy
    itself, never the journal overlay: a decision still waiting may yet be refused. Empty when the drafts cannot be
    read, so every refusal then stays with G."""
    try:
        rows = console_snapshot.SnapshotSource(pin).queue_rows()
        return {row["id"]: CLOSED[row["status"]] for row in rows if isinstance(row, dict)
                and isinstance(row.get("id"), str) and row.get("status") in CLOSED}
    except (OSError, ValueError, KeyError, TypeError, aq.ApprovalQueueError, console_snapshot.SnapshotError):
        return {}


def _letters(source):
    """{queue id: what became of the letter} in the words of its own page; None when nobody can say."""
    try:
        return {row["id"]: row["letter"]["short"] for row in source.queue_rows() if (row.get("letter") or {}).get("short")}
    except (OSError, ValueError, KeyError, TypeError, aq.ApprovalQueueError):
        return None


def _task(lines, evidence):
    """The one box: refused decisions first (one button to the first one), else what is waiting or not known.
    "All done" only when every decision took effect. A refusal G later made again, and which then took effect
    (line[4] true, see SATISFIED_BY), no longer needs G: the live page called 9 refusals "Needs you" when a later
    edit and approval of the same draft was already Done (AGE-3184 census 12-15). Nor does one on a draft since turned
    down or replaced (line[4] is then those words, see CLOSED)."""
    refused = [line for line in lines if line[2].startswith(NOT_USED) and not (len(line) > 4 and line[4])]
    settled = [line[4] for line in lines if line[2].startswith(NOT_USED) and len(line) > 4 and line[4]]
    waiting = sum(1 for line in lines if line[2] in (WAITING, REFUSALS["DEFERRED"]))
    unknown = sum(1 for line in lines if line[2] == UNAVAILABLE)
    if refused:
        what, link, status, kind = refused[0][:4]  # newest first
        why = status.partition(". ")[2]
        text = ("%s: not applied. %s" % (what, why) if len(refused) == 1 else
                "%d decisions were not applied. The newest: %s. %s" % (len(refused), what, why))
        button = ('<a class="task-primary" href="%s">Open the %s</a>' % (esc(link), esc(kind.lower()))
                  if link else "")
        return ('<section class="task"><h2>Needs you</h2><p>%s Decide again if you still want it.</p>%s</section>'
                % (esc(text), button))
    if evidence is None:
        return ('<section class="task"><h2>Not known yet</h2><p>We cannot tell yet which decisions took effect. Check '
                'again after the next records update.</p></section>')
    if waiting or unknown:
        text = []
        if waiting:  # waiting or left for later: the update may still refuse it, so no promise (RETURN #2287)
            text.append("1 decision is waiting for the next records update." if waiting == 1 else
                        "%d decisions are waiting for the next records update." % waiting)
        if unknown:
            text.append("We cannot tell yet what happened to %s." % (
                "1 decision" if unknown == 1 else "%d decisions" % unknown))
        return '<section class="task"><h2>Waiting</h2><p>%s</p></section>' % esc(" ".join(text))
    if settled:
        again = sum(1 for reason in settled if reason is True)
        closed = [reason for reason in settled if reason is not True]
        text = ["Nothing needs you."]
        if again:
            text.append("%s not applied, but you made it again later and that took effect." % (
                "1 decision was" if again == 1 else "%d decisions were" % again))
        if closed:
            words = " or ".join(w for w in CLOSED.values() if w in closed)
            text.append("%s not applied, but %s later %s." % (
                "1 decision was" if len(closed) == 1 else "%d decisions were" % len(closed),
                "the draft was" if len(closed) == 1 else "those drafts were", words))
        return '<section class="task"><h2>All done</h2><p>%s</p></section>' % esc(" ".join(text))
    if any(line[0] == ACTIONS[letter_send.SEND][0] and line[2] != APPLIED for line in lines):
        return '<section class="task"><h2>Letters</h2><p>The list says what became of each letter you tapped to send.</p></section>'
    return '<section class="task"><h2>All done</h2><p>Every decision you made here has taken effect.</p></section>'


def _page(content, technical=""):
    """h1 "Decisions" stays: the loopback rehearsal (rehearse_console) checks that exact heading. The export stamp,
    the footer and any technical line go in the collapsed Run details box."""
    return ("<h1>Decisions</h1><p class=\"purpose\">%s</p>%s" % (esc(PURPOSE), content)
            + console_layout.run_details("<p>%s</p>" % esc(technical) if technical else ""))


def serve(handler):
    title = "Decisions"

    def send(status, content):
        return handler._send(status, console_layout.start(title, title, task=True, page_style=STYLE) + content
                             + console_layout.END + "\n")

    directory, pin = handler.server.decisions_dir, handler.pin
    if directory is None:
        return send(200, _page('<section class="task"><h2>Not turned on</h2><p>This console does not record decisions, '
                               'so there are none to show.</p></section>', "Decisions: not configured on this console"))
    try:
        records = []
        for position, entry in enumerate(console_journal.read(directory)):  # oldest first: the append order
            if entry["source_project_id"] == pin.source_project_id and not (
                    entry.get("action") in console_journal.LETTER_ACTIONS and entry["actor"] == "sender"):  # not a decision of his
                at = _timestamp(entry.get("at"))
                records.append((at, position, entry["entry_id"], at.astimezone(PACIFIC), entry))
        records.sort(key=lambda record: record[:2], reverse=True)
    except (OSError, ValueError, KeyError, OverflowError, console_journal.JournalError, console_snapshot.SnapshotError):
        return send(503, _page('<section class="task"><h2>Not available</h2><p>Your recorded decisions could not be '
                               'read right now.</p></section>',
                               "Decision journal unavailable. The recorded decisions could not be read."))
    try:
        cutoff = _timestamp(pin.exported_at)
    except ValueError:
        cutoff = None
    evidence = _read_outcomes(pin) if cutoff is not None else None
    closed = _closed_drafts(pin)
    letters = _letters(handler.options["source"]) if any(r[-1].get("action") == letter_send.SEND for r in records) else {}
    technical = "Outcomes unavailable. This export does not have readable decision results." if evidence is None else ""
    if not records:
        return send(200, _page('<section class="task"><h2>Nothing yet</h2><p>You have not made any decisions here yet.'
                               '</p></section>', technical))
    lines, html, done = [], [], {}
    for at, _, ident, local, entry in records:
        # newest first: `done` holds (item, action) -> the latest time a decision carried it out. Only a decision
        # recorded at a later second settles a refusal: times are kept to the second, so a tie proves nothing.
        what, item, link, detail, kind = _item(entry)
        status = (_status(at, cutoff, ident, evidence) if entry.get("action") not in console_journal.LETTER_ACTIONS else
                  APPLIED if entry["action"] != letter_send.SEND else UNAVAILABLE if letters is None else
                  letters.pop(entry["target_id"], REPLACED))  # the words are those of the newest tap
        if status == APPLIED and entry.get("kind") == console_journal.MODEL_LINK_KIND and entry["value"] == "LINK":
            what, status = MATCHED, "Matched automatically"
        target = entry.get("target_id") if isinstance(entry.get("target_id"), str) and entry.get("target_id") else None
        action = entry.get("action") if isinstance(entry.get("action"), str) else ""
        redone = target is not None and any(done.get((target, a), at) > at
                                            for a in SATISFIED_BY.get(action, (action,)))
        refused = status.startswith(NOT_USED)
        settled = (refused and redone) or (refused and action in DRAFT_ACTIONS and closed.get(target)) or False
        lines.append((what, link, status, kind, settled))
        if status == APPLIED and target is not None:
            done[(target, action)] = max(at, done.get((target, action), at))
        html.append((local, what, item, status, detail, link, kind, target))
    shown = _grouped(html)
    listed = '<ol class="decisions" role="list" aria-label="Decisions">%s</ol>' % "".join(row for row, _ in shown[:OPEN])
    if len(shown) > OPEN:  # the live page listed 158 decisions open (AGE-3184 census 12-15): older ones wait folded
        rest = sum(count for _, count in shown[OPEN:])
        listed += ('<details class="decisions-more"><summary>Show %d older decision%s</summary><ol class="decisions" '
                   'role="list" aria-label="Older decisions">%s</ol></details>' % (
                       rest, "" if rest == 1 else "s", "".join(row for row, _ in shown[OPEN:])))
    return send(200, _page(_task(lines, evidence) + listed, technical))
