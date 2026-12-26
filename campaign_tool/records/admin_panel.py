"""Private local records console: its command line, its server and the approval forms. Nothing here publishes, sends or
runs anything.

The pages are in the console_* modules; see docs/RECORDS-ADMIN-PANEL.md. Stdlib only, loopback only.
"""
import argparse
import hmac
import http.server
import os
import re
import secrets
import shutil
import socket
import sys
import time
import urllib.parse
from datetime import date, datetime, timezone

from . import approval_queue, console_findings, console_manual_events, console_ocr, console_oversight, console_packets, console_redactions, draft_templates
from . import ask_gate, console_origin
from . import console_access, console_export, console_journal, console_layout, console_review, console_snapshot
from . import console_data_age, console_pages, console_phone, letter_send
from .outcomes import unmatched
from .outcomes.reading import esc

RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DRAFT_ID = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"0|[1-9][0-9]{0,19}")  # canonical ASCII decimal; parsed only after this bound
MAX_JSON = 8 * 1024 * 1024
MAX_BODY = 256 * 1024
ROW_LIMIT = 500
SOCKET_TIMEOUT = 10
DEFAULT_TIMERS = ("records-run.timer",)
RETURNS = ("/", "/dashboard", "/next-steps")  # the only places a decision may send the browser back to
MISSING_CSRF = "The form expired; reload the page and try again."
# AGE-3184 P0 (G 12-16 13:03/14:07): a console restart gives forms a new token, so a review page opened before it
# came back as a bare 403 and lost G's typed letter. Origin and sign-in already passed; show the page again, text kept.
STALE_FORM = "The console was updated while this page was open. Your text is still below; press the button again"
EMPTY_FIELD = {"approve": "Paste your signature", "reject": "Say why you are turning it down",
               "edit": "The edited text is empty"}
# Error pages in plain words (AGE-3184, G 12-12: system messages too). A heading says what happened, one short
# paragraph says what to do; an internal code is never the heading and sits only in a closed Technical details box.
REASONS = {400: "Something was missing", 403: "Not allowed", 404: "Not found", 405: "This page cannot do that",
           408: "That took too long", 409: "Not possible right now", 411: "Something was missing",
           413: "Too long", 415: "Could not read that", 503: "Not available right now"}
NOTHING = "Nothing was saved or decided."
DETAIL = {  # one plain sentence per refusal: what happened and what to do (S2-03 beyond the review page)
    "ask_review_required": "This letter's checks are not all clear yet, so it cannot be approved. Open the draft and "
                           "read its checks. Nothing was approved.",
    400: "The link or form was missing something, or had something we could not read. " + NOTHING + " Go back and try "
         "again.",
    403: "The console turned this down. " + NOTHING + " Reload the page and try again. If it keeps happening, open the "
         "console from its usual address.",
    404: "That page or item does not exist. A newer one may have replaced it. Go back to Home.",
    405: "This page cannot do what was asked. " + NOTHING,
    408: "The page took too long to send. " + NOTHING + " Try again.",
    409: "This item changed, or is not ready for that step. " + NOTHING + " Reload the page to see where it stands.",
    411: "The form arrived incomplete. " + NOTHING + " Reload the page and try again.",
    413: "The text was too long. " + NOTHING + " Shorten it and try again.",
    415: "We could not read what was sent. " + NOTHING + " Reload the page and try again.",
    503: "Something this page needs could not be read, or this copy of the console only shows records. " + NOTHING
         + " Try again in a few minutes. If it keeps happening, ask the team to check it.",
    "read_only_export": "This copy of the console only shows the records. It cannot save decisions. " + NOTHING,
    "export_unavailable": "The records this console reads are not available right now. " + NOTHING + " Try again in a "
                          "few minutes.",
    "journal_unavailable": "The place where your decisions are saved is not available right now. " + NOTHING
                           + " Try again in a few minutes. If it keeps happening, ask the team to check it.",
}
TITLES = {  # headings for the codes some refusals pass; any other code falls back to the status heading
    "ask_review_required": "Approval on hold", "read_only_export": "View only", "export_unavailable":
    "Records not available", "journal_unavailable": "Cannot save right now", "approve_unsaved_text":
    "Save your edit first", "approve_edit_pending": "Your edit is still being applied", "phone_mismatch":
    "Phone approval did not match", "phone_expired": "Phone approval expired", "phone_replay":
    "Phone approval already recorded",
}
CODE = re.compile(r"[a-z]+(?:_[a-z0-9]+)+")
STYLE = console_layout.STYLE


class PanelError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _load_disk(path):
    """{total, free} in bytes, or None when it cannot be read. For the System health page."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total": usage.total, "free": usage.free}


def parse_as_of(value):
    """Aware UTC instant for a fixed deadline/health clock; None means capture now once."""
    if value is None:
        return datetime.now(timezone.utc)
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise PanelError("as_of_invalid") from None
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def check_run_id(run_id):
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id in (".", ".."):
        raise PanelError("run_id_invalid")
    return run_id


def _check_stale_hours(value):
    if type(value) is not int or not 1 <= value <= console_data_age.MAX_STALE_HOURS:
        raise PanelError("stale_hours_invalid")


# ---- rendering ---------------------------------------------------------------------------------------


def _form(action, token, ident, label, field_html, button, back=None):
    ret = '<input type="hidden" name="return" value="%s">' % esc(back) if back else ""
    return ('<form method="post" action="%s"><input type="hidden" name="csrf_token" value="%s">'
            '<input type="hidden" name="id" value="%s">%s%s<button type="submit">%s</button></form>'
            % (esc(action), esc(token), esc(ident), ret, field_html, esc(button)))


def revision_field(row):
    """Edit forms carry the revision of the same row whose body they display; a stale save is refused (409)."""
    return '<input type="hidden" name="expected_revision" value="%d">' % row["revision"]


# ---- server ------------------------------------------------------------------------------------------

def check_actor(actor):
    if not (isinstance(actor, str) and actor.strip() and len(actor) <= 80
            and not any(ord(c) < 32 or ord(c) == 127 for c in actor)):
        raise PanelError("actor_invalid")
    return actor


ACCESS_REFUSED = "Sign in to decide"
DETAIL[ACCESS_REFUSED] = ("Decisions here need your console sign-in. Nothing was saved or decided. Open the console from "
                          "its usual address, sign in, then try again.")
SIGN_IN_UNCHECKED = "Cannot check your sign-in"


def access_actor(email):
    """The actor label of a decision taken with a verified Access identity (DFB-11)."""
    return "%s via Access" % email


ROUTES = {"/approvals/approve": ("approve", ("csrf_token", "id", "signature", "body", "expected_revision")),
          "/approvals/reject": ("reject", ("csrf_token", "id", "reason")),
          "/approvals/edit": ("edit", ("csrf_token", "id", "body", "expected_revision"))}
RELINK_PATH = "/message-links/relink"
# The two taps of the button go through the checks of "Approve this letter" and carry its fields; Send has these on top.
LETTER_TAPS = {"/review/send": ("letter", "mode", "seen", "mail"), "/review/cancel-send": ("seen",)}
SECURITY = (("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "same-origin"),
            ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                        "base-uri 'none'; frame-ancestors 'none'"))


def after_approve(row, ident):
    """Where the browser goes once an approval is saved. AGE-3184 one journey (G 12-14: "After I approve a message, it
    should go away and show me the next thing to do"): a letter goes on to Approve, which says what happened to it and
    shows the next letter. Anything else (a message's request, a next step) stays on its own page."""
    if row is not None and row.get("kind") in ask_gate.MAIL:
        return "/approve?done=" + urllib.parse.quote(ident)
    return "/review?id=" + urllib.parse.quote(ident)


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "RecordsPanel"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    timeout = SOCKET_TIMEOUT
    options = pin = actor = None  # set per request by _begin (actor: by do_POST)
    allow_script = False  # set per request by console_phone.section: that page may load the one same-origin script

    def log_message(self, *args):  # request lines and bodies may carry record text or tokens
        pass

    def _send(self, status, body, location=None):
        if self.pin is not None:  # every export page names its run and export
            body = body.replace("</main>", '<footer class="muted"><p>Run %s, export %s, exported %s.</p></footer></main>' % (
                esc(self.pin.run_id), esc(self.pin.name), esc(self.pin.exported_at)), 1)
        # Options are set only after admission. An unadmitted request never reads reports.
        options = self.options or {}
        body = console_data_age.insert(
            body, pin=self.pin, now=parse_as_of(options.get("as_of")) if self.pin is not None else None,
            report_path=options.get("run_report_path"), stale_hours=getattr(self.server, "stale_hours"))
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in SECURITY:
            if k == "Content-Security-Policy" and self.allow_script:  # the phone tap script (A6)
                v += "; script-src 'self'"
            self.send_header(k, v)
        if location:
            self.send_header("Location", location)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _fail(self, status, text=None, detail=None):
        """Plain error page: the reason, one sentence on what happened and what to do, and a way back. A code passed
        as the reason (e.g. journal_unavailable) is never shown as the heading: it gets its plain heading, or the
        status heading, and stays only in a closed Technical details box for debugging."""
        text = text or REASONS.get(status, "Error")
        detail = detail or DETAIL.get(text) or DETAIL.get(status) or NOTHING
        code = text if CODE.fullmatch(text) else None
        if code:
            text = TITLES.get(code) or REASONS.get(status, "Something went wrong")
        tech = ('<details class="tech"><summary>Technical details</summary><p>Code: %s</p></details>' % esc(code)
                if code else "")
        self._send(status, console_layout.shell(text, "<h1>%s</h1><p>%s</p><p>%s</p>%s" % (
            esc(text), esc(detail), console_layout.overview_link("Back to Home"), tech)))

    def _stale(self, ident, kept=None):
        """409 for an older page. Offer recovered edits outside any form, never on a newer revision."""
        copy = "" if kept is None else ("<p>Your text, not saved (copy it into the newer draft if you still want it):"
                                        "</p><pre>%s</pre>" % esc(kept))
        self._send(409, console_layout.shell("Draft changed", "<h1>Draft changed</h1><p>This draft changed after your "
                   "page was loaded. Your edit was not saved. Reload the draft and make the edit again.</p>" + copy +
                   '<p><a href="/review?id=%s">Reload the draft</a></p>' % esc(urllib.parse.quote(ident))))

    def _stale_form(self, ident, fields, typed, choice=None):
        """A review-page form whose token predates a console restart: the page again with the typed text, unless the
        draft moved past the revision that page showed (then 409 with the text to copy; never re-based on the newer
        revision). Nothing is recorded either way. The page is rendered from the same rows read that was checked, so a
        save by another writer between the check and the page cannot pair the typed text with a newer revision."""
        rows = None
        if "expected_revision" in fields:
            try:
                rows = {r["id"]: r for r in self.options["source"].queue_rows()}
            except (OSError, ValueError, KeyError, TypeError, approval_queue.ApprovalQueueError):
                return self._fail(503, "journal_unavailable")
            row = rows.get(ident)
            if row is None:
                return self._fail(404)
            if not REVISION.fullmatch(fields["expected_revision"]) or row["revision"] != int(fields["expected_revision"]) \
                    or row["status"] != "pending":
                return self._stale(ident, typed[1] if typed else None)
        return console_review.refuse(self, ident, STALE_FORM, typed, choice, rows=rows)

    def _approve_refused(self, code):
        return self._fail(409, code, detail=("Your last edit is still being applied. " if code == "approve_edit_pending"
                                             else "") + "Save your edit and wait for the next records update. Then "
                          "check the draft and approve it. Nothing was approved.")

    def _host_ok(self):
        return console_origin.request_ok(self, post=False)

    def _read_access_ok(self):
        """D2b, with --access-keys: a GET on the public Host also needs an Access token whose claims match AND whose RS256
        signature verifies (``console_access.identity``), so a forged token with copied claims cannot read through a missing
        or misconfigured edge. Loopback reads are unchanged. False: the refusal was sent and nothing was read."""
        if self.server.access_keys is None or self.headers.get_all("Host") != [self.server.public_pair[0]]:
            return True
        try:
            who = console_access.identity(self.headers, self.server.access_cfg, self.server.access_keys,
                                          self.server.access_clock())
        except ValueError:
            self._fail(503, SIGN_IN_UNCHECKED, detail="We could not check your sign-in right now, so nothing was shown. Try again in a few minutes.")
            return False
        if who is None:
            self._fail(403)
            return False
        return True

    def _begin(self):
        """Per-request options: a new dict pinned to one real export, so a swap of `current`
        during the request cannot mix two exports and shared server state is never mutated."""
        self.options, self.pin = self.server.options, None
        pinner = self.server.pinner
        try:
            self.pin = pinner.pin()
        except console_snapshot.SnapshotError:
            self._fail(503, "export_unavailable")
            return False
        source = console_snapshot.SnapshotSource(self.pin)
        if self.server.decisions_dir is not None:  # journal mode: pending decisions are shown over the export
            try:
                source = console_journal.JournalSource(self.pin, console_journal.overlay(self.server.decisions_dir, self.pin))
                source.edit_pending = console_journal.pending_edit_ids(self.server.decisions_dir, self.pin)
                source.journal, source.sending = self.server.decisions_dir, letter_send.mode(self.server.decisions_dir)
            except (console_journal.JournalError, console_snapshot.SnapshotError, approval_queue.ApprovalQueueError,
                    OSError, ValueError, KeyError, TypeError):
                self._fail(503, "journal_unavailable")
                return False
        source.ask_fallback = pinner.last_code is not None
        self.options = {**self.server.options, "project": self.pin.path, "run_id": self.pin.run_id, "source": source}
        return True

    def csrf_token(self):
        """The form token; None (no form is rendered) for a read-only export without a decision journal."""
        return None if self.pin is not None and self.server.decisions_dir is None else self.server.csrf_token

    def do_GET(self):
        if not self._host_ok():
            return self._fail(403)
        if not self._read_access_ok():
            return
        if not self._begin():
            return
        page = console_pages.find(self.path)
        if page is None:
            return self._fail(404)
        page.serve(self)

    def _refuse_method(self):
        self._fail(405)

    def _access_actor(self):
        """DFB-11, with --access-keys: a POST is taken only on the public Host with an Access token whose claims match and
        whose RS256 signature verifies; its email becomes this request's actor. Loopback POSTs are refused (decisions need
        the Access sign-in). False: the refusal was sent and nothing was read or written."""
        if self.headers.get_all("Host") != [self.server.public_pair[0]]:
            self._fail(403, ACCESS_REFUSED)
            return False
        try:
            who = console_access.identity(self.headers, self.server.access_cfg, self.server.access_keys,
                                          self.server.access_clock())
        except ValueError:
            self._fail(503, SIGN_IN_UNCHECKED, detail="We could not check your sign-in right now. " + NOTHING + " Try again in a few minutes.")
            return False
        if who is None:
            self._fail(403, ACCESS_REFUSED)
            return False
        self.actor = access_actor(who)
        return True

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = do_TRACE = do_CONNECT = _refuse_method

    def _body(self):
        """Parsed urlencoded fields, or an HTTP status int on any violation."""
        if self.headers.get("Transfer-Encoding") is not None:
            return 400
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1:
            return 411 if not lengths else 400
        if not (lengths[0].isascii() and lengths[0].isdigit()):
            return 400
        length = int(lengths[0])
        if length > MAX_BODY:
            return 413
        kinds = self.headers.get_all("Content-Type") or []
        if len(kinds) != 1 or kinds[0].split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
            return 415
        try:
            raw = self.rfile.read(length)
        except (socket.timeout, TimeoutError, OSError):
            return 408
        if len(raw) != length:
            return 400
        try:
            pairs = urllib.parse.parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                                           encoding="utf-8", errors="strict")
        except (UnicodeError, ValueError):
            return 400
        fields = dict(pairs)
        if len(fields) != len(pairs) or any("\x00" in v for v in fields.values()):
            return 400
        return fields

    def _post_relink(self):
        """POST /message-links/relink: "This tie is wrong" for one message. It only journals a
        queue-only action; no link is appended and nothing is approved here."""
        fields = self._body()
        if isinstance(fields, int):
            return self._fail(fields)
        if set(fields) != {"csrf_token", "message_sha256", "supersedes"}:
            return self._fail(400)
        if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), self.server.csrf_token.encode("ascii")):
            return self._fail(403)
        sha, supersedes = fields["message_sha256"], fields["supersedes"]
        if not (unmatched.HEX64.fullmatch(sha) and unmatched.HEX64.fullmatch(supersedes)):
            return self._fail(400)
        if console_journal.relink(self, sha, supersedes):
            self._send(200, console_layout.shell("Saved", "<h1>Saved</h1><p>You said this message is under the wrong "
                       "request. A later records update may bring it back to you to choose the right one, or turn "
                       "it down. Nothing has changed yet, and nothing is sent.</p><p>%s</p>" %
                       console_layout.overview_link("Back to Home")))

    def _row(self, ident, *, anew=False):
        """The queue row with what its page says and offers (``letter``); {} for an unknown one. ``anew``: the journal as it is now."""
        source = self.options["source"]
        if anew:
            source.letters = None
        return next((r for r in source.queue_rows() if r["id"] == ident), {})

    def _old_page(self, ident):
        """Asked first wherever another choice on a letter arrives. A choice that the letter's page does not offer now comes from
        a page opened before: it is not taken, and a letter that still waits to go out stays here. True: the answer was sent."""
        try:
            row = self._row(ident)
        except (OSError, ValueError, KeyError, TypeError, approval_queue.ApprovalQueueError):
            return False  # the caller reads the rows too, and answers
        if letter_send.undecided(row):
            return False
        said = row["letter"]["words"]
        if row["letter"]["cancel"]:
            try:
                letter_send.cancel(self.server.decisions_dir, self.pin, self.actor, ident, row["letter"]["cancel"]["seen"])
                said = letter_send.INSTEAD
            except (console_journal.JournalError, OSError) as error:
                if str(error) != "stale_revision":
                    return self._fail(503, "journal_unavailable") or True
                said = self._row(ident, anew=True)["letter"]["words"]  # the sender was faster
        return self._fail(409, "Not saved", detail=said) or True

    def _post_letter(self, ident, revision, body, claims, seen):
        """"Send this letter" or Cancel, after the checks of _post_edit_click. Cancel names the tap that its page showed, Send what the page offers now;
        only the mail check may be an older one, which makes the sender look further back."""
        journal, send = self.server.decisions_dir, self.path == "/review/send"
        try:
            if send:
                row = self._row(ident)
                offer = (row.get("letter") or {}).get("send")
                if (not offer or (row["revision"], row["body"]) != (revision, body) or {**offer, "mail": seen["mail"]} != seen
                        or datetime.fromisoformat(seen["mail"]) > datetime.fromisoformat(offer["mail"])):
                    raise console_journal.JournalError("stale_revision")
                letter_send.press(journal, self.pin, self.actor, ident, revision, {
                    "letter": seen["letter"], "claims": claims, "mode": seen["mode"], "mail": seen["mail"]}, seen=seen["seen"])
            else:
                letter_send.cancel(journal, self.pin, self.actor, ident, seen["seen"])
        except console_journal.JournalError as error:
            if str(error) != "stale_revision":
                return self._fail(503, "journal_unavailable")
            letter = self._row(ident, anew=True).get("letter")
            if letter and letter["words"] and (letter["state"] in letter_send.BUSY or not send):
                return self._fail(409, "Not saved", detail=letter["words"])
            if send and letter_send.limit_reached(journal, self.pin):
                return self._fail(409, "Not saved", detail=letter_send.LIMIT)
            return self._stale(ident)
        except (ValueError, TypeError):  # the mail check: missing, no time, or one without its zone
            return self._fail(400)
        except (OSError, KeyError, approval_queue.ApprovalQueueError):
            return self._fail(503, "journal_unavailable")
        self._send(303, "", location="/review?id=" + ident)  # there it says when it goes, with Cancel right below

    def _post_edit_click(self):
        """One verified click. The Drafts editor can save new text or approve checked text.
        Only the separate letter controls can request or cancel a send."""
        if self.server.decisions_dir is None or self.server.access_keys is None or self.pin is None:
            return self._fail(403, ACCESS_REFUSED)
        try:
            claims = console_access.click_provenance(self.headers, self.server.access_cfg,
                                                      self.server.access_keys, self.server.access_clock())
        except ValueError:
            return self._fail(503, SIGN_IN_UNCHECKED, detail="We could not check your sign-in right now. " + NOTHING + " Try again in a few minutes.")
        if claims is None or self.actor != access_actor(claims["email"]):
            return self._fail(403, ACCESS_REFUSED)
        fields = self._body()
        if isinstance(fields, int):
            return self._fail(fields)
        seen = {name: fields.pop(name, None) for name in LETTER_TAPS.get(self.path, ())}
        # The inline editor also offers the existing signed form under review notes.
        # Only its empty signature field belongs on the click route. Older click
        # forms and both send controls must still match their exact field sets.
        editor = (self.path == "/approvals/edit-click-approve" and fields.get("return") == "review"
                  and fields.get("signature") == "")
        if editor:
            del fields["return"], fields["signature"]
        if set(fields) != {"csrf_token", "id", "body", "expected_revision"}:
            return self._fail(400)
        if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), self.server.csrf_token.encode("ascii")):
            if fields["csrf_token"] and DRAFT_ID.fullmatch(fields["id"]):
                return self._stale_form(fields["id"], fields, ("body", fields["body"].replace("\r\n", "\n")))
            return self._fail(403)
        ident, body, revision = fields["id"], fields["body"].replace("\r\n", "\n"), fields["expected_revision"]
        if not DRAFT_ID.fullmatch(ident) or not REVISION.fullmatch(revision):
            return self._fail(400)
        invalid = not body.strip() or len(body.encode()) > approval_queue.MAX_BODY
        if invalid and not editor:
            return self._fail(400)
        if self.path in LETTER_TAPS:
            return self._post_letter(ident, int(revision), body, claims, seen)
        if self._old_page(ident):
            return
        try:
            rows = {r["id"]: r for r in self.options["source"].queue_rows()}
            row = rows.get(ident)
            if row is None:
                return self._fail(404)
            if row["revision"] != int(revision) or row["status"] != "pending" or row.get("approval_unverified"):
                return self._stale(ident, body if editor else None)
            if row["kind"] != approval_queue.CORRESPONDENCE:
                return self._fail(400)
            if invalid:
                reason = "Enter the letter text" if not body.strip() else "Shorten the letter"
                return console_review.refuse(self, ident, reason, ("body", body), rows=rows)
            changed = body != row["body"]
            if changed and not editor:
                return self._approve_refused("approve_unsaved_text")
            if not ask_gate.eligible(self.options["source"].ask_history(), row):
                if editor:
                    return console_review.refuse(self, ident, "The letter needs a fresh check before approval",
                                                 ("body", body), rows=rows, status=409)
                return self._fail(409, "ask_review_required")
            # A reader cleared the original wording only. Record exactly one
            # decision under the existing lock, never an approval on old text.
            action = "edit" if changed else "edit_click_approve"
            value = body if changed else console_journal._canon({"body": body, "claims": claims})
        except (OSError, ValueError, KeyError, TypeError, console_journal.JournalError, approval_queue.ApprovalQueueError):
            return self._fail(503, "journal_unavailable")
        return self._save_letter(ident, int(revision), action, value, after_approve(row, ident),
                                 body if editor else None)

    def _save_letter(self, ident, revision, action, value, location, kept=None):
        """All letter forms can hold the same revision. Check for a competing choice under the existing lock."""
        try:
            if action == "approve" and console_journal.pending_edit(self.server, ident, pin=self.pin):
                return self._approve_refused("approve_edit_pending")
            console_journal.append(self.server.decisions_dir, self.pin, self.actor, self.path, action,
                                   ident, revision, value,
                                   check=lambda _: not console_journal.waits(self.server.decisions_dir, self.pin, ident))
        except console_journal.JournalError as error:
            if str(error) == "stale_revision":
                if kept is not None:
                    return self._stale(ident, kept)
                return self._fail(409, detail="An earlier choice on this letter is still waiting. This choice was not "
                                  "saved. Check the letter again after the records update.")
            return self._fail(503, "journal_unavailable")
        except (OSError, ValueError, KeyError, TypeError, approval_queue.ApprovalQueueError):
            return self._fail(503, "journal_unavailable")
        self._send(303, "", location=location)

    def do_POST(self):
        if not console_origin.request_ok(self, post=True):
            return self._fail(403)
        self.actor = self.server.actor
        if self.server.access_keys is not None and not self._access_actor():
            return
        if not (self.server.manual_events_dir if self.path == "/manual-event" else self.server.decisions_dir):
            return self._fail(503, "read_only_export")  # no journal: nothing runs before this
        if not self._begin():
            return
        if self.path == "/approvals/edit-click-approve" or self.path in LETTER_TAPS:
            return self._post_edit_click()
        if console_phone.post(self):  # one phone tap (A6): journaled only, verified at decisions-apply
            return
        if console_packets.post(self):
            return
        if console_oversight.post(self):  # Screen F: Undo, OFF and kill only
            return
        if console_ocr.post(self):  # one OCR page: confirm or reject, journaled
            return
        if console_findings.post(self):  # one finding: approve or reject, journaled only
            return
        if console_redactions.post(self):  # one redaction sign-off signature, journaled only
            return
        if self.path == RELINK_PATH:
            return self._post_relink()
        route = ROUTES.get(self.path) or (console_manual_events.ROUTE if self.path == "/manual-event" else None)
        if route is None:
            return self._fail(404)
        fields = self._body()
        if isinstance(fields, int):
            return self._fail(fields)
        action, names = route
        back = fields.pop("return", "/")  # optional; it only chooses the 303 target
        choice = fields.pop("choice", None)  # DFGL-04: only an approve of a message_link row carries it
        if back == "review" and action in ("approve", "reject", "edit") and "csrf_token" not in fields \
                and DRAFT_ID.fullmatch(fields.get("id", "")):
            return console_review.refuse(self, fields["id"], MISSING_CSRF, None, choice)
        # A shared editor posts its optional signature on Save, but Save never approves.
        if action == "edit":
            fields.pop("signature", None)
        versioned_reject = action == "reject" and "expected_revision" in fields
        if versioned_reject:
            names += ("expected_revision",)
        link_approve = action == "approve" and choice is not None
        if link_approve:
            names = names[:3]  # message ties retain their choice-bound form, with no editor
        if set(fields) != set(names):
            return self._fail(400)
        if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), self.server.csrf_token.encode("ascii")):
            if back == "review" and action in ("approve", "reject", "edit") and fields["csrf_token"] \
                    and DRAFT_ID.fullmatch(fields["id"]):
                kept = "reason" if action == "reject" else "body"
                typed = (kept, fields[kept].replace("\r\n", "\n")) if kept in fields else None
                return self._stale_form(fields["id"], fields, typed, choice)
            return self._fail(403)
        if back not in RETURNS and not (back == "review" and action in ("approve", "reject", "edit")):
            return self._fail(400)
        if action == "manual":
            return console_manual_events.post(self, fields)
        ident = fields["id"]
        if not DRAFT_ID.fullmatch(ident):
            return self._fail(400)
        if self._old_page(ident):
            return
        value = fields[names[2]].replace("\r\n", "\n")
        if not value.strip():
            if back == "review":
                return console_review.refuse(self, ident, EMPTY_FIELD[action], (names[2], value), choice)
            return self._fail(400, detail="%s. %s Go back and fill it in." % (EMPTY_FIELD[action], NOTHING))
        try:
            row = next((r for r in self.options["source"].queue_rows() if r["id"] == ident), None)
            if row is not None and row["kind"] == draft_templates.MESSAGE_LINK and action == "approve":
                unmatched.choose(row, choice)  # not among the candidates -> 400 before anything changes
            elif choice is not None:
                return self._fail(400)
        except ValueError:
            return self._fail(400)
        except (approval_queue.ApprovalQueueError, OSError):
            return self._fail(503)
        letter = row is not None and row["kind"] == approval_queue.CORRESPONDENCE
        if versioned_reject and not letter:
            return self._fail(400)
        needs_revision = action == "edit" or versioned_reject or (action == "approve" and not link_approve)
        if needs_revision and not REVISION.fullmatch(fields["expected_revision"]):
            return self._fail(400)
        if action == "approve" and not link_approve:
            if row is None:
                return self._fail(404)
            if row["revision"] != int(fields["expected_revision"]):
                return self._stale(ident)
            if fields["body"].replace("\r\n", "\n") != row["body"].replace("\r\n", "\n"):
                return self._approve_refused("approve_unsaved_text")
            if row.get("edit_pending"):
                return self._approve_refused("approve_edit_pending")
            if (row["kind"] in ask_gate.MAIL and row["status"] == "pending" and not row.get("approval_unverified")
                    and not ask_gate.eligible(self.options["source"].ask_history(), row)):
                return self._fail(409, "ask_review_required")
        review = after_approve(row, ident) if action == "approve" else "/review?id=" + urllib.parse.quote(ident)
        location = review if back == "review" else back
        if letter:
            # Keep the queue's limits on the older forms. A pre-upgrade Turn down form
            # has no revision and can only refer to the original letter.
            if action != "edit" and (row["status"] != "pending" or row.get("approval_unverified")):
                return self._fail(409)
            if ((action == "reject" and len(value) > 2000)
                    or (action == "edit" and len(value.encode()) > approval_queue.MAX_BODY)):
                return self._fail(400)
            if action == "edit" and row["revision"] != int(fields["expected_revision"]):
                return self._stale(ident, value)
            if action == "reject" and row["revision"] != int(fields.get("expected_revision", "0")):
                return self._fail(409, detail="The letter changed. Read it again before turning it down.")
            return self._save_letter(ident, row["revision"], action, value, location,
                                     value if action == "edit" else None)
        # validated against the snapshot and journaled; the next records update applies it
        if console_journal.queue(self, action, ident, value, row, fields.get("expected_revision"), choice):
            self._send(303, "", location=location)


def _access_cfg(public_origin, access_config, access_keys):
    """Both public modes need claims and signature verification, including read-only exports."""
    if public_origin is None:
        if access_config is not None:
            raise PanelError("access_config_unused")
        if access_keys is not None:
            raise PanelError("access_keys_unused")
        return None
    if access_config is None:
        raise PanelError("access_config_required")
    if not isinstance(access_config, dict):
        try:
            access_config = console_access.load_config(access_config)
        except ValueError:
            raise PanelError("access_config_invalid") from None
    if access_keys is None:
        raise PanelError("access_keys_required")
    return access_config


def _check_access_keys(access_keys, access_cfg):
    """Check the file before listening. Requests read it again to pick up a refresh."""
    if access_cfg is None:
        return
    try:
        console_access.load_keys(access_keys)
    except ValueError:
        raise PanelError("access_keys_invalid") from None
    try:
        check_actor(access_actor(access_cfg["email"]))
    except PanelError:
        raise PanelError("access_config_invalid") from None  # the email is too long to label a decision


def _check_backup_alerts_dir(path, *write_locations):
    """The real, existing, absolute, non-symlink backup-alerts directory, or ValueError. Never creates or changes anything."""
    try:
        real = os.path.realpath(path)
        if not (isinstance(path, str) and os.path.isabs(path) and real == path and os.path.isdir(real)):
            raise ValueError
        for other in write_locations:  # read-only input: no enabled console write location may be, hold or sit inside it
            if other is not None:
                other = os.path.realpath(other)
                if os.path.commonpath((other, real)) in (other, real):  # root-safe: "/" + os.sep would be "//"
                    raise ValueError
    except (ValueError, OSError, TypeError):
        raise ValueError("backup_alerts_dir_invalid") from None
    return real


def build_server(export_root, run_id, *, actor, port=0, run_report_path=None, as_of=None,
                 timers=DEFAULT_TIMERS, system=True, public_origin=None,
                 access_config=None, access_clock=None, manual_events_dir=None, meetings_dir=None,
                 decisions_dir=None, access_keys=None, analysis_root=None, flock_store=None, backup_alerts_dir=None,
                 stale_hours=console_data_age.DEFAULT_STALE_HOURS):
    """Unstarted loopback-only server; the caller serves and closes it.

    export_root (DFGL-16A), with run_id "auto", holds the one real export that DIR/current points at, pinned per request.
    decisions_dir (DFGL-16B) journals decisions there; without it every POST is refused.
    A public_origin always requires access_config and an owner-only JWKS file (access_keys).
    Each public GET and every POST needs a verified signature. Only the public Host can POST in this mode.
    The verified email identifies the decision's actor.
    """
    check_run_id(run_id)
    check_actor(actor)
    parse_as_of(as_of)
    _check_stale_hours(stale_hours)
    try:
        console_export._check_dir(export_root)
    except console_export.ExportError:
        raise PanelError("export_mode_invalid") from None
    try:
        if decisions_dir is not None:
            console_journal.check_dir(decisions_dir, export_root)
    except ValueError:
        raise PanelError("decisions_dir_invalid") from None
    if run_id != "auto":
        raise PanelError("export_mode_invalid")
    if type(port) is not int or not 0 <= port <= 65535:
        raise PanelError("port_invalid")
    try:
        public_pair = console_origin.check_public_origin(public_origin) if public_origin is not None else None
    except ValueError:
        raise PanelError("public_origin_invalid") from None
    try:
        manual_events_dir = console_manual_events.check_manual_events_dir(manual_events_dir, export_root)
    except ValueError:
        raise PanelError("manual_events_dir_invalid") from None
    if analysis_root is not None:
        try:  # read-only input: it may overlap no enabled console write location (export, journal, manual events, meetings)
            analysis_root = console_findings.check_root(analysis_root, export_root, decisions_dir, manual_events_dir, meetings_dir)
        except ValueError:
            raise PanelError("analysis_root_invalid") from None
    if flock_store is not None:
        try:  # read-only input: it may not be, hold or sit inside any enabled console write location
            flock_store = console_redactions.check_store(flock_store, export_root, decisions_dir, manual_events_dir, meetings_dir)
        except ValueError:
            raise PanelError("flock_store_invalid") from None
    if backup_alerts_dir is not None:
        try:
            backup_alerts_dir = _check_backup_alerts_dir(backup_alerts_dir, export_root, decisions_dir, manual_events_dir, meetings_dir)
        except ValueError:
            raise PanelError("backup_alerts_dir_invalid") from None
    access_cfg = _access_cfg(public_origin, access_config, access_keys)
    _check_access_keys(access_keys, access_cfg)
    try:  # a journal keeps one form token across restarts (G card 54); otherwise a new one each start
        csrf_token = console_journal.form_token(decisions_dir) if decisions_dir is not None else secrets.token_urlsafe(32)
    except (console_journal.JournalError, OSError):
        raise PanelError("form_token_unusable") from None
    server = http.server.HTTPServer(("127.0.0.1", port), _Handler)
    server.public_pair = public_pair
    server.access_cfg = access_cfg
    server.access_keys = access_keys
    server.access_clock = access_clock or time.time
    server.csrf_token = csrf_token
    server.manual_event_key = secrets.token_urlsafe(32)
    server.actor = actor
    server.manual_events_dir = manual_events_dir
    server.meetings_dir = meetings_dir
    server.options = {"project": os.path.abspath(export_root), "run_id": run_id, "run_report_path": run_report_path,
                      "as_of": as_of, "timers": tuple(timers), "system": system}
    server.pinner = console_snapshot.Pinner(os.path.abspath(export_root))
    setattr(server, "stale_hours", stale_hours)
    server.decisions_dir = decisions_dir
    server.analysis_root = analysis_root
    server.flock_store = flock_store  # its own attribute: not among the options every page gets
    server.backup_alerts_dir = backup_alerts_dir  # likewise: read only by /health, never written
    return server


# ---- command line ------------------------------------------------------------------------------------

class _PanelParser(argparse.ArgumentParser):
    """An option of the console that opened the project folder stops the start first, whatever else is on the line."""

    def parse_known_args(self, args=None, namespace=None):
        args = sys.argv[1:] if args is None else list(args)
        for option in (word.partition("=")[0] for word in args):
            if option in ("--project", "--mail-drafts-config", "--phone-enrol-dir"):
                self.exit(2, "%s: %s is gone: the console only opens an exported copy (--export-root DIR --run-id auto) and "
                             "saves decisions in --decisions-dir J\n" % (self.prog, option))
        return super().parse_known_args(args, namespace)


def panel_parser():
    parser = _PanelParser(
        prog="records panel", description="Private local records dashboard; sends nothing.",
        epilog="Documentation: docs/RECORDS-ADMIN-PANEL.md")
    parser.add_argument("--export-root", metavar="DIR",
                        help="serve the one real export DIR/current points at (use --run-id auto); read-only")
    parser.add_argument("--decisions-dir", metavar="J",
                        help="journal each decision in J (absolute, 0700, outside DIR) for the next apply")
    parser.add_argument("--analysis-root", metavar="ROOT", help="read-only analysis root: adds /findings/review (finding review); never written here")
    parser.add_argument("--flock-store", metavar="STORE", help="read-only private Flock store: adds /redactions (redactions waiting for sign-off); never written here")
    parser.add_argument("--backup-alerts-dir", metavar="DIR", help="read-only host folder into which the unit of the daily backup writes (RUNTIME_DIR/backup): /health shows its last run; never written here")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-report")
    parser.add_argument("--meetings-dir", metavar="DIR", help="read-only campaign directory for calendar meetings")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-origin", metavar="URL", help="one exact HTTPS origin behind validated Access")
    parser.add_argument("--manual-events", metavar="DIR", help="private external manual-event journal directory")
    parser.add_argument("--actor", help="operator label for Reject and Edit (not authenticated identity)")
    parser.add_argument("--timer-unit", action="append", help="systemd user timer to report (repeatable)")
    parser.add_argument("--no-system", action="store_true", help="skip timer and disk checks")
    parser.add_argument("--access-config", metavar="FILE",
                        help="owner-only JSON {aud,email,team_domain}; required with --public-origin")
    parser.add_argument("--access-keys", metavar="FILE",
                        help="owner-only JWKS file required with --public-origin, including read-only exports. "
                             "Every POST and every public GET requires a signature-verified Access token.")
    return parser


def export_root_from_cwd(root, cwd):
    """Resolve a relative export only when it preserves the canonical-path guard."""
    if root is None or os.path.isabs(root):
        return root
    if not root:
        raise PanelError("export_mode_invalid")
    path = os.path.join(cwd, root)
    normalized = os.path.abspath(path)
    if os.path.realpath(path) != normalized:
        raise PanelError("export_mode_invalid")
    return normalized


def main(argv=None):
    args = panel_parser().parse_args(argv)
    timers = tuple(args.timer_unit) if args.timer_unit else DEFAULT_TIMERS
    try:
        args.export_root = export_root_from_cwd(args.export_root, os.getcwd())
        check_run_id(args.run_id)
        if args.export_root is None or args.run_id != "auto":
            raise PanelError("export_mode_invalid")
        try:
            console_manual_events.check_manual_events_dir(args.manual_events, args.export_root)
        except ValueError:
            raise PanelError("manual_events_dir_invalid") from None
        if not args.actor:
            raise PanelError("actor_required")
        if args.public_origin is not None:
            try:
                console_origin.check_public_origin(args.public_origin)
            except ValueError:
                raise PanelError("public_origin_invalid") from None
        access = _access_cfg(args.public_origin, args.access_config, args.access_keys)
        if not 1 <= args.port <= 65535:
            raise PanelError("port_invalid")
        server = build_server(args.export_root, args.run_id, actor=args.actor, port=args.port,
                              run_report_path=args.run_report,
                              timers=timers, system=not args.no_system,
                              public_origin=args.public_origin,
                              access_config=access, manual_events_dir=args.manual_events, meetings_dir=args.meetings_dir,
                              decisions_dir=args.decisions_dir, access_keys=args.access_keys,
                              analysis_root=args.analysis_root, flock_store=args.flock_store,
                              backup_alerts_dir=args.backup_alerts_dir)
    except PanelError as error:
        print(error.code, file=sys.stderr)
        return 2 if error.code.endswith(("_invalid", "_required", "_unused")) else 1
    except OSError:
        print("panel_start_failed", file=sys.stderr)
        return 1
    print(f"Records dashboard on http://127.0.0.1:{server.server_address[1]}/ (loopback only). Nothing is sent."
          + (" Public origin: " + args.public_origin if args.public_origin else ""), flush=True)
    if os.environ.get("INVOCATION_ID"):
        from .golive_adapt_host_console import log_panel_source

        log_panel_source(__spec__)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
