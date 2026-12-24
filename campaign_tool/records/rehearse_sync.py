"""Stage 2: rehearse the email intake (sync) stage in a sandbox, from a fetched mail export to adoption.

The real ``sync`` stage adapter runs with ``--sync-script`` pointing at a fixed in-sandbox stand-in for the authorized mail-sync
script: the stand-in copies a synthetic mail-store export (e2e_proof's fictional account and folder) into the project, the way
the authorized script fills ``mail-history`` from the mailbox, and writes ``SYNC-STATUS.json``. The driver checks the stage
counts the fetched receipts as a live (not offline) sync, that the real ``adoption`` stage then saves the fetched message,
and three controls: a failing fetch, an empty fetch and an unreadable sync status are never an ``ok`` sync.

The mailbox side of the authorized script (its IMAP login and fetch) is outside this repository and is not rehearsed here.
Every child runs under rehearse_adoption's audit fence: a socket use or a write outside the sandbox fails ``no_sends``.
Nothing is sent or published. Output is review-required evidence.
"""

import argparse
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from . import e2e_proof
from .rehearse_adoption import (
    _NOW,
    _RUN,
    _StepFailed,
    _child_violation,
    _children,
    _claim,
    _empty_sandbox,
    _fenced,
    _marker,
    _message,
    _sha,
    CHILD_LOG,
    CHILD_MODULES,
)

STAGES = ("2",)
TITLE = "Email intake: the sync stage counts a fetched export as live and adoption saves the new message"

# The stand-in for the authorized mail-sync script. It reads no setting and opens no socket: it copies the sandbox's
# synthetic mailbox export (``../mailbox``) into ``../project/mail-history`` and writes the sync status, then exits
# with the code named in ``../fetch-mode`` (0 = fetched; anything else = a failed fetch, nothing copied).
_FETCH = b'''import json, shutil, sys
from pathlib import Path

base = Path(__file__).resolve().parents[1]
mode = (base / "fetch-mode").read_text(encoding="utf-8").strip()
if mode != "ok":
    sys.exit(3)
mail = base / "project" / "mail-history"
shutil.copytree(base / "mailbox", mail, dirs_exist_ok=True)
(mail / "SYNC-STATUS.json").write_text(json.dumps({"status": "ok", "source": "rehearsal stand-in"}), encoding="utf-8")
'''
_FETCH_NAME = "fetch.py"


def _sync(c, *extra):
    """Run the real sync stage adapter behind e2e_proof's sandbox guard -> (status, error_code, counts, needs_g)."""
    e2e_proof._adoption_guard(c.project)
    code, line = e2e_proof._stage(["sync", "--project", str(c.project), "--timeout", str(e2e_proof.STAGE_TIMEOUT),
                                   "--run-id", _RUN, "--require-sandbox", *extra])
    status = "fail" if code != 0 else line.get("status")
    return status, line.get("error_code"), line.get("counts") or {}, line.get("needs_g") or []


def _mode(c, value):
    path = c.sandbox / "fetch-mode"
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)


def _receipts(directory):
    return sorted(p.name for p in (directory / "receipts").glob("*.json")) if (directory / "receipts").is_dir() else []


def _prepare_mailbox(c):
    """e2e_proof's own synthetic export of one message, moved out of the project into the stand-in's mailbox."""
    c.project = c.sandbox / "project"
    c.project.mkdir(mode=0o700)
    marker = _marker(c.project)
    try:
        e2e_proof._prepare_adoption(c.project, c.raw, _NOW)
    except e2e_proof.ProofError as error:
        raise _StepFailed(error.code) from None
    mailbox = c.sandbox / "mailbox"
    (c.project / "mail-history").rename(mailbox)
    c.expected = _receipts(mailbox)
    if len(c.expected) != 1:
        raise _StepFailed("MAILBOX_EXPORT_INVALID")
    tools = c.sandbox / "sync"
    tools.mkdir(mode=0o700)
    c.script = tools / _FETCH_NAME
    c.script.write_bytes(_FETCH)
    c.script.chmod(0o600)
    return [c.root_marker, marker, c.script, *(mailbox / "receipts").glob("*.json")]


def _failed_fetch_is_not_ok(c):
    _mode(c, "fail")
    status, code, _, _ = _sync(c, "--sync-script", str(c.script))
    if (status, code) != ("fail", "SYNC_FAILED") or (c.project / "mail-history").exists():
        raise _StepFailed("FAILED_FETCH_NOT_REFUSED")
    return []


def _empty_fetch_is_not_ok(c):
    """No sync script and nothing fetched: the stage refuses instead of counting an empty export."""
    status, code, _, _ = _sync(c)
    if (status, code) != ("fail", "SYNC_EXPORT_MISSING"):
        raise _StepFailed("EMPTY_FETCH_NOT_REFUSED")
    return []


def _sync_fetches_receipts(c):
    _mode(c, "ok")
    status, code, counts, needs = _sync(c, "--sync-script", str(c.script))
    mail = c.project / "mail-history"
    if status != "ok" or code is not None or any(item.get("code") == "SYNC_OFFLINE_SNAPSHOT" for item in needs):
        raise _StepFailed("SYNC_NOT_LIVE_OK")
    if counts.get("input") != counts.get("output") or counts.get("output") != len(c.expected) or counts.get("failed"):
        raise _StepFailed("SYNC_COUNTS_UNEXPECTED")
    if _receipts(mail) != c.expected or any((mail / "receipts" / name).read_bytes()
                                            != (c.sandbox / "mailbox" / "receipts" / name).read_bytes()
                                            for name in c.expected):
        raise _StepFailed("SYNC_RECEIPTS_NOT_FETCHED")
    return [mail / "SYNC-STATUS.json", *(mail / "receipts" / name for name in c.expected)]


def _unreadable_status_warns(c):
    """The same fetch with a corrupt sync status is a warning, never an ok sync; the good status is then restored."""
    status_file = c.project / "mail-history" / "SYNC-STATUS.json"
    good = status_file.read_bytes()
    status_file.write_bytes(b"{not json")
    try:
        status, code, _, _ = _sync(c)
    finally:
        status_file.write_bytes(good)
    if (status, code) != ("warn", "SYNC_STATUS_UNREADABLE"):
        raise _StepFailed("UNREADABLE_STATUS_NOT_FLAGGED")
    return [status_file]


def _adoption_saves_new_message(c):
    e2e_proof._adoption_guard(c.project)
    status, code, detail = e2e_proof._adapter("adoption", c.project, _RUN, "--config", str(c.project / e2e_proof.ADOPTION_CONFIG))
    counts = detail["counts"] or {}
    if status != "ok" or counts.get("input") != len(c.expected) or counts.get("output") != len(c.expected) \
            or counts.get("failed") or counts.get("skipped"):
        raise _StepFailed(code or "ADOPTION_DID_NOT_SAVE_FETCH")
    return []


def _no_sends(c):
    if c.attempts or _child_violation(c.sandbox) == "SEND_ATTEMPTED":
        raise _StepFailed("SEND_ATTEMPTED")
    if _child_violation(c.sandbox):
        raise _StepFailed(_child_violation(c.sandbox))
    starts = [value for kind, value in _children(c.sandbox) if kind == "start"]
    fetches = [argv for argv in starts if argv == ["-B", str(c.script)]]
    adopters = [argv for argv in starts if argv[:2] == ["-B", "-m"] and len(argv) > 3 and argv[2] in CHILD_MODULES
                and argv[3] == "adopt-mail"]
    if len(fetches) != 2 or not adopters:
        raise _StepFailed("CHILD_NOT_AUDITED")  # both stand-in fetches and adoption's adopt-mail must have been observed
    if len(fetches) + len(adopters) != len(starts):
        raise _StepFailed("CHILD_UNEXPECTED")
    return [c.sandbox / CHILD_LOG]


_STEPS = (_prepare_mailbox, _failed_fetch_is_not_ok, _empty_fetch_is_not_ok, _sync_fetches_receipts,
          _unreadable_status_warns, _adoption_saves_new_message, _no_sends)
STEP_NAMES = tuple(step.__name__.lstrip("_") for step in _STEPS)


def run(sandbox):
    """Write synthetic fixtures and return path/hash evidence, never message text."""
    sandbox = _empty_sandbox(sandbox)
    c = SimpleNamespace(sandbox=sandbox, raw=_message(), attempts=[], project=None, root_marker=_marker(sandbox))
    result = {"stages": list(STAGES), "steps": [], "manual_steps": [], "codes": []}
    with _fenced(c.attempts, sandbox):
        for action in _STEPS:
            name = action.__name__.lstrip("_")
            step = {"name": name, "code": "OK", "outputs": []}
            try:
                step["outputs"] = [{"path": path.relative_to(sandbox).as_posix(), "sha256": _sha(path.read_bytes())}
                                   for path in action(c)]
            except _StepFailed as error:
                step["code"] = (error.args[0] if name == "no_sends" else _child_violation(sandbox)) or error.args[0]
            except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, e2e_proof.ProofError):
                # Do not print a dependency exception: it may carry message text or private paths.
                step["code"] = "SEND_ATTEMPTED" if c.attempts else _child_violation(sandbox) or "SYNC_" + name.upper() + "_ERROR"
            result["steps"].append(step)
            if step["code"] != "OK":
                result["codes"].append(step["code"])
                break
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--sandbox", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        sandbox = _claim(args.sandbox)
    except (OSError, ValueError):
        parser.error("--sandbox must be a new or empty owner-only (0700) directory with no symlink in its path")
    result = run(sandbox)
    print(json.dumps(result, sort_keys=True))
    return int(bool(result["codes"]) or bool(result["manual_steps"]))


if __name__ == "__main__":
    raise SystemExit(main())
