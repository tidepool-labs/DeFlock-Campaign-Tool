"""records writer-lease: one admission lease for every records writer and the backup window (WP-19-1 slice 4).

Writers take the lease SHARED inside their own process (worker side, from the ``records`` entry point), so a writer
started by ``docker exec -d`` keeps it until its own exit; a lease taken only by the launcher does not cover the
container child (WP-19-1 C6). The backup window takes it EXCLUSIVE without waiting: an active writer refuses the
window, and a writer that arrives during the window is refused, never queued. A killed holder releases it in the
kernel. The window command inherits the exclusive descriptor, so the window lasts until the command itself exits
even when the holder is killed first.

Ending a window (or restoring fenced triggers) writes at most ONE wake of the arrival path, and only when arrival
work is pending: systemd does not re-trigger an arrival that was held during the window (WP-19-1 S3N, S8). The wake
is a dot-file created and removed inside ``RUNTIME/arrival``; stamp scans ignore dot-files.

Opt-in: nothing takes the lease unless ``RECORDS_WRITER_LEASE`` names it. The lease file is never created here: it
must be an existing regular file given by an absolute path, or the writer is refused (fail closed).
"""
import argparse
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys

ENV = "RECORDS_WRITER_LEASE"
# The same lease file as seen inside the records container. The rendered run wrapper exports it (opt-in) and the
# orchestrator forwards it across each ``docker exec ... env`` stage boundary as ``RECORDS_WRITER_LEASE``.
CONTAINER_ENV = "RECORDS_WRITER_LEASE_CONTAINER"
EXIT_HELD = 75  # EX_TEMPFAIL: try again after the window
EXIT_INVALID = 2
HELD = "WRITER_LEASE_HELD"
INVALID = "WRITER_LEASE_INVALID"
WAKE_FAILED = "WRITER_LEASE_WAKE_FAILED"
SCHEMA = "records-writer-lease-v1"


class LeaseError(Exception):
    """Carries a fixed code only."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _open(path):
    if not path or not os.path.isabs(path) or "\n" in path:
        raise LeaseError(INVALID)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise LeaseError(INVALID) from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise LeaseError(INVALID)
    return fd


def _take(path, mode):
    fd = _open(path)
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise LeaseError(HELD) from None
    except OSError:
        os.close(fd)
        raise LeaseError(INVALID) from None
    return fd


def hold_shared(path):
    """Shared lease for this writer process; the descriptor stays open (and the lease held) until the process exits."""
    return _take(path, fcntl.LOCK_SH)


def worker_admission(environ=None):
    """None when the lease is not configured; else the held descriptor. Raises LeaseError (HELD or INVALID)."""
    path = (os.environ if environ is None else environ).get(ENV)
    if path is None:
        return None
    return hold_shared(path)


def wake(runtime):
    """One arrival-path wake when arrival work is pending; True when written. Raises LeaseError(WAKE_FAILED)."""
    from . import arrival
    if not os.path.isabs(runtime):
        return False
    try:
        if not arrival.has_work(runtime):
            return False
        folder = os.path.join(runtime, "arrival")
        arrival._check_dir(folder, True)  # mark-pending alone does not create the watched dir
        name = os.path.join(folder, ".wake-%d" % os.getpid())
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(fd)
        os.unlink(name)
    except (OSError, arrival.ArrivalError):
        raise LeaseError(WAKE_FAILED) from None
    return True


def window(path, command, runtime=None):
    """Run COMMAND under the exclusive lease. Returns (exit code, summary)."""
    fd = _take(path, fcntl.LOCK_EX)
    env = {key: value for key, value in os.environ.items() if key != ENV}
    child = None
    forwarded = []

    def forward(signum, _frame):
        forwarded.append(signum)
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        try:
            child = subprocess.Popen(command, env=env, pass_fds=(fd,))
        except OSError:
            code = 127
        else:
            code = child.wait()
            code = 128 - code if code < 0 else code  # killed by a signal: shell convention
    finally:
        os.close(fd)  # the window ends once the child has exited too
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    summary = {"schema": SCHEMA, "action": "window", "exit": code, "woke": False, "signals": sorted(set(forwarded))}
    if runtime is not None:
        try:
            summary["woke"] = wake(runtime)
        except LeaseError as error:  # never masks the command's exit code; the arrival stays pending for the next run
            summary["wake_error"] = error.code
    return code, summary


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records writer-lease", description="One admission lease for records writers and the backup window.")
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("window", help="run COMMAND under the exclusive lease, then wake pending arrivals once")
    run.add_argument("--lease", required=True)
    run.add_argument("--runtime", help="records runtime dir; enables the end-of-window arrival wake")
    run.add_argument("command", nargs=argparse.REMAINDER)
    woken = sub.add_parser("wake", help="one arrival wake if work is pending (after a fence restore)")
    woken.add_argument("--runtime", required=True)
    probe = sub.add_parser("check", help="exit 0 when a writer would be admitted now, 75 when a window holds it")
    probe.add_argument("--lease", required=True)
    args = parser.parse_args(argv)
    if args.action == "wake":
        try:
            print(json.dumps({"schema": SCHEMA, "action": "wake", "woke": wake(args.runtime)}))
        except LeaseError as error:
            print(json.dumps({"schema": SCHEMA, "action": "wake", "woke": False, "code": error.code}))
            return 1
        return 0
    if args.action == "check":
        try:
            os.close(hold_shared(args.lease))
        except LeaseError as error:
            print(json.dumps({"schema": SCHEMA, "action": "check", "code": error.code}))
            return EXIT_HELD if error.code == HELD else EXIT_INVALID
        print(json.dumps({"schema": SCHEMA, "action": "check", "code": None}))
        return 0
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("window needs a command after --")
    try:
        code, summary = window(args.lease, command, args.runtime)
    except LeaseError as error:
        print(json.dumps({"schema": SCHEMA, "action": "window", "code": error.code}), file=sys.stderr)
        return EXIT_HELD if error.code == HELD else EXIT_INVALID
    print(json.dumps(summary), file=sys.stderr)
    return code
