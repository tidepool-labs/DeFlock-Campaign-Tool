"""Console page for redaction sign-off (DF2007-08, CON-REDACT-1): ``records panel --flock-store STORE``, ``GET /redactions``.

Lists each proposal ``tools/flock_redact.py propose`` made that has no SIGNOFF.json: agency, document hash prefix, the proposal
and the exact text ``flock_redact payload`` prints (the one a reviewer signs). ``POST /redactions/signoff`` (a pasted detached SSH
signature) only appends a ``redaction_signoff`` entry to the console decision journal; ``flock_redact.py signoff-apply
--decisions DIR`` later replays it through the one existing signoff function. Success here means "submitted, awaiting
signoff-apply", never "signed". STORE is read-only to the console: nothing in it is created, locked, repaired or written, no
original is opened and no derivative is built. No signature is verified here.
"""
import hmac
import importlib.util
import json
import os
import stat
import urllib.parse
from pathlib import Path

from . import console_layout
from .outcomes.reading import esc

ACTION, ROUTE = "redaction_signoff", "/redactions/signoff"
FIELDS = {"csrf_token", "slug", "sha", "proposal_sha256", "signature"}
REFUSED = "This copy of the console cannot take a signature. Nothing was saved."
NOTE = ("Your pasted signature is saved here. It is checked later, when the team applies it; until then the proposal "
        "is unsigned. Signing does not approve anything for publication. Nothing is sent or published.")
# AGE-3184 census 12-16: NOTE named the tool ("when an operator runs `flock_redact.py signoff-apply`") and said
# "Eligibility is not publication approval". The tool name stays for checking, folded.
TOOL_NOTE = "The team applies signatures with flock_redact.py signoff-apply."
# Plain words (AGE-3184): what this page is for and what each proposal would cover. Codes, document ids, byte offsets
# and the tool names above stay under Technical details; the exact text to sign stays byte for byte in its own box.
PURPOSE = ("Private details we found in documents from agencies, and what we would cover up. Your signature confirms "
           "the list. Signing does not publish or send anything.")
KINDS = {"email": ("email address", "email addresses"), "phone": ("phone number", "phone numbers"),
         "plate": ("license plate", "license plates")}
PLAIN_NOTE = ("The check finds email addresses, phone numbers and license plates only. Names, home addresses and words "
              "in pictures still need a person to read the original.")
LAST = {"SIGNATURE_REFUSED": "Your last signature did not match this text. Sign it again.",
        "STALE_PROPOSAL": "This list changed after your last signature. Check it and sign again.",
        "SIGNOFF_CONFLICT": "A different signature was already saved for this list. The team checks it."}
STYLE = """
.redaction{border-top:1px solid var(--line);padding:.25rem 0 1rem}.redaction form{display:grid;gap:.4rem;margin-top:1rem}
.redaction button{width:100%}.redaction pre{font-size:.85rem;background:var(--paper);border-radius:.5rem;padding:.75rem;
white-space:pre-wrap;overflow-wrap:anywhere}.tech{font-size:.9rem;color:var(--muted)}
"""
_TOOL = []


def tool():
    """tools/flock_redact.py, loaded once from the repository (ValueError(redact_tool_unavailable) when absent)."""
    if not _TOOL:
        path = Path(__file__).resolve().parents[2] / "tools" / "flock_redact.py"
        try:
            spec = importlib.util.spec_from_file_location("_console_flock_redact", path)
            module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
            spec.loader.exec_module(module)  # type: ignore[union-attr]
        except (OSError, ImportError, AttributeError, SyntaxError):
            raise ValueError("redact_tool_unavailable") from None
        _TOOL.append(module)
    return _TOOL[0]


def check_store(store, *others):
    """The real STORE path, or ValueError(flock_store_invalid): absolute, link-free, owner-only 0700, outside the repository
    and disjoint from every console write location. Never creates or changes anything."""
    try:
        real = os.path.realpath(store)
        info = os.lstat(real)
        repo = os.path.realpath(Path(__file__).resolve().parents[2])
        if not (isinstance(store, str) and os.path.isabs(store) and real == store and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700
                and not (real == repo or real.startswith(repo + os.sep) or repo.startswith(real + os.sep))):
            raise ValueError
        for other in others:
            if other is not None:
                other = os.path.realpath(other)
                if other == real or other.startswith(real + os.sep) or real.startswith(other + os.sep):
                    raise ValueError
    except (ValueError, OSError, TypeError):
        raise ValueError("flock_store_invalid") from None
    return real


def _private_chain(store, folder):
    path = folder
    while True:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("proposal_unsafe")
        if str(path) == str(store):
            return
        path = path.parent


def _read_capped(path, cap):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("proposal_unsafe")
        chunks, size = [], 0
        while size <= cap:
            block = os.read(fd, min(1 << 20, cap + 1 - size))
            if not block:
                break
            chunks.append(block)
            size += len(block)
    finally:
        os.close(fd)
    if size > cap:
        raise ValueError("proposal_oversized")
    return b"".join(chunks)


def _pairs(items):
    out = {}
    for key, value in items:
        if key in out:
            raise ValueError("duplicate_key")
        out[key] = value
    return out


def read_proposal(store, slug, sha):
    """-> row dict of one unsigned, valid proposal; ValueError(code) when it is signed, unsafe or malformed. Read-only."""
    from . import admin_panel
    t = tool()
    folder = t.record.record_dir(Path(store), slug, sha)
    _private_chain(Path(store), folder)
    if os.path.lexists(folder / "SIGNOFF.json"):  # any entry, a dangling link included, closes the proposal
        raise ValueError("signed")
    raw = _read_capped(folder / "PROPOSAL.json", admin_panel.MAX_JSON)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        rule = json.loads((t.REPO / "schemas" / "redaction-proposal-v1.json").read_text())
        if (not t.record._valid(value, rule) or value["source_sha256"] != sha or value["document_id"] != sha
                or value["redaction_required"] != bool(value["proposed"]) or t.encode(value) != raw
                or t.record.privacy.categories(value["not_detected_note"])
                or any(i["category"] not in {n for n, _ in t.record.privacy.PATTERNS} for i in value["proposed"])):
            raise ValueError
        text = t.payload(raw, sha).decode("utf-8")
    except (ValueError, UnicodeError, KeyError, TypeError, OSError):
        raise ValueError("proposal_invalid") from None
    return {"agency": slug, "sha": sha, "prefix": sha[:12], "required": value["redaction_required"], "proposed": value["proposed"],
            "note": value["not_detected_note"], "payload": text, "digest": t.digest(raw)}


def load(store):
    """-> {state: ok|unavailable, code, rows (unsigned proposals), refused (unsafe), overflow}. Read-only; never a silent empty list."""
    from . import admin_panel
    try:
        tool()
        _private_chain(Path(store), Path(store))  # a store that moved or lost its mode is unavailable, never an empty list
        agencies = Path(store) / "agencies"
        names = sorted(e.name for e in os.scandir(agencies) if e.is_dir(follow_symlinks=False)) if os.path.lexists(agencies) else []
        rows, refused, overflow = [], 0, False
        for slug in names:
            folder = agencies / slug / "redaction"
            if not os.path.lexists(folder):
                continue
            for entry in sorted(os.scandir(folder), key=lambda e: e.name):
                if not (tool().HEX64.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)):
                    refused += 1
                    continue
                try:
                    row = read_proposal(store, slug, entry.name)
                except ValueError as error:
                    if str(error) != "signed":
                        refused += 1
                    continue
                if len(rows) >= admin_panel.ROW_LIMIT:
                    overflow = True
                else:
                    rows.append(row)
    except (OSError, ValueError):
        return {"state": "unavailable", "code": "flock_store_unavailable"}
    return {"state": "ok", "rows": rows, "refused": refused, "overflow": overflow}


def pending(handler, store):
    """({(target_id, proposal digest)} journaled for this store and not yet receipted, {entry_id: outcome});
    ValueError(redaction_pending_unreadable) when the journal or receipts cannot be read."""
    from . import console_journal as cj
    t = tool()
    try:
        sid, done = t.store_id(store), t.read_receipts(handler.server.decisions_dir)
        held, last = set(), {}
        for e in cj.read(handler.server.decisions_dir):
            if e.get("action") != ACTION or e.get("source_project_id") != handler.pin.source_project_id:
                continue
            try:
                entry_store, _ = t.entry_signature(e)
            except ValueError:
                continue
            if entry_store != sid:
                continue
            if e["entry_id"] in done:
                last[(e["target_id"], e["revision_seen"])] = done[e["entry_id"]]
            else:
                held.add((e["target_id"], e["revision_seen"]))
        return held, last
    except (cj.JournalError, OSError, ValueError, KeyError):
        raise ValueError("redaction_pending_unreadable") from None


def _count(n, one, many):
    return "%d %s" % (n, one if n == 1 else many)


def _key(row):
    return (row["agency"] + ":" + row["sha"], row["digest"])


def _covers(row):
    """What the proposal would cover, in words: "We would cover 2 email addresses and 1 phone number." """
    if not row["proposed"]:
        return "The check found no email addresses, phone numbers or license plates."
    counts = {}
    for p in row["proposed"]:
        counts[p["category"]] = counts.get(p["category"], 0) + 1
    parts = [_count(n, *KINDS.get(c, (console_layout.words(c).lower(),) * 2)) for c, n in counts.items()]
    return "We would cover %s." % (parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1])


def _note(row):
    """The proposal's fixed caveat in plain words; any other caveat is shown as written."""
    try:
        known = getattr(tool(), "NOTE", None)
    except ValueError:
        known = None
    return PLAIN_NOTE if row["note"] == known else row["note"]


def _task(doc, token, held):
    """The one thing to know: how many documents wait for G's signature, and one button to the first. A list cut
    short (a document that could not be opened, or more waiting than shown) never reads as nothing waiting."""
    rows, refused, overflow = doc["rows"], doc["refused"], doc["overflow"]
    waiting = [n for n, row in enumerate(rows, 1) if _key(row) not in held]
    button = ""
    if token is None:
        head = "Read-only copy"
        if rows:
            text = "%s waiting%s. You cannot sign on this copy." % (
                _count(len(rows), "document", "documents"), ", and more not shown here" if refused or overflow else "")
        elif refused:
            text = "%s could not be opened, so we cannot tell if %s waiting. You cannot sign on this copy." % (
                _count(refused, "document", "documents"), "it is" if refused == 1 else "they are")
        else:
            text = "Nothing is waiting."
    elif not waiting and (refused or overflow):
        saved = ("Your signature is saved for %s. " % _count(len(rows), "document", "documents")) if rows else ""
        if overflow:
            head = "More waiting"
            text = saved + "More documents are waiting. They show here once the team checks your signatures."
        else:
            head = "Could not open everything"
            text = saved + "%s could not be opened, so we cannot tell if %s your signature. The team checks %s." % (
                _count(refused, "document", "documents"), "it needs" if refused == 1 else "they need",
                "it" if refused == 1 else "them")
    elif not waiting:
        head = "Nothing to sign"
        text = ("Your signature is saved for %s. It counts once the team checks it."
                % _count(len(rows), "document", "documents") if rows else "No redactions are waiting for you.")
    else:
        head = _count(len(waiting), "document", "documents") + " to sign"
        text = "Check what we would cover, then sign."
        button = '<a class="task-primary" href="#redaction-%d">%s</a>' % (
            waiting[0], "Check it" if len(waiting) == 1 else "Check the first one")
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(head), esc(text), button)


def _forms(token, row, number):
    hidden = "".join('<input type="hidden" name="%s" value="%s">' % (k, esc(v)) for k, v in
                     (("csrf_token", token), ("slug", row["agency"]), ("sha", row["sha"]), ("proposal_sha256", row["digest"])))
    return ('<form method="post" action="%s">%s<label for="sig-%d">Sign the text above, then paste your signature here'
            '</label><textarea id="sig-%d" name="signature" rows="8" required></textarea><button type="submit">Sign'
            '</button></form>' % (ROUTE, hidden, number, number))


def _tech(row, outcome):
    spans = "".join("<li>%s: line %d, byte offset %d, %d bytes</li>" % (
        esc(p["category"]), p["locator"]["line"], p["locator"]["offset"], p["locator"]["length"]) for p in row["proposed"])
    facts = (("Agency", row["agency"]), ("Document", row["sha"]), ("Redaction required", "yes" if row["required"] else "no"),
             ("Proposal", row["digest"])) + ((("Last sign-off outcome", outcome),) if outcome else ())
    return ('<details class="tech"><summary>Technical details</summary><dl>%s</dl>%s<p>%s</p></details>' % (
        "".join("<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v)) for k, v in facts),
        "<ul>%s</ul>" % spans if spans else "<p>None proposed.</p>", esc(row["note"])))


def _item(row, number, token, held, last):
    key = _key(row)
    out = ['<section class="redaction" id="redaction-%d"><h2>Document %d from %s</h2><p>%s</p><p>%s</p>' % (
        number, number, esc(console_layout.words(row["agency"])), esc(_covers(row)), esc(_note(row)))]
    if key in held:
        out.append('<p role="status">Your signature is saved. It counts once the team checks it.</p>')
    elif key in last:
        out.append('<p class="diag" role="status">%s</p>' % esc(LAST.get(last[key], "Your last signature could not be used. Sign it again.")))
    out.append('<details class="tech sign"><summary>Text to sign</summary><pre>%s</pre></details>' % esc(row["payload"]))
    if key not in held and token is not None:
        out.append(_forms(token, row, number))
    out.append(_tech(row, None if key in held else last.get(key)))
    return "".join(out) + "</section>"


def render_body(doc, token, held=frozenset(), last=None):
    out = ["<h1>Redactions to sign</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE)]
    if doc is None:
        out.append('<section class="task"><h2>Not turned on</h2><p>This console is not set up to show redactions.</p>'
                   '</section><details class="tech"><summary>Technical details</summary><p>Redaction sign-off needs '
                   "configuration: start the console with --flock-store STORE.</p></details>")
        return "".join(out)
    if doc["state"] != "ok":
        out.append('<p class="diag" role="status">We could not load the redactions waiting for you. This does not mean '
                   "there are none.</p>")
        out.append('<details class="tech"><summary>Technical details</summary><p>Redaction sign-off: unavailable (%s). '
                   "Nothing is listed; this is not an empty list.</p></details>" % esc(doc["code"]))
        return "".join(out)
    out.append(_task(doc, token, held))
    # The task box already says why the list is short when there is nothing to sign on it; say it once.
    waiting = token is not None and any(_key(r) not in held for r in doc["rows"])
    told_refused = not doc["rows"] if token is None else not waiting and not doc["overflow"]
    if doc["refused"] and not told_refused:
        out.append('<p class="diag" role="status">%s could not be opened. The team checks %s.</p>' % (
            _count(doc["refused"], *(("more document", "more documents") if doc["rows"] else ("document", "documents"))),
            "it" if doc["refused"] == 1 else "them"))
    if doc["overflow"] and (waiting or token is None):
        out.append('<p class="diag" role="status">More documents are waiting than are shown here.%s</p>'
                   % (" Sign these first." if waiting else ""))
    out += [_item(r, n, token, held, last or {}) for n, r in enumerate(doc["rows"], 1)]
    return "".join(out)


def render_page(doc, token, held=frozenset(), last=None):
    return (console_layout.start("Redactions to sign", page_style=STYLE, task=True) +
            render_body(doc, token, held, last) + console_layout.run_details(
                "<p>%s</p><details class=\"tech\"><summary>Technical details</summary><p>%s</p></details>" % (
                    esc(NOTE), esc(TOOL_NOTE))) +
            console_layout.END + "\n")


def serve(handler):
    path = urllib.parse.urlsplit(handler.path)
    if path.path != "/redactions":
        return False
    if path.query:
        handler._fail(400)
        return True
    store = getattr(handler.server, "flock_store", None)
    if store is None:
        handler._send(200, render_page(None, None))
        return True
    form_ok = handler.pin is not None and handler.server.decisions_dir is not None
    doc, held, last, token = load(store), frozenset(), {}, handler.csrf_token() if form_ok else None
    if form_ok:
        try:
            held, last = pending(handler, store)
        except ValueError:
            doc, token = {"state": "unavailable", "code": "redaction_pending_unreadable"}, None
    handler._send(200, render_page(doc, token, held, last))
    return True


def post(handler):
    """POST /redactions/signoff: journal one pasted signature for the proposal the person saw. True when the path is ours."""
    if handler.path != ROUTE:
        return False
    from . import console_journal, console_origin
    if not console_origin.request_ok(handler, post=True):
        handler._fail(403)
        return True
    store = getattr(handler.server, "flock_store", None)
    if handler.pin is None or handler.server.decisions_dir is None or store is None:
        handler._fail(503, REFUSED)
        return True
    fields = handler._body()
    if isinstance(fields, int):
        handler._fail(fields)
        return True
    if set(fields) != FIELDS:
        handler._fail(400)
        return True
    if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), handler.server.csrf_token.encode("ascii")):
        handler._fail(403)
        return True
    try:
        t = tool()
        slug, sha, digest = fields["slug"], fields["sha"], fields["proposal_sha256"]
        signature = t.signature_text(fields["signature"].encode("utf-8"))
        if not (t.HEX64.fullmatch(sha) and t.HEX64.fullmatch(digest)):
            raise ValueError("bad")
        t.record.record_dir(Path(store), slug, sha)
    except ValueError as error:
        handler._fail(503 if str(error) == "redact_tool_unavailable" else 400)
        return True
    try:  # the proposal is read again now: the page the person saw must still be current and unsigned
        row = read_proposal(store, slug, sha)
    except FileNotFoundError:
        handler._fail(409)
        return True
    except (OSError, ValueError) as error:
        handler._fail(409 if str(error) == "signed" else 503)
        return True
    if row["digest"] != digest:
        handler._fail(409)
        return True
    try:
        held, _ = pending(handler, store)
    except ValueError:
        handler._fail(503)
        return True
    if (slug + ":" + sha, digest) in held:
        handler._fail(409)
        return True
    value = console_journal._canon({"store_id": t.store_id(store), "signature": signature})
    if console_journal.redaction_signoff(handler, slug + ":" + sha, digest, value):
        handler._send(303, "", location="/redactions")
    return True
