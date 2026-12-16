"""One data-age strip for private console responses and static renders."""
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import console_automation, pipeline_health, run_report


DEFAULT_STALE_HOURS = 13
MAX_STALE_HOURS = 168
PACIFIC = ZoneInfo("America/Los_Angeles")
RUN_STAMP = re.compile(r"run_([0-9]{8}T[0-9]{6}Z)_[0-9a-f]{8}")
TECH = '<details class="tech"><summary>Technical details</summary>'


def _run_start(run_id):
    match = RUN_STAMP.fullmatch(run_id)
    if match is not None:
        try:
            return datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _reports(path, now):
    """Use the health report format and recent window for this configured target only."""
    path = Path(path)
    latest = console_automation.report(path, now)["data"]
    if latest is not None:
        yield latest
    if path.name != "run-report.json":
        return
    directory = path.parent / "reports"
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return
        names = sorted(p for p in directory.iterdir() if p.suffix == ".json" and RUN_STAMP.fullmatch(p.stem))
    except OSError:
        return
    for file in names[-pipeline_health.LIMITS["report_window"]:]:
        data = console_automation.report(file, now)["data"]
        if data is not None and data["run_id"] == file.stem:
            yield data


def _newer_run(path, pin, exported, now):
    if not path:
        return False
    reports = list(_reports(path, now))
    # Prefer the real start of the pinned run, then its encoded start. For a legacy
    # ID of unknown age, only a run that started after the export proves it is newer.
    start = next((run_report._parse_utc(r["started_at"]) for r in reports if r["run_id"] == pin.run_id), None)
    start = start or _run_start(pin.run_id) or exported
    return any(r["run_id"] != pin.run_id and run_report._parse_utc(r["started_at"]) > start for r in reports)


def _pacific(stamp):
    return stamp.astimezone(PACIFIC).strftime("%H:%M PT, %Y-%m-%d")


# Plain words (AGE-3184, G 12-12): the strip says when the records were last updated, never a run id or "export".
# The exact run and export stay in the page footer, folded under Technical details.
UNKNOWN = "Last updated: unknown"


def _when(stamp):
    local = stamp.astimezone(PACIFIC)
    return f"{local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"


def _ago(age):
    hours = age // timedelta(hours=1)
    if hours < 1:
        return "less than an hour ago"
    if hours < 48:
        return "1 hour ago" if hours == 1 else f"{hours} hours ago"
    return f"{age.days} days ago"


def _export_label(pin, path, now, stale_hours):
    try:
        exported = datetime.fromisoformat(pin.exported_at)
        if exported.tzinfo is None or exported > now:
            return UNKNOWN, None
        exported = exported.astimezone(timezone.utc)
        stamp = _when(exported)
    except (TypeError, ValueError, OverflowError):
        return UNKNOWN, None
    age = now - exported
    label = f"Last updated {stamp} ({_ago(age)})"
    if age > timedelta(hours=stale_hours):
        reason = f"more than {stale_hours} hours old."
    elif _newer_run(path, pin, exported, now):
        reason = "a newer update has finished but is not shown here yet."
    else:
        return label, None
    return label, reason


def _fold_footer(body):
    """Fold the footer's run and export names (admin_panel._send) under Technical details; the bytes stay intact."""
    page, footer, tail = body.rpartition('<footer class="muted">')
    content, end, rest = tail.partition("</footer>")
    if not footer or not content.startswith("<p>Run ") or not rest.startswith("</main>"):
        return body
    # A page that already ends on its own Technical details fold (only closing tags after it, e.g. Draft history)
    # takes the footer into that fold, last: two "Technical details" one under the other read as clutter.
    last = _last_page_fold(page)
    if last is not None:
        return page[:last] + footer + content + end + page[last:] + rest
    return (page + footer + TECH + content + "</details>" + end + rest)


def _last_page_fold(page):
    """Index of the closing </details> of the page's last top-level Technical details fold, when only closing tags
    and spaces follow it; else None (a fold nested in another fold, or text or a link after it, never takes it)."""
    stack, last = [], None
    for tag in re.finditer(r"<details\b|</details>", page):
        if tag.group(0) == "</details>":
            if not stack:
                return None  # unbalanced: leave the page alone
            opened = stack.pop()
            last = tag.start() if not stack and page.startswith(TECH, opened) else None
        else:
            stack.append(tag.start())
    if stack or last is None or not re.fullmatch(r"(?:\s|</(?!details)[a-z]+>)*", page[last + len("</details>"):]):
        return None
    return last


def _into_box_fold(body, footer):
    """body with footer put first inside the box's own top-level Technical details fold (the box starts at
    <!--run-stamp-->), or None when the box has no such fold. Folds nested deeper, and folds after the box, never
    take it."""
    start = body.find("<!--run-stamp-->")
    depth = 0
    for tag in re.finditer(r"<details\b|</details>", body[start:]):
        at = start + tag.start()
        if tag.group(0) == "</details>":
            if not depth:
                return None  # the box ended
            depth -= 1
        elif not depth and body.startswith(TECH, at):
            return body[:at + len(TECH)] + footer + body[at + len(TECH):]
        else:
            depth += 1
    return None


def insert(body, *, live=False, pin=None, now=None, report_path=None, stale_hours=DEFAULT_STALE_HOURS, static=False):
    """Insert after the shared header; preserve empty redirects and headerless result fragments."""
    if not body:
        return body
    label, reason = UNKNOWN, None
    if live:
        label = "Live project data"
        if static:
            label += f" · Static snapshot rendered {_pacific(now)}"
    elif pin is not None:
        label, reason = _export_label(pin, report_path, now, stale_hours)
    if reason:
        label += f' <strong style="color:#b00020">Out of date: {reason}</strong>'
    strip = f'<div class="data-age" style="grid-column:1/-1;overflow-wrap:anywhere">{label}</div>'
    if "<!--run-stamp-->" in body:
        # The panel appends the pin footer just before </main>. Keep the exact
        # export identity with its timestamp, out of the task's reading order.
        page, footer, tail = body.rpartition('<footer class="muted">')
        if pin is not None and footer and "</footer></main>" in tail:
            content, end, rest = tail.partition("</footer>")
            # AGE-3184 census 12-16: the box opened "Last updated ..." then "Run run_..., export ..., exported
            # 2026-...Z." in plain view. The run and export names fold under Technical details, as on Home and the
            # error pages (_fold_footer); the footer line itself stays byte for byte (the host console readback).
            # A box with its own Technical details takes the footer into that fold: one fold per box, not two.
            body = page + rest
            merged = _into_box_fold(body, footer + content + end)
            if merged is None:
                strip += footer + TECH + content + "</details>" + end
            else:
                body = merged
        body = body.replace("<!--run-stamp-->", strip, 1)
        if not reason and label != UNKNOWN:
            return body
        warning = "This data may be out of date." if reason else "We could not check when this data was updated."
        strip = ('<p class="freshness" role="status"><strong>' + warning +
                 '</strong> Check the latest records before acting.</p>')
    elif pin is not None:
        body = _fold_footer(body)
    head, header, rest = body.partition("</header>")
    return head + header + strip + rest if header else body
