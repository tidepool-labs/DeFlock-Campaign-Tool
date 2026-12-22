"""Durable publication hold for retirement of cached automated review.

Callers hold the existing root lock. Only protected issuer/authority metadata
selects work; no record text, schema migration or new validation grant is needed.
Current done review states form the retry queue, retaining immutable history.
"""
from .publish import COMPLETE, KEY, PENDING, pending

LIMIT = 400
ELIGIBLE = (
    "FROM stage_state s LEFT JOIN receipts r ON r.sha256=s.receipt_sha256 "
    "LEFT JOIN stage_validation_authority v ON v.receipt_sha256=s.receipt_sha256 "
    "WHERE s.stage='review' AND s.status='done' "
    "AND (r.reviewer_id LIKE 'challenge:%' OR v.test_only=1)"
)


def _write(con, value):
    con.execute("INSERT INTO ledger_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (KEY, value))


def start(con):
    """First action under the run lock, before startup can fail or cancel.

    Do not depend on controller setup or a successful eligible-queue query.
    A pending hold is harmless on a new empty root; finish verifies clearance.
    """
    pending(con)
    _write(con, PENDING)
    con.commit()


def arm(con):
    """Commit a hold before selection limits, cancellation, intake or row work.

    An existing pending hold can only be cleared by finish(), which rechecks
    the protected queue under a write transaction. Failures leave it pending.
    """
    held = pending(con)
    if con.execute("SELECT 1 " + ELIGIBLE + " LIMIT 1").fetchone() is not None:
        _write(con, PENDING)
        con.commit()
        return True
    return held


def _abort(con):
    """End finish()'s own transaction after a failed step; the committed hold stays."""
    con.rollback()


def finish(con):
    """Clear the hold only after every eligible current review has reopened.

    A failure to BEGIN leaves any caller-owned transaction alone. Once BEGIN
    succeeds, every failure (including interruption) rolls back and re-raises.
    """
    con.execute("BEGIN IMMEDIATE")
    try:
        pending(con)  # Invalid metadata never gets silently replaced.
        if con.execute("SELECT 1 " + ELIGIBLE + " LIMIT 1").fetchone() is not None:
            con.rollback()
            return False
        if con.execute("SELECT 1 FROM ledger_meta WHERE key=?", (KEY,)).fetchone() is not None:
            _write(con, COMPLETE)
        con.commit()
    except BaseException:
        _abort(con)
        raise
    return True
