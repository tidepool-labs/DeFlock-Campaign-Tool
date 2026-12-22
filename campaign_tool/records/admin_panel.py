"""Private local records dashboard with draft decisions. Nothing here publishes or runs anything, and it sends
only through the opt-in, switched-off-by-default Approve and send path in ``mail_send`` (``--send-config``).

Read model over the canonical ledger, an explicit run report, one run's received items, an optional kit
root and the approval queue; see docs/RECORDS-ADMIN-PANEL.md. Stdlib only, loopback only.
"""
import argparse
import hmac
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.parse
from datetime import date, datetime, timezone
from pathlib import Path

from . import approval_queue, console_board, console_calendar, console_documents, console_findings, console_holds, console_home, console_jobs, console_manual_events, console_ocr, console_oversight, console_packets, console_redactions, draft_templates, mail_drafts, mail_send, run_report, schedule, site_prs
from . import ask_gate, ask_ledger, console_origin, console_automation
from . import console_access, console_export, console_journal, console_layout, console_review, console_settings, console_snapshot
from . import console_data_age, console_pages, console_phone, console_phone_enrol
from .ledger import store
from .outcomes import unmatched
from .outcomes.reading import esc

RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DRAFT_ID = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"0|[1-9][0-9]{0,19}")  # canonical ASCII decimal; parsed only after this bound
MAX_JSON = 8 * 1024 * 1024
MAX_BODY = 256 * 1024
ROW_LIMIT = 500
STAGE_LIMIT = 20000
SOCKET_TIMEOUT = 10
DEFAULT_TIMERS = ("records-run.timer",)
RETURNS = ("/", "/dashboard", "/next-steps")  # the only places a decision may send the browser back to
NEXT_SECTIONS = (("social", "Draft social media post", "next-social-post", "approved-to-publish"),
                 ("site", "Proposed website update (diff)", "next-site-update", "approved-to-publish"),
                 ("followup", "Follow-up to the agency (probe)", "next-followup-probe", "approved-to-send"))
NEXT_CAVEAT = "Approving records your decision on this draft only. Nothing is posted, published, edited or sent."
SECTIONS = (("mail", "Inbox: mail received"), ("documents", "Documents"), ("stages", "Stage status and run health"),
            ("findings", "Findings"), ("deadlines", "Deadlines"), ("drafts", "Drafts"))
# Upstream codes are content-free; only these are ever shown.
QUEUE_CODES = frozenset({"queue_invalid", "queue_io", "queue_unwritable", "unknown_id", "invalid_transition", "approval_required",
                         "invalid_draft", "invalid_actor", "source_invalid", "source_conflict", "console_model_missing",
                         "console_model_invalid", "console_model_mismatch"})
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


# ---- bounded private readers ---------------------------------------------------------------------

def _no_symlinks(path):
    path = Path(os.path.abspath(path))
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise PanelError("unsafe_path")
    except OSError:
        raise PanelError("unreadable") from None
    return path


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate")
        out[key] = value
    return out


def _nonfinite(_):
    raise ValueError("nonfinite")


def _read_json(path):
    """Returns (document, sha-free diagnostic code). Never follows symlinks or opens FIFOs blocking."""
    path = _no_symlinks(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise PanelError("missing") from None
    except OSError:
        raise PanelError("unsafe_path") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise PanelError("unsafe_path")
        if info.st_size > MAX_JSON:
            raise PanelError("oversize")
        raw = stream.read(MAX_JSON + 1)
    if len(raw) > MAX_JSON:
        raise PanelError("oversize")
    try:
        doc = json.loads(raw, object_pairs_hook=_unique, parse_constant=_nonfinite)
        json.dumps(doc, ensure_ascii=False).encode("utf-8")  # lone surrogates are refused
    except (ValueError, UnicodeError, RecursionError):
        raise PanelError("invalid_json") from None
    return doc


def _text(value, limit=240):
    if value is None:
        return ""
    value = str(value)
    value = "".join(c if c in "\n\t" or ord(c) >= 32 and ord(c) != 127 else "?" for c in value)
    return value if len(value) <= limit else value[:limit] + "…"


def _diag(code):
    return {"state": "unavailable", "code": code}


# ---- sources ---------------------------------------------------------------------------------------

def _load_ledger(path):
    try:
        path = _no_symlinks(path)
        if not path.exists():
            return _diag("ledger_missing")
        with store.ledger(path, readonly=True) as con:
            con.execute("BEGIN")
            mail = [dict(r) for r in con.execute(
                "SELECT m.id, m.received_at, m.eml_sha256, (SELECT COUNT(*) FROM occurrences a "
                "JOIN occurrences p ON a.parent_occurrence_id=p.id WHERE a.kind='attachment' AND p.kind='mail' "
                "AND p.original_sha256=m.eml_sha256) AS attachments FROM mail_messages m "
                "ORDER BY m.received_at DESC, m.id LIMIT ?", (ROW_LIMIT,))]
            mail_total = con.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0]
            docs, doc_total = [], con.execute("SELECT COUNT(*) FROM originals").fetchone()[0]
            for row in con.execute("SELECT sha256, bytes, mime_detected, first_seen_at FROM originals "
                                   "ORDER BY first_seen_at DESC, sha256 LIMIT ?", (ROW_LIMIT,)).fetchall():
                try:
                    fields = store.effective_original_fields(con, row)
                except ValueError:
                    fields = {k: row[k] for k in row.keys()}
                docs.append({k: fields[k] for k in ("sha256", "bytes", "mime_detected", "first_seen_at")})
            stage_rows = [dict(r) for r in con.execute(
                "SELECT original_sha256, stage, status, reason, updated_at, run_id FROM stage_state "
                "ORDER BY original_sha256, stage LIMIT ?", (STAGE_LIMIT,))]
            matrix = [dict(r) for r in con.execute(
                "SELECT stage, status, COUNT(*) AS n FROM stage_state GROUP BY stage, status ORDER BY stage, status")]
            causes = [dict(r) for r in con.execute(
                "SELECT stage, COALESCE(reason,'(no reason recorded)') AS reason, COUNT(*) AS n FROM stage_state "
                "WHERE status='blocked' GROUP BY stage, reason ORDER BY n DESC, stage, reason LIMIT 100")]
            pages = [dict(r) for r in con.execute(
                "SELECT status, needs_visual_review AS review, COUNT(*) AS n FROM page_state "
                "GROUP BY status, needs_visual_review ORDER BY status, review")]
            con.execute("COMMIT")
        return {"state": "ok", "mail": mail, "mail_total": mail_total, "documents": docs, "documents_total": doc_total,
                "stage_rows": stage_rows, "matrix": matrix, "causes": causes, "pages": pages}
    except PanelError as error:
        return _diag(error.code)
    except (ValueError, OSError):
        return _diag("ledger_unreadable")
    except Exception as error:  # sqlite3 busy/locked/corrupt: a category, never the message
        return _diag("ledger_busy" if "lock" in str(error).lower() else "ledger_unreadable")


def _load_report(path, run_id):
    if path is None:
        return {"state": "not_configured"}
    try:
        doc = _read_json(path)
        run_report.validate_run_report(doc)
        if doc.get("run_id") != run_id:
            return _diag("report_run_mismatch")
        return {"state": "ok", "report": doc}
    except PanelError as error:
        return _diag("report_" + error.code)
    except (ValueError, TypeError, KeyError, OSError):
        return _diag("report_invalid")


def _load_received(project, run_id):
    path = project / "run-outputs" / run_id / "outcomes" / "received-items.json"
    try:
        doc = _read_json(path)
        if type(doc) is not dict or doc.get("schema") != "records-received-item-v1" \
                or not isinstance(doc.get("items"), list) or any(type(i) is not dict for i in doc["items"]):
            return _diag("received_schema_invalid")
        if doc.get("run_id") != run_id:
            return _diag("received_run_mismatch")
        return {"state": "ok", "items": doc["items"], "diagnostics": [_text(d, 80) for d in doc.get("diagnostics") or []
                                                                      if isinstance(d, str)]}
    except PanelError as error:
        return _diag("received_" + error.code)


def _load_kit(kit_root, day):
    if kit_root is None:
        return {"state": "not_configured"}
    try:
        from .. import kit_track
        return {"state": "ok", "due": kit_track.due(kit_root, as_of=day.isoformat())}
    except (ValueError, OSError, KeyError, TypeError):
        return _diag("kit_unreadable")


def _load_queue(project, source=None):
    source = source or console_snapshot.LiveSource(project)
    try:
        rows = source.queue_rows()
    except approval_queue.ApprovalQueueError as error:
        return _diag(error.code if error.code in QUEUE_CODES else "queue_invalid")
    except OSError:
        return _diag("queue_io")
    drafts = []
    history = source.ask_history() if any(r["kind"] in ask_gate.MAIL for r in rows) else None
    for row in rows:
        row = dict(row)
        if history and row["kind"] in ask_gate.MAIL:
            row["office_name"] = ask_ledger.display_office(history, row)[1]
        row["payload"] = None
        row["review_context"] = source.review_context(row["id"])
        if row["status"] == "pending" and ask_gate.eligible(history, row):
            try:
                row["payload"] = source.queue_payload(row["id"]).decode("utf-8", "replace")
            except (approval_queue.ApprovalQueueError, OSError):
                row["payload"] = None
        drafts.append(row)
    return {"state": "ok", "drafts": drafts}


def _load_mail_drafts(project, source=None):
    try:
        return {"state": "ok", "rows": (source or console_snapshot.LiveSource(project)).mail_drafts()}
    except mail_drafts.MailDraftError as error:
        return _diag(error.code)
    except OSError:
        return _diag("journal_io")


def _timer_state(unit):
    try:
        done = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=3)
        out = done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out if out in ("active", "inactive", "failed", "activating", "deactivating") else "unknown"


def _load_system(project, timers):
    out = {"disk": None, "timers": [(unit, _timer_state(unit)) for unit in timers]}
    try:
        usage = shutil.disk_usage(project)
        out["disk"] = {"total": usage.total, "free": usage.free}
    except OSError:
        pass
    return out


def _load_health(processing, now):
    try:
        report = schedule.health(processing, now=now)
        keys = ("status", "reason", "last_run", "next_slot", "missed_in_lookback", "open_alerts", "blocked_stages")
        return {"state": "ok", **{k: report.get(k) for k in keys}}
    except Exception:  # health parses the ledger itself; any failure is a category only
        return _diag("health_unreadable")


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


def load_dashboard(project, run_id, *, run_report_path=None, kit_root=None, as_of=None, timers=DEFAULT_TIMERS,
                   system=True, send_config=None, source=None):
    """Read-only. Every source fails independently; nothing is created or written."""
    check_run_id(run_id)
    now, day = parse_as_of(as_of)
    project = Path(os.path.abspath(project))
    processing = project / "processing-v1"
    run_dir = project / "run-outputs" / run_id
    try:
        present = run_dir.is_dir()
    except OSError:
        present = False
    model = {"run_id": run_id, "captured_at": now.isoformat(), "as_of": day.isoformat(),
             "run_outputs_present": present,
             "ledger": _load_ledger(processing / "ledger.sqlite"),
             "report": _load_report(run_report_path, run_id), "received": _load_received(project, run_id),
             "kit": _load_kit(kit_root, day), "queue": _load_queue(project, source),
             "mail_drafts": _load_mail_drafts(project, source),
             "send": mail_send.switch_state(project, send_config, now=now) if send_config else None,
             "mail_send": mail_send.results(project) if send_config else None,
             "health": _load_health(processing, now),
             "system": _load_system(project, timers) if system else None}
    return model


# ---- rendering ---------------------------------------------------------------------------------------

def _table(headers, rows, caption):
    if not rows:
        return "<p>None reported in this source.</p>"
    out = ['<div class="scroll" tabindex="0" role="region" aria-label="%s"><table><caption>' % esc(caption) + esc(caption) + "</caption><thead><tr>"]
    out += ['<th scope="col">' + esc(h) + "</th>" for h in headers]
    out.append("</tr></thead><tbody>")
    for row in rows:
        out.append("<tr>" + "".join("<td>" + (c if isinstance(c, _Raw) else esc(_text(c))) + "</td>" for c in row)
                   + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


class _Raw(str):
    """Markup already escaped by this module."""


def _source_note(name, source):
    state = source.get("state")
    if state == "ok":
        return ""
    if state == "not_configured":
        return '<p class="diag" role="status">' + esc(name) + ": not configured.</p>"
    return '<p class="diag" role="status">' + esc(name) + ": unavailable (" + esc(source.get("code")) + ").</p>"


def _short(sha):
    return _Raw("<code>" + esc(str(sha or "")[:12]) + "</code>")


def _mail_section(model):
    led = model["ledger"]
    out = [_source_note("Ledger", led)]
    if led["state"] != "ok":
        return "".join(out)
    stages = {}
    for r in led["stage_rows"]:
        stages.setdefault(r["original_sha256"], []).append(r["stage"] + ":" + r["status"])
    out.append("<p>Messages in ledger: %d (showing %d). Attachment counts come from ledger occurrences only; "
               "a message count is not a received-item count.</p>" % (led["mail_total"], len(led["mail"])))
    out.append(_table(("Message", "Received", "Original hash", "Attachments", "Canonical stages of the message file"),
                      [(m["id"], m["received_at"], _short(m["eml_sha256"]), m["attachments"],
                        ", ".join(stages.get(m["eml_sha256"], [])) or "no stage rows") for m in led["mail"]],
                      "Mail messages"))
    return "".join(out)


def _documents_section(model):
    led = model["ledger"]
    out = [_source_note("Ledger", led)]
    if led["state"] != "ok":
        return "".join(out)
    by_doc = {}
    for r in led["stage_rows"]:
        by_doc.setdefault(r["original_sha256"], []).append(r)
    out.append("<p>Documents in ledger: %d (showing %d). Pages: %s.</p>" % (
        led["documents_total"], len(led["documents"]),
        esc(", ".join("%s%s=%d" % (p["status"], " needs-visual-review" if p["review"] else "", p["n"])
                      for p in led["pages"]) or "no page state")))
    out.append(_table(("Hash", "MIME", "Bytes", "First seen", "Stage state (reason)"),
                      [(_short(d["sha256"]), d["mime_detected"], d["bytes"], d["first_seen_at"],
                        "\n".join("%s: %s%s" % (r["stage"], r["status"], " (" + _text(r["reason"], 120) + ")"
                                                if r["reason"] else "") for r in by_doc.get(d["sha256"], []))
                        or "no stage rows") for d in led["documents"]], "Documents"))
    out.append("<h3>Errors by cause (blocked stages, all documents)</h3>")
    out.append(_table(("Stage", "Cause", "Documents"), [(c["stage"], c["reason"], c["n"]) for c in led["causes"]],
                      "Blocked stages grouped by recorded reason"))
    return "".join(out)


def _stages_section(model):
    out = []
    rep = model["report"]
    out.append("<h3>Orchestration run report (the eight run stages)</h3>" + _source_note("Run report", rep))
    if rep["state"] == "ok":
        r = rep["report"]
        out.append("<p>Run %s: overall %s, %s to %s. Metadata only; review required, not semantic acceptance.</p>" % (
            esc(r["run_id"]), esc(r["overall_status"]), esc(r["started_at"]), esc(r["finished_at"])))
        out.append(_table(("Stage", "Status", "Error code", "Input", "Output", "Failed", "Skipped"),
                          [(s["name"], s["status"], s["error_code"], *(s["counts"].get(k) for k in
                                                                      ("input", "output", "failed", "skipped")))
                           for s in r["stages"]], "Run report stages"))
        out.append(_table(("Code", "Stage", "Count"), [(n.get("code"), n.get("stage"), n.get("count"))
                                                       for n in r.get("needs_g", [])], "Needs G (unchanged)"))
    led = model["ledger"]
    out.append("<h3>Canonical per-document stages (the seven evidence stages)</h3>" + _source_note("Ledger", led))
    if led["state"] == "ok":
        out.append(_table(("Stage", "Status", "Documents"), [(m["stage"], m["status"], m["n"]) for m in led["matrix"]],
                          "Stage slots observed; missing, held or unknown is never treated as passed"))
        out.append("<p>End-to-end completion is not established by these counts.</p>")
    h = model["health"]
    out.append("<h3>Run health</h3>" + _source_note("Health", h))
    if h["state"] == "ok":
        last = h.get("last_run") or {}
        out.append("<p>Status: %s%s. Last run: %s %s (%s, ended %s). Next slot: %s. Missed in lookback: %s.</p>" % (
            esc(h["status"]), esc(" (" + h["reason"] + ")" if h.get("reason") else ""), esc(last.get("run_id", "none")),
            esc(last.get("status", "")), esc(last.get("started_at", "")), esc(last.get("ended_at", "")),
            esc(h.get("next_slot")), esc(h.get("missed_in_lookback"))))
    sysm = model["system"]
    if sysm is None:
        out.append("<p>System checks skipped.</p>")
    else:
        out.append("<p>Timers: %s. Disk: %s.</p>" % (
            esc(", ".join("%s is %s" % t for t in sysm["timers"]) or "none configured"),
            esc("%.1f GiB free of %.1f GiB" % (sysm["disk"]["free"] / 2**30, sysm["disk"]["total"] / 2**30)
                if sysm["disk"] else "unknown")))
    return "".join(out)


def _findings_section(model):
    rec = model["received"]
    out = [_source_note("Received items", rec)]
    if rec["state"] != "ok":
        return "".join(out)
    rows = []
    for item in rec["items"]:
        for f in item.get("findings") or []:
            f = f if isinstance(f, dict) else {}
            rule = f.get("rule_ref")
            rows.append((item.get("agency_id"), item.get("request_id"), item.get("item_id"), item.get("kind"),
                         f.get("rating"), json.dumps(rule, sort_keys=True, ensure_ascii=False)
                         if isinstance(rule, (dict, list)) else rule,
                         json.dumps(f.get("policy_ref"), sort_keys=True, ensure_ascii=False)
                         if f.get("policy_ref") else "", f.get("page"), f.get("quote")))
    out.append("<p>%d received items in run %s; a blank list means none reported in this source and run, not "
               "compliance. Ratings are documentary (meets/gap/unknown), review required, not legal findings.</p>"
               % (len(rec["items"]), esc(model["run_id"])))
    out.append(_table(("Agency", "Request", "Item", "Kind", "Rating", "Rule", "Policy", "Page", "Quote"), rows,
                      "Findings from received items"))
    return "".join(out)


def _days(value, day):
    try:
        return (date.fromisoformat(value) - day).days
    except (TypeError, ValueError):
        return None


def _deadlines_section(model):
    day = date.fromisoformat(model["as_of"])
    kit = model["kit"]
    out = ["<p>As of %s. Provisional dates only; not a legal calculation and no gap proves a violation.</p>"
           % esc(model["as_of"])]
    if kit["state"] == "not_configured":
        out.append('<p class="diag">Campaign deadlines not configured.</p>')
    else:
        out.append(_source_note("Campaign deadlines", kit))
    if kit["state"] == "ok":
        due = kit["due"]
        # stated_passed rows carry the agency's stated date ("stated") and a positive count of days past it;
        # show the date and a negative (overdue) day count so they sort and render as overdue, not as future days.
        rows = [(r.get("days"), r.get("due"), r.get("state"), r.get("agency_id"), r.get("request"), r.get("note"))
                for r in due["open"]]
        rows += [(-abs(r["days"]) if isinstance(r.get("days"), int) else None, r.get("stated"), r.get("state"),
                  r.get("agency_id"), r.get("request"), r.get("note")) for r in due["stated_passed"]]
        rows.sort(key=lambda r: (r[0] is None, r[0] if r[0] is not None else 0))
        out.append("<p>Law package: %s. %s</p>" % (esc(due["law_package_status"]), esc(due["note"])))
        out.append(_table(("Days (negative is overdue)", "Due", "State", "Agency", "Request", "Note"),
                          [(_Raw('<span class="overdue">%s</span>' % esc(r[0])) if isinstance(r[0], int) and r[0] < 0
                            else r[0], *r[1:]) for r in rows], "Campaign deadlines, overdue first"))
    rec = model["received"]
    stated = []
    if rec["state"] == "ok":
        for item in rec["items"]:
            for d in item.get("deadlines") or []:
                if isinstance(d, dict):
                    stated.append((_days(d.get("date"), day), d.get("date"), item.get("agency_id"),
                                   item.get("request_id"), item.get("item_id"), d.get("page"), d.get("quote")))
    stated.sort(key=lambda r: (r[0] is None, r[0] if r[0] is not None else 0))
    out.append("<h3>Dates stated in received mail</h3>" + _source_note("Received items", rec))
    if rec["state"] == "ok":
        out.append(_table(("Days (negative is passed)", "Stated date", "Agency", "Request", "Item", "Page", "Quote"),
                          [(_Raw('<span class="overdue">%s</span>' % esc(r[0])) if isinstance(r[0], int) and r[0] < 0
                            else r[0], *r[1:]) for r in stated], "Stated dates, passed first (not legal deadlines)"))
    return "".join(out)


def _form(action, token, ident, label, field_html, button, back=None):
    ret = '<input type="hidden" name="return" value="%s">' % esc(back) if back else ""
    return ('<form method="post" action="%s"><input type="hidden" name="csrf_token" value="%s">'
            '<input type="hidden" name="id" value="%s">%s%s<button type="submit">%s</button></form>'
            % (esc(action), esc(token), esc(ident), ret, field_html, esc(button)))


def revision_field(row):
    """Edit forms carry the revision of the same row whose body they display; a stale save is refused (409)."""
    return '<input type="hidden" name="expected_revision" value="%d">' % row["revision"]


def approval_fields(row):
    return revision_field(row) + '<input type="hidden" name="body" value="%s">' % esc(row["body"])


def _next_label(d, approved_word):
    return {"pending": "proposed", "approved": approved_word, "rejected": "denied"}.get(d["status"], d["status"])


def _next_row(d, approved_word, token, project_live):
    i = esc(d["id"])
    request = d["request_id"] if d["request_id"] != "agency-wide" else "agency-wide"
    ev = d.get("evidence") if isinstance(d.get("evidence"), dict) else {}
    out = ['<article class="draft" aria-label="Next step %s"><h3>%s, request: %s</h3>' % (i[:12], esc(d["agency_id"]), esc(request))]
    out.append("<dl><dt>Status</dt><dd>%s</dd><dt>Why recommended</dt><dd>%s</dd><dt>Wording</dt><dd>%s</dd>" % (
        esc(_next_label(d, approved_word)) + esc(" (%s)" % d["pending_apply"] if d.get("pending_apply") else ""),
        esc(_text(ev.get("why"), 400)),
        esc("Template draft" if ev.get("wording") == "template" else "Draft: model-assisted wording, review required")))
    if d.get("reason"):
        out.append("<dt>Denial reason</dt><dd>%s</dd>" % esc(d["reason"]))
    if d.get("approved_by"):
        out.append("<dt>Decided by</dt><dd>%s at %s</dd>" % (esc(d["approved_by"]), esc(d["updated_at"])))
    elif d["status"] == "rejected":
        out.append("<dt>Decided by</dt><dd>%s at %s</dd>" % (esc(d["actor"]), esc(d["updated_at"])))
    out.append("<dt>Source finding(s)</dt><dd>")
    for p in ev.get("proposals") or []:
        if isinstance(p, dict):
            out.append("<p>%s on page %s, record %s: <q>%s</q></p>" % (esc(_text(p.get("type"), 40)), esc(p.get("page")),
                                                                        esc(_text(p.get("item_id"), 80)),
                                                                        esc(_text(p.get("quote"), 600))))
    out.append("</dd><dt>Text</dt><dd><pre>%s</pre></dd></dl>" % esc(d["body"]))
    if project_live and d["status"] == "pending":
        out.append("<p>%s</p>" % esc(NEXT_CAVEAT))
        if d.get("payload") is not None and not d.get("edit_pending"):
            out.append("<p>To approve, sign this exact payload with the approver key "
                       "(<code>ssh-keygen -Y sign -n deflock-approval</code>) and paste the signature.</p><pre>%s</pre>"
                       % esc(d["payload"]))
            out.append(_form("/approvals/approve", token, d["id"], "", (
                approval_fields(d) + '<label for="sig-%s">Detached SSH signature</label><textarea id="sig-%s" name="signature" rows="6" '
                'required></textarea>' % (i[:12], i[:12])), "Approve (%s only)" % approved_word, "/next-steps"))
        if d.get("edit_pending"):
            out.append("<p>Waiting for edit to apply; refresh the export before signing.</p>")
        out.append(_form("/approvals/reject", token, d["id"], "", (
            '<label for="rej-%s">Denial reason (required)</label><input type="text" id="rej-%s" name="reason" '
            'required maxlength="2000">' % (i[:12], i[:12])), "Deny", "/next-steps"))
    out.append("</article>")
    return "".join(out)


def _next_sections(model, token):
    """The three Next Steps sections (stable ids social, site, followup) from the queue's current rows."""
    q = model["queue"]
    out = ["<p>%s</p>" % esc(NEXT_CAVEAT), _source_note("Approval queue", q)]
    if q["state"] != "ok":
        return "".join(out)
    for ident, title, kind, approved_word in NEXT_SECTIONS:
        rows = [d for d in q["drafts"] if d["kind"] == kind][:ROW_LIMIT]
        out.append('<section id="%s"><h2>%s</h2>' % (ident, esc(title)))
        out.append("".join(_next_row(d, approved_word, token, token is not None) for d in rows)
                   or "<p>No recommendations of this kind.</p>")
        out.append("</section>")
    return "".join(out)


def render_next_steps(model, *, csrf_token=None):
    """Next steps in plain words (AGE-3184): one task box with one button to the first suggestion waiting for G, then
    the three kinds (stable ids social, site, followup), waiting ones open and decided ones folded. Kinds, ids,
    request codes, record ids and saved-choice notes sit under Technical details; the exact text to sign in a
    "Text to sign" box above the signature box. Every form posts the same fields to the same routes as before.
    csrf_token=None renders the static, non-actionable copy (no forms, no token)."""
    q = model["queue"]
    ok = q["state"] == "ok"
    groups, number, waiting, total = [], 0, [], 0
    for ident, title, kind, approved_word in NEXT_SECTIONS:
        every = [d for d in q["drafts"] if d["kind"] == kind] if ok else []
        every.sort(key=lambda d: d["status"] != "pending")  # waiting first, each group in queue order, then the limit
        pending = sum(d["status"] == "pending" for d in every)
        total += pending
        cards = []
        for d in every[:ROW_LIMIT]:
            number += 1
            if d["status"] == "pending":
                waiting.append(number)
            cards.append(_step_card(d, number, approved_word, csrf_token))
        more = len(every) - ROW_LIMIT
        if more > 0:
            cards.append("<p>%s</p>" % esc("%d more not shown here." % more))
        groups.append((ident, kind, cards, pending))
    # AGE-3184 census 12-17: with no suggestion at all the page still opened "Approve or turn down each one. Approving
    # records your decision on this draft only. Nothing is posted, ..." above "Nothing needs you". The page says what
    # it is; what approving does is said only when a suggestion is shown (waiting, or decided and read "Approved to
    # post"), and the task box already says "Read each one, then approve it or turn it down".
    purpose = STEPS_PURPOSE + (" " + NEXT_CAVEAT if number else "")
    out = [console_layout.start("Next steps", page_style=STEPS_STYLE, task=True), "<h1>Next steps</h1>",
           '<p class="purpose">%s</p>' % esc(purpose),
           console_layout.sources_banner([] if ok else ["the list of suggested drafts"]),
           _steps_task(q, waiting, total, csrf_token)]
    # AGE-3184 live 12-15: under "Nothing needs you" the page went on "Social media posts: 0 waiting. No suggested
    # posts." for each of the three kinds. A kind with no suggestions at all (or an unread list, which the box
    # already names) gets no section; one with only decided suggestions keeps its section and folded cards.
    for ident, kind, cards, pending in groups:
        if not cards:
            continue
        out.append('<section class="task-list" id="%s"><h2>%s</h2>%s</section>' % (
            ident, esc("%s: %d waiting" % (STEP_TITLES[kind], pending)), "".join(cards)))
    if not ok:
        out.append('<details class="tech"><summary>Technical details</summary>%s</details>' % _source_note(
            "Approval queue", q))
    out.append(console_layout.run_details("<p>%s</p>" % esc(
        "Live: a decision is recorded only; nothing is sent or published." if csrf_token is not None
        else "Static copy: decisions are not available here.")))
    return "\n".join(out) + console_layout.END + "\n"


STEPS_PURPOSE = "Posts, website updates and follow-up letters we suggest."
STEPS_STYLE = """
.step{border-top:1px solid var(--line);padding:.75rem 0 1rem}.step h3{font-size:1.05rem;margin:0 0 .25rem}
.step pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--paper);border-radius:.5rem;padding:.75rem}
.decide{display:grid;gap:.6rem;margin-top:.6rem}.decide form{display:grid;gap:.4rem}.decide button{width:100%}
.fold>summary{font-weight:600;padding:.6rem 0}.tech{font-size:.9rem;color:var(--muted)}
"""
STEP_TITLES = {"next-social-post": "Social media posts", "next-site-update": "Website updates",
               "next-followup-probe": "Follow-up letters to agencies"}
STEP_DONE = {"approved-to-publish": "Approved to post", "approved-to-send": "Approved to send"}


def _steps_task(q, waiting, total, token):
    """total counts every waiting suggestion, also ones past ROW_LIMIT; waiting holds the shown card numbers."""
    if q["state"] != "ok":
        box = ('<section class="task"><h2>The suggestions could not be read</h2><p>This does not mean there are none. '
               'Try again after the next records update.</p></section>')
    elif not total:
        box = '<section class="task"><h2>Nothing needs you</h2><p>No suggestion waits for you.</p></section>'
    else:
        box = ('<section class="task"><h2>%s for you</h2><p>Read each one, then approve it or turn it down.</p>'
               '<a class="task-primary" href="#step-%d">Read the first one</a></section>' % (
                   esc("%d suggestion%s" % (total, " waits" if total == 1 else "s wait")), waiting[0]))
    if token is None:
        box = box.replace("</section>", "<p>This is a read-only copy. Nothing can be changed here.</p></section>", 1)
    return box


def _step_saved(note):
    """A choice saved on this console but not used yet. A records update can defer it with no reason or refuse it,
    so no result or reason is promised."""
    if str(note).startswith("not applied"):
        return console_layout.not_used(note)
    return "Your choice is saved but not used yet. A later records update may use it or turn it down."


def _step_card(d, number, approved_word, token):
    """One suggestion: who it is for, where it stands, why, its text and what it is based on, then (live, waiting)
    the Text to sign box, the signature box with Approve, and Turn down with a reason. Codes are folded."""
    ev = d.get("evidence") if isinstance(d.get("evidence"), dict) else {}
    who = console_layout.words(d.get("office_name") or d["agency_id"]) or "Agency not known"
    scope = "all their requests" if d["request_id"] == "agency-wide" else "one request"
    state = {"pending": "Waiting for you.", "approved": STEP_DONE.get(approved_word, "Approved") + ".",
             "rejected": "Turned down."}.get(d["status"], console_layout.words(d["status"]) + ".")
    wording = ("Written from a template." if ev.get("wording") == "template"
               else "Written with a computer's help. Check every word.")
    out = ['<article class="step" id="step-%d" aria-label="Suggestion %d"><h3>%s · %s</h3><p>%s %s</p>' % (
        number, number, esc(who), esc(scope), esc(state), esc(wording))]
    if ev.get("why"):
        out.append("<p><strong>Why we suggest it:</strong> %s</p>" % esc(_text(ev.get("why"), 400)))
    if d.get("reason"):
        out.append("<p><strong>Why it was turned down:</strong> %s</p>" % esc(d["reason"]))
    # AGE-3184: a console sign-in reads as the address, not "<email> via Access" (console_layout.person).
    if d.get("approved_by"):
        out.append("<p>Approved by %s.</p>" % esc(console_layout.person(d["approved_by"])))
    elif d["status"] == "rejected" and d.get("actor"):
        out.append("<p>Turned down by %s.</p>" % esc(console_layout.person(d["actor"])))
    out.append("<p><strong>The text:</strong></p><pre>%s</pre>" % esc(d["body"]))
    based = [p for p in ev.get("proposals") or [] if isinstance(p, dict)]
    if based:
        out.append("<p><strong>Based on:</strong></p><ul>%s</ul>" % "".join(
            "<li>%s%s<q>%s</q></li>" % (esc(console_layout.words(_text(p.get("type"), 40)) or "A passage"),
                                         esc(", page %s: " % p["page"] if p.get("page") is not None else ": "),
                                         esc(_text(p.get("quote"), 600))) for p in based))
    if d.get("pending_apply"):
        out.append('<p role="status">%s</p>' % esc(_step_saved(d["pending_apply"])))
    if token is not None and d["status"] == "pending":
        forms = []
        if d.get("edit_pending"):
            forms.append("<p>An edit is still being saved. You can sign after the next records update.</p>")
        elif d.get("payload") is not None:
            forms.append('<details class="tech"><summary>Text to sign</summary><p>Sign these exact words with your '
                         'approver key (<code>ssh-keygen -Y sign -n deflock-approval</code>) and paste the signature '
                         'below.</p><pre>%s</pre></details>' % esc(d["payload"]))
            forms.append(_form("/approvals/approve", token, d["id"], "", (
                approval_fields(d) + '<label for="sig-%d">Your signature over the words in "Text to sign" above'
                '</label><textarea id="sig-%d" name="signature" rows="5" required></textarea>' % (number, number)),
                "Approve", "/next-steps"))
        forms.append(_form("/approvals/reject", token, d["id"], "", (
            '<label for="rej-%d">Why not? (required)</label><input type="text" id="rej-%d" name="reason" required '
            'maxlength="2000">' % (number, number)), "Turn down", "/next-steps"))
        out.append('<div class="decide">%s</div>' % "".join(forms))
    tech = [("Kind", d["kind"]), ("Draft", d["id"]), ("Office", d["agency_id"]), ("Request", d["request_id"]),
            ("State", _next_label(d, approved_word)), ("Saved choice", d.get("pending_apply")),
            ("Last change", "%s at %s" % (d.get("actor"), d.get("updated_at")) if d.get("updated_at") else None),
            ("Records quoted", ", ".join(str(p.get("item_id")) for p in based if p.get("item_id")))]
    out.append('<details class="tech"><summary>Technical details</summary><dl>%s</dl></details></article>' % "".join(
        "<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v)) for k, v in tech if v))
    card = "".join(out)
    if d["status"] == "pending":
        return card
    return '<details class="fold"><summary>%s</summary>%s</details>' % (
        esc("%s: %s" % (who, state.rstrip(".").lower())), card)


def _mailbox_cell(model, d):
    """Mailbox state of one draft from the placement journal. Nothing here sends or contacts a server."""
    mb = model.get("mail_drafts")
    if mb is None:
        return ""
    if mb.get("state") != "ok":
        return "<dt>Mailbox</dt><dd>Placement state unavailable: %s</dd>" % esc(mb.get("code", "unknown"))
    mine = {r["revision"]: r for r in mb["rows"] if r["queue_id"] == d["id"]}
    now = mine.get(d["revision"])
    sent = {rev: mail_drafts.sent_note(r) for rev, r in mine.items() if mail_drafts.sent_note(r)}
    sent_lines = ["Revision %s: %s" % (esc(rev), esc(note)) for rev, note in sorted(sent.items())]
    if d["status"] != "approved":
        earlier = [r for r in mine.values() if r["state"] in ("placed", "found_existing") and r["revision"] not in sent]
        if not earlier and not sent:
            return ""
        lines = ["Earlier revision %s is in Drafts; the edited text is not placed until it is approved."
                 % esc(max(r["revision"] for r in earlier))] if earlier else []
        lines += sent_lines or ["Draft only. Nothing has been sent."]
        return "<dt>Mailbox</dt><dd>%s</dd>" % "<br>".join(lines)
    lines = []
    if now is None:
        lines.append("Not placed yet")
    elif now["state"] == "failed":
        lines.append("Placement failed: %s" % esc(now.get("code", "unknown")))
    elif d["revision"] in sent:
        mid = str(now.get("message_id") or "")
        lines.append("Message-ID <code>%s</code>" % esc(mid))
    else:
        mid = str(now.get("message_id") or "")
        lines.append("In Drafts (%s)" % ("threaded" if now.get("threaded")
                                         else "not threaded: " + esc(now.get("thread_reason") or "thread_not_found")))
        lines.append('<a href="mid:%s">open by Message-ID</a> <code>%s</code>' % (
            esc(urllib.parse.quote(mid.strip("<>"), safe="@")), esc(mid)))
        lines.append("Text fingerprint <code>%s</code>" % esc(now.get("fingerprint") or ""))
    for r in sorted(mine.values(), key=lambda r: r["revision"]):
        if r["state"] == "superseded":
            lines.append("Revision %s superseded by revision %s" % (esc(r["revision"]), esc(r.get("superseded_by"))))
    lines += sent_lines or ["Draft only. Nothing has been sent."]
    return "<dt>Mailbox</dt><dd>%s</dd>" % "<br>".join(lines)


def _drafts_section(model, token):
    q = model["queue"]
    live = token is not None
    out = [_source_note("Approval queue", q)]
    out.append("<p>Approval marks a correspondence draft approved-to-send for a human. It does not send anything, "
               "publish, verify facts, or clear OCR/review flags. Attribution of reject/edit is the local "
               "operator label, not authenticated identity.</p>")
    if q["state"] != "ok":
        return "".join(out) + "<p>Decisions are disabled while the queue is unavailable.</p>"
    if not q["drafts"]:
        out.append("<p>No drafts in the queue.</p>")
    for d in q["drafts"][:ROW_LIMIT]:
        i = esc(d["id"])
        out.append('<article class="draft" aria-label="Draft %s"><h3>%s draft for %s</h3>' % (
            i[:12], esc(d["kind"]), esc(d.get("office_name") or d["agency_id"])))
        out.append("<dl><dt>Status</dt><dd>%s (revision %s)</dd><dt>Audit</dt><dd>last action by %s at %s; created %s"
                   "</dd><dt>Item / request / run</dt><dd>%s / %s / %s</dd>" % (
                       esc(d["status"] + (" (%s)" % d["pending_apply"] if d.get("pending_apply") else "")),
                       esc(d["revision"]), esc(d["actor"]), esc(d["updated_at"]),
                       esc(d["created_at"]), esc(d["item_id"]), esc(d["request_id"]), esc(d["source_run_id"])))
        if d.get("reason"):
            out.append("<dt>Rejection reason</dt><dd>%s</dd>" % esc(d["reason"]))
        if d.get("approved_by"):
            out.append("<dt>Approved by</dt><dd>%s</dd>" % esc(d["approved_by"]))
        from . import mail_preview
        out.append("</dl>" + mail_preview.context_html(d.get("review_context")) + "<dl>")
        out.append(_mailbox_cell(model, d))
        out.append(mail_send.send_cell(model, d, live))
        out.append("<dt>Text</dt><dd><pre>%s</pre></dd></dl>" % esc(d["body"]))
        if live and d["status"] == "pending":
            out.append('<p><a href="/review?id=%s">Review</a></p>' % i)
            if d.get("payload") is not None and not d.get("edit_pending"):
                out.append("<p>To approve, sign this exact payload with the approver key "
                           "(<code>ssh-keygen -Y sign -n deflock-approval</code>) and paste the signature.</p>"
                           "<pre>%s</pre>" % esc(d["payload"]))
            out.append(_form("/approvals/reject", token, d["id"], "", (
                '<label for="rej-%s">Rejection reason (required)</label><input type="text" id="rej-%s" '
                'name="reason" required maxlength="2000">' % (i[:12], i[:12])), "Reject"))
            editor = revision_field(d) + (
                '<label for="ed-%s">Draft text</label><textarea id="ed-%s" name="body" rows="10" required>\n%s'
                '</textarea>' % (i[:12], i[:12], esc(d["body"])))
            editor += '<button type="submit">Save edit</button>'
            if d.get("edit_pending"):
                editor += '<p>Waiting for edit to apply; refresh the export before signing.</p>'
            elif d.get("payload") is not None:
                editor += ('<label>Detached SSH signature<textarea name="signature"></textarea></label>'
                           '<button type="submit" formaction="/approvals/approve">Approve (marks approved-to-send only)</button>')
            out.append(_form("/approvals/edit", token, d["id"], "", editor, "Save edit").replace(
                '<button type="submit">Save edit</button></form>', "</form>"))
        out.append("</article>")
    return "".join(out)


OLD_PAGE_PURPOSE = "This page used to show everything at once. Each part now has its own, simpler page."


def render_dashboard(model, *, csrf_token=None, served=False):
    """Same model, same bytes. csrf_token=None renders the static, non-actionable snapshot.

    served=True is the console's /dashboard (AGE-3184 audit: retired, Home has what G needs): one plain box with one
    button to Home, the old all-in-one view folded whole under Technical details for debugging. Its sections, forms
    and headings stay byte-for-byte inside that box. The static file (records panel --render) keeps served=False."""
    if served:
        return "\n".join([
            console_layout.start("Old overview page", task=True), "<h1>Old overview page</h1>",
            '<p class="purpose">%s</p>' % esc(OLD_PAGE_PURPOSE),
            '<section class="task"><h2>Nothing to do here</h2><p>Home shows what needs you.</p>'
            '<a class="task-primary" href="/">Go to Home</a></section>',
            '<details class="tech"><summary>Technical details</summary>%s</details>' % _dashboard_body(model, csrf_token),
            console_layout.run_details("<p>The old view is kept only to help find problems.</p>"),
        ]) + console_layout.END + "\n"
    return console_layout.shell("Private records dashboard", _dashboard_body(model, csrf_token))


def _dashboard_body(model, csrf_token):
    live = csrf_token is not None
    mode = ("Live: approvals mark approved-to-send only; nothing is sent." if live
            else "Static snapshot — decisions unavailable")
    sections = {"mail": _mail_section(model), "documents": _documents_section(model),
                "stages": _stages_section(model), "findings": _findings_section(model),
                "deadlines": _deadlines_section(model), "drafts": _drafts_section(model, csrf_token)}
    out = ['<header>',
           '<h1>Records pipeline dashboard</h1>',
           '<p class="notice">' + esc(mode) + "</p>",
           "<p>Run %s, captured %s, deadlines as of %s. Current ledger state and the selected run's outcomes are "
           "separate sources.</p>" % (esc(model["run_id"]), esc(model["captured_at"]), esc(model["as_of"])),
           '<nav aria-label="Dashboard sections">']
    out += ['<a href="#%s">%s</a>' % (i, esc(t)) for i, t in SECTIONS]
    out.append('<a href="/next-steps">Next steps</a>' if live else '<a href="#social">Next steps</a>')
    out.append('</nav></header>')
    if not model["run_outputs_present"]:
        out.append('<p class="diag" role="status">Selected run outputs unavailable (run_outputs_missing).</p>')
    for ident, title in SECTIONS:
        out.append('<section id="%s"><h2>%s</h2>%s</section>' % (ident, esc(title), sections[ident]))
    if not live:
        out.append(_next_sections(model, None))
    return "\n".join(out)


# ---- static writer -----------------------------------------------------------------------------------

def write_snapshot(out_path, text, protected=()):
    out = Path(os.path.abspath(out_path))
    parent = out.parent
    if any(p.is_symlink() for p in (parent, *parent.parents)) or not parent.is_dir():
        raise PanelError("output_unsafe_path")
    if out in {Path(os.path.abspath(p)) for p in protected}:
        raise PanelError("output_collides_with_source")
    try:
        info = os.lstat(out)
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise PanelError("output_unsafe_path")
    tmp = parent / (".%s.%s.tmp" % (out.name, secrets.token_hex(6)))
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        info = None
        try:
            info = os.lstat(out)
        except FileNotFoundError:
            pass
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise PanelError("output_unsafe_path")
        os.replace(tmp, out)
    except OSError:
        raise PanelError("output_write_failed") from None
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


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
SEND_ROUTE = ("send", ("csrf_token", "id", "fingerprint", "signature", "to", "confirm"))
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
        path, _, query = self.path.partition("?")
        if path == "/send":
            return self._prepare_send(query)
        route = path
        if route not in RETURNS:
            if console_pages.serve(self):
                return
            return self._fail(404)
        try:
            if route == "/next-steps":
                model = {"queue": _load_queue(self.options["project"], self.options["source"])}
            else:
                model = load_dashboard(**self.options)
        except PanelError:
            return self._fail(503)
        if route == "/next-steps":
            return self._send(200, render_next_steps(model, csrf_token=self.csrf_token()))
        self._send(200, render_dashboard(model, csrf_token=self.csrf_token(), served=route == "/dashboard"))

    def _prepare_send(self, query):
        """Review page behind Approve and send: read-only, contacts the Drafts mailbox only when sending is on."""
        path = self.server.options.get("send_config")
        args = urllib.parse.parse_qs(query, keep_blank_values=True)
        ident = (args.get("id") or [""])[0]
        if path is None or not DRAFT_ID.fullmatch(ident) or len(args.get("to", [])) > 1:
            return self._fail(404 if path is None else 400)
        hooks = self.server.send_hooks
        info = mail_send.prepare(self.server.options["project"], path, ident, to=(args.get("to") or [None])[0],
                                 imap_factory=hooks.get("imap_factory", mail_send.mail_poll.default_connect))
        if info["code"] == "recipient_missing":
            return self._send(200, mail_send.render_need_to(ident))
        self._send(200, mail_send.render_prepare(info, self.server.csrf_token))

    def _post_send(self, fields):
        path = self.server.options.get("send_config")
        if path is None:
            return self._fail(404)
        hooks = self.server.send_hooks
        result = mail_send.send_one(
            self.server.options["project"], path, fields["id"], actor=self.server.actor,
            page_fingerprint=fields["fingerprint"], signature=fields["signature"].replace("\r\n", "\n"),
            to=fields["to"], confirm=fields["confirm"], imap_factory=hooks.get("imap_factory", mail_send.mail_poll.default_connect),
            smtp_factory=hooks.get("smtp_factory"))
        self._send(409 if result["state"] == "refused" else 200, mail_send.render_result(result))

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
            if journal and self.path == "/send":
                return self._fail(404)  # sending stays unavailable in export mode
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
        route = ROUTES.get(self.path) or (SEND_ROUTE if self.path == "/send" else console_manual_events.ROUTE if self.path == "/manual-event" else None)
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
        if action == "send":  # one message per POST; nothing else is read from the body
            return self._post_send(fields)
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
                 timers=DEFAULT_TIMERS, system=True, mail_drafts_config=None, send_config=None, public_origin=None,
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
        if project is not None or run_id != "auto" or send_config or mail_drafts_config:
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
    server.send_hooks = {}  # tests inject imap_factory / smtp_factory; production uses the real ones
    server.options = {"project": os.path.abspath(project), "run_id": run_id, "run_report_path": run_report_path,
                      "kit_root": kit_root, "as_of": as_of, "timers": tuple(timers), "system": system,
                      "send_config": send_config, "source": console_snapshot.LiveSource(os.path.abspath(project))}
    server.pinner = console_snapshot.Pinner(os.path.abspath(project)) if export_root is not None else None
    setattr(server, "stale_hours", stale_hours)
    server.decisions_dir = decisions_dir
    server.analysis_root = analysis_root
    server.flock_store = flock_store  # its own attribute: never passed to the dashboard loaders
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
    parser.add_argument("--backup-alerts-dir", metavar="DIR", help="read-only host path of the folder with the log of the daily backup: /health shows its last run; never written here")
    parser.add_argument("--phone-enrol-dir", metavar="DIR",
                        help="with --decisions-dir: adds /phone/enrol, which stores each new phone passkey's PUBLIC "
                             "record in DIR (absolute, 0700, apart from every other location); trusts nothing")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-report")
    parser.add_argument("--stale-hours", type=int, default=console_data_age.DEFAULT_STALE_HOURS,
                        help="warn when an export exceeds this age in hours (1..168; default: %(default)s)")
    parser.add_argument("--kit-root")
    parser.add_argument("--meetings-dir", metavar="DIR", help="read-only campaign directory for calendar meetings")
    parser.add_argument("--as-of", help="YYYY-MM-DD; fixes the deadline day and health clock (UTC midnight)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-origin", metavar="URL", help="one exact HTTPS origin behind validated Access")
    parser.add_argument("--manual-events", metavar="DIR", help="private external manual-event journal directory")
    parser.add_argument("--actor", help="operator label for Reject and Edit (not authenticated identity)")
    parser.add_argument("--render", metavar="OUT.html", help="write a static, non-actionable snapshot and exit")
    parser.add_argument("--timer-unit", action="append", help="systemd user timer to report (repeatable)")
    parser.add_argument("--no-system", action="store_true", help="skip timer and disk checks")
    parser.add_argument("--mail-drafts-config", metavar="FILE",
                        help="owner-only mailbox config: after Approve, place that one draft in the Drafts folder")
    parser.add_argument("--send-config", metavar="FILE",
                        help="owner-only send.json: enables the Approve and send button (still off until enabled)")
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
        parse_as_of(args.as_of)
        _check_stale_hours(args.stale_hours)
        if args.decisions_dir is not None and args.export_root is None:
            raise PanelError("journal_needs_export")
        if (args.project is None) == (args.export_root is None) or (args.export_root is not None and (
                args.run_id != "auto" or args.render or args.send_config or args.mail_drafts_config)):
            raise PanelError("export_mode_invalid")
        try:
            console_manual_events.check_manual_events_dir(args.manual_events, args.project or args.export_root)
        except ValueError:
            raise PanelError("manual_events_dir_invalid") from None
        if args.render:
            model = load_dashboard(args.project, args.run_id, run_report_path=args.run_report, kit_root=args.kit_root,
                                   as_of=args.as_of, timers=timers, system=not args.no_system)
            project = Path(os.path.abspath(args.project))
            protected = [project / "processing-v1" / "ledger.sqlite", project / "approvals" / "queue.jsonl",
                         project / "run-outputs" / args.run_id / "outcomes" / "received-items.json"]
            protected += [Path(p) for p in (args.run_report,) if p]
            text = render_dashboard(model)
            if args.analysis_root is not None:  # the same renderer with no token: the list and exact text, no forms
                try:
                    root = console_findings.check_root(args.analysis_root, None, None)
                except ValueError:
                    raise PanelError("analysis_root_invalid") from None
                out = os.path.abspath(args.render)
                if out == root or out.startswith(root + os.sep):
                    raise PanelError("output_collides_with_source")
                text = text.replace("</main>", "<section id=\"finding-review\">%s</section></main>" % console_findings.render_body(console_findings.load(root), None), 1)
            text = console_data_age.insert(text, live=True, static=True, now=datetime.fromisoformat(model["captured_at"]))
            write_snapshot(args.render, text, protected)
            return 0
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
                              run_report_path=args.run_report, kit_root=args.kit_root, as_of=args.as_of,
                              timers=timers, system=not args.no_system, mail_drafts_config=args.mail_drafts_config,
                              send_config=args.send_config, public_origin=args.public_origin,
                              access_config=access, manual_events_dir=args.manual_events, meetings_dir=args.meetings_dir,
                              export_root=args.export_root, decisions_dir=args.decisions_dir, access_keys=args.access_keys,
                              analysis_root=args.analysis_root, flock_store=args.flock_store,
                              backup_alerts_dir=args.backup_alerts_dir, stale_hours=args.stale_hours,
                              phone_enrol_dir=args.phone_enrol_dir)
    except PanelError as error:
        print(error.code, file=sys.stderr)
        return 2 if error.code.endswith(("_invalid", "_required", "_unused", "_needs_export")) else 1
    except OSError:
        print("panel_start_failed", file=sys.stderr)
        return 1
    print(f"Records dashboard on http://127.0.0.1:{server.server_address[1]}/ (loopback only). " + (
        "Approve and send is configured (off until enabled)." if args.send_config else "Nothing is sent.")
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
