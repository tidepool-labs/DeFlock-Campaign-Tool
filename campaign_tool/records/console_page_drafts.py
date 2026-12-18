"""GET /drafts: every approval-queue item the console queue reader returns, not only those awaiting a decision.

Read-only metadata view in plain words (AGE-3184): what the letter is, the agency, its state, when it was written and
last changed (Pacific), and a /review link. Request references and version numbers sit under Technical details. It
never shows a body, evidence, actor, reason, approval record or pending-apply overlay, and has no decision control.
Rows carry whatever status the reader returns; superseded/sent appear only if a compatible snapshot supplies them.
"""
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

from . import approval_queue, console_layout, draft_templates, mail_send
from .outcomes.reading import esc

PATHS = ("/drafts",)
NAV = ("Draft history", 30)
STATES = ("pending", "approved", "rejected", "superseded", "sent")  # the last two: reserved, shown only when supplied
# AGE-3184: a rejected draft reads as the button G pressed ("Turn down"), like What happened and Home already say.
STATE_WORDS = {"pending": "Not decided", "approved": "Approved", "rejected": "Turned down",
               "superseded": "Replaced by a newer draft", "sent": "Sent"}
KINDS = frozenset(draft_templates.KINDS) | {draft_templates.MESSAGE_LINK}
_TEXT = ("id", "status", "kind", "agency_id", "request_id")
# Home shows both refusal replies as "Reply to a refusal"; the kind links need distinct words to pick between.
_KIND_LINK = {"appeal-denial": "Reply to a refusal (appeal)", "followup-playbook": "Reply to a refusal (automatic follow-up)"}
_KIND_WORDS = {draft_templates.MESSAGE_LINK: "Match a message to its request"}
PURPOSE = "Every letter written for an agency, newest change first. Open one to read it."
OPEN = 20  # rows listed open (same-reading drafts are one row); the rest sit under one closed "Show the other N drafts"
STYLE = """
.drafts{list-style:none;padding:0;margin:.5rem 0}.drafts li{padding:.55rem 0;border-bottom:1px solid var(--line)}
.drafts span{display:block;color:var(--muted);font-size:.95rem}.drafts a,.drafts strong{font-weight:650}
.drafts .each a{display:inline-block;padding:.45rem 0}
.drafts-more>summary{padding:.65rem 0}
.tech{font-size:.9rem;color:var(--muted)}
"""


def _what(kind):
    from .console_home import PLAIN_KINDS
    return _KIND_WORDS.get(kind) or PLAIN_KINDS.get(kind) or console_layout.words(kind) or "Draft"


def _state(state):
    return STATE_WORDS.get(state) or console_layout.words(state) or "State not known"


REPLACED_WORDS = "Replaced by a later letter"  # the replaced letter's own page heads its box the same way
# AGE-3184 live 12-18 08:1x: two letters G approved at 08:10 read "Not decided" here. The Home and Approve box heading
# (console_page_approve.SAVED_HEAD); never "not in Drafts": the served copy can be older than a records update.
SAVED_WORDS = "Approved by you"


def _said(row):
    """A row's state in words: a letter a later letter replaced says so (Home: "Nothing to do"), never "Not decided";
    so does a letter G approved here that no records update has used yet, and an approved letter already sent."""
    if row.get("sent"):
        return row["sent"]
    if row.get("replaced"):
        return REPLACED_WORDS
    return SAVED_WORDS if row.get("approved_here") else _state(row["state"])


# AGE-3184 live 12-18 13:2x (after G sent Paso Robles and Santa Maria from his mail at 13:05): their rows here read
# "Approved" while each letter's own page opened with "Already sent from your mail." An approved row now says what
# the letter page says, through the same check (console_review.delivery_context) on the same send history.
SENT_WORDS = {"sent": "Sent", "mail": "Sent from your mail"}


def _mark_sent(rows, source):
    """Set row["sent"] on each approved row whose letter page starts "Already sent" (from here or from G's mail).
    History this page cannot read, or a source without it, leaves every row's words as they were: an unread history
    must never read as sent, nor as not sent."""
    from . import console_review, mail_drafts, mail_send  # lazy, as _project's imports
    if not (hasattr(source, "send_results") and hasattr(source, "mail_drafts")):
        return rows
    try:
        results, placements = source.send_results(), source.mail_drafts()
    except (mail_drafts.MailDraftError, mail_send.MailSendError, OSError, ValueError, KeyError, TypeError):
        return rows

    class Read:  # one read of each history for every row, as console_review.waiting_in_drafts does
        def send_results(self):
            return results

        def mail_drafts(self):
            return placements

    try:
        said = {row["id"]: console_review.delivery_context(Read(), row)[1]
                for row in rows if row["state"] == "approved"}
    except (ValueError, KeyError, TypeError, AttributeError):
        return rows
    for row in rows:
        text = said.get(row["id"]) or ""
        if text.startswith(console_review.SENT_FROM_MAIL):
            row["sent"] = SENT_WORDS["mail"]
        elif text.startswith(console_review.SENT_HERE):
            row["sent"] = SENT_WORDS["sent"]
    return rows


def _this_year():
    """The current year in Pacific time; a date in it reads without the year."""
    return datetime.now(ZoneInfo(mail_send.TZ)).year


# console_oversight and console_home build the nav at import, which loads this registry: import them lazily.
def _time(value, year=None):
    """(epoch or None, Pacific display text such as "Jul 1, 12:30 PM", or "Jul 1, 2025, 12:30 PM" outside `year`).
    AGE-3184 census 12-16: every row read "Written Dec 15, 2026, 11:57 am", the year and a lower-case "am" that no
    other page uses ("Last updated Dec 15, 8:30 PM" at the top of the same page)."""
    from . import console_oversight as co
    moment = co._parse_ts(value)
    if moment is None:
        return None, "not known"
    try:  # a timestamp the reader accepts may still be outside what Pacific conversion can represent (year 0001)
        local = moment.astimezone(ZoneInfo(mail_send.TZ))
        stamp = moment.timestamp()
    except (OverflowError, ValueError, OSError):
        return None, "not known"
    return stamp, "%s, %d:%02d %s" % (console_layout.day(local, year=local.year != year), local.hour % 12 or 12,
                                      local.minute, "AM" if local.hour < 12 else "PM")


def _project(queue, year=None):
    from .console_page_approve import MAIL_KINDS, _awaiting, _saved  # lazy: Home builds the nav at import (see _time)
    rows, offices = queue["rows"], queue.get("mail_offices", {})
    # Pending letters as Home sorts them (console_page_approve.held_note): one waiting for G's decision is on hold
    # when the letter check does not offer it (mail_context's held_mail, Home's "On hold" list), else ready. A letter
    # G already approved here, not yet used by a records update, is "saved": neither (live 12-14: two were counted
    # on hold). Ready is the letter check's own list (ready_mail, the letters Home and Approve offer); every other
    # letter waiting for G is on hold, as Home's held_note counts it. Any other kind (a social post, a site update,
    # a message to match) gets no wait: it is not a letter (#2568 review: a pending social post was counted ready).
    ready = queue.get("ready_mail") or ()
    # A letter on hold whose reason is Home's "A later letter replaced this draft. Nothing to do." (the same held_mail
    # entry Home lists) reads as replaced, not "Not decided": AGE-3184 census of main 12-17 (throwaway copy, GET
    # only) listed two such Santa Maria letters as "Not decided" here while Home said "Nothing to do". It still counts
    # as on hold in the box above, as Home's On hold list counts it.
    from .console_page_asks import REPLACED
    held = queue.get("held_mail")
    held = held if isinstance(held, dict) else {}
    if not isinstance(rows, list):
        raise TypeError("queue rows")
    out = []
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in _TEXT) or type(row.get("revision")) is not int:
            raise TypeError("queue row")
        _, made = _time(row.get("created_at"), year)
        changed_at, changed = _time(row.get("updated_at"), year)
        agency, name = offices.get(row["id"], (row["agency_id"], None))
        # a message not yet matched carries the placeholder agency "unmatched" (outcomes/unmatched.py): say so in words
        unmatched = agency == "unmatched" and "Agency not known yet"
        out.append({"id": row["id"], "state": row["status"], "kind": row["kind"], "what": _what(row["kind"]),
                    "agency": agency, "name": name or unmatched or console_layout.words(agency) or "Agency not known",
                    "request": row["request_id"], "revision": row["revision"],
                    "created": made, "changed": changed, "changed_at": changed_at,
                    "wait": ("ready" if row["id"] in ready else "held") if _awaiting(row) else
                            "saved" if row["status"] == "pending" and row["kind"] in MAIL_KINDS and not _awaiting(row)
                            else None,
                    "replaced": _awaiting(row) and row["id"] not in ready and held.get(row["id"]) == REPLACED,
                    "approved_here": _saved(row)})
    return sorted(out, key=lambda r: (r["changed_at"] is None, -(r["changed_at"] or 0), r["id"]))


def _queue(options):
    """(projected rows, None) or (None, unavailable code), through the same reader and codes as Home."""
    from . import console_oversight as co
    try:
        state = co._load_queue(options["project"], options["source"], options.get("run_id"))
        if state["state"] != "ok":
            return None, state.get("code")
        return _mark_sent(_project(state, _this_year()), options["source"]), None
    except (approval_queue.ApprovalQueueError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, "queue_invalid"


def _filters(query):
    """{name: value} for at most one each of state, agency, kind; None when the query is refused."""
    args = urllib.parse.parse_qs(query, keep_blank_values=True)
    if not set(args) <= {"state", "agency", "kind"} or any(len(v) != 1 for v in args.values()):
        return None
    found = {k: v[0] for k, v in args.items()}
    if any(not found.get(k) for k in ("agency", "kind") if k in found):  # blank is refused whatever the rows hold
        return None
    return found if found.get("state", STATES[0]) in STATES else None


def _unknown(rows, found):
    """True when an agency or kind filter names nothing the queue knows (a kind may also be any queue contract kind)."""
    return (("agency" in found and found["agency"] not in {r["agency"] for r in rows})
            or ("kind" in found and found["kind"] not in KINDS | {r["kind"] for r in rows}))


def _link(**query):
    return esc("/drafts?" + urllib.parse.urlencode(query))


def _tech(rows):
    """Collapsed box for the request references, version numbers and source codes G does not need to act."""
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(rows)


def _page(body):
    return (console_layout.start("Draft history", NAV[0], page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.END + "\n")


def _count(n, one, many):
    return ("1 " + one) if n == 1 else "%d %s" % (n, many)


def _are(n):
    return "%d %s" % (n, "is" if n == 1 else "are")


def _task(rows, found):
    """Counts first: how many drafts still wait for a decision, and one button that lists only those.

    AGE-3184 census 12-16 (main, throwaway copy, GET only): the box read "60 drafts not decided yet" while Home said
    "2 need your decision" and 4 letters on hold; 54 of the 60 were messages to match to a request. Letters and
    messages to match are counted apart, letters first, so the number reads like Home's.

    AGE-3184 census of main 12-17 (throwaway copy, GET only): Home said "Nothing needs your decision" and listed 5
    letters on hold, while this box said "5 letters not decided yet. Open each one to read it and decide." Letters on
    hold (the same list Home names, mail_context's held_mail) are said as on hold, so the two pages agree."""
    pending = [r for r in rows if r["state"] == "pending"]
    if not rows:
        return '<section class="task"><h2>No drafts yet</h2><p>Nothing here waits for you.</p></section>'
    if not pending:
        return '<section class="task"><h2>Every draft is decided</h2><p>Nothing here waits for you.</p></section>'
    messages = sum(r["kind"] == draft_templates.MESSAGE_LINK for r in pending)
    # AGE-3184 live 12-18 08:1x: "6 letters not decided yet. 4 are on hold." while G had approved the other two at
    # 08:10 (Home and Approve named neither). A letter G approved here is not undecided: it is said apart.
    approved = sum(bool(r.get("approved_here")) for r in pending)
    # letters only: _project gives every pending letter a wait
    letters = sum(r["wait"] is not None and not r.get("approved_here") for r in pending)
    others = len(pending) - messages - letters - approved  # a social post, site update or other draft, not a letter
    held = sum(r["wait"] == "held" for r in pending)
    ready = sum(r["wait"] == "ready" for r in pending)
    # AGE-3184 census of main af90c9b8 (12-17, throwaway copy, GET only): "1 is ready for you. 4 are on hold. Open each
    # one to read it and decide.", though later letters had replaced 3 of the 4 (their rows read "Replaced by a later
    # letter"; Home: "Later letters replaced 3 drafts, so there is nothing to do"). Beside other letters on hold they
    # still count as on hold, as on Home; the box now says how many need nothing and no longer asks G to decide them.
    gone = sum(bool(r.get("replaced")) for r in pending if r["wait"] == "held")
    # AGE-3184 census of main 23a63583 (12-18): when later letters replaced every letter on hold, Home no longer counts
    # them on hold (console_page_approve.REPLACED_ONLY); this box says the same: only that they need nothing.
    if not gone:
        gone_line = ""
    elif gone != held:
        gone_line = "Later letters replaced %d of them, so there is nothing to do with %s. " % (
            gone, "that one" if gone == 1 else "those")
    elif ready:
        gone_line = ("A later letter replaced the other one, so there is nothing to do. " if held == 1 else
                     "Later letters replaced the other %d, so there is nothing to do. " % held)
    else:
        gone_line = ("A later letter replaced it, so there is nothing to do. " if held == 1 else
                     "Later letters replaced %s, so there is nothing to do. " % (
                         "both" if held == 2 else "all %d" % held))
    to_match = _count(messages, "message to match to a request", "messages to match to a request")
    line = "Open each one to read it and decide."
    from .console_review import approved_check  # lazy, as _project's import (Home builds the nav at import)
    check = approved_check(approved)
    if not letters and approved:
        head = _count(approved, "letter", "letters") + " you approved"
        line = check
    elif not letters:
        head = to_match if messages else _count(others, "draft", "drafts") + " not decided yet"
    elif held and not ready:
        head = (_count(letters, "letter", "letters") + (" on hold" if held == letters else " not decided yet")
                if gone != held or held != letters else "No letters to decide")
        line = (("" if held == letters else _are(held) + " on hold. ") + gone_line
                + ("" if gone == held else "None is ready to approve yet. Open one to see why.")).strip()
    else:
        head = _count(letters, "letter", "letters") + " not decided yet"
        if held and gone == held:
            line = "%s ready for you. %s" % (_are(ready), gone_line.strip())
        elif held:
            line = "%s ready for you. %s on hold. %s" % (_are(ready), _are(held), gone_line.strip() if gone else line)
    if letters and approved:
        line += " You approved %d more. %s" % (approved, check)
    also = [to_match] if (letters or approved) and messages else []
    if others and (letters or messages or approved):
        also.append(_count(others, "other draft", "other drafts") + " not decided yet")
    also = " Also %s." % " and ".join(also) if also else ""
    button = ("" if found == {"state": "pending"} else
              '<a class="task-primary" href="%s">Show the ones not decided</a>' % _link(state="pending"))
    return '<section class="task"><h2>%s</h2><p>%s%s</p>%s</section>' % (esc(head), esc(line), esc(also), button)


def _chosen(rows, found):
    """The active filters in the same words their links use."""
    names = {r["agency"]: r["name"] for r in rows}
    out = []
    if "state" in found:
        out.append(_state(found["state"]))
    if "agency" in found:
        out.append(names.get(found["agency"]) or console_layout.words(found["agency"]))
    if "kind" in found:
        out.append(_KIND_LINK.get(found["kind"]) or _what(found["kind"]))
    return ", ".join(out)


def render(rows, code, found):
    out = ["<h1>Draft history</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE)]
    if rows is None:
        out += ['<section id="drafts">',
                '<p role="status" class="diag">The draft list could not be read. This does not mean there are none.</p>',
                _tech(["<p>%s</p>" % esc(console_layout.coded_note("Drafts", code))]), "</section>"]
        return _page(out)
    out += [_task(rows, found), '<section id="drafts">']
    seen = {}
    for row in rows:
        seen[row["state"]] = seen.get(row["state"], 0) + 1
    # A state with no drafts is left out: "Replaced by a newer draft 0 · Sent 0" (live 12-15) only gave G links
    # to empty lists (AGE-3184).
    counts = [(s, seen[s]) for s in STATES if seen.get(s)] + sorted((s, n) for s, n in seen.items() if s not in STATES)
    state_filters = {k: found[k] for k in ("agency", "kind") if k in found}
    # AGE-3184 (after #2627): rows read "Sent from your mail" under a count that only said "Approved 206"; the count
    # now says how many of those were already sent, from the same per-row words (_mark_sent).
    sent = sum(1 for r in rows if r["state"] == "approved" and r.get("sent"))
    out.append("<p>All %d: %s</p>" % (len(rows), " · ".join(
        '<a href="%s">%s %d</a>%s' % (_link(state=s, **state_filters), esc(_state(s)), n,
                                       " (%d already sent)" % sent if s == "approved" and sent else "")
        for s, n in counts)))
    kind_filters = {k: found[k] for k in ("agency", "state") if k in found}
    # AGE-3184 census 12-16: "Show one kind of letter" listed all 16 kinds the console knows, so most links opened an
    # empty list. It lists only kinds with a draft under the other chosen filters, and only when there is another
    # kind to switch to.
    kinds = {r["kind"] for r in rows if r["kind"] and all(r[k] == v for k, v in kind_filters.items())}
    if len(kinds - {found.get("kind")}) > (0 if "kind" in found else 1):
        out.append('<details class="kinds"%s><summary>Show one kind of letter</summary><p>%s</p></details>' % (
            " open" if "kind" in found else "", " · ".join(
                '<a href="%s">%s</a>' % (_link(kind=k, **kind_filters), esc(_KIND_LINK.get(k) or _what(k)))
                for k in sorted(kinds))))
    shown = [r for r in rows if all(r[k] == found[k] for k in ("state", "agency", "kind") if k in found)]
    if found:
        out.append('<p>Showing %d: %s. <a href="/drafts">Show all</a></p>' % (len(shown), esc(_chosen(rows, found))))
    if rows and not shown:
        out.append("<p>No drafts match this filter.</p>")
    elif shown:
        items = _items(shown, found)
        out.append('<ul class="drafts">%s</ul>' % "".join(html for html, _ in items[:OPEN]))
        if len(items) > OPEN:  # the live list held 342 drafts, all open (AGE-3184 census 12-15): the rest wait folded
            rest = sum(n for _, n in items[OPEN:])
            out.append('<details class="drafts-more"><summary>Show the other %d draft%s</summary><ul class="drafts">%s</ul>'
                       '</details>' % (rest, "" if rest == 1 else "s", "".join(html for html, _ in items[OPEN:])))
        out.append(_tech(["<ul>%s</ul>" % "".join("<li>%s, %s: request %s, version %d</li>" % (
            esc(r["what"]), esc(r["name"]), esc(r["request"]), r["revision"]) for r in shown)]))
    return _page(out + ["</section>"])


def _items(shown, found):
    """[(list item, how many drafts it stands for)] in list order. Without a kind filter, two or more messages still
    to match are one row where the newest of them sits, linking to just those (AGE-3184 census 12-16: 13 of the
    first 20 rows were "Match a message to its request", so the letters G reads came below them)."""
    waiting = [] if "kind" in found else [r for r in shown if r["kind"] == draft_templates.MESSAGE_LINK
                                         and r["state"] == "pending"]
    if len(waiting) < 2:
        return [_item(group) for group in _same(shown)]
    picked = {id(r) for r in waiting}
    before = sum(1 for r in shown[:shown.index(waiting[0])] if id(r) not in picked)
    rest = [r for r in shown if id(r) not in picked]
    items = [_item(group) for group in _same(rest[:before])] + [_matches(waiting, found)]
    return items + [_item(group) for group in _same(rest[before:])]


def _matches(waiting, found):
    """One row for the messages still to match: how many, when the newest changed, and a link to only those."""
    href = _link(kind=draft_templates.MESSAGE_LINK, state="pending", **{k: found[k] for k in ("agency",) if k in found})
    newest = waiting[0]["changed"]
    when = "" if newest == "not known" else " · newest %s" % newest
    return ('<li data-state="pending"><a href="%s">%d messages to match to a request</a><span>%s%s</span></li>' % (
        href, len(waiting), esc(_state("pending")), esc(when)), len(waiting))


def _same(shown):
    """Runs of rows next to each other that would read exactly the same (what, agency, state and a known time) as
    one group. AGE-3184 live census 12-15: 18 of the 20 open rows were "Match a message to its request · Agency not
    known yet · Not decided", five of them written the same minute. Rows with no known time never join: nothing
    shows they were written together.

    Decided messages to match also join when they were decided at the same known time, whenever each was written
    (_decided_together()): AGE-3184 census 12-16 (throwaway copy, GET only) listed 67 "Match a message to its
    request · Approved · Last changed Dec 9, 12:26 PM" rows, one approval, split only by two written times.

    Both keys hold the agency itself, not only its shown name: two agencies can read the same ("alpha-pd" and
    "alpha_pd"; a not-yet-matched message and an office named "Agency not known yet")."""
    groups, last = [], None
    for r in shown:
        key = _decided_together(r) or ((r["state"], r.get("replaced"), r.get("approved_here"), r.get("sent"), r["what"],
                                        r["agency"], r["name"], _when(r))
                                       if r["created"] != "not known" else None)
        if key is not None and key == last:
            groups[-1].append(r)
        else:
            groups.append([r])
        last = key
    return groups


def _decided_together(row):
    """The join key of a decided message to match with a known change time, else None (every other row keeps
    _same()'s own key). A letter never joins this way: its written time tells G which letter it is."""
    if row["kind"] != draft_templates.MESSAGE_LINK or row["state"] == "pending" or row["changed"] == "not known":
        return None
    return ("decided message", row["state"], row["what"], row["agency"], row["name"], row["changed"])


def _item(group):
    """(list item, how many drafts it stands for). One draft links its agency; a group says how many and links each
    draft by its place in the group ("Draft 1 · Draft 2"), in list order. The agency comes first and the kind sits
    with the state (AGE-3184 census 12-16: 19 of the open rows were links reading just "Letter", so G could not tell
    them apart without reading the grey line under each)."""
    first = group[0]
    if first["kind"] == draft_templates.MESSAGE_LINK:
        return _message_item(group)
    lead, rest = first["name"], first["what"]
    # AGE-3184 census 12-16: 19 of the 20 open rows read "Letter · <state>" on a page that says every row is a
    # letter. A plain letter's line is its state alone; every other kind keeps its name ("Reply to an extension").
    said = esc(_said(first)) if first["kind"] == approval_queue.CORRESPONDENCE else "%s · %s" % (
        esc(rest), esc(_said(first)))
    href = [esc("/review?id=" + urllib.parse.quote(r["id"], safe="")) for r in group]
    if len(group) == 1:
        head = '<a href="%s">%s</a>' % (href[0], esc(lead))
    else:
        head = '<strong>%s, %d drafts</strong>' % (esc(lead), len(group))
    links = "" if len(group) == 1 else '<span class="each">%s</span>' % " · ".join(
        '<a href="%s">Draft %d</a>' % (h, n) for n, h in enumerate(href, 1))
    return ('<li data-state="%s">%s<span>%s</span><span>%s</span>%s</li>' % (
        esc(first["state"]), head, said, esc(_when(first)), links),
        len(group))


def _message_item(group):
    """A message to match to its request, or several that read the same, called messages (not "drafts"), with no
    "Agency not known yet": finding its agency is what matching does. AGE-3184 census 12-16: the "54 messages to
    match" link landed on rows each reading "Match a message to its request, 5 drafts / Agency not known yet · Not
    decided / Draft 1 · Draft 2 ...". A message whose agency is known keeps its agency on the line under it."""
    first = group[0]
    href = [esc("/review?id=" + urllib.parse.quote(r["id"], safe="")) for r in group]
    waiting = first["state"] == "pending"  # a decided one is no longer "to match": it keeps its kind's words
    if len(group) == 1:
        head = '<a href="%s">%s</a>' % (href[0], "A message to match" if waiting else esc(first["what"]))
        links = ""
    else:
        head = '<strong>%s</strong>' % ("%d messages to match" % len(group) if waiting
                                         else "%s, %d messages" % (esc(first["what"]), len(group)))
        links = '<span class="each">%s</span>' % " · ".join(
            '<a href="%s">Message %d</a>' % (h, n) for n, h in enumerate(href, 1))
    known = first["agency"] != "unmatched"
    # Messages decided together may have been written at different times: the line says when they were decided and
    # that, never one message's written time as if it were all of theirs.
    when = _when(first) if len({_when(r) for r in group}) == 1 else "Last changed %s · written at different times" % (
        first["changed"])
    return ('<li data-state="%s">%s<span>%s%s</span><span>%s</span>%s</li>' % (
        esc(first["state"]), head, esc(first["name"]) + " · " if known else "", esc(_state(first["state"])),
        esc(when), links), len(group))


def _when(row):
    """When it was written, and when it last changed only if that is a different time."""
    if row["changed"] == row["created"]:
        return "Date not known" if row["created"] == "not known" else "Written %s" % row["created"]
    return "Last changed %s · written %s" % (row["changed"], row["created"])


def serve(handler):
    found = _filters(urllib.parse.urlsplit(handler.path).query)
    rows, code = (None, None) if found is None else _queue(handler.options)
    if found is None or (rows is not None and _unknown(rows, found)):
        handler._fail(400)
        return True
    handler._send(200, render(rows, code, found))
    return True
