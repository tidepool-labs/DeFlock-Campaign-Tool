"""Derive stage A4 evidence from a saved anonymous `console_edge_smoke` transcript.

The transcript proves only that anonymous requests were refused at the edge
when it was captured. It never proves G's phone login, and this module never
runs the sweep or opens a connection.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timedelta, timezone

from . import console_edge_smoke, golive_evidence
from .golive_adapt_console import MAX_AGE

MAX_BYTES = 64 * 1024
ANONYMOUS_ONLY = "ACCESS_SWEEP_ANONYMOUS_ONLY"
FAILED = "ACCESS_SWEEP_FAILED"
_ACCESS_HEADER = "ACCESS CHECK"
_ISOLATION_HEADER = "ISOLATION CHECK (not an Access check)"
# The location-host column is `urlsplit(Location).hostname` verbatim (`-` when absent, `?` when malformed). A
# recorded FAIL may print any host text (an IPv6 literal such as `::1`, even one with a space), so a FAIL line takes
# any non-control text there. An `ok` line is accepted only when the sweep's own access-mode rule
# (console_edge_smoke.judge / _refused_by_access) can print `ok` for that probe scheme, status and host column; see
# _ok_possible. Anything else is a line the sweep never prints, and is refused. The adapter never fetches or follows
# that value, and the row carries codes only.
_PROBE = re.compile(
    r"(GET|HEAD|OPTIONS|POST) ([!-~]+) \[([A-Za-z -]+)\] ([0-9]{3}|ERR:[A-Za-z0-9_]+) ([^\x00-\x1f\x7f]+?) (ok|FAIL)")
_OK_REFUSED = frozenset({"401", "403"})
_OK_ACCESS_REDIRECT = frozenset({"302", "303"})
_OK_UPGRADE_REDIRECT = frozenset({"301", "302", "307", "308"})
_FOOTER_FAIL = re.compile(r"FAIL ([1-9][0-9]*) probes")


class AccessSweepRefused(ValueError):
    """Input that cannot be evidence; `.code` is the stable reason."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _shown(scheme, path):
    """Pattern for the path column the checked-out sweep prints for one probe."""
    return re.escape(path) if scheme == "https" else r"http://[a-z0-9.-]+" + re.escape(path)


def _ok_possible(scheme, path, shown, status, host):
    """True when the checked-out sweep can print `ok` for this probe line in access mode.

    It mirrors console_edge_smoke.judge over what a transcript line shows (probe scheme, status, location-host
    column): a 401/403 refusal with any Location; a 302/303 whose Location host ends with the Access suffix (the sweep
    also requires an https Location, which the line does not show); and, for a plain http probe only, a
    301/302/307/308 to the console's own host (the host printed in the http:// path column; the sweep also requires
    an https Location with the same path). Every other status, including errors and 301/307/308 on an https probe,
    is FAIL in the sweep. tests/records/test_golive_adapt_access.py checks this against judge() itself."""
    if status in _OK_REFUSED:
        return True
    if status in _OK_ACCESS_REDIRECT and host.endswith(console_edge_smoke.ACCESS_SUFFIX):
        return True
    if scheme != "http" or status not in _OK_UPGRADE_REDIRECT:
        return False
    return host == shown[len("http://"):len(shown) - len(path)]


def _judge(text):
    """Return True when a well-formed Access transcript records a failure."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    if lines[:1] == [_ISOLATION_HEADER]:
        raise AccessSweepRefused("ACCESS_SWEEP_NOT_ACCESS_MODE")
    if len(lines) < 2 or lines[0] != _ACCESS_HEADER:
        raise AccessSweepRefused("ACCESS_SWEEP_BAD_TRANSCRIPT")
    footer, probes = lines[-1], lines[1:-1]
    footer_fail = _FOOTER_FAIL.fullmatch(footer)
    if footer != "PASS" and not footer_fail:
        raise AccessSweepRefused("ACCESS_SWEEP_BAD_TRANSCRIPT")
    expected = console_edge_smoke._probes()  # read from the checked-out sweep, never a literal
    if len(probes) != len(expected):
        raise AccessSweepRefused("ACCESS_SWEEP_PROBE_COUNT")
    failures = 0
    for line, (scheme, method, path, _body, _extra, phase) in zip(probes, expected):
        match = _PROBE.fullmatch(line)
        if not match:
            raise AccessSweepRefused("ACCESS_SWEEP_BAD_TRANSCRIPT")
        if (match.group(1) != method or not re.fullmatch(_shown(scheme, path), match.group(2))
                or match.group(3) != phase):
            raise AccessSweepRefused("ACCESS_SWEEP_PROBE_SET")
        status, host, verdict = match.group(4), match.group(5), match.group(6)
        if verdict == "ok" and not _ok_possible(scheme, path, match.group(2), status, host):
            raise AccessSweepRefused("ACCESS_SWEEP_BAD_TRANSCRIPT")
        failures += verdict == "FAIL"
    if footer_fail and int(footer_fail.group(1)) != failures:
        raise AccessSweepRefused("ACCESS_SWEEP_BAD_TRANSCRIPT")
    return failures > 0 or footer != "PASS"


def records(raw, observed, now, *, name="edge-sweep.txt"):
    """Return one record from saved transcript bytes; refused input raises AccessSweepRefused."""
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise AccessSweepRefused("ACCESS_SWEEP_BAD_INPUT")
    if observed.utcoffset() is None or now.utcoffset() is None:
        raise AccessSweepRefused("ACCESS_SWEEP_BAD_INPUT")
    if observed > now:
        raise AccessSweepRefused("ACCESS_SWEEP_FUTURE")
    if now - observed > MAX_AGE:
        raise AccessSweepRefused("ACCESS_SWEEP_STALE")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise AccessSweepRefused("ACCESS_SWEEP_BAD_INPUT") from None
    failed = _judge(text)
    row = {
        "schema": "records-golive-evidence-v1", "stage": "A4", "kind": "live",
        "result": "fail" if failed else "pass",
        "recorded_at": observed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "engine": None, "actor": "operator",
        "codes": [*([FAILED] if failed else []), ANONYMOUS_ONLY],
        "source": {"schema": "records-console-edge-sweep-v1", "sha256": hashlib.sha256(raw).hexdigest(),
                   "name": name},
    }
    golive_evidence.validate(row)
    return row


def _now():
    return datetime.now(timezone.utc)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="golive_adapt_access", description=__doc__, allow_abbrev=False)
    parser.add_argument("transcript", help="saved `console_edge_smoke` stdout (access mode)")
    parser.add_argument("--observed-at", required=True, help="ISO-8601 capture time with a UTC offset")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        observed = datetime.fromisoformat(args.observed_at)
        fd = os.open(args.transcript, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise AccessSweepRefused("ACCESS_SWEEP_BAD_INPUT")
            raw = source.read(MAX_BYTES + 1)
        row = records(raw, observed, _now(), name=os.path.basename(args.transcript))
    except AccessSweepRefused as refused:
        print(refused.code, file=sys.stderr)
        return 2
    except (OSError, ValueError, OverflowError):
        print("ACCESS_SWEEP_BAD_INPUT", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([row]))
    else:
        print(row["stage"], row["kind"], row["result"], row["recorded_at"],
              row["source"]["schema"], ",".join(row["codes"]), sep="\t")
    return 0 if row["result"] == "pass" else 2


if __name__ == "__main__":
    raise SystemExit(main())
