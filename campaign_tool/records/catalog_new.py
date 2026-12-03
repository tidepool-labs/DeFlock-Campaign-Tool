"""Opt-in catalog of documents adopted in THIS scheduled run (stage 8, owner decision 2026-11-30).

Default off. Only the operator stage plan turns it on, with ``--catalog-new-adoptions`` on the
``extract`` stage. After native extraction, in the same stage invocation and under the
records-root lock, the deterministic ``catalog`` stage (no model, no OCR, no network, no send)
is advanced for an original only when all of these hold:

1. this run's adoption stage added it: it is in the ledger now and absent from the pre-apply
   adoption backup ``processing-v1/backups/<run_id>/ledger.sqlite``, whose manifest names this
   exact run id and whose file digest still matches the manifest;
2. its scope is ``in_scope``;
3. its ``extract`` stage is ``done``;
4. its ``catalog`` stage is still open (not done, inapplicable or blocked with a receipt).

Nothing past catalog runs and no backlog is swept: an original that existed before this run's
adoption is never selected. The catalog stage runner is bound to the report run id
(``run_YYYYMMDDTHHMMSSZ_xxxxxxxx``) so the ``digest_gates`` stage of the same run can count the
completion; the ledger ``runs`` row for that id must not exist yet, so a replay of the same run
writes nothing. A missing or mismatched backup (including a run whose adoption skipped the
backup because nothing could be written), a run id of the wrong shape or an already used run id
selects nothing and is reported by code.

The only output is the owner-only ``processing-v1/runs/catalog-new-<run_id>.json``: a fixed
schema with counts and codes, no digests, paths or record text. A machine-valid catalog
completion is review-required, not semantic acceptance.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

SCHEMA = "records-catalog-new-v1"
RUN_ID_RE = re.compile(r"run_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}")
OUTCOMES = ("CATALOGED", "CATALOG_INAPPLICABLE", "CATALOG_NOT_DONE", "CATALOG_BLOCKED", "CATALOG_ERROR",
            "CONTEXT_UNRESOLVED", "EXTRACT_NOT_DONE", "ALREADY_CATALOGED", "DEFERRED_RUN_BUDGET")
MIN_SECONDS = 10


class Refused(Exception):
    """Nothing selected; the argument is a fixed UPPER_SNAKE code."""


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _private_regular(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077


def _digests(path, where=""):
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return {row[0] for row in db.execute("SELECT sha256 FROM originals" + where)}


def adopted_this_run(processing, run_id):
    """In-scope originals the adoption stage of ``run_id`` added; raise ``Refused`` without a binding."""
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise Refused("CATALOG_RUN_ID_INVALID")
    run_dir = Path(processing) / "backups" / run_id
    manifest_path, backup = run_dir / "manifest.json", run_dir / "ledger.sqlite"
    if not (_private_regular(manifest_path) and _private_regular(backup)):
        raise Refused("CATALOG_NO_ADOPTION_BACKUP")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files = {item["name"]: item["sha256"] for item in manifest["files"]}
        bound = manifest["run_id"] == run_id and files.get("ledger.sqlite") == _sha256(backup)
    except (OSError, ValueError, KeyError, TypeError):
        bound = False
    if not bound:
        raise Refused("CATALOG_ADOPTION_BACKUP_MISMATCH")
    try:
        before = _digests(backup)
        now = _digests(Path(processing) / "ledger.sqlite", " WHERE scope='in_scope'")
    except (OSError, sqlite3.Error):
        raise Refused("CATALOG_LEDGER_UNREADABLE") from None
    return sorted(now - before)


def _catalog_one(pipeline, stage, subject):
    """Advance only ``catalog`` for one subject, exactly as ``Pipeline.advance_all`` does for that stage."""
    states = pipeline._states(subject)
    if states.get("extract", {}).get("status") != "done":
        return "EXTRACT_NOT_DONE"
    state = states.get("catalog") or {}
    if state.get("status") in ("done", "inapplicable"):
        return "ALREADY_CATALOGED"
    if state.get("status") == "blocked" and state.get("receipt_sha256"):
        return "CATALOG_BLOCKED"
    from .context_runtime import reconcile
    try:
        current, _ = reconcile(pipeline, subject, stage["runner"])
        pipeline._contexts[subject] = current
    except Exception:  # noqa: BLE001 - one record never stops the run
        return "CONTEXT_UNRESOLVED"
    try:
        outcome = pipeline.stage_catalog(subject, stage)
    except Exception:  # noqa: BLE001 - one record never stops the run
        return "CATALOG_ERROR"
    return {"done": "CATALOGED", "inapplicable": "CATALOG_INAPPLICABLE",
            "blocked": "CATALOG_BLOCKED"}.get(outcome.get("status"), "CATALOG_NOT_DONE")


def _used(pipeline, run_id):
    rows = pipeline._query("SELECT count(*) AS n FROM runs WHERE run_id=?", (run_id,))
    return rows[0]["n"] != 0


def run(processing, *, run_id, deadline, clock, max_documents, pipeline_kwargs=None):
    """Catalog this run's adopted in-scope documents; write and return the counts-only summary."""
    from . import native_extract
    from . import run as records_run

    processing = Path(os.path.abspath(processing))
    outcomes = {code: 0 for code in OUTCOMES}
    summary = {"schema": SCHEMA, "code": None, "selected": 0, "outcomes": outcomes}
    try:
        subjects = adopted_this_run(processing, run_id)
        summary["selected"] = len(subjects)
        if subjects:
            pipeline = records_run.Pipeline(processing, run_id=run_id, **(pipeline_kwargs or {}))
            with records_run.root_lock(pipeline.root.path):
                if _used(pipeline, run_id):
                    raise Refused("CATALOG_RUN_REPLAYED")
                stage = None
                try:
                    for index, subject in enumerate(subjects):
                        if index >= max_documents or deadline - clock() < MIN_SECONDS:
                            outcomes["DEFERRED_RUN_BUDGET"] += 1
                            continue
                        if stage is None:
                            stage = pipeline._open_stage_run()
                        outcomes[_catalog_one(pipeline, stage, subject)] += 1
                finally:
                    if stage is not None:
                        pipeline._close_stage_run({"stage": "catalog", "outcomes": outcomes})
    except Refused as refused:
        summary["code"] = refused.args[0]
    except records_run.RunError as error:
        # Another writer holds the root (or the id is unusable): nothing written, the next run retries.
        summary["code"] = "CATALOG_ROOT_LOCKED" if error.args == ("root_locked",) else "CATALOG_RUN_FAILED"
    name = native_extract.safe_run_name(run_id) if isinstance(run_id, str) else "run"
    native_extract._write_private(processing / "runs" / f"catalog-new-{name}.json",
                                  json.dumps({**summary, "run_id": run_id if isinstance(run_id, str) else None},
                                             sort_keys=True) + "\n")
    return summary
