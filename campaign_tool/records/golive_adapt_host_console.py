"""Capture and derive stage A1 evidence: the installed host console service serves its export.

``capture`` is a read-only readback of one running ``campaign_tool.records panel`` user
service: its systemd invocation (unchanged across the capture), the process argv and
working tree revision, a 127.0.0.1-only listener owned by that process, and one loopback
``GET /board`` whose footer must name the export its own ``--export-root`` currently pins.
It prints the readback JSON on stdout. It never starts, stops or reloads a unit, never
writes a file and never contacts anything but 127.0.0.1.

``adapt`` turns saved readback bytes into one A1 live row bound to their digest. It
needs the expected installed revision; anything else (for example a saved A3
console-check transcript) is refused as bad input. A pass proves loopback service only,
never Access, phone login or the A3/A4 checks.
"""

import argparse
import hashlib
import html
import http.client
import io
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone

from . import console_check, console_snapshot, golive_evidence

SCHEMA = "records-host-console-readback-v1"
MAX_BYTES = 64 * 1024
MAX_AGE = timedelta(hours=24)
PANEL = ["-m", "campaign_tool.records", "panel"]
_HEX40 = re.compile(r"[0-9a-f]{40}")
_INVOCATION = re.compile(r"[0-9a-f]{32}")
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_KEYS = {"schema", "observed_at", "unit", "state", "invocation", "invocation_after", "main_pid", "main_pid_after",
         "nrestarts", "nrestarts_after", "argv", "cwd", "revision", "source_clean", "source_newer", "port",
         "export_root", "listeners", "export", "board"}
_BOARD_KEYS = {"status", "csp", "marker", "sha256", "bytes"}
_EXPORT_KEYS = {"run_id", "name", "exported_at"}
_LISTENER_KEYS = {"address", "owned"}


# ---- capture (read-only) ----

def _show(unit):
    done = subprocess.run(["systemctl", "--user", "show", unit, "-p",
                           "ActiveState,SubState,InvocationID,MainPID,NRestarts"],
                          capture_output=True, text=True, timeout=5)
    props = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    return (f"{props.get('ActiveState', '')}/{props.get('SubState', '')}", props.get("InvocationID", ""),
            int(props.get("MainPID") or 0), int(props.get("NRestarts") or 0))


def _process(pid):
    with open(f"/proc/{pid}/cmdline", "rb") as stream:
        argv = [part.decode("utf-8", "replace") for part in stream.read().split(b"\0") if part]
    cwd = os.readlink(f"/proc/{pid}/cwd")
    with open(f"/proc/{pid}/stat", "rb") as stream:
        ticks = int(stream.read().rpartition(b")")[2].split()[19])
    with open("/proc/stat", "rb") as stream:
        boot = next(int(line.split()[1]) for line in stream if line.startswith(b"btime "))
    sockets = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("socket:["):
            sockets.add(target[8:-1])
    return argv, cwd, boot + ticks / os.sysconf("SC_CLK_TCK"), sockets


def _git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=10)


def _source(cwd, started):
    """Revision, clean tracked tree, and tracked Python files modified after the process started."""
    head = _git(cwd, "rev-parse", "HEAD")
    status = _git(cwd, "status", "--porcelain", "--untracked-files=no")
    files = _git(cwd, "ls-files", "-z", "campaign_tool")
    if head.returncode or status.returncode or files.returncode:
        return None, False, 0
    newer = sum(1 for name in files.stdout.split("\0")
                if name.endswith(".py") and os.stat(os.path.join(cwd, name)).st_mtime > started)
    return head.stdout.strip(), status.stdout == "", newer


def _listeners(port, sockets):
    """Every LISTEN socket on ``port`` in this network namespace, and whether ``sockets`` owns it."""
    found = []
    for table, width in (("/proc/net/tcp", 4), ("/proc/net/tcp6", 16)):
        try:
            with open(table) as stream:
                lines = stream.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            address, _, hexport = fields[1].partition(":")
            if fields[3] != "0A" or int(hexport, 16) != port:
                continue
            raw = bytes.fromhex(address)
            # The kernel prints each 32-bit word in host (little-endian) order.
            raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
            ip = ipaddress.ip_address(raw) if len(raw) == width else None
            found.append({"address": f"{ip}:{port}", "owned": fields[9] in sockets})
    return sorted(found, key=lambda item: item["address"])


def _option(argv, name):
    return argv[argv.index(name) + 1] if name in argv[:-1] else None


def _board(port, pin):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/board", headers={"Connection": "close"})
        with connection.getresponse() as response:
            body = response.read(4 * 1024 * 1024 + 1)
            status, csp = response.status, response.headers.get_all("Content-Security-Policy")
    except (OSError, http.client.HTTPException):
        return {"status": 0, "csp": False, "marker": False, "sha256": None, "bytes": 0}
    finally:
        connection.close()
    # The exact footer admin_panel._send adds to every export page (esc == html.escape, quote=True).
    marker = None if pin is None else "<p>Run %s, export %s, exported %s.</p>" % (
        html.escape(pin.run_id, quote=True), html.escape(pin.name, quote=True), html.escape(pin.exported_at, quote=True))
    return {"status": status, "csp": csp == [console_check.CSP],
            "marker": marker is not None and marker.encode("utf-8") in body,
            "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}


def capture(unit, now=None):
    """Return one readback dict of ``unit``; reads only, writes nothing."""
    state, invocation, pid, restarts = _show(unit)
    argv, cwd, started, sockets = _process(pid) if pid > 0 else ([], "", 0.0, set())
    revision, clean, newer = _source(cwd, started) if cwd else (None, False, 0)
    port_text, root = _option(argv, "--port"), _option(argv, "--export-root")
    port = int(port_text) if port_text and port_text.isdigit() and 0 < int(port_text) < 65536 else 0
    pin = None
    if root:
        try:
            with redirect_stderr(io.StringIO()):
                pin = console_snapshot.Pinner(root).pin()
        except console_snapshot.SnapshotError:
            pin = None
    board = _board(port, pin) if port else {"status": 0, "csp": False, "marker": False, "sha256": None, "bytes": 0}
    listeners = _listeners(port, sockets) if port else []
    state_after, invocation_after, pid_after, restarts_after = _show(unit)
    now = now or datetime.now(timezone.utc)
    return {
        "schema": SCHEMA, "observed_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "unit": unit, "state": state if state == state_after else f"{state}->{state_after}",
        "invocation": invocation, "invocation_after": invocation_after, "main_pid": pid, "main_pid_after": pid_after,
        "nrestarts": restarts, "nrestarts_after": restarts_after, "argv": argv, "cwd": cwd, "revision": revision,
        "source_clean": clean, "source_newer": newer, "port": port, "export_root": root, "listeners": listeners,
        "export": None if pin is None else {"run_id": pin.run_id, "name": pin.name, "exported_at": pin.exported_at},
        "board": board,
    }


# ---- adapt (pure) ----

def _parse(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise ValueError("readback must be bounded bytes")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=golive_evidence._unique_object)
    except (ValueError, RecursionError):
        raise ValueError("readback is not JSON") from None
    if (not isinstance(value, dict) or value.keys() != _KEYS or value["schema"] != SCHEMA
            or not isinstance(value["observed_at"], str) or not _STAMP.fullmatch(value["observed_at"])
            or not isinstance(value["argv"], list) or not all(isinstance(item, str) for item in value["argv"])
            or not isinstance(value["listeners"], list)
            or not all(isinstance(item, dict) and item.keys() == _LISTENER_KEYS for item in value["listeners"])
            or not isinstance(value["board"], dict) or value["board"].keys() != _BOARD_KEYS
            or not (value["export"] is None or isinstance(value["export"], dict)
                    and value["export"].keys() == _EXPORT_KEYS)):
        raise ValueError("not a host console readback")
    return value


def _problem(value, engine):
    """The first problem code, in a fixed order, or None."""
    argv = value["argv"]
    if value["state"] != "active/running" or not isinstance(value["main_pid"], int) or value["main_pid"] <= 0:
        return "HOST_SERVICE_NOT_RUNNING"
    if (not isinstance(value["invocation"], str) or not _INVOCATION.fullmatch(value["invocation"])
            or value["invocation_after"] != value["invocation"] or value["main_pid_after"] != value["main_pid"]
            or value["nrestarts_after"] != value["nrestarts"]):
        return "HOST_INVOCATION_CHANGED"
    if not any(argv[index:index + 3] == PANEL for index in range(len(argv))):
        return "HOST_NOT_PANEL"
    if value["revision"] != engine:
        return "HOST_REVISION_MISMATCH"
    if value["source_clean"] is not True or value["source_newer"] != 0:
        return "HOST_SOURCE_CHANGED"
    port = value["port"]
    if (not isinstance(port, int) or not 0 < port < 65536
            or value["listeners"] != [{"address": f"127.0.0.1:{port}", "owned": True}]):
        return "HOST_NOT_LOOPBACK"
    if value["export"] is None:
        return "HOST_EXPORT_UNAVAILABLE"
    board = value["board"]
    if board["status"] != 200 or board["csp"] is not True or board["marker"] is not True:
        return "HOST_BOARD_MISMATCH"
    return None


def records(raw, now, *, engine, name="host-console.json"):
    """Return one A1 live row from saved readback bytes; bad input raises ValueError."""
    if not isinstance(engine, str) or not _HEX40.fullmatch(engine):
        raise ValueError("expected engine must be a 40-hex revision")
    if now.utcoffset() is None:
        raise ValueError("evaluation clock must be timezone-aware")
    value = _parse(raw)
    observed = datetime.strptime(value["observed_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if observed > now:
        raise ValueError("future observation time")
    if now - observed > MAX_AGE:
        raise ValueError("observation older than 24 hours")
    problem = _problem(value, engine)
    row = {
        "schema": "records-golive-evidence-v1", "stage": "A1", "kind": "live",
        "result": "fail" if problem else "pass", "recorded_at": value["observed_at"],
        # Engine stays null: the console revision is checked above and bound by the
        # source digest; naming it here would make it the ledger's newest engine.
        "engine": None, "actor": "operator", "codes": [problem] if problem else [],
        "source": {"schema": SCHEMA, "sha256": hashlib.sha256(raw).hexdigest(), "name": name},
    }
    golive_evidence.validate(row)
    return row


def _now():
    return datetime.now(timezone.utc)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="golive_adapt_host_console", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    take = commands.add_parser("capture", help="print one read-only readback of the console service")
    take.add_argument("--unit", default="records-console.service")
    adapt = commands.add_parser("adapt", help="derive one A1 live row from saved readback bytes")
    adapt.add_argument("readback")
    adapt.add_argument("--engine", required=True, help="expected installed 40-hex revision")
    adapt.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "capture":
        try:
            print(json.dumps(capture(args.unit), sort_keys=True))
        except (OSError, ValueError, subprocess.SubprocessError):
            print("HOST_CONSOLE_CAPTURE_FAILED", file=sys.stderr)
            return 2
        return 0
    try:
        fd = os.open(args.readback, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("readback must be a regular file")
            raw = source.read(MAX_BYTES + 1)
        row = records(raw, _now(), engine=args.engine, name=os.path.basename(args.readback))
    except (OSError, ValueError, OverflowError):
        print("HOST_CONSOLE_EVIDENCE_BAD_INPUT", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([row]))
    else:
        print(row["stage"], row["kind"], row["result"], row["recorded_at"], row["source"]["schema"],
              ",".join(row["codes"]) or "-", sep="\t")
    return 0 if row["result"] == "pass" else 2


if __name__ == "__main__":
    raise SystemExit(main())
