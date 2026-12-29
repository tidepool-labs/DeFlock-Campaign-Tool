#!/usr/bin/env python3
"""Render the records runtime templates into a private output directory.

    python3 deploy/records-runtime/render.py --values VALUES.json --out DIR \
        --target TEST=deploy/records-runtime/targets/stub.json.in [--target ...]

VALUES.json is a flat object mapping each placeholder name (without @) to a
string. The renderer fails closed. It refuses a missing, unknown or
shell-unsafe value, a leftover placeholder, an invalid stage plan, a timer
whose OnCalendar lines are not exactly the validated schedule, a timer without
Persistent=true, a budget that does not fit the unit's 47 minute
TimeoutStartSec, and a MIN_FREE_BYTES free-space threshold that is not a
canonical byte count between 64 MiB and 1 PiB (or a wrapper template that
lost the placeholder). It also refuses an output directory that already has files
or sits inside a Git checkout, because rendered files hold private host
values.

The timer calendar is data. VALUES.json may set TIMER_DAYS (default Mon..Fri; a
list such as Mon,Wed,Fri, or daily), TIMER_TIMES (default 07:00,15:00; ascending
HH:MM, at least 60 minutes apart) and TIMER_TIMEZONE (default America/Los_Angeles;
any IANA zone). Each OnCalendar line is built from those after strict validation
(campaign_tool.records.schedule, the same rules `records pipeline-health` uses) and, where
`systemd-analyze` exists, checked by `systemd-analyze calendar`. Persistent=true
stays, so a slot missed during downtime catches up.

BACKUP_DIR (the backup folder as the container sees it) also renders the daily backup, records-backup-check.service
and .timer. It needs BACKUP_HOST_DIR (the same folder on the host), ANALYSIS_ROOT, DECISIONS_DIR and the CONTAINER_*
values, and a RECORDS_ROOT that ends in processing-v1. BACKUP_ROOTS (optional, HOST:CONTAINER[,HOST:CONTAINER...]) names
the folders outside the project that database rows point into.

SEND_SWITCH (always DECISIONS_DIR/SEND-ON) also renders the sender of approved letters, records-letter-send.service and .timer. It
needs CONSOLE_EXPORT_DIR, WRITER_LEASE and the CONTAINER_* values. Rendering or installing it sends nothing: without that file the
service does not start.

With --analysis-root ROOT (and the CONTAINER_* values) it also renders run-analysis.sh (0700), records-analysis.service
and records-analysis.timer; without it the output is exactly as before. With --analysis-findings-only the wrapper
does not read or import the packet outbox.

Opt-in console units (DFCON17-15): VALUES.json keys console_port (1024..65535, not 8781) and console_export_root
(absolute), required together, optionally console_decisions_dir, also render records-console.service (loopback
panel) and records-console-check.service/.timer (hourly `records console-check`). Any other
send/bind/console key, a port equal to another rendered listener, a half pair, or a console_decisions_dir different
from DECISIONS_DIR (approvals journaled where the wrapper never replays them) is refused before any write.
console_check_port (instead of console_port, with console_export_root, without console_decisions_dir) renders ONLY
records-console-check.service/.timer, byte-identical to the group's pair, for a console installed by another step; that
port may be the reserved 8781 because the check only probes it and nothing rendered listens on it.

Output: run-records.sh (0700), records-run.service, records-run.timer,
records-arrival.path, records-arrival.service, records-health.service,
records-health.timer and targets/NAME.json (0600). Installing them into the private runtime and the
systemd user directory is a separate, owner-approved cutover step (plan T17).
Nothing here installs, enables or starts anything.
"""
import argparse
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool.records import run_orchestrator, schedule as records_schedule  # noqa: E402
from campaign_tool.records.portal.policy import FETCH_MIN_TOTAL_BYTES, MAX_DOCUMENT_BYTES  # noqa: E402

TEMPLATES = (("run-records.sh.in", "run-records.sh", 0o700),
             ("records-run.service.in", "records-run.service", 0o600),
             ("records-run.timer.in", "records-run.timer", 0o600),
             ("records-arrival.path.in", "records-arrival.path", 0o600),
             ("records-arrival.service.in", "records-arrival.service", 0o600),
             ("records-health.service.in", "records-health.service", 0o600),
             ("records-health.timer.in", "records-health.timer", 0o600))
MAIL_ARRIVAL_TEMPLATES = (("mail-arrival-stamp.sh.in", "mail-arrival-stamp.sh", 0o700),)
# Marker lines that bracket the optional console-export post-step in run-records.sh.in.
CONSOLE_BLOCK = re.compile(r"^# CONSOLE-EXPORT-BEGIN.*?^# CONSOLE-EXPORT-END\n", re.MULTILINE | re.DOTALL)
# Nested inside it: rendered only when DECISIONS_DIR (the host journal directory of `records panel --decisions-dir`) is given too.
DECISIONS_BLOCK = re.compile(r"^# DECISIONS-APPLY-BEGIN.*?^# DECISIONS-APPLY-END\n", re.MULTILINE | re.DOTALL)
# The same journal in run-analysis.sh.in: analysis-tick applies the finding decisions that decisions-apply leaves alone.
FINDING_DECISIONS_BLOCK = re.compile(r"^# FINDING-DECISIONS-BEGIN.*?^# FINDING-DECISIONS-END\n", re.MULTILINE | re.DOTALL)
# DF-1618: the worker-side writer lease in run-records.sh.in, rendered only when WRITER_LEASE (host path of the lease
# file) and CONTAINER_WRITER_LEASE (the same file inside the records container) are both given.
WRITER_LEASE_BLOCK = re.compile(r"^# WRITER-LEASE-BEGIN.*?^# WRITER-LEASE-END\n", re.MULTILINE | re.DOTALL)
WRITER_LEASE_KEYS = ("WRITER_LEASE", "CONTAINER_WRITER_LEASE")
# Rendered only when BACKUP_DIR (the backup directory as mounted in the container) is given; see backup_values.
BACKUP_CHECK_TEMPLATES = (("records-backup-check.service.in", "records-backup-check.service", 0o600),
                          ("records-backup-check.timer.in", "records-backup-check.timer", 0o600))
BACKUP_PATHS = ("ANALYSIS_ROOT", "BACKUP_DIR", "BACKUP_HOST_DIR", "CONTAINER_PROJECT_DIR", "DECISIONS_DIR", "ENGINE_DIR",
                "RECORDS_ROOT", "RUNTIME_DIR")
MOUNT_PATH = re.compile(r"(?:/[A-Za-z0-9_.+=-]+)+")  # no comma and no colon: docker reads those as the end of a path
# Rendered only when ANALYSIS_ROOT (render.py --analysis-root) is given; the container values it needs
# (CONTAINER_USER, CONTAINER_ENGINE_DIR, CONTAINER_PYTHON, CONTAINER_PROJECT_DIR) must then be in VALUES.
ANALYSIS_TEMPLATES = (("run-analysis.sh.in", "run-analysis.sh", 0o700),
                      ("records-analysis.service.in", "records-analysis.service", 0o600),
                      ("records-analysis.timer.in", "records-analysis.timer", 0o600))
ANALYSIS_PACKET_BEGIN = "# ANALYSIS-PACKET-IMPORT-BEGIN\n"
ANALYSIS_PACKET_END = "# ANALYSIS-PACKET-IMPORT-END\n"
# Rendered only when SEND_SWITCH, the switch file of campaign_tool/records/letter_send.py, is given.
SEND_TEMPLATES = (("records-letter-send.service.in", "records-letter-send.service", 0o600),
                  ("records-letter-send.timer.in", "records-letter-send.timer", 0o600))
# DFCON17-15: rendered only when console_port and console_export_root are both given (lower-case keys, popped
# from VALUES before the shell-safe check; console_decisions_dir is optional). The panel is hard-bound to
# 127.0.0.1 and has no bind option, so no value may add a bind or any other panel flag.
CONSOLE_TEMPLATES = (("records-console.service.in", "records-console.service", 0o600),
                     ("records-console-check.service.in", "records-console-check.service", 0o600),
                     ("records-console-check.timer.in", "records-console-check.timer", 0o600))
# console_check_port instead of console_port renders ONLY the check pair (no panel) for a console that is already
# installed by another step, so that port may be a reserved one (8781); it never listens and has no decisions dir.
CONSOLE_CHECK_TEMPLATES = CONSOLE_TEMPLATES[1:]
CONSOLE_KEYS = {"console_port", "console_check_port", "console_export_root", "console_decisions_dir"}
CONSOLE_PORT_RANGE = (1024, 65535)
CONSOLE_RESERVED_PORTS = {8781}  # the existing SSH-fallback console
CONSOLE_PANEL_FLAGS = {"--export-root", "--run-id", "--run-report", "--port", "--actor", "--decisions-dir",
                       "--backup-alerts-dir"}
REFUSED_KEY = re.compile(r"send|bind|listen|mail_?drafts|manual_?events")
LISTENER_PORT = re.compile(r"--port[= ](\d+)|ListenStream=(?:[^\s]*:)?(\d+)\s*$", re.MULTILINE)
PLACEHOLDER = re.compile(r"@([A-Z][A-Z0-9_]*)@")
SAFE_VALUE = re.compile(r"^[A-Za-z0-9_./:+=,-]+$")
ABSOLUTE = {"ANALYSIS_ROOT", "BACKUP_DIR", "ENGINE_DIR", "DOCKER", "TIMEOUT", "FLOCK", "RUNTIME_DIR", "HOST_PYTHON",
            "NOTIFY_PY", "NOTIFY_ENV_FILE", "CONSOLE_EXPORT_DIR", "DECISIONS_DIR", "RUN_RECORDS_SH", "STUB_FIXTURE", "RECORDS_DROP_DIR",
            # Host path of the records root holding ledger.sqlite (health check only).
            "RECORDS_ROOT",
            # Container stage plans (targets/test-container.json.in,
            # targets/live-container.json.in and the Phase 2 OCR plans
            # targets/live-ocr-container.json.in and
            # targets/live-ocr-vision-container.json.in).
            # CONTAINER_OCR_VISION_CONFIG is the owner-only local-vision-config-v1
            # inside the container; only the live-ocr-vision plan uses (and so
            # requires) it.
            "CONTAINER_OCR_VISION_CONFIG",
            "CONTAINER_ENGINE_DIR", "CONTAINER_PROJECT_DIR", "CONTAINER_APPROVAL_FILE",
            "CONTAINER_PYTHON", "CONTAINER_SYNC_SCRIPT", "ADOPTION_CONFIG",
            # PORTAL-ARGV-1: root-owned egress policy of the opt-in live-portal plan only.
            "PORTAL_EGRESS_FILE",
            # AUD-DF1: the TEST plan's own sandbox project, adoption config and approval file.
            "CONTAINER_PROJECT_DIR_TEST", "ADOPTION_CONFIG_TEST", "CONTAINER_APPROVAL_FILE_TEST",
            # DF-1618: the writer lease file, host and container paths.
            "WRITER_LEASE", "CONTAINER_WRITER_LEASE"}
INTEGERS = {"RUN_UID", "DOCKER_WAIT_ATTEMPTS", "DOCKER_WAIT_DELAY", "DOCKER_WAIT_MAX_DELAY",
            "DOCKER_CMD_TIMEOUT", "DOCKER_WAIT_DEADLINE", "NOTIFY_TIMEOUT", "RUN_BUDGET_SECONDS",
            "MIN_FREE_BYTES"}
# PORTAL-ARGV-1: the portal engine's own bounds (portal/engine.py Limits, portal/policy.py
# fetch_settings), checked here so a bad cap is a render refusal and not a run-time refusal.
PORTAL_BOUNDS = {"PORTAL_MAX_ITEMS": (1, 1000), "PORTAL_MAX_BYTES": (1, MAX_DOCUMENT_BYTES),
                 "PORTAL_TOTAL_BYTES": (FETCH_MIN_TOTAL_BYTES, 1024 ** 3), "PORTAL_REQUEST_TIMEOUT": (1, 120)}
# Free-space preflight (Fable audit F4(a)): bytes that must be available on
# the RUNTIME_DIR filesystem before a run starts. The floor refuses values
# that would make the check meaningless (0, or a unit slip such as "2" for
# 2 GiB); the ceiling (1 PiB) refuses typos and keeps shell arithmetic safe.
MIN_FREE_BYTES_FLOOR = 64 * 1024 ** 2
MIN_FREE_BYTES_CEILING = 1024 ** 5
# Worst case of the wrapper's df probe (DF_TIMEOUT + kill grace), which runs
# before the Docker wait and so counts against RUN_BUDGET_SECONDS.
DF_PROBE_SECONDS = 10 + 2
TARGET_NAMES = {"DEFAULT_TARGET", "SCHEDULED_TARGET"}
# Supplied per target by the renderer, never by VALUES.json.
RESERVED = {"RUN_ANALYSIS_SH", "TARGET_NAME", "TIMER_ONCALENDAR", "HEALTH_DAYS", "HEALTH_TIMES", "HEALTH_TIMEZONE",
            "HEALTH_EXTRA_ARGS", "BACKUP_PROJECT", "BACKUP_ROOT_MOUNTS", "BACKUP_FLOOR"}
# Health-unit flags derived from optional values (ANALYSIS-HEALTH-1): each check runs only once its root is rendered.
HEALTH_FLAGS = (("ANALYSIS_ROOT", "--analysis-root"), ("CONSOLE_EXPORT_DIR", "--console-export-root"))
# Optional timer calendar inputs; absent means the default weekday schedule.
TIMER_KEYS = ("TIMER_DAYS", "TIMER_TIMES", "TIMER_TIMEZONE")
# Safety placeholders a template must keep: a wrapper template that dropped
# the free-space preflight would otherwise render cleanly without it.
REQUIRED_PLACEHOLDERS = {"mail-arrival-stamp.sh.in": {"ENGINE_DIR", "HOST_PYTHON", "RUNTIME_DIR"},
                         "run-records.sh.in": {"MIN_FREE_BYTES", "RECORDS_DROP_DIR", "SCHEDULED_TARGET"},
                         "records-arrival.path.in": {"RECORDS_DROP_DIR", "RUNTIME_DIR"},
                         "records-arrival.service.in": {"RUN_RECORDS_SH"},
                         "records-health.service.in": {"RECORDS_ROOT", "RUNTIME_DIR", "SCHEDULED_TARGET"}}
UNIT_TIMEOUT_SECONDS = 47 * 60
KILL_GRACE = 2
BACKSTOP_GRACE = 15
SAFETY_MARGIN = 30
ONCALENDAR_LINE = re.compile(r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:\.\.(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun))?"
                             r"(?:,(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:\.\.(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun))?)* )?"
                             r"\*-\*-\* (?:[01][0-9]|2[0-3]):[0-5][0-9]:00 [A-Za-z][A-Za-z0-9_+-]*"
                             r"(?:/[A-Za-z0-9_+-]+){0,2}")


class RenderError(ValueError):
    pass


def split_console(values):
    """Return (values without console_* keys, validated console values or None). Refuses before any write."""
    if not isinstance(values, dict):
        raise RenderError("values: expected a JSON object")
    console = {key: value for key, value in values.items() if key in CONSOLE_KEYS}
    rest = {key: value for key, value in values.items() if key not in CONSOLE_KEYS}
    for key in rest:
        lower = key.lower()
        if key != "SEND_SWITCH" and REFUSED_KEY.search(lower) or (lower.startswith("console_") and key != "CONSOLE_EXPORT_DIR"):
            raise RenderError(f"{key}: refused; the console is loopback-only with no send config, bind or extra flags "
                              f"(only console_port, console_check_port, console_export_root and console_decisions_dir "
                              f"are accepted)")
    if not console:
        return rest, None
    check_only = "console_check_port" in console
    if check_only and ("console_port" in console or "console_decisions_dir" in console):
        raise RenderError("console_check_port: renders only the check pair for an installed console; "
                          "not with console_port or console_decisions_dir")
    port_key = "console_check_port" if check_only else "console_port"
    if "console_decisions_dir" in console and not {"console_port", "console_export_root"} <= set(console):
        raise RenderError("console_decisions_dir: needs console_port and console_export_root")
    if set(console) & {port_key, "console_export_root"} != {port_key, "console_export_root"}:
        raise RenderError(f"console: {port_key} and console_export_root are required together")
    port = console[port_key]
    if isinstance(port, bool) or not (isinstance(port, int) or isinstance(port, str)
                                      and re.fullmatch(r"[1-9][0-9]{0,4}", port)):
        raise RenderError(f"{port_key}: expected a decimal integer")
    port = int(port)
    reserved = set() if check_only else CONSOLE_RESERVED_PORTS
    if not CONSOLE_PORT_RANGE[0] <= port <= CONSOLE_PORT_RANGE[1] or port in reserved:
        raise RenderError(f"{port_key}: expected {CONSOLE_PORT_RANGE[0]} to {CONSOLE_PORT_RANGE[1]}"
                          + (f", not {sorted(reserved)}" if reserved else ""))
    checked = {"CONSOLE_PORT": str(port), "CHECK_ONLY": check_only}
    for key, name in (("console_export_root", "CONSOLE_EXPORT_ROOT"), ("console_decisions_dir", "CONSOLE_DECISIONS_DIR")):
        if key not in console:
            continue
        value = console[key]
        if not isinstance(value, str) or not SAFE_VALUE.match(value) or not value.startswith("/") \
                or os.path.normpath(value) != value or value == "/":
            raise RenderError(f"{key}: expected a normalised absolute shell-safe path")
        checked[name] = value
    checked["CONSOLE_DECISIONS_ARGS"] = (f" --decisions-dir {checked['CONSOLE_DECISIONS_DIR']}"
                                         if "CONSOLE_DECISIONS_DIR" in checked else "")
    return rest, checked


def check_decisions_pairing(values, console):
    """Refuse a panel journal directory that differs from the wrapper's DECISIONS_DIR (D49 finding).

    The panel appends approvals to `<console_decisions_dir>/decisions.jsonl`; the wrapper's apply step replays
    `$DECISIONS_DIR/decisions.jsonl` and returns quietly when that file is absent. Two different directories would
    record approvals that are never applied. The comparison is exact: the console value is already normalised, so a
    DECISIONS_DIR that only normalises to it (`..`, `.`, `//`, trailing slash) is refused too, because `..` after a
    symlinked component can name another directory than the lexical result. Either one alone is unchanged (staged
    roll-out)."""
    panel = (console or {}).get("CONSOLE_DECISIONS_DIR")
    wrapper = values.get("DECISIONS_DIR")
    if panel is not None and wrapper is not None and panel != wrapper:
        raise RenderError("console_decisions_dir: differs from DECISIONS_DIR (must be the identical normalised "
                          "path); approvals the panel records would never be applied by the wrapper")


def check_console_listener(port, files):
    """Refuse a console port equal to another rendered unit's explicit listener port."""
    for output, text, _ in files:
        for match in LISTENER_PORT.finditer(text):
            if int(match.group(1) or match.group(2)) == int(port):
                raise RenderError(f"console_port: {port} is already listened on by {output}")


def check_console_service(text):
    """The rendered panel argv may only carry the expected flags, never a bind."""
    start = next((line for line in text.splitlines() if line.startswith("ExecStart=")), "")
    flags = {token.split("=", 1)[0] for token in start.split() if token.startswith("--")}
    if flags - CONSOLE_PANEL_FLAGS:
        raise RenderError(f"console service: unexpected flag(s) {sorted(flags - CONSOLE_PANEL_FLAGS)}")


def check_values(values):
    if not isinstance(values, dict):
        raise RenderError("values: expected a JSON object")
    for key, value in values.items():
        if key in RESERVED:
            raise RenderError(f"{key}: reserved; set per target by the renderer")
        if not isinstance(value, str) or not SAFE_VALUE.match(value):
            raise RenderError(f"{key}: value must be a non-empty shell-safe word")
        if key in ABSOLUTE and not value.startswith("/"):
            raise RenderError(f"{key}: expected an absolute path")
        if (key in INTEGERS or key in PORTAL_BOUNDS) and not value.isdigit():
            raise RenderError(f"{key}: expected a non-negative integer")
        if key in TARGET_NAMES and not run_orchestrator.TARGET_RE.match(value):
            raise RenderError(f"{key}: expected an upper-case target name")
    timer_schedule(values)
    check_portal_values(values)
    if "RELEASE_COMMIT" in values and not re.fullmatch(r"[0-9a-f]{40}", values["RELEASE_COMMIT"]):
        raise RenderError("RELEASE_COMMIT: expected 40 lower-case hex characters")
    if "EXPECTED_IMAGE" in values and not re.fullmatch(r"sha256:[0-9a-f]{64}",
                                                       values["EXPECTED_IMAGE"]):
        raise RenderError("EXPECTED_IMAGE: expected sha256:<64 hex>")
    if "MIN_FREE_BYTES" in values:
        check_min_free_bytes(values["MIN_FREE_BYTES"])
    if "ANALYSIS_ROOT" in values and os.path.normpath(values["ANALYSIS_ROOT"]) != values["ANALYSIS_ROOT"]:
        raise RenderError("ANALYSIS_ROOT: expected a normalised absolute path")
    if "RECORDS_DROP_DIR" in values:
        check_drop_dir(values["RECORDS_DROP_DIR"], values.get("RUNTIME_DIR"))
    lease = [key for key in WRITER_LEASE_KEYS if key in values]
    if lease and len(lease) != len(WRITER_LEASE_KEYS):
        raise RenderError("writer lease: WRITER_LEASE and CONTAINER_WRITER_LEASE are required together")
    for key in lease:
        if os.path.normpath(values[key]) != values[key]:
            raise RenderError(f"{key}: expected a normalised absolute path")


def check_portal_values(values):
    """Portal download values are all-or-nothing and inside the engine's limits (PORTAL-ARGV-1)."""
    given = [key for key in ("PORTAL_EGRESS_FILE", *PORTAL_BOUNDS) if key in values]
    if given and len(given) != 1 + len(PORTAL_BOUNDS):
        raise RenderError(f"portal: PORTAL_EGRESS_FILE and every PORTAL_* cap are required together; "
                          f"missing {sorted({'PORTAL_EGRESS_FILE', *PORTAL_BOUNDS} - set(given))}")
    for key, (low, high) in PORTAL_BOUNDS.items():
        if key in values and not re.fullmatch(r"[1-9][0-9]*", values[key]):
            raise RenderError(f"{key}: expected a positive decimal integer without leading zeros")
        if key in values and not low <= int(values[key]) <= high:
            raise RenderError(f"{key}: expected {low} to {high}")
    if "PORTAL_MAX_BYTES" in values and int(values["PORTAL_TOTAL_BYTES"]) < int(values["PORTAL_MAX_BYTES"]):
        raise RenderError("PORTAL_TOTAL_BYTES: must be at least PORTAL_MAX_BYTES")


def timer_schedule(values):
    """The validated timer calendar from the optional TIMER_* values (default: weekdays twice a day)."""
    default = records_schedule.DEFAULT_SCHEDULE
    try:
        return records_schedule.Schedule(values.get("TIMER_DAYS", default.days_spec),
                                         values.get("TIMER_TIMES", default.times_spec),
                                         values.get("TIMER_TIMEZONE", default.timezone))
    except records_schedule.ScheduleError as exc:
        raise RenderError(f"timer: {exc}") from None


def check_drop_dir(drop, runtime):
    """The drop folder must be a normalised absolute path apart from the runtime tree.

    The runtime tree holds the arrival stamps, done/, reports and receipts, so a
    drop folder equal to, inside or around it would let the pipeline's own output
    re-trigger the path unit.
    """
    path = PurePosixPath(drop)
    if os.path.normpath(drop) != drop or drop == "/":
        raise RenderError("RECORDS_DROP_DIR: expected a normalised absolute path")
    if runtime is not None:
        other = PurePosixPath(os.path.normpath(runtime))
        if path == other or path in other.parents or other in path.parents:
            raise RenderError("RECORDS_DROP_DIR: must be separate from RUNTIME_DIR "
                              "(arrival, done and report trees)")


def check_min_free_bytes(value):
    """Validate the free-space preflight threshold (canonical decimal bytes)."""
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise RenderError("MIN_FREE_BYTES: expected a positive decimal byte count "
                          "without leading zeros")
    number = int(value)
    if number < MIN_FREE_BYTES_FLOOR:
        raise RenderError(f"MIN_FREE_BYTES: {number} is below the {MIN_FREE_BYTES_FLOOR} byte "
                          f"floor (64 MiB); the value is in bytes, not GiB")
    if number > MIN_FREE_BYTES_CEILING:
        raise RenderError(f"MIN_FREE_BYTES: {number} exceeds the {MIN_FREE_BYTES_CEILING} byte "
                          f"ceiling (1 PiB)")


def check_budget(values):
    number = {key: int(values[key]) for key in INTEGERS}
    total = (number["RUN_BUDGET_SECONDS"] + BACKSTOP_GRACE + KILL_GRACE
             + number["NOTIFY_TIMEOUT"] + KILL_GRACE + SAFETY_MARGIN)
    if total > UNIT_TIMEOUT_SECONDS:
        raise RenderError(f"budget: RUN_BUDGET_SECONDS + notify + grace = {total}s exceeds the "
                          f"{UNIT_TIMEOUT_SECONDS}s unit timeout")
    readiness = (DF_PROBE_SECONDS + number["DOCKER_WAIT_DEADLINE"]
                 + 3 * (number["DOCKER_CMD_TIMEOUT"] + KILL_GRACE))
    if readiness >= number["RUN_BUDGET_SECONDS"]:
        raise RenderError(f"budget: worst-case Docker readiness {readiness}s leaves no time "
                          f"inside RUN_BUDGET_SECONDS")
    if number["DOCKER_WAIT_ATTEMPTS"] < 1 or number["DOCKER_CMD_TIMEOUT"] < 1 \
            or number["NOTIFY_TIMEOUT"] < 1:
        raise RenderError("budget: attempts and timeouts must be at least 1")


def substitute(text, values, where):
    missing = sorted({name for name in PLACEHOLDER.findall(text) if name not in values})
    if missing:
        raise RenderError(f"{where}: no value for {missing}")
    rendered = PLACEHOLDER.sub(lambda match: values[match.group(1)], text)
    if "@" in rendered and PLACEHOLDER.search(rendered):
        raise RenderError(f"{where}: placeholder left after rendering")
    return rendered


def check_timer(text, expected=None):
    """Refuse a timer whose OnCalendar lines are not exactly the validated schedule's, or that lost Persistent=true."""
    expected = (expected or records_schedule.DEFAULT_SCHEDULE).on_calendar()
    slots = [line.split("=", 1)[1].strip() for line in text.splitlines()
             if line.startswith("OnCalendar=")]
    if slots != expected:
        raise RenderError(f"timer: expected OnCalendar slots {expected}, got {slots}")
    for slot in slots:
        if not ONCALENDAR_LINE.fullmatch(slot):
            raise RenderError(f"timer: unsafe OnCalendar value {slot!r}")
    if "Persistent=true" not in text.splitlines():
        raise RenderError("timer: Persistent=true is required so a missed slot catches up after downtime")
    analyzer = shutil.which("systemd-analyze")
    if analyzer:  # the strict pattern above is the fallback where systemd is absent
        for slot in slots:
            try:
                result = subprocess.run([analyzer, "calendar", slot], capture_output=True, text=True,
                                        timeout=20, check=False)
            except (OSError, subprocess.SubprocessError):
                continue
            if result.returncode != 0:
                raise RenderError(f"timer: systemd-analyze rejected OnCalendar {slot!r}")


def check_health_timer(text):
    """The health timer must fire hourly and catch up after downtime."""
    lines = text.splitlines()
    if [line for line in lines if line.startswith("OnCalendar=")] != ["OnCalendar=hourly"]:
        raise RenderError("health timer: OnCalendar must be exactly hourly")
    if "Persistent=true" not in lines:
        raise RenderError("health timer: Persistent=true is required")


def inside_git_checkout(path):
    for parent in [path, *path.parents]:
        if (parent / ".git").exists():
            return True
    return False


def plan_projects(config):
    """Normalised ``--project`` values of a stage plan's enabled stages."""
    return {PurePosixPath(os.path.normpath(value)) for stage in config["stages"]
            if stage.get("enabled", True)
            for flag, value in zip(stage["argv"], stage["argv"][1:]) if flag == "--project"}


def backup_values(values):
    """The derived words of the backup unit, after every path it mounts was checked. No mount may hide another one: a set
    would then say BACKUP_OK without the records behind it."""
    missing = sorted(set(BACKUP_PATHS) - set(values))
    if missing:
        raise RenderError(f"BACKUP_DIR: the backup unit needs {missing}")
    roots = [pair.split(":") for pair in values["BACKUP_ROOTS"].split(",")] if "BACKUP_ROOTS" in values else []
    for key, path in [(key, values[key]) for key in BACKUP_PATHS] + [("BACKUP_ROOTS", path) for pair in roots for path in pair]:
        if not MOUNT_PATH.fullmatch(path) or os.path.normpath(path) != path:
            raise RenderError(f"{key}: expected a normalised absolute path without comma or colon")
    if any(len(pair) != 2 for pair in roots):
        raise RenderError("BACKUP_ROOTS: expected HOST:CONTAINER[,HOST:CONTAINER...]")
    records = PurePosixPath(values["RECORDS_ROOT"])
    if records.name != "processing-v1":
        raise RenderError("RECORDS_ROOT: must end in processing-v1; the folder that holds it is the project to back up")
    host = [("RECORDS_ROOT", str(records.parent)), ("BACKUP_HOST_DIR", values["BACKUP_HOST_DIR"]),
            ("BACKUP_HOST_DIR", values["BACKUP_HOST_DIR"] + "-alerts")]
    container = [("CONTAINER_PROJECT_DIR", values["CONTAINER_PROJECT_DIR"]), ("BACKUP_DIR", values["BACKUP_DIR"]),
                 ("BACKUP_DIR", values["BACKUP_DIR"] + "-alerts"), ("ANALYSIS_ROOT", values["ANALYSIS_ROOT"] + "/.analysis"),
                 ("DECISIONS_DIR", values["DECISIONS_DIR"]), *(("BACKUP_ROOTS", inner) for _, inner in roots)]
    for places in (host, container):
        for (key, one), (other, two) in itertools.combinations(places, 2):
            if os.path.commonpath((one, two)) in (one, two):
                raise RenderError(f"{other}: lies in or around {key}, and one mount of the backup unit would hide the other")
    return {"BACKUP_PROJECT": str(records.parent), "BACKUP_FLOOR": str(2 * int(values["MIN_FREE_BYTES"])),
            "BACKUP_ROOT_MOUNTS": "".join(f" --mount type=bind,src={outer},dst={inner},readonly" for outer, inner in roots)}


def check_overlap(plans):
    """Refuse a TEST plan whose project equals, holds or lies inside a LIVE plan's (AUD-DF1)."""
    for test_name, test in plans:
        for live_name, live in plans:
            if test["mode"] == "test" and live["mode"] == "live" and any(
                    a == b or a in b.parents or b in a.parents
                    for a in plan_projects(test) for b in plan_projects(live)):
                raise RenderError(f"target {test_name}: test plan project overlaps live target "
                                  f"{live_name}'s project")


def render(values, targets, out, *, analysis_findings_only=False):
    values, console = split_console(values)
    check_values(values)
    if analysis_findings_only and "ANALYSIS_ROOT" not in values:
        raise RenderError("--analysis-findings-only requires an analysis root")
    check_decisions_pairing(values, console)
    out = Path(out).resolve()
    if inside_git_checkout(out):
        raise RenderError("out: refusing to write rendered private files inside a Git checkout")
    if out.exists() and any(out.iterdir()):
        raise RenderError("out: directory exists and is not empty")
    timer = timer_schedule(values)
    names = [name for name, _ in targets]
    if len(set(names)) != len(names):
        raise RenderError("targets: duplicate target name")
    for key in TARGET_NAMES:
        if key in values and values[key] not in names:
            raise RenderError(f"{key}: {values[key]} has no rendered stage plan (--target)")

    used = set()
    files = []
    if "DECISIONS_DIR" in values and "CONSOLE_EXPORT_DIR" not in values:
        raise RenderError("DECISIONS_DIR: needs CONSOLE_EXPORT_DIR (the apply step runs before the console export)")
    plans = []
    templates = TEMPLATES + (MAIL_ARRIVAL_TEMPLATES if "RECORDS_DROP_DIR" in values else ())
    for template, output, mode in templates:
        text = (HERE / template).read_text(encoding="utf-8")
        found = set(PLACEHOLDER.findall(text))
        missing_required = sorted(REQUIRED_PLACEHOLDERS.get(template, set()) - found)
        if missing_required:
            raise RenderError(f"{template}: template lost required placeholder(s) "
                              f"{missing_required}")
        used.update(found)
        extra = {"TIMER_ONCALENDAR": "\n".join("OnCalendar=" + line for line in timer.on_calendar()),
                 "HEALTH_DAYS": timer.days_spec, "HEALTH_TIMES": timer.times_spec,
                 "HEALTH_TIMEZONE": timer.timezone,
                 "HEALTH_EXTRA_ARGS": "".join(f" {flag} {values[key]}" for key, flag in HEALTH_FLAGS if key in values)}
        if "CONSOLE_EXPORT_DIR" not in values:  # the post-step exists only when its target is given
            text = CONSOLE_BLOCK.sub("", text)
        if "DECISIONS_DIR" not in values:
            text = DECISIONS_BLOCK.sub("", text)
        if "WRITER_LEASE" not in values:
            text = WRITER_LEASE_BLOCK.sub("", text)
        files.append((output, substitute(text, {**values, **extra}, template), mode))
    backup = {**values, **backup_values(values)} if "BACKUP_DIR" in values else {}
    for template, output, mode in BACKUP_CHECK_TEMPLATES if backup else ():
        text = (HERE / template).read_text(encoding="utf-8")
        used.update(PLACEHOLDER.findall(text), ["BACKUP_ROOTS"])
        files.append((output, substitute(text, backup, template), mode))
    if "SEND_SWITCH" in values and values["SEND_SWITCH"] != values.get("DECISIONS_DIR", "") + "/SEND-ON":
        raise RenderError("SEND_SWITCH: must be DECISIONS_DIR/SEND-ON, the file that the sender reads")
    for template, output, mode in SEND_TEMPLATES if "SEND_SWITCH" in values else ():
        text = (HERE / template).read_text(encoding="utf-8")
        used.update(PLACEHOLDER.findall(text))
        files.append((output, substitute(text, values, template), mode))
    for template, output, mode in ANALYSIS_TEMPLATES if "ANALYSIS_ROOT" in values else ():
        text = (HERE / template).read_text(encoding="utf-8")
        if template == "run-analysis.sh.in":
            before, begin, remainder = text.partition(ANALYSIS_PACKET_BEGIN)
            block, end, after = remainder.partition(ANALYSIS_PACKET_END)
            if not begin or not end or text.count(begin) != 1 or text.count(end) != 1:
                raise RenderError(f"{template}: expected one packet import block")
            text = before + ("S_IMPORT=disabled\n" if analysis_findings_only else block) + after
            if analysis_findings_only and "analysis-packets-import" in text:
                raise RenderError(f"{template}: packet import outside its block")
            if "DECISIONS_DIR" not in values:
                text = FINDING_DECISIONS_BLOCK.sub("", text)
        used.update(PLACEHOLDER.findall(text))
        sh = str(PurePosixPath(values["RUN_RECORDS_SH"]).with_name("run-analysis.sh"))
        files.append((output, substitute(text, {**values, "RUN_ANALYSIS_SH": sh}, template), mode))
    for name, template in targets:
        if not run_orchestrator.TARGET_RE.match(name):
            raise RenderError(f"target {name!r}: expected an upper-case target name")
        text = Path(template).read_text(encoding="utf-8")
        used.update(set(PLACEHOLDER.findall(text)) - RESERVED)
        rendered = substitute(text, {**values, "TARGET_NAME": name}, f"target {name}")
        try:
            config = run_orchestrator.validate_target_config(json.loads(rendered))
        except ValueError as exc:
            raise RenderError(f"target {name}: {exc}") from None
        if config["target"] != name:
            raise RenderError(f"target {name}: stage plan names target {config['target']}")
        files.append((f"targets/{name}.json", rendered, 0o600))
        plans.append((name, config))
    check_overlap(plans)
    if console:  # opt-in console group; the other units above are untouched
        check_only = console.pop("CHECK_ONLY")
        console["CONSOLE_BACKUP_ARGS"] = f" --backup-alerts-dir {values['RUNTIME_DIR']}/backup" if backup else ""
        calendar = {"HEALTH_DAYS": timer.days_spec, "HEALTH_TIMES": timer.times_spec, "HEALTH_TIMEZONE": timer.timezone}
        if not check_only:
            check_console_listener(console["CONSOLE_PORT"], files)
        for template, output, mode in CONSOLE_CHECK_TEMPLATES if check_only else CONSOLE_TEMPLATES:
            text = (HERE / template).read_text(encoding="utf-8")
            used.update(PLACEHOLDER.findall(text))
            files.append((output, substitute(text, {**values, **console, **calendar}, template), mode))
        if not check_only:
            check_console_service(next(text for output, text, _ in files if output == "records-console.service"))
        check_health_timer(next(text for output, text, _ in files if output == "records-console-check.timer"))
    unknown = sorted(set(values) - used - set(TIMER_KEYS))
    if unknown:
        raise RenderError(f"values: unknown placeholder(s) {unknown}")
    check_budget(values)
    check_timer(next(text for output, text, _ in files if output == "records-run.timer"), timer)
    check_health_timer(next(text for output, text, _ in files if output == "records-health.timer"))

    old_umask = os.umask(0o077)
    try:
        (out / "targets").mkdir(parents=True, exist_ok=True)
        for output, text, mode in files:
            path = out / output
            path.write_text(text, encoding="utf-8")
            path.chmod(mode)
    finally:
        os.umask(old_umask)
    return [output for output, _, _ in files]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Render the records runtime templates.")
    parser.add_argument("--values", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--target", action="append", default=[], metavar="NAME=TEMPLATE",
                        required=True)
    parser.add_argument("--analysis-root", help="also render the off-by-default analysis cycle kit for this root")
    parser.add_argument("--analysis-findings-only", action="store_true",
                        help="omit the canonical packet import step from the analysis cycle")
    args = parser.parse_args(argv)
    try:
        values = json.loads(Path(args.values).read_text(encoding="utf-8"))
        if args.analysis_root is not None and isinstance(values, dict):
            values["ANALYSIS_ROOT"] = args.analysis_root
        targets = []
        for spec in args.target:
            name, sep, template = spec.partition("=")
            if not sep or not template:
                raise RenderError(f"--target {spec!r}: expected NAME=TEMPLATE")
            targets.append((name, template))
        written = render(values, targets, args.out, analysis_findings_only=args.analysis_findings_only)
    except (OSError, ValueError) as exc:
        print(f"render: refused: {exc}", file=sys.stderr)
        return 1
    for output in written:
        print(f"rendered {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
