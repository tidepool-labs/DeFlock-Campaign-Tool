"""records quiescence-audit: one-moment check of every known records writer (DFGL-12B).

Writes ``records-quiescence-v1`` evidence for ``records backup``. Unit states come from a file the operator captured
(``systemctl --user show -p Id,ActiveState,SubState <units>``); this module never calls systemctl. The run lock is one
check among several and never decides alone. The evidence is an attestation the operator makes; nothing authenticates it.
"""
import argparse
import errno
import fcntl
import hashlib
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone

from .runtime_fds import receive_runtime_fds, RuntimeSocketError, RUNTIME_SOCKET_UNSAFE

PROC_ROOT = "/proc"
MAX_AGE = 120
MAX_UNITS = 65536
MOUNT_ALIAS_INVALID = "MOUNT_ALIAS_INVALID"
WRITER_UNITS = (
    "records-run.service", "records-run.timer", "records-arrival.path", "records-arrival.service",
    "deflockslo-daily-mail.service", "deflockslo-daily-mail.timer", "records-console.service",
    "records-analysis.service", "records-analysis.timer")


def _units(path):
    """(check, codes). The capture is stale unless its ``Captured=<epoch>`` line is at most MAX_AGE old."""
    check, codes = {"listed": len(WRITER_UNITS), "missing": 0, "active": 0, "stale": True}, []
    if path == "-":  # a pipe (docker exec -i) carries no file age, so the capture time travels in the data
        raw = sys.stdin.buffer.read(MAX_UNITS + 1)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            raw = os.read(fd, MAX_UNITS + 1)
        finally:
            os.close(fd)
    states = {}
    for block in raw[:MAX_UNITS].decode("utf-8", "replace").split("\n\n"):
        pairs = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if pairs.get("Captured", "").isdigit():
            check["stale"] = not 0 <= time.time() - int(pairs["Captured"]) <= MAX_AGE
        if "Id" in pairs:
            states[pairs["Id"]] = pairs.get("ActiveState")
    check["missing"] = sum(1 for unit in WRITER_UNITS if unit not in states)
    check["active"] = sum(1 for unit in WRITER_UNITS if unit in states and states[unit] not in ("inactive", "failed"))
    for failed, code in ((check["stale"], "UNITS_STALE"), (check["missing"], "UNITS_INCOMPLETE"),
                         (check["active"], "WRITER_ACTIVE")):
        if failed:
            codes.append(code)
    return check, codes


def _open_files(root):
    held = unreadable = 0
    roots = {root, os.path.realpath(root)}  # /proc reports resolved paths
    for pid in os.listdir(PROC_ROOT):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        base = os.path.join(PROC_ROOT, pid)
        targets = []
        try:
            targets.append(os.readlink(os.path.join(base, "cwd")))
        except OSError as error:
            unreadable += error.errno not in (errno.ENOENT, errno.ESRCH)
        try:
            for name in os.listdir(os.path.join(base, "fd")):
                try:
                    targets.append(os.readlink(os.path.join(base, "fd", name)))
                except FileNotFoundError:  # that descriptor closed meanwhile
                    pass
        except OSError as error:
            unreadable += error.errno not in (errno.ENOENT, errno.ESRCH)
        held += sum(1 for target in targets for r in roots if target == r or target.startswith(r + "/"))
    return {"count": held, "proc_unreadable": unreadable}


def _open_files_user(roots):
    """Selected-user scan (--roots-user): every pid once; count = distinct pids holding a path under any root,
    proc_unreadable = distinct pids with a denied read. Listing /proc failing raises OSError (AUDIT_UNAVAILABLE)."""
    wanted = {r for root in roots for r in (root, os.path.realpath(root))}
    held = unreadable = 0
    for pid in os.listdir(PROC_ROOT):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        base = os.path.join(PROC_ROOT, pid)
        targets, denied = [], False
        try:
            targets.append(os.readlink(os.path.join(base, "cwd")))
        except OSError as error:
            denied |= error.errno not in (errno.ENOENT, errno.ESRCH)
        try:
            for name in os.listdir(os.path.join(base, "fd")):
                try:
                    targets.append(os.readlink(os.path.join(base, "fd", name)))
                except OSError as error:  # a closed descriptor is a benign race; any other error is unreadable
                    denied |= error.errno not in (errno.ENOENT, errno.ESRCH)
        except OSError as error:
            denied |= error.errno not in (errno.ENOENT, errno.ESRCH)
        held += any(t == r or t.startswith(r + "/") for t in targets for r in wanted)
        unreadable += denied
    return {"count": held, "proc_unreadable": unreadable}


def _parse_alias(value):
    """``HOST=ALIAS`` from --mount-alias: a host directory and the path a container bind-mounts it at. A container
    writer's /proc/<pid>/fd shows the container path, so a host-path scan alone misses it (WP-19-1 C7)."""
    host, sep, alias = value.partition("=")
    for path in (host, alias):
        if (not sep or not os.path.isabs(path) or os.path.normpath(path) != path or path == "/" or ";" in path
                or "\n" in path):
            raise ValueError(MOUNT_ALIAS_INVALID)
    if host == alias:
        raise ValueError(MOUNT_ALIAS_INVALID)
    return host, alias


def _alias_roots(roots, aliases):
    """(alias roots, unmatched): each backup root inside a declared host directory, seen at its container path."""
    found, unmatched = [], 0
    for host, alias in aliases:
        hit = False
        for root in roots:
            for seen in dict.fromkeys((root, os.path.realpath(root))):
                if seen == host or seen.startswith(host + "/"):
                    found.append(alias + seen[len(host):])
                    hit = True
        unmatched += not hit
    return list(dict.fromkeys(found)), unmatched


def _lock(runtime, *, runtime_fd=None):
    try:
        fd = (os.open(os.path.join(runtime, "run-records.lock"), os.O_RDONLY | os.O_NOFOLLOW)
              if runtime_fd is None else os.open("run-records.lock",
                  os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=runtime_fd))
    except FileNotFoundError:
        return "absent" if runtime_fd is not None or os.path.isdir(runtime) else "unreadable"
    except OSError:
        return "unreadable"
    try:
        if runtime_fd is not None and not stat.S_ISREG(os.fstat(fd).st_mode):
            return "unreadable"
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return "free"
    except BlockingIOError:
        return "held"
    except OSError:
        return "unreadable"
    finally:
        os.close(fd)  # closing releases the momentary lock


def _pending(runtime_fd):
    try:
        fd = os.open("arrival.pending", os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=runtime_fd)
    except FileNotFoundError:
        return False
    try:
        os.fstat(fd)
        return True
    finally:
        os.close(fd)


def audit(project, runtime, units_file, *, runtime_socket=None, roots_user=None, aliases=()):
    account = None
    if roots_user is not None:  # root-only, resolved before any runtime, units, proc or output access
        from .recovery.records_profile import named_account
        account = named_account(roots_user)[0]
    if (runtime is None) == (runtime_socket is None):
        raise RuntimeSocketError(RUNTIME_SOCKET_UNSAFE)
    if runtime_socket is None:
        return _audit(project, runtime, units_file, roots_user=account, aliases=aliases)
    with receive_runtime_fds(runtime_socket) as source:
        doc = _audit(project, None, units_file, runtime_fd=source.runtime_fd, roots_user=account, aliases=aliases)
        doc["runtime_source"] = "socket"
        return doc


def _audit(project, runtime, units_file, *, runtime_fd=None, roots_user=None, aliases=()):
    """Evidence for ``records backup``: ``roots`` names every root the backup reads (the project, then each declared
    off-project store root that exists), and the open-file check covers each of them."""
    from .recovery.records_profile import ProfileIncomplete, backup_roots
    unsafe = False
    try:
        roots = list(backup_roots(project, roots_user=roots_user))
    except ProfileIncomplete as error:  # a missing project keeps today's evidence; an unsafe declared root is refused
        roots, unsafe = [project], error.reason == "extra_root_unsafe" or roots_user is not None
    checks, codes = {}, []
    checks["units"], found = _units(units_file)
    codes += found
    if unsafe:
        codes.append("ROOTS_UNSAFE")
    checks["open_files"] = {"count": 0, "proc_unreadable": 0}
    scanned = list(roots)
    if aliases:  # evidence keys appear only when aliases are declared; records backup checks roots, not these
        extra, unmatched = _alias_roots(roots, aliases)
        scanned += [path for path in extra if path not in scanned]
        checks["mount_aliases"] = {"declared": [list(pair) for pair in aliases], "alias_roots": extra,
                                   "unmatched": unmatched}
        if unmatched:
            codes.append("MOUNT_ALIAS_UNMATCHED")  # a declared alias covering no backup root is a wrong declaration
    if roots_user is not None:
        checks["open_files"] = _open_files_user(scanned)
    else:
        for root in scanned:
            for key, value in _open_files(root).items():
                checks["open_files"][key] += value
    if checks["open_files"]["count"]:
        codes.append("OPEN_FILE")
    if checks["open_files"]["proc_unreadable"]:
        codes.append("PROC_UNREADABLE")
    checks["run_lock"] = _lock(runtime) if runtime_fd is None else _lock(None, runtime_fd=runtime_fd)
    if checks["run_lock"] in ("held", "unreadable"):
        codes.append("RUN_LOCK_" + checks["run_lock"].upper())
    checks["arrival_pending"] = (os.path.lexists(os.path.join(runtime, "arrival.pending"))
                                 if runtime_fd is None else _pending(runtime_fd))
    if checks["arrival_pending"]:
        codes.append("ARRIVAL_PENDING")
    checks["codes"] = codes
    doc = {"schema": "records-quiescence-v1", "basis": "independent_all_writer_audit", "roots": roots,
           "observed_utc": datetime.now(timezone.utc).isoformat(), "all_writers_stopped": not codes,
           "checks": checks, "auditor": "records quiescence-audit"}
    if roots_user is not None:
        doc["roots_user"] = roots_user
    return doc


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records quiescence-audit", description="Check every known records writer at one moment; write quiescence evidence.")
    parser.add_argument("--project", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--runtime")
    source.add_argument("--runtime-socket")
    parser.add_argument("--units-file", required=True, help="captured units (first line Captured=<epoch>), or - for stdin")
    parser.add_argument("--roots-user", help="root auditor only: check the backup roots of this account")
    parser.add_argument("--mount-alias", action="append", default=[], metavar="HOST=ALIAS",
                        help="a host directory and the container path it is bind-mounted at; the open-file check also "
                             "covers each backup root inside HOST at its ALIAS path (repeatable)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        aliases = [_parse_alias(value) for value in args.mount_alias]
    except ValueError:
        print(MOUNT_ALIAS_INVALID)
        return 2
    project, out = os.path.abspath(args.project), os.path.realpath(args.out)  # out resolved through symlinks
    if out.startswith(os.path.realpath(project) + "/"):
        print("OUT_INSIDE_PROJECT")
        return 2
    from .recovery.records_profile import ProfileIncomplete
    try:
        doc = audit(project, os.path.abspath(args.runtime) if args.runtime is not None else None,
                    args.units_file, runtime_socket=args.runtime_socket, roots_user=args.roots_user,
                    aliases=aliases)
        raw = (json.dumps(doc, sort_keys=True) + "\n").encode()
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, raw)
        finally:
            os.close(fd)
    except RuntimeSocketError as error:
        print(error.code)
        return 2
    except ProfileIncomplete as error:  # only named_account raises here: the root/identity guard
        print("ROOTS_USER_REQUIRES_ROOT" if error.reason == "roots_user_requires_root" else "ROOTS_USER_UNKNOWN")
        return 2
    except OSError:
        print("AUDIT_UNAVAILABLE")
        return 2
    for code in doc["checks"]["codes"]:
        print(code)
    print("evidence_sha256=" + hashlib.sha256(raw).hexdigest())
    return 0 if doc["all_writers_stopped"] else 1
