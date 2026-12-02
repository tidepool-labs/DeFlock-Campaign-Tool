"""Stage 8: rehearse the read-only gate rollup on a private, fictional database."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from . import run_stages
from .rehearse_console import _empty_private, _output

STAGES = ("8",)
TITLE = "Digest gates: counts, review-required proposals and blocked work"


def run(sandbox):
    sandbox = Path(sandbox)
    if sandbox != sandbox.resolve() or not _empty_private(sandbox):
        raise ValueError("requires an empty private sandbox")
    (sandbox / run_stages.SANDBOX_MARKER).touch(mode=0o600, exist_ok=False)
    result = {"stages": list(STAGES), "steps": [], "manual_steps": [], "codes": []}
    project = sandbox / 'project'
    path = project / 'processing-v1' / 'ledger.sqlite'
    path.parent.mkdir(parents=True, mode=0o700)
    # Deliberately a minimal synthetic projection, never a copy of the canonical ledger.
    with closing(sqlite3.connect(path)) as db:
        db.executescript('CREATE TABLE stage_state(stage TEXT, status TEXT); CREATE TABLE proposals(id TEXT);')
        db.executemany('INSERT INTO stage_state VALUES (?,?)', [('catalog', 'done'), ('detect', 'pending'),
                                                                 ('preserve', 'done')])
        db.commit()

    def observe(name, status, counts, code=None, reviews=None, needs=None):
        before = hashlib.sha256(path.read_bytes()).digest()
        output, rc = run_stages.stage_digest_gates(SimpleNamespace(project=project))
        log = sandbox / (name + '.json')
        log.write_text(json.dumps(output, sort_keys=True), encoding='utf-8')
        expected = run_stages.result(status, dict(zip(('input', 'output', 'failed', 'skipped'), counts)), code,
                                     review_required=reviews, needs_g=needs)
        ok = (rc == 0 and output == expected and before == hashlib.sha256(path.read_bytes()).digest()
              and set(path.parent.iterdir()) == {path})
        verdict = 'OK' if ok else 'GATE_OBSERVATION_MISMATCH'
        result['steps'].append(dict(name=name, code=verdict, outputs=[_output(sandbox, log)]))
        if not ok:
            result['codes'].append(verdict)
        return ok

    if not observe('count_gated_only', 'ok', (2, 1, 0, 1)):
        return result
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO proposals VALUES ('fixture')")
        db.commit()
    if not observe('proposal_needs_review', 'warn', (2, 1, 0, 1), 'GATE_REVIEW_REQUIRED', 1):
        return result
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO stage_state VALUES ('privacy','blocked')")
        db.commit()
    observe('blocked_work_visible', 'warn', (3, 1, 1, 1), 'GATE_REVIEW_REQUIRED', 1,
            [{'code': 'GATE_BLOCKED', 'severity': 'action', 'count': 1}])
    return result
