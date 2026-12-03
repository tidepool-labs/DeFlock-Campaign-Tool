"""Capture and derive stage A1 evidence: the installed host console service serves its export.

``capture`` is a read-only readback of one running ``campaign_tool.records panel`` user
service: its systemd invocation (unchanged across the capture), the process argv and
in-process source attestation, a 127.0.0.1-only listener owned by that process, and one loopback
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
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypeGuard

from . import console_check, console_export, console_snapshot, golive_evidence

SCHEMA = "records-host-console-readback-v2"
_SOURCE_PREFIX = "RECORDS_PANEL_SOURCE_V1 "
MAX_BYTES = 64 * 1024
MAX_BOARD_BYTES = 4 * 1024 * 1024
MAX_AGE = timedelta(hours=24)
PANEL = ["-m", "campaign_tool.records", "panel"]
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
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
    restarts = props.get("NRestarts", "")
    if done.returncode or not re.fullmatch(r"[0-9]+", restarts):
        raise ValueError("systemd restart count unavailable")
    return (f"{props.get('ActiveState', '')}/{props.get('SubState', '')}", props.get("InvocationID", ""),
            int(props.get("MainPID") or 0), int(restarts))


def _process(pid):
    with open(f"/proc/{pid}/cmdline", "rb") as stream:
        argv = [part.decode("utf-8", "replace") for part in stream.read().split(b"\0") if part]
    cwd = os.readlink(f"/proc/{pid}/cwd")
    sockets = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("socket:["):
            sockets.add(target[8:-1])
    return argv, cwd, _started(pid), sockets


def _started(pid):
    with open(f"/proc/{pid}/stat", "rb") as stream:
        ticks = int(stream.read().rpartition(b")")[2].split()[19])
    with open("/proc/stat", "rb") as stream:
        boot = next(int(line.split()[1]) for line in stream if line.startswith(b"btime "))
    # /proc/stat's boot timestamp is rounded down to whole seconds.
    return boot + ticks / os.sysconf("SC_CLK_TCK")


def _git(cwd, *args):
    return subprocess.run(["git", "--no-optional-locks", "-C", cwd, *args], capture_output=True, text=True, timeout=10)


def _source(root, started, origins=()):
    """Check a source checkout identified by loaded modules, never by the service cwd."""
    top = _git(root, "rev-parse", "--show-toplevel")
    head = _git(root, "rev-parse", "HEAD")
    status = _git(root, "status", "--porcelain", "--untracked-files=all", "--", "campaign_tool")
    files = _git(root, "ls-files", "-z", "campaign_tool")
    if (any(result.returncode for result in (top, head, status, files))
            or Path(top.stdout.strip()) != root or not _HEX40.fullmatch(head.stdout.strip())):
        return None, False, 0
    tracked = {root / name for name in files.stdout.split("\0") if name.endswith(".py")}
    if not tracked or any(origin not in tracked for origin in origins):
        return None, False, 0
    newer = 0
    for path in tracked:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or path.resolve() != path:
            return None, False, 0
        if max(info.st_mtime, info.st_ctime) > started:
            newer += 1
    return head.stdout.strip(), status.stdout == "", newer


def _loaded_source(panel_spec, started):
    """Only attest a Git source install with the actual loaded Records entry point and panel."""
    try:
        panel = Path(panel_spec.origin).resolve(strict=True)
        if panel.parts[-3:] != ("campaign_tool", "records", "admin_panel.py"):
            return None
        root = panel.parents[2]
        entry = getattr(sys.modules.get("__main__"), "__spec__", None)
        if getattr(entry, "name", None) != "campaign_tool.records.__main__":
            return None
        spec_list = [entry, panel_spec] + [getattr(module, "__spec__", None)
                     for name, module in tuple(sys.modules.items())
                     if name == "campaign_tool" or name.startswith("campaign_tool.")]
        origins = [Path(spec.origin).resolve(strict=True) for spec in spec_list]
        revision, clean, newer = _source(root, started, origins)
        if revision and clean and not newer:
            return {"root": str(root), "revision": revision}
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def log_panel_source(panel_spec):
    """Emit a local startup witness, with nothing added to web responses."""
    try:
        proof = _loaded_source(panel_spec, _started(os.getpid()))
    except (OSError, ValueError, IndexError, StopIteration):
        return
    if proof is not None:
        print(_SOURCE_PREFIX + json.dumps(proof), flush=True)


def _journal_source(unit, invocation, pid, started):
    if not _INVOCATION.fullmatch(invocation):
        return None, False, 0
    try:
        done = subprocess.run(["journalctl", "--user", "--no-pager", "-o", "cat", "-n", "2",
                               "--grep", "^" + _SOURCE_PREFIX, "_TRANSPORT=stdout",
                               f"_SYSTEMD_USER_UNIT={unit}", f"_SYSTEMD_INVOCATION_ID={invocation}",
                               f"_PID={pid}"], capture_output=True, text=True, timeout=5)
        lines = done.stdout.splitlines()
        if done.returncode or len(lines) != 1 or not lines[0].startswith(_SOURCE_PREFIX):
            return None, False, 0
        proof = json.loads(lines[0][len(_SOURCE_PREFIX):], object_pairs_hook=golive_evidence._unique_object)
        if (not isinstance(proof, dict) or proof.keys() != {"root", "revision"}
                or not isinstance(proof["root"], str) or not os.path.isabs(proof["root"])):
            return None, False, 0
        # Do not let a new checkout at the same path inherit the startup attestation.
        result = _source(Path(proof["root"]), started)
        return result if result[0] == proof["revision"] else (None, False, 0)
    except (OSError, ValueError, RecursionError, RuntimeError, subprocess.SubprocessError):
        return None, False, 0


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


def _panel_args(argv):
    from .admin_panel import panel_parser

    # Match the service's interpreter prefix, not a panel-looking argument value.
    for index in (1, 2):
        if argv[index:index + 3] == PANEL and (index == 1 or argv[1] == "-B"):
            try:
                with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    return panel_parser().parse_args(argv[index + 3:])
            except SystemExit:
                return None
    return None


def _board(port, pin):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/board", headers={"Connection": "close"})
        with connection.getresponse() as response:
            body = response.read(MAX_BOARD_BYTES + 1)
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
    from .admin_panel import PanelError, export_root_from_cwd

    state, invocation, pid, restarts = _show(unit)
    argv, cwd, started, sockets = _process(pid) if pid > 0 else ([], "", 0.0, set())
    args = _panel_args(argv)
    port = args.port if args and 0 < args.port < 65536 else 0
    try:
        root = export_root_from_cwd(args.export_root, cwd) if args and cwd else None
    except PanelError:
        root = None
    pin = None
    if root:
        try:
            with redirect_stderr(io.StringIO()):
                pin = console_snapshot.Pinner(root).pin()
        except console_snapshot.SnapshotError:
            pin = None
    board = _board(port, pin) if port else {"status": 0, "csp": False, "marker": False, "sha256": None, "bytes": 0}
    listeners = _listeners(port, sockets) if port else []
    revision, clean, newer = _journal_source(unit, invocation, pid, started) if args else (None, False, 0)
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

def _text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and "\0" not in value


def _count(value):
    return type(value) is int and value >= 0


def _parse(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise ValueError("readback must be bounded bytes")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=golive_evidence._unique_object)
    except (ValueError, RecursionError):
        raise ValueError("readback is not JSON") from None
    if (not isinstance(value, dict) or value.keys() != _KEYS or value["schema"] != SCHEMA
            or not isinstance(value["observed_at"], str) or not _STAMP.fullmatch(value["observed_at"])
            or not all(_text(value[key]) for key in ("unit", "state", "invocation", "invocation_after", "cwd"))
            or not all(_count(value[key]) for key in ("main_pid", "main_pid_after", "nrestarts", "nrestarts_after",
                                                     "source_newer", "port"))
            or type(value["source_clean"]) is not bool
            or not (value["revision"] is None or _text(value["revision"]) and _HEX40.fullmatch(value["revision"]))
            or not (value["export_root"] is None or _text(value["export_root"]))
            or not isinstance(value["argv"], list) or not all(_text(item) for item in value["argv"])
            or not isinstance(value["listeners"], list)
            or not all(isinstance(item, dict) and item.keys() == _LISTENER_KEYS
                       and _text(item["address"]) and type(item["owned"]) is bool for item in value["listeners"])
            or not isinstance(value["board"], dict) or value["board"].keys() != _BOARD_KEYS
            or not (value["export"] is None or isinstance(value["export"], dict)
                    and value["export"].keys() == _EXPORT_KEYS and all(map(_text, value["export"].values())))):
        raise ValueError("not a host console readback")
    board = value["board"]
    digest = board["sha256"]
    if (not _count(board["status"]) or not _count(board["bytes"])
            or type(board["csp"]) is not bool or type(board["marker"]) is not bool
            or not (digest is None and board["status"] == 0 and board["bytes"] == 0
                    or _text(digest) and _HEX64.fullmatch(digest))):
        raise ValueError("not a host console readback")
    return value


def _export_matches(value, args, observed):
    """Check saved identity and argv without consulting the adapter's filesystem."""
    root, cwd, export = value["export_root"], value["cwd"], value["export"]
    if (export is None or not root or not os.path.isabs(root) or not os.path.isabs(cwd)
            or not args.export_root or args.run_id != "auto" or args.project is not None or args.render is not None):
        return False
    expected = os.path.normpath(os.path.join(cwd, args.export_root))
    if (root != expected or not console_export.RUN_ID.fullmatch(export["run_id"])
            or not console_export.NAME.fullmatch(export["name"]) or export["name"][17:] != export["run_id"]
            or not _STAMP.fullmatch(export["exported_at"])):
        return False
    try:
        exported = datetime.strptime(export["exported_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return exported <= observed


def _problem(value, engine, observed):
    """The first problem code, in a fixed order, or None."""
    if not value["unit"].endswith(".service") or value["state"] != "active/running" or value["main_pid"] <= 0:
        return "HOST_SERVICE_NOT_RUNNING"
    if (not _INVOCATION.fullmatch(value["invocation"])
            or value["invocation_after"] != value["invocation"] or value["main_pid_after"] != value["main_pid"]
            or value["nrestarts_after"] != value["nrestarts"]):
        return "HOST_INVOCATION_CHANGED"
    args = _panel_args(value["argv"])
    if args is None:
        return "HOST_NOT_PANEL"
    if value["revision"] != engine:
        return "HOST_REVISION_MISMATCH"
    if value["source_clean"] is not True or value["source_newer"] != 0:
        return "HOST_SOURCE_CHANGED"
    port = value["port"]
    if (not 0 < port < 65536 or port != args.port
            or value["listeners"] != [{"address": f"127.0.0.1:{port}", "owned": True}]):
        return "HOST_NOT_LOOPBACK"
    if not _export_matches(value, args, observed):
        return "HOST_EXPORT_UNAVAILABLE"
    board = value["board"]
    if board["status"] != 200 or not board["csp"] or not board["marker"] or not 0 < board["bytes"] <= MAX_BOARD_BYTES:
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
    problem = _problem(value, engine, observed)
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
