"""Private manual-event form and append-only journal (REC-CON-4); no transport."""
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.parse
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from . import approval_queue as aq
from . import console_documents as cd
from .outcomes import timeline as tl
from .outcomes.reading import esc

TYPES = ("call", "portal check", "hand note")
FIELDS = ("csrf_token", "id", "ticket", "type", "date", "summary", "corrects")
ROUTE = ("manual", FIELDS)
TTL = 3600
KIND_WORDS = {"call": "Phone call", "portal check": "Checked the records portal", "hand note": "Other note"}
PURPOSE = "Write down something that happened outside email, such as a phone call or a check of a records portal. Nothing is sent."
STYLE = """
.note-form label{display:block;margin:.9rem 0;font-weight:650}
.note-form input:not([type=hidden]),.note-form select{display:block;width:100%;margin-top:.3rem;font:inherit;
    min-height:44px;border:1px solid var(--line);border-radius:.5rem;padding:.5rem;background:white;color:var(--ink)}
.note-form button.task-primary{border:0;font:inherit;font-weight:650;cursor:pointer}.tech{font-size:.9rem;color:var(--muted)}
"""


class ManualError(ValueError):
    def __init__(self, status):
        self.status = status


def _require(ok, status=400):
    if not ok:
        raise ManualError(status)


def _register(project, run_id):
    run = cd._check_run(project, run_id)
    raw = tl._read_bytes(run / "CURRENT-REQUEST-REGISTER.json")
    doc = tl._loads(raw)
    _require(type(doc) is dict and type(doc.get("requests")) is list
             and all(type(row) is dict for row in doc["requests"]), 503)
    return doc, hashlib.sha256(raw).hexdigest()


def _target(doc, agency, request):
    return any(tl._matches(row, agency, request) for row in doc["requests"])


def _sign(payload, key):
    return hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()


def ticket(project, run_id, agency, request, key, ident, now=None):
    doc, fingerprint = _register(project, run_id)
    _require(_target(doc, agency, request), 404)
    payload = json.dumps([run_id, agency, request, ident, fingerprint, int(time.time() if now is None else now)],
                         separators=(",", ":"))
    return payload + "." + _sign(payload, key)


def check_manual_events_dir(directory, project):
    """Require a private existing directory disjoint from the project snapshot."""
    if directory is None:
        return None
    try:
        path = Path(directory)
        real, snapshot = path.resolve(), Path(project).resolve()
        if (not path.is_absolute() or not aq._private(path.lstat(), True)
                or real == snapshot or real in snapshot.parents or snapshot in real.parents):
            raise ValueError("manual_events_dir_invalid")
        return str(real)
    except (OSError, ValueError, RuntimeError):
        raise ValueError("manual_events_dir_invalid") from None


@contextmanager
def _journal_lock(project, directory):
    if directory is None:
        with aq._Store(project, True):
            yield project
        return
    directory = check_manual_events_dir(directory, project)
    root = aq._open_chain(directory)
    lock = None
    try:
        lock = aq._open_file(root, "manual-events.lock", os.O_RDWR | os.O_NONBLOCK)
        if lock is None:
            try:
                lock = aq._open_file(root, "manual-events.lock", os.O_RDWR | os.O_NONBLOCK, create=True)
            except aq.ApprovalQueueError:
                lock = aq._open_file(root, "manual-events.lock", os.O_RDWR | os.O_NONBLOCK)
        _require(lock is not None, 503)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory
    finally:
        if lock is not None:
            os.close(lock)
        os.close(root)


def append(project, run_id, actor, key, fields, now=None, *, manual_events_dir=None):
    """Validate a form's target/version, then append once under the existing journal lock discipline."""
    from .admin_panel import check_actor
    check_actor(actor)
    payload, separator, signature = fields["ticket"].rpartition(".")
    _require(separator and re.fullmatch(r"[a-f0-9]{64}", signature)
             and hmac.compare_digest(signature, _sign(payload, key)), 403)
    try:
        run, agency, request, ident, fingerprint, issued = json.loads(payload)
    except (ValueError, TypeError):
        raise ManualError(400) from None
    _require(run == run_id and ident == fields["id"] and re.fullmatch(r"[a-f0-9]{32}", ident))
    now = time.time() if now is None else now
    _require(type(issued) is int and 0 <= now - issued <= TTL, 410)
    doc, current = _register(project, run_id)
    _require(current == fingerprint and _target(doc, agency, request), 409)
    kind, day, summary, corrects = (fields[k] for k in ("type", "date", "summary", "corrects"))
    _require(kind in TYPES and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day))
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ManualError(400) from None
    _require(0 < len(summary.strip()) <= 2000 and all(c.isprintable() for c in summary))
    _require(not corrects or re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", corrects))
    event = dict(event_id=ident, agency_id=agency, request_id=request, type=kind, date=day,
                 actor=actor, summary=summary)
    if corrects:
        event["corrects"] = corrects
    append_events(project, [event], reject_conflicts=True, manual_events_dir=manual_events_dir)
    return event


def append_events(project, incoming, *, reject_conflicts=False, manual_events_dir=None):
    """Append a batch once under the private journal lock; return added/present counts."""
    # Reuse the approval store's private, symlink-safe lock; never append to its journal.
    with _journal_lock(project, manual_events_dir) as directory:
        root = aq._open_chain(directory)
        fd = None
        try:
            fd = aq._open_file(root, "manual-events.jsonl", os.O_RDWR | os.O_APPEND | os.O_NONBLOCK)
            if fd is None:
                fd = aq._open_file(root, "manual-events.jsonl", os.O_RDWR | os.O_APPEND | os.O_NONBLOCK, create=True)
            if fd is None:
                raise OSError("manual_open_failed")
            info = os.fstat(fd)
            _require(info.st_size <= tl.MAX_INPUT_BYTES, 503)
            raw = os.read(fd, tl.MAX_INPUT_BYTES + 1)
            _require(not raw or raw.endswith(b"\n"), 503)
            events = tl.read_manual_events(Path(directory) / "manual-events.jsonl")
            known = {e["event_id"]: e for e in events}
            added, present = [], 0
            for event in incoming:
                ident = event["event_id"]
                if ident in known:
                    _require(not reject_conflicts or known[ident] == event, 409)
                    present += 1
                    continue
                if event.get("corrects"):
                    _require(any(e["event_id"] == event["corrects"] and e["agency_id"] == event["agency_id"]
                                 and e["request_id"] == event["request_id"] for e in known.values()), 409)
                known[ident] = event
                added.append(event)
            _require(len(known) <= tl.MAX_MANUAL, 503)
            data = "".join(aq._canon(event) + "\n" for event in added).encode()
            _require(info.st_size + len(data) <= tl.MAX_INPUT_BYTES, 503)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if not written:
                    raise OSError("manual_write_failed")
                view = view[written:]
            os.fsync(fd)
        finally:
            if fd is not None:
                os.close(fd)
            os.close(root)
    return {"added": len(added), "already_present": present}


def _tech(rows):
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(rows)


def _agency_name(options, agency, request):
    """The register's name for this request's agency, never a bare tracker key or digest (AGE-3184). An office the
    list names two ways goes by its first named request's name, as its agency page heading does (census of main
    68cbf4f6: Grover Beach's second request's note form said "Grover Beach" while its agency page is headed "City of
    Grover Beach / Grover Beach Police Department")."""
    from . import console_board, console_layout
    doc, _ = _register(options["project"], options["run_id"])
    rows = doc["requests"]
    matched = any(tl._matches(row, agency, request) for row in rows)
    title = console_board.agency_title(console_board.office_names(rows).get(agency) if matched else None, agency)
    if title != "Agency requests":
        return title
    return "This agency" if re.search(r"[0-9a-fA-F]{12,}", agency) else console_layout.words(agency)


def _request_words(options, agency, request):
    """The request as the agency page names it, never by its code (AGE-3184). An office's only request has no number
    there, so none here; a known sent day is named, and a send with no known day reads as the agency page's title
    for it (census of main 68cbf4f6: "Request 1 · Sent date not known" here, "Request sent" there). A request the
    agency page does not list, or an unreadable history, reads as 'One of their requests'."""
    from . import console_board
    try:
        model = console_board.load(options["project"], options["run_id"], options.get("source"))
        views = console_board.agency_view(model, agency)
    except (OSError, ValueError):  # the note can still be saved without the agency page's numbering
        views = []
    number = console_board.request_numbers(views).get(request)
    if not number:
        return "One of their requests"
    view = views[number - 1]
    sent = console_board._sent_words(view)
    if sent == "Sent date not known" and view.get("stage") in console_board.STAGE_WORDS:
        sent = console_board._stage_words(view)
    return sent if len(views) == 1 else "Request %d · %s" % (number, sent)


def can_save(server):
    """False exactly when admin_panel refuses POST /manual-event (read_only_export): a pinned export console started
    without --manual-events. The form is then not offered, so nobody types a note that cannot be kept."""
    return getattr(server, "pinner", None) is None or bool(getattr(server, "manual_events_dir", None))


def render_form(agency, request, name, actor, hidden, back, which="One of their requests"):
    """Plain words first (AGE-3184): what the form is for, who it is about, three fields and one Save button.
    which names the request as the agency page does; its code, the agency key, the attribution note and the field
    for replacing an earlier note sit in collapsed boxes.
    hidden None (this console cannot save notes) shows why and one way back instead of the form."""
    kinds = "".join('<option value="%s">%s</option>' % (esc(k), esc(KIND_WORDS[k])) for k in TYPES)
    body = ["<h1>Add a call or note</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE),
            '<p class="for"><strong>%s</strong> · %s</p>' % (esc(name), esc(which))]
    tech = ["<p>Agency %s; request %s.</p>" % (esc(agency), esc(request))]
    if hidden is None:
        body.append('<section class="task"><h2>Notes cannot be saved here yet</h2><p>This console has no place to keep '
                    'notes. Ask the operator to turn notes on.</p><a class="task-primary" href="%s">Back to the agency</a>'
                    "</section>" % esc(back))
        tech.append("<p>This pinned export console was started without --manual-events DIR, so a save would be refused "
                    "(read_only_export).</p>")
    else:
        body += ['<form method="post" action="/manual-event" class="note-form">',
                 "".join('<input type="hidden" name="%s" value="%s">' % (k, esc(v)) for k, v in hidden.items()),
                 '<label>What happened <select name="type">%s</select></label>' % kinds,
                 '<label>When <input type="date" name="date" required></label>',
                 '<label>What was said or found <input name="summary" maxlength="2000" required></label>',
                 '<details class="tech"><summary>Replace an earlier note</summary><label>Id of the note it replaces, from '
                 "the agency page's details (leave empty for a new note) <input name=\"corrects\" maxlength=\"128\"></label>"
                 "</details>",
                 '<button class="task-primary">Save note</button></form>',
                 '<p><a href="%s">Cancel</a></p>' % esc(back)]
        tech.append("<p>Saved as %s: the name this console was started with (local attribution, not authenticated "
                    "identity).</p>" % esc(actor))
    body.append(_tech(tech))
    return _page("Add a call or note", body)


def render_saved(event_id, location):
    """The hosted console's answer after a save: the note is in its own journal and shows after the next update."""
    body = ["<h1>Note saved</h1>", '<p class="purpose">It shows on the agency page after the next update. Nothing is sent.</p>',
            '<a class="task-primary" href="%s">Back to the agency</a>' % esc(location),
            _tech(["<p>Recorded (event %s). It appears on the agency timeline after the next data refresh.</p>" % esc(event_id)])]
    return _page("Note saved", body)


def _page(title, body):
    """Task shell; the data-age stamp of a pinned export lands in the folded Run details box, not above the task."""
    from . import console_layout
    return (console_layout.start(title, "Agencies", page_style=STYLE, task=True) + "\n".join(body) +
            console_layout.run_details("<p>Notes go to a private notes file of their own. Saving one sends nothing.</p>") +
            console_layout.END)


def serve(handler):
    parts = urllib.parse.urlsplit(handler.path)
    if parts.path != "/manual-event":
        return False
    try:
        args = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        _require(set(args) == {"agency", "request"} and all(len(v) == 1 for v in args.values()))
        agency, request = args["agency"][0], args["request"][0]
        options = handler.options
        ident = secrets.token_hex(16)
        signed = ticket(options["project"], options["run_id"], agency, request, handler.server.manual_event_key, ident)
        back = "/agency?" + urllib.parse.urlencode({"agency": agency})
        hidden = dict(csrf_token=handler.server.csrf_token, id=ident, ticket=signed) if can_save(handler.server) else None
        handler._send(200, render_form(agency, request, _agency_name(options, agency, request), handler.server.actor,
                                       hidden, back, _request_words(options, agency, request)))
    except ManualError as error:
        handler._fail(error.status)
    except (OSError, ValueError, aq.ApprovalQueueError):
        handler._fail(503)
    return True


def post(handler, fields):
    try:
        options = handler.options
        event = append(options["project"], options["run_id"], handler.server.actor, handler.server.manual_event_key, fields,
                       manual_events_dir=getattr(handler.server, "manual_events_dir", None))
        # Refresh only the derived timeline, never the tracker or coordinator ledger.
        if getattr(handler.server, "manual_events_dir", None) is None:
            tl.write_run_timeline(options["project"], options["run_id"])
        location = "/agency?" + urllib.parse.urlencode({"agency": event["agency_id"]})
        if getattr(handler.server, "manual_events_dir", None) is not None:
            handler._send(200, render_saved(event["event_id"], location))
        else:
            handler._send(303, "", location=location)
    except ManualError as error:
        handler._fail(error.status)
    except (OSError, ValueError, aq.ApprovalQueueError):
        handler._fail(503)
