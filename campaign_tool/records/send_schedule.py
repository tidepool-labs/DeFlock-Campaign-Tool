"""Private, append-only delayed-send decisions; this module never sends mail.

Call schedule/cancel only *after* the gateway has authenticated G and verified
its CSRF/session and the exact displayed draft. Actor is audit data, not auth.
An attempt consumes a decision even if the callback crashes: reconcile manually,
never retry automatically. This is deliberately not wired to mail_send yet.
"""
import fcntl
import json
import os
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import approval_queue as aq

FILE = "send-schedule.jsonl"
LOCK = "send-schedule.lock"
MAX_BYTES = 16 * 1024 * 1024
HEX = re.compile(r"[0-9a-f]{64}\Z")


class ScheduleError(Exception):
    pass


def _time(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ScheduleError("aware clock required")
    return value.astimezone(timezone.utc)


def _stamp(value):
    return _time(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse(value):
    try:
        if not isinstance(value, str) or not value.endswith("Z"):
            raise ValueError()
        result = datetime.fromisoformat(value[:-1] + "+00:00")
        if _stamp(result) != value:
            raise ValueError()
        return result
    except (ValueError, TypeError, OverflowError):
        raise ScheduleError("invalid time") from None


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and not any(ord(c) < 32 for c in value)


def _provenance(value, actor):
    return (isinstance(value, dict) and set(value) == {"sub", "email", "iat", "token_sha256"}
            and _text(value["sub"]) and _text(value["email"])
            and actor.casefold() in (value["email"].casefold(), (value["email"] + " via Access").casefold())
            and type(value["iat"]) is int and value["iat"] >= 0
            and isinstance(value["token_sha256"], str) and HEX.fullmatch(value["token_sha256"]) is not None)


class Journal:
    def __init__(self, project, clock=None):
        self.project = project
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self):
        return _time(self.clock())

    def _locked(self, operation):
        root = directory = lock = None
        try:
            root = aq._open_chain(self.project)
            directory = aq._open_approvals(root, False)
            if directory is None:
                raise ScheduleError("approvals missing")
            lock = aq._open_file(directory, LOCK, os.O_RDWR)
            if lock is None:
                try:
                    lock = aq._open_file(directory, LOCK, os.O_RDWR, create=True, write=True)
                except aq.ApprovalQueueError as exc:
                    if not isinstance(exc.__cause__, FileExistsError):
                        raise
                    lock = aq._open_file(directory, LOCK, os.O_RDWR)
            if lock is None:
                raise ScheduleError("schedule lock unavailable")
            fcntl.flock(lock, fcntl.LOCK_EX)
            fd = aq._open_file(directory, FILE, os.O_RDONLY)
            if fd is None:
                data = b""
            else:
                try:
                    data = aq._read_capped(fd, MAX_BYTES)
                finally:
                    os.close(fd)
            if len(data) > MAX_BYTES or (data and not data.endswith(b"\n")):
                raise ScheduleError("invalid journal")
            rows = self._fold(data)
            return operation(directory, rows, len(data))
        except (aq.ApprovalQueueError, OSError) as exc:
            raise ScheduleError("schedule io") from exc
        finally:
            for fd in (lock, directory, root):
                if fd is not None:
                    os.close(fd)

    @staticmethod
    def _fold(data):
        rows = {}
        for line in data.splitlines():
            try:
                e = aq._strict_load(line, "invalid")
                if not isinstance(e, dict):
                    raise ValueError()
                action, ident = e.get("action"), e.get("id")
                if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{32}", ident):
                    raise ValueError()
                if action == "scheduled":
                    if set(e) != {"action", "id", "queue_id", "revision", "fingerprint", "recipients_sha256", "actor", "clicked_at", "send_after", "provenance"}:
                        raise ValueError()
                    if (ident in rows or not _text(e["queue_id"]) or type(e["revision"]) is not int
                            or e["revision"] < 1 or not isinstance(e["fingerprint"], str)
                            or not HEX.fullmatch(e["fingerprint"]) or not isinstance(e["recipients_sha256"], str)
                            or not HEX.fullmatch(e["recipients_sha256"]) or not _text(e["actor"])
                            or not _provenance(e["provenance"], e["actor"])
                            or _parse(e["send_after"]) != _parse(e["clicked_at"]) + timedelta(minutes=30)
                            or any(r["queue_id"] == e["queue_id"] and r["revision"] == e["revision"]
                                   and r["state"] != "cancelled" for r in rows.values())):
                        raise ValueError()
                    rows[ident] = {**e, "state": "scheduled"}
                elif action in ("cancelled", "attempt"):
                    if set(e) != {"action", "id", "actor", "at"} or not _text(e["actor"]):
                        raise ValueError()
                    moment = _parse(e["at"])
                    r = rows[ident]
                    if r["state"] != "scheduled" or moment < _parse(r["clicked_at"]):
                        raise ValueError()
                    if action == "cancelled" and e["actor"].casefold() != r["actor"].casefold():
                        raise ValueError()
                    if action == "attempt" and moment < _parse(r["send_after"]):
                        raise ValueError()
                    r["state"] = action
                    r[action + "_at"] = e["at"]
                else:
                    raise ValueError()
            except (aq.ApprovalQueueError, ValueError, KeyError, TypeError, ScheduleError):
                raise ScheduleError("invalid journal") from None
        return rows

    @staticmethod
    def _append(directory, length, event):
        data = (aq._canon(event) + "\n").encode()
        if length + len(data) > MAX_BYTES:
            raise ScheduleError("journal full")
        fd = aq._open_file(directory, FILE, os.O_WRONLY | os.O_APPEND, write=True)
        if fd is None:
            fd = aq._open_file(directory, FILE, os.O_WRONLY | os.O_APPEND, create=True, write=True)
        if fd is None:
            raise ScheduleError("journal unavailable")
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                if n <= 0:
                    raise ScheduleError("journal write")
                view = view[n:]
            os.fsync(fd)
            os.fsync(directory)
        finally:
            os.close(fd)

    def schedule(self, queue_id, revision, fingerprint, actor, provenance, recipients_sha256, *, clicked_at):
        if (not _text(queue_id) or type(revision) is not int or revision < 1
                or not isinstance(fingerprint, str) or not HEX.fullmatch(fingerprint) or not _text(actor)
                or not _provenance(provenance, actor) or not isinstance(recipients_sha256, str)
                or not HEX.fullmatch(recipients_sha256)):
            raise ScheduleError("invalid decision")
        clicked_at = _time(clicked_at)
        def add(directory, rows, length):
            if any(r["queue_id"] == queue_id and r["revision"] == revision and r["state"] != "cancelled"
                   for r in rows.values()):
                raise ScheduleError("already scheduled or attempted")
            now = self._now()
            if clicked_at > now or now >= clicked_at + timedelta(minutes=30):
                raise ScheduleError("click time outside scheduling window")
            e = {"action": "scheduled", "id": uuid4().hex, "queue_id": queue_id, "revision": revision,
                 "fingerprint": fingerprint, "recipients_sha256": recipients_sha256, "actor": actor, "clicked_at": _stamp(clicked_at),
                 "send_after": _stamp(clicked_at + timedelta(minutes=30)), "provenance": dict(provenance)}
            self._append(directory, length, e)
            return {**e, "state": "scheduled"}
        return self._locked(add)

    def cancel(self, ident, actor):
        if not _text(actor):
            raise ScheduleError("invalid actor")
        def cancel_locked(directory, rows, length):
            row = rows.get(ident)
            if not row or row["state"] != "scheduled":
                raise ScheduleError("not cancellable")
            if actor.casefold() != row["actor"].casefold():
                raise ScheduleError("actor mismatch")
            now = self._now()
            if now < _parse(row["clicked_at"]):
                raise ScheduleError("clock moved backwards")
            self._append(directory, length, {"action": "cancelled", "id": ident, "actor": actor, "at": _stamp(now)})
        return self._locked(cancel_locked)

    def rows(self):
        return self._locked(lambda _d, rows, _n: list(rows.values()))

    def claim_due(self, actor):
        """Atomically consume one due decision; cancellation and claim serialize.

        A crash after claim leaves an attempt, not a retryable decision.
        """
        if not _text(actor):
            raise ScheduleError("invalid actor")
        def claim(directory, rows, length):
            now = self._now()
            due = sorted((r for r in rows.values() if r["state"] == "scheduled"
                          and _parse(r["send_after"]) <= now), key=lambda r: (r["send_after"], r["id"]))
            if not due:
                return None
            row = due[0]
            self._append(directory, length, {"action": "attempt", "id": row["id"], "actor": actor, "at": _stamp(now)})
            return {**row, "state": "attempt", "attempt_at": _stamp(now)}
        return self._locked(claim)

    def run_due(self, actor, callback):
        """Claim and invoke callback once per due row. Exceptions stop the run; no retry."""
        count = 0
        while True:
            row = self.claim_due(actor)
            if row is None:
                return count
            callback(row)
            count += 1

    def attest(self, outbox_row, evidence, match_exact):
        """Outbox attestor. match_exact(outbox_row, scheduled_row) MUST verify the
        exact queue revision, fingerprint and full outgoing payload against trusted
        current draft/placement data; returning anything other than True refuses.
        The gateway must supply this verifier, never data supplied by the caller.
        """
        from .. import outbox
        if not isinstance(evidence, dict) or set(evidence) != {"kind", "schedule_id"} or evidence.get("kind") != "gateway":
            raise outbox.OutboxError("invalid schedule evidence")
        # An outbox retry is a new approval round, not authorized by the old click.
        if not isinstance(outbox_row, dict) or outbox_row.get("state") not in ("proposed", "approved"):
            raise outbox.OutboxError("schedule evidence refused")
        try:
            rows = self.rows()
            row = next((r for r in rows if r["id"] == evidence["schedule_id"]), None)
            if (row is None or row["state"] != "attempt" or self._now() < _parse(row["send_after"])
                    or match_exact(outbox_row, dict(row)) is not True):
                raise outbox.OutboxError("schedule evidence refused")
            return row["actor"]
        except (ScheduleError, KeyError, TypeError):
            raise outbox.OutboxError("schedule evidence refused") from None
