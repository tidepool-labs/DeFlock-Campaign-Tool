"""A4: rehearse interpreting anonymous access evidence, not a phone login.

No transport, identity, signing key, or external configuration. Neither a sweep
transcript nor an adapter live row is persisted. Actual owner and second-person
checks stay attended, even after this synthetic receipt qualifies.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from . import console_edge_smoke as edge, golive_adapt_access as adapter
from .rehearse_console import _empty_private, _output
from .run_stages import SANDBOX_MARKER

STAGES = ("A4",)
TITLE = "Anonymous access evidence and its limits (offline)"
_CLOCK = datetime(2000, 1, 1, tzinfo=timezone.utc)


def _interpret(exposed):
    host = "console.invalid"
    lines = ["ACCESS CHECK"]
    failures = 0
    for scheme, method, path, _, _, phase in edge._probes():
        status = 200 if exposed and method == "GET" and path == "/board" else 403
        verdict = edge.judge("access", host, scheme, path, status, {})
        shown = path if scheme == "https" else "http://" + host + path
        lines.append(f"{method} {shown} [{phase}] {status} - {verdict}")
        failures += verdict == "FAIL"
    lines.append(f"FAIL {failures} probes" if failures else "PASS")
    return adapter.records("\n".join(lines).encode(), _CLOCK, _CLOCK)


def run(sandbox):
    sandbox = Path(sandbox)
    result = {"stages": list(STAGES), "steps": [], "codes": [], "manual_steps": []}

    def step(name, code="OK", outputs=()):
        result["steps"].append(dict(name=name, code=code, outputs=list(outputs)))
        if code != "OK":
            result["codes"].append(code)
        return result

    if sandbox != sandbox.resolve() or not _empty_private(sandbox):
        return step("private_fixture", "SANDBOX_INVALID")
    fd = os.open(sandbox / SANDBOX_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as marker:
        marker.write('{"sandbox_marker_version":1}\n')
    step("private_fixture")
    refused = _interpret(False)
    if (refused["stage"], refused["result"], refused["codes"]) != ("A4", "pass", [adapter.ANONYMOUS_ONLY]):
        return step("anonymous_only", "ANONYMOUS_SCOPE_LOST")
    step("anonymous_only")
    exposed = _interpret(True)
    if (exposed["stage"], exposed["result"], exposed["codes"]) != ("A4", "fail", [adapter.FAILED, adapter.ANONYMOUS_ONLY]):
        return step("exposed_board_refused", "EXPOSURE_NOT_DETECTED")
    out = sandbox / "access-rehearsal.json"
    with out.open("x") as f:
        json.dump({"synthetic": True, "phone_checked": False, "anonymous": refused["codes"], "exposed": exposed["codes"]}, f)
    return step("exposed_board_refused", outputs=[_output(sandbox, out)])
