"""Private mailbox accountability. Count active arrivals independently of adoption and actual timeline events.

Never project header or message text. Owner reports and alerts receive only counts, age and fixed words.
"""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import os
from pathlib import Path

from . import approval_queue as aq
from .outcomes import mail_filing, received_items as ri, timeline

MODEL = "mail-coverage.json"
WINDOW = timedelta(minutes=60)


def model(project, now=None):
    """Read the sync inventory again at export. Include unadopted and not yet classified INBOX mail."""
    if not os.path.lexists(Path(project) / "mail-history"):
        return {"monitored": False}
    try:
        data, stamps = mail_filing.after_sync(project, lambda: mail_filing.snapshot(project))
        decisions, invalid = mail_filing.unmatched.current_link_rows(project)
        if invalid:
            raise ValueError("links_invalid")
        rows = []
        for key, sha in data["active"].items():
            if key[0] != "INBOX" or sha in data["non_case"]:
                continue
            if decisions.get(sha, {}).get("request_id") == "not_a_response":
                continue
            rows.append({"item_id": ri.item_id(sha), "received_at": stamps.get(key)})
        return {"monitored": True, "rows": rows, "synced_at": data["synced"]}
    except mail_filing.ERRORS:
        return {"state": "unavailable", "code": "mail_coverage_unavailable"}


def unavailable():
    return dict(check="agency_mail", state="stop", reason_code="agency_mail_unavailable", since=None, unhandled=None)


def _stamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("naive")
    return stamp.astimezone(timezone.utc)


def _verified(events, filing, dates):
    """Count actual dated placements only. A bad or truncated inventory cannot report zero."""
    from .outcomes import mail_views
    seen = set()
    for entry in filing["inbound"]:
        ident = entry["item_id"]
        if ident in seen or dates.get(ident) != _stamp(entry["received_at"]):
            raise ValueError("mail_identity")
        seen.add(ident)
    if any(h["item_id"] not in seen for h in filing["history"]):
        raise ValueError("mail_history")
    return mail_views.on_timeline(filing, events["requests"], events.get("agency_mail", {}).get("history", []))


def check(inventory, received, events, now):
    """Age from IMAP INTERNALDATE. Exact sixty-minute boundary, unaffected by the last poll or export time."""
    try:
        if inventory.get("state") == "unavailable" or inventory["monitored"] is not True:
            return unavailable()
        filing = received["mail_filing"]
        if (received["schema"] != ri.SCHEMA or events["schema"] != timeline.SCHEMA
                or received["run_id"] != events["run_id"] or filing.get("error") or not isinstance(inventory["rows"], list)):
            return unavailable()
        dates = {}
        for row in inventory["rows"]:
            ident, stamp = row["item_id"], _stamp(row["received_at"])
            if not aq.HEX64.fullmatch(ident) or ident in dates or stamp > now:
                return unavailable()
            dates[ident] = stamp
        seen = _verified(events, filing, dates)
        synced = _stamp(inventory["synced_at"]) if "synced_at" in inventory else None
        if synced and synced > now:
            return unavailable()
        stale = bool(synced and now - synced >= WINDOW)
        # A message first adopted after an hour can already have its timeline event by the next
        # assessment. Keep the late intake visible for a full day, separately from outstanding work.
        delayed = 0
        for entry in filing["inbound"]:
            if entry.get("adopted_at"):
                adopted = _stamp(entry["adopted_at"])
                if (now - timedelta(days=1) < adopted <= now and entry["item_id"] in seen
                        and adopted - dates[entry["item_id"]] >= WINDOW):
                    delayed += 1
        missing = [t for key, t in dates.items() if key not in seen]
        oldest = min(missing, default=None)
        late = sum(now - t >= WINDOW for t in missing)
        state, reason = (("stop", "agency_mail_overdue") if late else
                         ("warn", "agency_mail_waiting") if missing else
                         ("warn", "agency_mail_late_intake") if delayed else
                         ("warn", "agency_mail_old_snapshot") if stale else ("ok", "agency_mail_filed"))
        return dict(check="agency_mail", state=state, reason_code=reason, total=len(dates), unhandled=len(missing),
                    late_intake=delayed, synced_at=synced.isoformat() if synced else None, stale=stale,
                    overdue=late, since=oldest.isoformat() if oldest else None,
                    escalate_at=(oldest + WINDOW).isoformat() if oldest else None,
                    oldest_minutes=int((now - oldest).total_seconds() // 60) if oldest else None)
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
        return unavailable()


@lru_cache(maxsize=4)
def _pinner(root):
    """Reuse directory checks only. Re-read and hash all three inputs against this manifest on every assessment."""
    from . import console_snapshot
    return console_snapshot.Pinner(root)


def _confirmed(mail_store, synced, now):
    """The latest time the sealed inbox inventory is known to be the whole inbox (AGE-893).

    Only a records run writes an export, three times a day, so its own inbox check is soon over an hour old. The host
    mailbox poll records each successful check and stamps an arrival when it found new mail. A later good check with
    no mail stamp newer than the sealed one confirms the inventory. Any doubt keeps the sealed time.
    """
    from . import arrival
    try:
        sealed = _stamp(synced)
        root, pending, done = arrival._paths(mail_store)
        state = json.loads(arrival._read_bounded(root / "mail-poll" / "state.json", arrival.MAX_STAMP_BYTES))
        polled = _stamp(state["updated_at"])
        if not sealed < polled <= now:
            return synced
        # Pending first: a run claims a stamp by moving it under done/, so this order cannot miss one.
        names = os.listdir(pending)
        for run in os.listdir(done):
            if arrival.RUN_ID_RE.match(run):
                names += os.listdir(done / run)
        for found in filter(arrival.STAMP_NAME_RE.match, names):
            seen, source = found.split("-", 1)
            if source.startswith("mail") and datetime.strptime(seen, "%Y%m%dT%H%M%S.%fZ").replace(
                    tzinfo=timezone.utc) > sealed:
                return synced
        return polled.isoformat()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, arrival.ArrivalError):
        return synced


def _sealed(root, name, now, mail_store=None):
    from . import console_export as ce, console_snapshot as cs
    try:
        pin, raw = _pinner(str(root)).historical_sealed(name)
        files = aq._strict_load(raw, "export_manifest_invalid")["files"]
        source = cs.SnapshotSource(pin, expected=files)
        configured = ce.MODEL_DIR + "/" + MODEL in files
        inventory = source._doc(MODEL, aq.ApprovalQueueError) if configured else None
        if inventory is None or inventory.get("monitored") is False:
            key = "run-outputs/" + pin.run_id + "/outcomes/received-items.json"
            if key in files:
                doc = source.outcome("received-items.json", ri.SCHEMA, ri.MAX_OUTPUT_BYTES)
                if doc.get("mail_coverage_required") or (configured and "mail_filing" in doc):
                    return unavailable()
            return None  # pre-monitor exports or a project without a mailbox
        if not inventory.get("synced_at"):
            return unavailable()
        received = source.outcome("received-items.json", ri.SCHEMA, ri.MAX_OUTPUT_BYTES)
        events = source.outcome("timeline.json", timeline.SCHEMA, timeline.MAX_OUTPUT_BYTES)
        if mail_store is not None:
            inventory = dict(inventory, synced_at=_confirmed(mail_store, inventory["synced_at"], now))
        return check(inventory, received, events, now)
    except (cs.SnapshotError, ce.ExportError, *mail_filing.ERRORS):
        return unavailable()


def assess(project, run_id, now, *, export_root=None, mail_store=None):
    """Follow only the configured seal or the console's exact pin. A live project reads its own run.

    mail_store is the host poll's runtime directory: it can confirm the configured seal's inbox check, no more.
    """
    from . import console_snapshot as cs
    project = Path(project)
    try:
        if export_root is not None:
            current = Path(export_root) / "current"
            if current.is_symlink():
                target = os.readlink(current)
                name = cs.LINK.fullmatch(target)
                result = _sealed(export_root, name[1], now, mail_store) if name else unavailable()
                return result if os.readlink(current) == target else unavailable()
            if os.path.lexists(current) or (current.parent / "exports").exists():
                return unavailable()
        if project.parent.name == "exports" and cs.LINK.fullmatch("exports/" + project.name):
            return _sealed(project.parent.parent, project.name, now)
        if not os.path.lexists(project / "mail-history"):
            return None
        if run_id is None or not timeline._RUN_ID.fullmatch(run_id):
            return unavailable()
        folder = ri._safe_dir(project / "run-outputs" / run_id / "outcomes")
        received = timeline._loads(timeline._read_bytes(folder / "received-items.json"))
        events = timeline._loads(timeline._read_bytes(folder / "timeline.json"))
        if events["run_id"] != run_id:
            return unavailable()
        return check(model(project), received, events, now)
    except mail_filing.ERRORS:
        return unavailable()


def status(result):
    if not result:
        return ""
    n = result.get("unhandled")
    if type(n) is not int:
        return "unhandled agency mail unknown"
    late = result["overdue"]
    detail = f" ({late} overdue)" if late else ""
    if result.get("late_intake"):
        detail += " · %d filed after late intake" % result["late_intake"]
    if result.get("stale"):
        detail += " · inbox snapshot at least one hour old"
    return f"unhandled agency mail {n}" + detail


def _emails(n):
    return "1 email" if n == 1 else "%d emails" % n


def words(result):
    """The console's plain sentences for one check (AGE-3184). The census of 12-17 read "Unhandled agency mail 0 ·
    inbox snapshot at least one hour old · Inbox through Dec 16, 08:30 PM PST · Check the timeline" on Go-live and
    What changed. Same facts in words: how many agency emails are not on What happened yet, how many waited over an
    hour, and when mail was last checked. status() keeps the short form for the owner's health line and alerts."""
    n = result.get("unhandled")
    if type(n) is not int:
        return "We could not check whether every email from an agency is on What happened."
    if not n:
        text = "Every email from an agency is on What happened."
    else:
        late = result.get("overdue") or 0
        text = "%s from %s not on What happened yet" % (
            _emails(n), "an agency is" if n == 1 else "agencies are")
        if late:
            text += "; " + ("it came in" if n == 1 else "all came in" if late == n else
                            "%d came in" % late) + " over an hour ago"
        text += "."
    if result.get("late_intake"):
        k = result["late_intake"]
        text += " In the last day, %s reached What happened more than an hour after %s came in." % (
            _emails(k), "it" if k == 1 else "they")
    if result.get("synced_at"):
        from zoneinfo import ZoneInfo
        from .console_layout import day
        local = _stamp(result["synced_at"]).astimezone(ZoneInfo("America/Los_Angeles"))
        when = "%s at %d:%02d %s" % (day(local), local.hour % 12 or 12, local.minute, "AM" if local.hour < 12 else "PM")
        # RETURN #2590: an old time is the age of the copy read here (a pinned export can hold an hour-old mail check
        # after a newer one succeeded), so it is not said as when mail was last checked.
        text += (" The copy of the mail check shown here is from %s, over an hour old." if result.get("stale") else
                 " Mail checked %s.") % when
    return text


def needs_you(result):
    """An email is not on What happened yet, or the check failed: the reader has something to look at. A late email
    already filed, or an old copy of the check, leaves nothing to do (AGE-3184)."""
    unhandled = (result or {}).get("unhandled")
    return bool(result) and (result.get("state") == "stop" or type(unhandled) is not int or unhandled > 0)


def banner(result, *, show_clear=True, calm=False):
    """Counts stay visible between consecutive quiet runs, even when the change list is empty. calm: the caller shows
    this only when every email is filed (Home under the tasks, What changed), so nothing is left to do and it is never red."""
    from .outcomes.reading import esc
    if not result or (result["state"] == "ok" and not show_clear):
        return ""
    red = not calm and (result["state"] == "stop" or result.get("late_intake"))
    attrs = 'role="alert" class="diag overdue"' if red else 'role="status"'
    link = '<a href="/timeline">Open What happened</a>'
    return '<p %s><strong>%s</strong> %s</p>' % (attrs, esc(words(result)), link)


def for_page(options):
    if not options.get("project"):
        return None
    from . import admin_panel
    return assess(options["project"], options.get("run_id"), admin_panel.parse_as_of(options.get("as_of"))[0])
