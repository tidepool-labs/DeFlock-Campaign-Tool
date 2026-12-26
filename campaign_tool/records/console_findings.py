"""Console page for the human finding review (DF2007-06): ``records panel --analysis-root ROOT``, ``GET /findings/review``.

Lists each finding DF2007-05 currently holds as FINDING_UNREVIEWED: agency, topic, claim, every cited fact (quote, record
prefix and page), the F4 verdict (a model check, not a human review) and the exact ``finding-review-v1`` text a reviewer signs.
``POST /findings/review/approve`` (a pasted detached SSH signature) and ``/findings/review/reject`` (a private reason) only
append a ``finding_review`` entry to the console decision journal; the next ``records analysis-tick --from-journal`` applies it
through ``finding_review`` (see ``finding_review_apply``). Success here means "recorded for the next analysis tick", never
"approved". The analysis root is read-only to the console: nothing in it is created, locked, repaired or written, and the page
is served with forms only from a pinned export with a decision journal. No signing happens here.
"""
import hmac
import json
import os
import re
import stat
import urllib.parse
from pathlib import Path

from . import analysis_config as ac, console_layout, finding_review as fr, finding_review_apply as fa
from .outcomes.reading import esc

ROUTES = {"/findings/review/approve": "finding_approve", "/findings/review/reject": "finding_reject"}
FIELDS = {"finding_approve": {"csrf_token", "agency", "finding_id", "finding_sha256", "signature"},
          "finding_reject": {"csrf_token", "agency", "finding_id", "finding_sha256", "reason"}}
HEX64 = re.compile(r"[0-9a-f]{64}")
REFUSED = "This copy of the console cannot save finding reviews"
NOTE = ("A computer made the checks on this page. Only your signature, or your reason for turning a finding down, is a "
        "person's review. Your choice is saved here. A later analysis update may use it or turn it down. Nothing is "
        "sent or published.")
TECH = '<details class="tech"><summary>Technical details</summary>%s</details>'
UNAVAILABLE = ('<section class="task"><h2>Check incomplete</h2>'
               '<p role="status">We could not read the findings, so none are shown. This does not mean there are none.</p>'
               '<p>Tell the records owner that the findings list did not load.</p></section>')


def check_root(root, *write_locations):
    """The real analysis-root path, or ValueError(analysis_root_invalid). Never creates or changes anything."""
    try:
        real = os.path.realpath(root)
        if not (isinstance(root, str) and os.path.isabs(root) and real == root and os.path.isdir(real)):
            raise ValueError
        fr._admit(real)
        inner = os.path.join(real, ".analysis")
        if os.path.lexists(inner) and not stat.S_ISDIR(os.lstat(inner).st_mode):
            raise ValueError
        for other in write_locations:  # every enabled console write location: none may be, hold or sit inside the root
            if other is not None:
                other = os.path.realpath(other)
                if other == real or other.startswith(real + os.sep) or real.startswith(other + os.sep):
                    raise ValueError
    except (ValueError, OSError, fr.FindingReviewError, TypeError):
        raise ValueError("analysis_root_invalid") from None
    return real


def reviewable(row):
    """True for a row the review page lists: held FINDING_UNREVIEWED with the exact payload and hash to sign."""
    return row.get("hold_code") == "FINDING_UNREVIEWED" and bool(row.get("payload")) and bool(row.get("finding_sha256"))


def load_all(root):
    """-> {state: ok|unavailable, code, rows (every finding, any review state, unfiltered), broken agencies}. Read-only; never a silent empty list."""
    try:
        if not os.path.isdir(root):  # a removed or unreadable root must not look like a root with no findings (glob swallows it)
            raise OSError
        if os.path.lexists(os.path.join(root, "agencies")):
            os.listdir(os.path.join(root, "agencies"))
        names = sorted(p.parent.name for p in Path(root).glob("agencies/*/review-config.json"))
        rows, broken = [], 0
        for slug in names:
            try:
                rows += fr.list_findings(root, agency=slug)
            except (fr.FindingReviewError, OSError, ValueError, KeyError, TypeError):
                broken += 1  # one agency's inputs cannot be read: counted and said, never dropped silently
    except (OSError, ValueError, TypeError):
        return {"state": "unavailable", "code": "finding_inputs_unavailable"}
    if broken and broken == len(names):
        return {"state": "unavailable", "code": "finding_inputs_unavailable"}
    return {"state": "ok", "rows": rows, "broken": broken}


def load(root):
    """-> {state: ok|unavailable, code, rows (FINDING_UNREVIEWED), counts, broken agencies}. Read-only; never a silent empty list."""
    doc = load_all(root)
    if doc["state"] != "ok":
        return doc
    rows = doc["rows"]
    waiting = [r for r in rows if reviewable(r)]
    count = lambda state: sum(1 for r in rows if r["review_state"] == state)  # noqa: E731
    return {"state": "ok", "rows": waiting, "rejected": count("rejected"), "deferred": count("deferred"), "broken": doc["broken"],
            "other": len(rows) - len(waiting) - count("rejected") - count("deferred")}


def pending(handler, root):
    """{(target_id, finding sha256)} journaled for this root and not yet receipted; raises ValueError when unreadable."""
    from . import console_journal as cj
    try:
        done, mine = fa.read_receipts(root), fa.root_binding(root)
        return {(e["target_id"], e["revision_seen"]) for e in cj.read(handler.server.decisions_dir)
                if e.get("kind") == cj.FINDING_KIND and e["source_project_id"] == handler.pin.source_project_id
                and cj.finding_value(e)["analysis_root_sha256"] == mine and e["entry_id"] not in done}
    except (fa.ApplyError, cj.JournalError, OSError, KeyError, ValueError):
        raise ValueError("finding_pending_unreadable") from None


def _plural(n, one, many):
    return "%d %s" % (n, one if n == 1 else many)


# The model's own check of a finding (the F4 verdict column) in plain words; it is never the human review.
CHECK_WORDS = {"confirm": "The computer check agrees with the records.",
               "challenge": "The computer check questions this finding. Read the records closely.",
               "unavailable": "No computer check is on file."}
STYLE = """
.claim{font-size:1.12rem;font-weight:600;line-height:1.4}
.quotes{padding-left:1.1rem}.quotes li{margin:.4rem 0}
.decide{display:grid;gap:.75rem;margin-top:1rem}.decide form{display:grid;gap:.4rem}
.decide button{width:100%}
.decide form+form button{border:1px solid var(--ink);background:transparent;color:var(--ink)}
.tech{font-size:.9rem;color:var(--muted)}
.later{border-top:1px solid var(--line)}.later>summary{padding:.75rem 0}
"""


def _where(fact, unknown):
    """Where a cited fact sits: the sheet row, record or line of a row/line record, else its page."""
    return fact.get("where") or "page %s" % (fact.get("page") or unknown)


def _fact(fact):
    """One cited fact: the quote and its page or row; the record reference stays under Technical details."""
    where = _where(fact, "not known")
    return "<li><q>%s</q><br><span class=\"muted\">%s</span></li>" % (
        esc(fact.get("quote") or "(no quote on file)"), esc(where[:1].upper() + where[1:]))


def _tech(row):
    """Reference numbers kept for checking a problem, collapsed."""
    refs = "".join("<li>%s: record %s, %s</li>" % (
        esc(f["fact_id"]), esc((f.get("source_sha256") or "")[:12] or "unknown"), esc(_where(f, "unknown")))
        for f in row["facts"])
    return ('<details class="tech"><summary>Technical details</summary><p>Agency %s · topic %s · finding %s · '
            'computer check %s · finding hash %s</p><ul>%s</ul></details>' % (
                esc(row["agency"]), esc(row["topic"]), esc(row["finding_id"]), esc(row["f4_verdict"]),
                esc(row["finding_sha256"][:12]), refs))


def _forms(token, row):
    hidden = "".join('<input type="hidden" name="%s" value="%s">' % (k, esc(v)) for k, v in
                     (("csrf_token", token), ("agency", row["agency"]), ("finding_id", row["finding_id"]),
                      ("finding_sha256", row["finding_sha256"])))
    key = "%s-%s" % (row["agency"], row["finding_sha256"][:12])
    return ('<div class="decide"><form method="post" action="/findings/review/approve">%s<label for="sig-%s">'
            'To approve: sign the “Text to sign” above and paste your signature here</label>'
            '<textarea id="sig-%s" name="signature" rows="8" required></textarea><button type="submit">Approve</button></form>'
            '<form method="post" action="/findings/review/reject">%s<label for="why-%s">To reject: say why (only you see this)</label>'
            '<textarea id="why-%s" name="reason" rows="3" maxlength="%d" required></textarea><button type="submit">Reject</button></form></div>'
            % (hidden, esc(key), esc(key), hidden, esc(key), esc(key), fr.MAX_REASON))


def _item(row, token, waiting, names=None):
    out = ['<section class="draft"><h2>%s: %s</h2><p class="claim">%s</p>' % (
        esc(office(row, names)), esc(console_layout.words(row["topic"])), esc(row["claim"]))]
    out.append("<h3>What the records say</h3><ul class=\"quotes\">%s</ul>" % "".join(_fact(f) for f in row["facts"]))
    out.append('<p class="muted">%s You make the final call.</p>' % esc(
        CHECK_WORDS.get(row["f4_verdict"]) or "The computer check gave another answer (see Technical details)."))
    out.append('<details class="tech"><summary>Text to sign (needed to approve)</summary><pre>%s</pre></details>' % esc(row["payload"]))
    if waiting:
        out.append('<p role="status"><strong>Your decision is saved.</strong> The findings list shows it after the next '
                   'records update.</p>')
    elif token is not None:
        out.append(_forms(token, row))
    return "".join(out) + _tech(row) + "</section>"


def office_names(handler, root, rows):
    """{analysis agency slug: the office's name as the Agencies list shows it}, display only.

    AGE-3184 live census 12-17: the findings pages named an office by its analysis folder read as words ("Slo county
    sheriff") while every other page said "San Luis Obispo County Sheriff-Coroner". An analysis profile
    (profiles/<slug>.json) names its records agency (records_agency_id); that key's Agencies-list name is used.
    Read-only. Any slug whose profile cannot be read, or whose agency the list does not name, keeps its old wording, and
    a console with no records copy gets {} (old wording everywhere): a name never makes a finding unavailable."""
    from .console_page_facts import list_names  # imported here: console_page_facts reaches the console pages

    options = getattr(handler, "options", None) or {}
    names = list_names(options.get("project"), options.get("run_id"))
    found = {}
    if not names:
        return found
    for slug in {r.get("agency") for r in rows if isinstance(r, dict)}:
        if not isinstance(slug, str) or not ac.SLUG.fullmatch(slug):
            continue
        path = Path(root) / "profiles" / (slug + ".json")
        try:
            if not path.is_file() or path.stat().st_size > 1 << 20:
                continue
            key = json.loads(path.read_text(encoding="utf-8")).get("records_agency_id")
        except (OSError, ValueError, AttributeError, RecursionError):  # RecursionError: deeply nested JSON (RETURN #2589)
            continue
        if isinstance(key, str) and isinstance(names.get(key), str) and names[key].strip():
            found[slug] = names[key]
    return found


def office(row, names=None):
    """The finding's office: its Agencies-list name (office_names), else its folder read as words, as before."""
    return (names or {}).get(row["agency"]) or console_layout.words(row["agency"])


def unread_note(broken):
    """" N agencies could not be read, so findings there may still wait." (empty when every agency was read). Said once,
    in the task box: the page also opened with "N agencies could not be read, so this list may be incomplete." and the
    box said "Some agencies could not be read" again (AGE-3184 live census 12-15)."""
    if not broken:
        return ""
    return " %s could not be read, so findings there may still wait." % (
        "1 agency" if broken == 1 else "%d agencies" % broken)


def decided(row, held):
    """Only a saved decision about this exact version counts."""
    return (str(row.get("agency")) + ":" + str(row.get("finding_id")), row.get("finding_sha256")) in held


def review_order(rows, held):
    """Stable in each group. Leave the source and its ordering untouched."""
    return sorted(rows, key=lambda row: not reviewable(row) or decided(row, held))


def review_task(rows, broken, held, *, overview=False, pending_ok=True, writable=True):
    """Both pages count the same actionable findings. Missing reviews never mean all clear."""
    eligible = [row for row in rows if reviewable(row)]
    waiting = sum(not decided(row, held) for row in eligible)
    link = ""
    if not pending_ok and eligible:
        title = "Next for you"
        text = ("We could not check which findings you already decided. Up to %d%s may wait for your review." % (
            len(eligible), " of the findings we could read" if broken else ""))
        link = "Check again"
    elif waiting:
        title = "Next for you" if writable else "Waiting for review"
        text = _plural(waiting, "finding waits", "findings wait") + " for your review."
        if overview:
            link = "Review findings"
    else:
        title = "Nothing to review"
        if eligible and not overview:
            text = ("Your decisions on the findings we could read are saved." if broken else
                    "Your decisions are saved. Nothing else waits for you.")
        else:
            text = "No readable finding waits for your review." if broken else "No finding waits for your review."
    help_text = ""
    if broken:
        title = "Check incomplete"
        text += unread_note(broken)
        help_text = "<p>Tell the records owner how many agency reviews could not be opened.</p>"
    action = '<a class="task-primary" href="/findings/review">%s</a>' % link if link else ""
    return '<section class="task"><h2>%s</h2><p>%s</p>%s%s</section>' % (title, esc(text), help_text, action)



def render_body(doc, token, held=frozenset(), names=None):
    """The page fragment. token None: the read-only list (no form, button, token or submit URL). names: office_names()."""
    out = ["<h1>Review findings</h1>",
           '<p class="purpose">Check each finding against the records it cites. Then approve or reject it.</p>']
    back = '<p><a href="/findings">All findings</a></p>'
    if doc is None:
        out.append('<p class="diag" role="status">This page is not set up yet. Ask the operator to connect the '
                   'findings folder.</p>')
        return "".join(out) + back + console_layout.run_details(TECH % (
            "<p>Finding review needs configuration: start the console with --analysis-root ROOT.</p>"))
    if doc["state"] != "ok":
        out.append(UNAVAILABLE)
        return "".join(out) + back + console_layout.run_details(TECH % (
            "<p>Finding review: unavailable (%s). Nothing is listed; this is not an empty list.</p>" % esc(doc["code"])))
    out.append(review_task(doc["rows"], doc["broken"], held, writable=token is not None))
    if token is None:
        out.append('<p class="diag" role="status">View only. Decisions can be saved only on the console that '
                   'keeps your decisions.</p>')
    if doc["deferred"]:
        out.append('<p class="diag" role="status">%s cannot be reviewed right now: the review record or the '
                   'signature check could not be read.</p>' % _plural(doc["deferred"], "finding", "findings"))
    rows = review_order(doc["rows"], held)
    for i, row in enumerate(rows):
        saved = decided(row, held)
        item = _item(row, token, saved, names)
        if i:  # one open finding at a time, the first one still awaiting a decision
            item = '<details class="later"><summary>%s: %s%s</summary>%s</details>' % (
                esc(office(row, names)), esc(console_layout.words(row["topic"])),
                " · decision saved" if saved else "", item)
        out.append(item)
    out.append(back)
    count = len(rows) if doc["broken"] else sum(not decided(row, held) for row in rows)

    # AGE-3184 census 12-16: "About this data" said "Queue incomplete. Readable agencies only: ... listed for human
    # review", "deferred", "(finding_inputs_unavailable)" and "a model's (F4) ... applied at the next analysis tick".
    # The same counts now read in words; the code stays for checking, folded.
    status = ("Some agencies could not be read, so this list may be missing findings. %s listed." % _plural(
        count, "finding is", "findings are") if doc["broken"] else
              "%s waiting for your review." % _plural(count, "finding", "findings"))
    out.append(console_layout.run_details("<p>%s Turned down: %d. Cannot be reviewed right now: %d. On hold for "
                                          "another reason: %d.</p><p>%s</p>%s" % (
        status, doc["rejected"], doc["deferred"], doc["other"], esc(NOTE),
        "<p>%d agency review%s could not be read.</p>%s" % (
            doc["broken"], "" if doc["broken"] == 1 else "s", TECH % "<p>finding_inputs_unavailable</p>")
        if doc["broken"] else "")))
    return "".join(out)


def render_page(doc, token, held=frozenset(), names=None):
    return console_layout.start("Review findings", "Findings", task=True, page_style=STYLE) + \
        render_body(doc, token, held, names) + console_layout.END + "\n"


def serve(handler):
    if urllib.parse.urlsplit(handler.path).query:
        return handler._fail(400)
    root = getattr(handler.server, "analysis_root", None)
    if root is None:
        return handler._send(200, render_page(None, None))
    form_ok = handler.server.decisions_dir is not None
    doc, held, token = load(root), frozenset(), handler.csrf_token() if form_ok else None
    if form_ok:
        try:
            held = pending(handler, root)
        except ValueError:
            doc, token = {"state": "unavailable", "code": "finding_pending_unreadable"}, None
    names = office_names(handler, root, doc["rows"]) if doc["state"] == "ok" else {}
    handler._send(200, render_page(doc, token, held, names))


def post(handler):
    """POST /findings/review/approve|reject: journal one decision for the finding the person saw. True when the path is ours."""
    action = ROUTES.get(handler.path)
    if action is None:
        return False
    from . import console_journal, console_origin
    if not console_origin.request_ok(handler, post=True):
        handler._fail(403)
        return True
    root = getattr(handler.server, "analysis_root", None)
    if root is None:
        handler._fail(503, REFUSED)
        return True
    fields = handler._body()
    if isinstance(fields, int):
        handler._fail(fields)
        return True
    if set(fields) != FIELDS[action]:
        handler._fail(400)
        return True
    if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), handler.server.csrf_token.encode("ascii")):
        handler._fail(403)
        return True
    agency, finding_id, digest = fields["agency"], fields["finding_id"], fields["finding_sha256"]
    key = "signature" if action == "finding_approve" else "reason"
    text = fields[key].replace("\r\n", "\n")
    limit = 8192 if key == "signature" else fr.MAX_REASON
    if not (ac.SLUG.fullmatch(agency) and 0 < len(finding_id) <= 200 and finding_id.isprintable() and HEX64.fullmatch(digest)
            and text.strip() and len(text) <= limit and (key == "signature" or text.isprintable())):
        handler._fail(400)
        return True
    doc = load(root)  # the finding is read again now: the page the person saw must still be current
    if doc["state"] != "ok":
        handler._fail(503)
        return True
    row = next((r for r in doc["rows"] if (r["agency"], r["finding_id"]) == (agency, finding_id)), None)
    if row is None or row["finding_sha256"] != digest:
        handler._fail(409)
        return True
    try:
        if (agency + ":" + finding_id, digest) in pending(handler, root):
            handler._fail(409)
            return True
    except ValueError:
        handler._fail(503)
        return True
    value = console_journal._canon({"analysis_root_sha256": fa.root_binding(root), key: text})
    if console_journal.finding(handler, action, agency + ":" + finding_id, digest, value):
        handler._send(303, "", location="/findings/review")
    return True
