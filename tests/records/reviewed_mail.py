"""Synthetic upstream verdicts for tests of downstream queue, signature and delivery behavior.

Only the caller's temporary project tree gets this precondition. Gate and HTTP refusal
tests exercise real evidence with no provider patch.
"""
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq, ask_gate, ask_ledger


def reviewed_mail(case, root):
    original = ask_gate.evaluated
    synced = datetime.now(timezone.utc).isoformat()

    def evaluated(project, rows=None, now=None):
        if not Path(project).resolve().is_relative_to(Path(root).resolve()):
            return original(project, rows, now)
        office_sha256 = {}
        data = dict(healthy=True, synced=synced, coverage="fixture",
                    unassigned=0, custodians={}, agencies={},
                    strategy={"sha256": "fixture", "office_sha256": office_sha256, "superseded": [],
                              "questions": {}, "claims": {}, "vendors": {}}, reviews={})
        for row in aq.load_queue(project) if rows is None else rows:
            if row["kind"] in ask_gate.MAIL:
                key = row["agency_id"]
                ref = key + "#example"
                data["strategy"]["questions"][key] = {"timing": "When did the office act?"}
                data["strategy"]["claims"][key] = {ref: dict(questions=["timing"], date="2025-01-01",
                    source="minutes", locator="p.1", finding="UNSUPPORTED")}
                data["strategy"]["vendors"][key] = [dict(vendor="unknown", name="-", evidence=["NO RECORDS"])]
                office_sha256[key] = ask_ledger.digest(key)
                data["agencies"][key] = dict(name=key, gaps=[], held=[], subjects=[], messages=[], asks=[], coverage="fixture")
                data["reviews"][row["id"]] = dict(agency=key, basis=ask_gate.basis(data, row, key), gaps=[],
                    first_contact={"problems": [], "exceptions": {}},
                    reviewer="synthetic", verdict="SEND", recommendation="SEND",
                    items=[dict(number="letter", prior=[], answers=[], held=[], paused=[], problems=[], specificity=4,
                                question="timing", claims=[ref])])
        return data

    patch = mock.patch.object(ask_gate, "evaluated", evaluated)
    patch.start()
    case.addCleanup(patch.stop)
