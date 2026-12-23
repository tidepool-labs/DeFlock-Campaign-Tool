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

from . import approval_queue, console_board, console_calendar, console_documents, console_findings, console_holds, console_home, console_jobs, console_manual_events, console_ocr, console_oversight, console_packets, console_redactions, draft_templates, mail_drafts, site_prs
from . import ask_gate, console_origin, console_automation
from . import console_access, console_export, console_journal, console_layout, console_review, console_settings, console_snapshot
from . import console_data_age, console_pages, console_phone, console_phone_enrol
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
ACTION_STATUS = {"unknown_id": 404, "invalid_transition": 409, "approval_required": 403,
                 "invalid_draft": 400, "invalid_actor": 400}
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
UNSYNCED_DETAIL = ("Your change was saved, but the disk did not confirm it, so it could still be lost in a crash. Nothing "
                   "else was done, and nothing went to your Drafts folder. Reload the draft to see where it stands "
                   "before you act on it.")
PLACED_UNSYNCED_DETAIL = ("Your approval was saved. We tried to put the letter in your Drafts folder, but the record of that "
                          "try was not confirmed on disk, so it could still be lost in a crash. Nothing was sent. Reload the "
                          "draft and check your Drafts folder. If we try again later, a letter already there is not added "
                          "twice.")
STYLE = console_layout.STYLE


class PanelError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _diag(code):
    return {"state": "unavailable", "code": code}


def _load_kit(kit_root, day):
    if kit_root is None:
        return {"state": "not_configured"}
    try:
        from .. import kit_track
        return {"state": "ok", "due": kit_track.due(kit_root, as_of=day.isoformat())}
    except (ValueError, OSError, KeyError, TypeError):
        return _diag("kit_unreadable")


def _load_disk(path):
    """{total, free} in bytes, or None when it cannot be read. For the System health page."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total": usage.total, "free": usage.free}


def parse_as_of(value):
    """Aware UTC instant and day for a fixed deadline/health clock; None means capture now once."""
    if value is None:
        now = datetime.now(timezone.utc)
        return now, now.date()
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise PanelError("as_of_invalid") from None
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc), day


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


def _place_after_approve(project, config_path, ident):
    """Draft-only placement of the one approved row. A failure is journaled and shown; it never undoes the approval.
    Returns True when placement journaled its result but the disk did not confirm it (journal_unsynced)."""
    try:
        mail_drafts.place(project, mail_drafts.load_config(config_path), only_id=ident)
    except Exception as error:  # nothing here may break the approval that already happened
        code = error.code if isinstance(error, mail_drafts.MailDraftError) else "placement_failed"
        if code == "journal_unsynced":  # the placement row is committed (not yet durable); a failure row would mislabel it
            return True
        try:
            mail_drafts.record_failure(project, ident, code)
        except Exception:
            pass
    return False


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "RecordsPanel"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    timeout = SOCKET_TIMEOUT
    options = pin = actor = None  # set per request by _begin (actor: by do_POST)
    allow_script = False  # set per request by console_phone.section: that page may load the one same-origin script

    def log_message(self, *args):  # request lines and bodies may carry record text or tokens
        pass

    def _send(self, status, body, location=None, csp=None):
        if self.pin is not None:  # every export page names its run and export
            body = body.replace("</main>", '<footer class="muted"><p>Run %s, export %s, exported %s.</p></footer></main>' % (
                esc(self.pin.run_id), esc(self.pin.name), esc(self.pin.exported_at)), 1)
        # Options are set only after admission. An unadmitted request never reads reports.
        options = self.options or {}
        body = console_data_age.insert(
            body, live=self.options is not None and getattr(self.server, "pinner") is None,
            pin=self.pin, now=parse_as_of(options.get("as_of"))[0] if self.pin is not None else None,
            report_path=options.get("run_report_path"), stale_hours=getattr(self.server, "stale_hours"))
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in SECURITY:
            if k == "Content-Security-Policy" and csp:  # csp: /phone/enrol's own script
                v = csp
            elif k == "Content-Security-Policy" and self.allow_script:  # the phone tap script (A6)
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
        self._send(status, console_layout.shell(text, "<h1>%s</h1><p>%s</p><p><a href=\"/\">Back to Home</a></p>%s" % (
            esc(text), esc(detail), tech)))

    def _stale(self, ident, kept=None):
        """409 for an edit made from an older page: nothing was saved. Only a stale-token form (kept) echoes its text,
        escaped and outside any form, so G can copy it into the newer draft by hand."""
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
        """Per-request options: in export mode a new dict pinned to one real export, so a swap of `current`
        during the request cannot mix two exports and shared server state is never mutated."""
        self.options, self.pin = self.server.options, None
        pinner = self.server.pinner
        if pinner is None:
            return True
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
        if console_packets.serve(self):
            return
        if console_phone_enrol.serve(self):  # A6 enrolment: public key record only, with --phone-enrol-dir
            return
        if console_settings.serve(self):
            return
        if console_jobs.serve(self):
            return
        if console_automation.serve(self):
            return
        if console_home.serve(self):
            return
        if console_phone.serve(self):  # the static "Approve with phone" script (A6)
            return
        if console_review.serve(self):
            return
        if console_manual_events.serve(self):
            return
        if console_ocr.serve(self):  # OCR page confirm / reject
            return
        if console_holds.serve(self):  # held documents, read-only (DF2222-07)
            return
        if console_findings.serve(self):  # finding review (DF2007-06)
            return
        if console_redactions.serve(self):  # redactions waiting for sign-off (DF2007-08)
            return
        if site_prs.serve(self):  # captured site draft PRs, read-only (DF2007-09)
            return
        if console_documents.serve(self):  # Screen C
            return
        if console_board.serve(self):  # Screens A and B
            return
        if console_calendar.serve(self):  # Calendar
            return
        if console_oversight.serve(self):  # Screens E and F
            return
        if console_pages.serve(self):
            return
        if self.path.partition("?")[0] == "/dashboard":  # the old overview page: a saved link or an open form of it
            return self._send(303, "", location="/")
        self._fail(404)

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
        """POST /message-links/relink: "This tie is wrong" for one message. It only queues the replacement decision (live) or
        journals a queue-only action (journal mode); no link is appended and nothing is approved here."""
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
        if self.server.decisions_dir is not None:
            if console_journal.relink(self, sha, supersedes):
                self._send(200, console_layout.shell("Saved", "<h1>Saved</h1><p>You said this message is under the wrong "
                           "request. A later records update may bring it back to you to choose the right one, or turn "
                           "it down. Nothing has changed yet, and nothing is sent.</p><p><a href=\"/\">Back to Home</a></p>"))
            return
        try:
            ident, _ = unmatched.queue_relink(self.server.options["project"], self.options["run_id"], sha, supersedes)
        except ValueError as error:
            return self._fail(409 if str(error) == "message_link_stale" else 400 if str(error) == "message_link_invalid" else 503)
        except (approval_queue.ApprovalQueueError, OSError):
            return self._fail(503)
        self._send(303, "", location="/review?id=" + urllib.parse.quote(ident))

    def _post_edit_click(self):
        """Journal one Access-verified click for Drafts placement only; never send."""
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
        if set(fields) != {"csrf_token", "id", "body", "expected_revision"}:
            return self._fail(400)
        if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), self.server.csrf_token.encode("ascii")):
            if fields["csrf_token"] and DRAFT_ID.fullmatch(fields["id"]):
                return self._stale_form(fields["id"], fields, ("body", fields["body"].replace("\r\n", "\n")))
            return self._fail(403)
        ident, body, revision = fields["id"], fields["body"].replace("\r\n", "\n"), fields["expected_revision"]
        if not DRAFT_ID.fullmatch(ident) or not REVISION.fullmatch(revision) or not body.strip() or len(body.encode()) > approval_queue.MAX_BODY:
            return self._fail(400)
        try:
            row = next((r for r in self.options["source"].queue_rows() if r["id"] == ident), None)
            if row is None:
                return self._fail(404)
            if row["revision"] != int(revision) or row["status"] != "pending" or row.get("approval_unverified"):
                return self._stale(ident)
            if row["kind"] != approval_queue.CORRESPONDENCE:
                return self._fail(400)
            if body != row["body"]:
                return self._approve_refused("approve_unsaved_text")
            if not ask_gate.eligible(self.options["source"].ask_history(), row):
                return self._fail(409, "ask_review_required")
            value = console_journal._canon({"body": body, "claims": claims})
            console_journal.append(self.server.decisions_dir, self.pin, self.actor, self.path, "edit_click_approve",
                                   ident, int(revision), value, guard_queue=True)
        except console_journal.JournalError as error:
            return self._stale(ident) if str(error) == "stale_revision" else self._fail(503, "journal_unavailable")
        except (OSError, ValueError, KeyError, TypeError, approval_queue.ApprovalQueueError):
            return self._fail(503, "journal_unavailable")
        self._send(303, "", location=after_approve(row, ident))

    def do_POST(self):
        if not console_origin.request_ok(self, post=True):
            return self._fail(403)
        self.actor = self.server.actor
        if self.server.access_keys is not None and not self._access_actor():
            return
        if self.server.pinner is not None:
            journal = self.server.decisions_dir is not None
            if (self.path == "/manual-event" and not self.server.manual_events_dir) or (self.path != "/manual-event" and not journal):
                return self._fail(503, "read_only_export")  # no journal: nothing runs before this
        if not self._begin():
            return
        if self.path == "/approvals/edit-click-approve":
            return self._post_edit_click()
        if console_phone.post(self):  # one phone tap (A6): journaled only, verified at decisions-apply
            return
        if console_packets.post(self):
            return
        if console_phone_enrol.post(self):  # stores one public record in --phone-enrol-dir, never journaled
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
        value = fields[names[2]].replace("\r\n", "\n")
        if not value.strip():
            if back == "review":
                return console_review.refuse(self, ident, EMPTY_FIELD[action], (names[2], value), choice)
            return self._fail(400, detail="%s. %s Go back and fill it in." % (EMPTY_FIELD[action], NOTHING))
        link = None
        try:
            row = next((r for r in self.options["source"].queue_rows() if r["id"] == ident), None)
            if row is not None and row["kind"] == draft_templates.MESSAGE_LINK and action == "approve":
                link = unmatched.choose(row, choice)  # not among the candidates -> 400 before anything changes
                supersedes = approval_queue.link_supersedes(row)
                if supersedes is not None and row["status"] == "pending" and self.server.decisions_dir is None:
                    unmatched.require_current(self.server.options["project"], row["item_id"], supersedes, link)  # stale: nothing recorded
            elif choice is not None:
                return self._fail(400)
        except ValueError as error:
            return self._fail(409 if str(error) == "message_link_stale" else 400)
        except (approval_queue.ApprovalQueueError, OSError):
            return self._fail(503)
        if (action == "edit" or (action == "approve" and not link_approve)) and not REVISION.fullmatch(fields["expected_revision"]):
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
        if self.server.decisions_dir is not None:  # journal mode: validated against the snapshot, journaled, never written
            if console_journal.queue(self, action, ident, value, row, fields.get("expected_revision"), choice):
                self._send(303, "", location=review if back == "review" else back)
            return
        project, actor = self.server.options["project"], self.actor or self.server.actor
        hook = False
        try:
            if action == "approve":
                approval_queue.approve(project, ident, {"kind": "ssh", "signature": value}, choice=choice,
                                       **({} if link_approve else {"expected_revision": int(fields["expected_revision"]),
                                                                  "expected_body": fields["body"]}))
                expected = {"approved"}
                hook = True
            elif action == "reject":
                approval_queue.reject(project, ident, actor, value)
                expected = {"rejected"}
            else:
                approval_queue.edit(project, ident, actor, value,
                                    expected_revision=int(fields["expected_revision"]))
                expected = {"pending"}
            rows = {r["id"]: r for r in approval_queue.load_queue(project)}
        except approval_queue.ApprovalQueueError as error:
            if error.code == "approve_unsaved_text":
                return self._approve_refused(error.code)
            if error.code == "stale_revision":
                return self._stale(ident)
            if error.code == approval_queue.UNSYNCED:  # committed but not confirmed on disk: never "nothing was saved"
                return self._fail(503, "Saved, not yet confirmed", detail=UNSYNCED_DETAIL)
            return self._fail(ACTION_STATUS.get(error.code, 503))
        except OSError:
            return self._fail(503)
        if rows.get(ident, {}).get("status") not in expected:  # never claim success from a return value alone
            return self._fail(503)
        if link is not None:
            if rows[ident].get("approved_choice") != link[1]:  # only the choice the signature names is ever linked
                return self._fail(403)
            try:
                unmatched.append_link(project, rows[ident]["item_id"], link[0], link[1], rows[ident]["approved_by"],
                                      supersedes=approval_queue.link_supersedes(rows[ident]))  # only the signed evidence's own fingerprint
            except ValueError as error:
                return self._fail(409 if str(error) in ("message_link_conflict", "message_link_stale") else 503)
            except OSError:
                return self._fail(503)
        if hook and self.server.mail_drafts_config and rows[ident].get("kind") not in draft_templates.NON_MAIL_KINDS:
            if _place_after_approve(project, self.server.mail_drafts_config, ident):  # never a plain success redirect
                return self._fail(503, "Approved. The copy in Drafts is not confirmed yet", detail=PLACED_UNSYNCED_DETAIL)
        self._send(303, "", location=review if back == "review" else back)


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


def build_server(project=None, run_id=None, *, actor, port=0, run_report_path=None, kit_root=None, as_of=None,
                 timers=DEFAULT_TIMERS, system=True, mail_drafts_config=None, public_origin=None,
                 access_config=None, access_clock=None, manual_events_dir=None, meetings_dir=None, export_root=None,
                 decisions_dir=None, access_keys=None, analysis_root=None, flock_store=None, backup_alerts_dir=None,
                 stale_hours=console_data_age.DEFAULT_STALE_HOURS, phone_enrol_dir=None):
    """Unstarted loopback-only server; the caller serves and closes it.

    export_root (DFGL-16A) with run_id "auto" serves the one real export DIR/current points at, pinned per request.
    decisions_dir (DFGL-16B, needs export_root) journals decisions there instead of refusing every POST.
    A public_origin always requires access_config and an owner-only JWKS file (access_keys).
    Each public GET and every POST needs a verified signature. Only the public Host can POST in this mode.
    The verified email identifies the decision's actor.
    """
    check_run_id(run_id)
    check_actor(actor)
    parse_as_of(as_of)
    _check_stale_hours(stale_hours)
    if decisions_dir is not None and export_root is None:
        raise PanelError("journal_needs_export")
    if export_root is not None:
        try:
            console_export._check_dir(export_root)
        except console_export.ExportError:
            raise PanelError("export_mode_invalid") from None
        try:
            if decisions_dir is not None:
                console_journal.check_dir(decisions_dir, export_root)
        except ValueError:
            raise PanelError("decisions_dir_invalid") from None
        if project is not None or run_id != "auto" or mail_drafts_config:
            raise PanelError("export_mode_invalid")
        project = export_root
    elif project is None or run_id == "auto":
        raise PanelError("export_mode_invalid")
    if type(port) is not int or not 0 <= port <= 65535:
        raise PanelError("port_invalid")
    try:
        public_pair = console_origin.check_public_origin(public_origin) if public_origin is not None else None
    except ValueError:
        raise PanelError("public_origin_invalid") from None
    try:
        manual_events_dir = console_manual_events.check_manual_events_dir(manual_events_dir, project)
    except ValueError:
        raise PanelError("manual_events_dir_invalid") from None
    if analysis_root is not None:
        try:  # read-only input: it may overlap no enabled console write location (project, export, journal, manual events, meetings)
            analysis_root = console_findings.check_root(analysis_root, project, export_root, decisions_dir, manual_events_dir, meetings_dir)
        except ValueError:
            raise PanelError("analysis_root_invalid") from None
    if flock_store is not None:
        try:  # read-only input: it may not be, hold or sit inside any enabled console write location
            flock_store = console_redactions.check_store(flock_store, project, export_root, decisions_dir, manual_events_dir, meetings_dir)
        except ValueError:
            raise PanelError("flock_store_invalid") from None
    if backup_alerts_dir is not None:
        try:
            backup_alerts_dir = _check_backup_alerts_dir(backup_alerts_dir, project, export_root, decisions_dir, manual_events_dir, meetings_dir)
        except ValueError:
            raise PanelError("backup_alerts_dir_invalid") from None
    if phone_enrol_dir is not None:  # A6: journal mode only; its own 0700 directory, apart from every other location
        try:
            if decisions_dir is None:
                raise ValueError
            phone_enrol_dir = console_phone_enrol.phone_enrol.check_dir(
                phone_enrol_dir, project, export_root, decisions_dir, manual_events_dir, meetings_dir, analysis_root,
                flock_store, backup_alerts_dir)
        except ValueError:
            raise PanelError("phone_enrol_dir_invalid") from None
    access_cfg = _access_cfg(public_origin, access_config, access_keys)
    _check_access_keys(access_keys, access_cfg)
    try:  # journal mode keeps one form token across restarts (G card 54); otherwise a new one each start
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
    server.mail_drafts_config = mail_drafts_config
    server.meetings_dir = meetings_dir
    server.options = {"project": os.path.abspath(project), "run_id": run_id, "run_report_path": run_report_path,
                      "kit_root": kit_root, "as_of": as_of, "timers": tuple(timers), "system": system,
                      "source": console_snapshot.LiveSource(os.path.abspath(project))}
    server.pinner = console_snapshot.Pinner(os.path.abspath(project)) if export_root is not None else None
    setattr(server, "stale_hours", stale_hours)
    server.decisions_dir = decisions_dir
    server.analysis_root = analysis_root
    server.flock_store = flock_store  # its own attribute: not among the options every page gets
    server.backup_alerts_dir = backup_alerts_dir  # likewise: read only by /health, never written
    server.phone_enrol_dir = phone_enrol_dir  # public enrolment records only; never the export or the journal
    server.phone_enrol_key = secrets.token_bytes(32)  # binds each enrol challenge to this console process
    return server


# ---- command line ------------------------------------------------------------------------------------

def panel_parser():
    parser = argparse.ArgumentParser(
        prog="records panel", description="Private local records dashboard; sends nothing.",
        epilog="Documentation: docs/RECORDS-ADMIN-PANEL.md")
    parser.add_argument("--project")
    parser.add_argument("--export-root", metavar="DIR",
                        help="serve the one real export DIR/current points at (use --run-id auto); read-only, no --project")
    parser.add_argument("--decisions-dir", metavar="J",
                        help="with --export-root: journal each decision in J (absolute, 0700, outside DIR) for the next apply")
    parser.add_argument("--analysis-root", metavar="ROOT", help="read-only analysis root: adds /findings/review (finding review); never written here")
    parser.add_argument("--flock-store", metavar="STORE", help="read-only private Flock store: adds /redactions (redactions waiting for sign-off); never written here")
    parser.add_argument("--backup-alerts-dir", metavar="DIR", help="read-only host folder into which the unit of the daily backup writes (RUNTIME_DIR/backup): /health shows its last run; never written here")
    parser.add_argument("--phone-enrol-dir", metavar="DIR",
                        help="with --decisions-dir: adds /phone/enrol, which stores each new phone passkey's PUBLIC "
                             "record in DIR (absolute, 0700, apart from every other location); trusts nothing")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-report")
    parser.add_argument("--kit-root")
    parser.add_argument("--meetings-dir", metavar="DIR", help="read-only campaign directory for calendar meetings")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-origin", metavar="URL", help="one exact HTTPS origin behind validated Access")
    parser.add_argument("--manual-events", metavar="DIR", help="private external manual-event journal directory")
    parser.add_argument("--actor", help="operator label for Reject and Edit (not authenticated identity)")
    parser.add_argument("--timer-unit", action="append", help="systemd user timer to report (repeatable)")
    parser.add_argument("--no-system", action="store_true", help="skip timer and disk checks")
    parser.add_argument("--mail-drafts-config", metavar="FILE",
                        help="owner-only mailbox config: after Approve, place that one draft in the Drafts folder")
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
        if args.decisions_dir is not None and args.export_root is None:
            raise PanelError("journal_needs_export")
        if (args.project is None) == (args.export_root is None) or (args.export_root is not None and (
                args.run_id != "auto" or args.mail_drafts_config)):
            raise PanelError("export_mode_invalid")
        try:
            console_manual_events.check_manual_events_dir(args.manual_events, args.project or args.export_root)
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
        if args.mail_drafts_config:
            try:
                mail_drafts.load_config(args.mail_drafts_config)
            except mail_drafts.MailDraftError:
                raise PanelError("mail_drafts_config_invalid") from None
        if not 1 <= args.port <= 65535:
            raise PanelError("port_invalid")
        server = build_server(args.project, args.run_id, actor=args.actor, port=args.port,
                              run_report_path=args.run_report, kit_root=args.kit_root,
                              timers=timers, system=not args.no_system, mail_drafts_config=args.mail_drafts_config,
                              public_origin=args.public_origin,
                              access_config=access, manual_events_dir=args.manual_events, meetings_dir=args.meetings_dir,
                              export_root=args.export_root, decisions_dir=args.decisions_dir, access_keys=args.access_keys,
                              analysis_root=args.analysis_root, flock_store=args.flock_store,
                              backup_alerts_dir=args.backup_alerts_dir,
                              phone_enrol_dir=args.phone_enrol_dir)
    except PanelError as error:
        print(error.code, file=sys.stderr)
        return 2 if error.code.endswith(("_invalid", "_required", "_unused", "_needs_export")) else 1
    except OSError:
        print("panel_start_failed", file=sys.stderr)
        return 1
    print(f"Records dashboard on http://127.0.0.1:{server.server_address[1]}/ (loopback only). Nothing is sent."
          + (" Public origin: " + args.public_origin if args.public_origin else ""), flush=True)
    if args.export_root and os.environ.get("INVOCATION_ID"):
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
