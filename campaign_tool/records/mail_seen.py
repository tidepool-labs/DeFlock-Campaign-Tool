"""records mail-seen: mark inbox mail read once the pipeline has saved it; dry run by default, with an undo.

Only the ``\\Seen`` flag changes, only in INBOX, and only on a message (UIDVALIDITY and UID) whose export receipt is
complete and whose message and attachments are all preserved in the canonical ledger. Everything else stays unread and
is counted. Nothing is fetched, moved, deleted, appended or sent. ``--apply`` writes a private list of message numbers
before the first flag write; ``undo`` reads that list. Each message is handled once, so one a person marks unread again
stays unread. Only one ``--apply`` runs at a time. Output is codes, counts and message numbers, never addresses, headers
or text.
"""
import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from . import mail_adoption
from .intake import folder, imap_intake
from .run_report import MAX_MAIL_SEEN

SCHEMA = "records-mail-seen-v1"
FOLDER = "INBOX"  # fixed, not configuration: Sent, Drafts and every other folder are out of reach
SANDBOX_MARKER = ".t12-sandbox-v1"
BATCH = 100
MAX_LIST = 4 * 1024 * 1024
RUN_LIMIT = MAX_MAIL_SEEN  # one records run handles at most this many; the rest wait for the next run


class Refused(RuntimeError):
    """A named refusal. ``args[0]`` is a stable code; it never carries a value."""


def _need(condition, code):
    if not condition:
        raise Refused(code)


# --- what the pipeline saved --------------------------------------------------------------

def saved_messages(project, account):
    """``({(uidvalidity, uid): in_ledger}, receipts)`` for this account's INBOX receipts. Read-only."""
    from .run_stages import LedgerBusy, ledger_ro
    processing = Path(project) / "processing-v1"
    receipts, _ = mail_adoption.discover(Path(project) / "mail-history", processing / "intake")
    _need(any(item["identity"][0] == account for item in receipts), "account_has_no_receipts")
    saved = {}
    try:
        with ledger_ro(processing) as con:
            con.row_factory = sqlite3.Row
            for item in receipts:
                owner, mailbox, validity, uid = item["identity"]
                if (owner, mailbox) != (account, FOLDER):
                    continue
                row = con.execute("SELECT eml_sha256 FROM mail_messages WHERE account=? AND folder=? AND uidvalidity=? "
                                  "AND uid=?", (account, FOLDER, int(validity), int(uid))).fetchone()
                saved[int(validity), int(uid)] = (row is not None and row["eml_sha256"] == item["originals"][0][0]
                                                  and mail_adoption._preserved(con, item))
    except LedgerBusy:
        raise Refused("ledger_busy") from None
    except sqlite3.Error:
        raise Refused("ledger_unreadable") from None
    return saved


# --- the private id lists -----------------------------------------------------------------

def _runs(project):
    return Path(project) / "processing-v1" / "runs"


def _list_path(project, run_id, list_id):
    return _runs(project) / f"mail-seen-{run_id}-{list_id}.json"


@contextlib.contextmanager
def _exclusive(project):
    """One mark or undo at a time, from reading the lists to the last flag write; a second one is refused, not queued."""
    try:
        fd = os.open(_runs(project), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Refused("runs_unreadable") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("mail_seen_busy") from None
        yield
    finally:
        os.close(fd)


def _uids(value):
    return isinstance(value, list) and all(type(uid) is int and uid > 0 for uid in value)


def read_list(path, account=None):
    """One list written by ``mark --apply``, checked against this mailbox account when one is given."""
    try:
        with folder.secure_open(path) as stream:
            raw = stream.read(MAX_LIST + 1)
        value = json.loads(raw) if len(raw) <= MAX_LIST else None
    except (OSError, ValueError):
        raise Refused("list_unreadable") from None
    _need(isinstance(value, dict) and value.get("schema") == SCHEMA and value.get("folder") == FOLDER
          and value.get("state") in ("started", "done", "undone") and type(value.get("uidvalidity")) is int
          and all(_uids(value.get(key)) for key in ("flagged", "already_read", "failed")), "list_invalid")
    _need(account in (None, value.get("account")), "list_other_account")
    return value


def _finished_lists(project, account):
    # A "started" list never finished: its messages are looked at again. Undo accepts it and closes it as "undone".
    lists = [read_list(path, account) for path in sorted(_runs(project).glob("mail-seen-*.json"))]
    return [value for value in lists if value["state"] != "started"]


def run_summary(project, run_id, list_id):
    """What one run's own list says, for the run report; None when that run wrote no list. Numbers only.

    Read from the list and not from the command's output, so a killed or failed command is reported too:
    ``unconfirmed`` messages were tried, but the mailbox did not confirm them as read.
    """
    path = _list_path(project, run_id, list_id)
    if not os.path.lexists(path):
        return None
    value = read_list(path)
    finished = value["state"] != "started"
    return {"list_id": list_id, "uidvalidity": value["uidvalidity"], "flagged": value["flagged"] if finished else [],
            "unconfirmed": value["failed"] if finished else value["flagged"]}


# --- the mailbox --------------------------------------------------------------------------

def _ok(status, code):
    _need(status == "OK", code)


def _select(client, readonly):
    _ok(client.select(imap_intake._quote(FOLDER), readonly=readonly)[0], "imap_select_failed")
    values = [value for value in (client.response("UIDVALIDITY")[1] or []) if value]
    _need(values, "imap_uidvalidity_missing")
    return int(values[-1])


def _unread(client):
    status, data = client.uid("SEARCH", None, "UNSEEN")
    _ok(status, "imap_search_failed")
    return {int(uid) for uid in ((data or [b""])[0] or b"").split()}


def _store(client, uids, change):
    for start in range(0, len(uids), BATCH):
        batch = ",".join(str(uid) for uid in uids[start:start + BATCH])
        _ok(client.uid("STORE", batch, change, "(\\Seen)")[0], "imap_store_failed")


@contextlib.contextmanager
def _mailbox(config, factory):
    try:
        client = factory(config)
    except Exception:
        raise Refused("imap_connection_or_login_failed") from None
    try:
        yield client
    except Refused:
        raise
    except Exception:  # never echo a server response or exception text
        raise Refused("imap_failed") from None
    finally:
        with contextlib.suppress(Exception):
            client.logout()  # no CLOSE, no EXPUNGE


# --- commands -----------------------------------------------------------------------------

def mark(project, config, *, apply=False, **options):
    """Mark saved, still unread INBOX mail read. Without ``apply`` the folder is opened read-only and nothing is written."""
    with _exclusive(project) if apply else contextlib.nullcontext():
        return _mark(project, config, apply, **options)


def _mark(project, config, apply, *, run_id="backfill", list_id=None, after_backfill=False,
          factory=imap_intake.default_client_factory):
    account = config["account_id"]
    list_id = list_id or uuid.uuid4().hex[:8]
    _need(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id), "run_id_invalid")
    _need(re.fullmatch(r"[0-9a-f]{8}", list_id), "list_id_invalid")
    path = _list_path(project, run_id, list_id)
    _need(not os.path.lexists(path), "list_exists")  # never replace a list that undo may need
    lists = _finished_lists(project, account)
    _need(lists or not after_backfill, "backfill_first")
    handled = {(value["uidvalidity"], uid) for value in lists for uid in value["flagged"] + value["already_read"]}
    saved = saved_messages(project, account)
    todo = {key for key, in_ledger in saved.items() if in_ledger and key not in handled}
    report = {"schema": SCHEMA, "command": "mark", "applied": apply, "folder": FOLDER, "saved": len(saved),
              "in_ledger": sum(saved.values()), "handled_before": len(handled & set(saved)), "flagged": []}
    if after_backfill and not todo:
        return report  # an ordinary run with no new mail opens no connection
    with _mailbox(config, factory) as client:
        validity = _select(client, readonly=True)
        unread = _unread(client)
        mine = sorted(uid for value, uid in todo if value == validity)
        elsewhere = len(todo) - len(mine)
        if after_backfill:
            mine = mine[:RUN_LIMIT]
        targets = [uid for uid in mine if uid in unread]
        known = {uid for value, uid in saved if value == validity}
        report.update(
            uidvalidity=validity, unread_before=len(unread), other_uidvalidity=elsewhere,
            unread_saved_not_in_ledger=sum(uid in unread and not saved[validity, uid] for uid in known),
            unread_without_receipt=len(unread - known))
        if not apply:
            report["to_flag"] = targets
            return report
        entry = {"schema": SCHEMA, "state": "started", "account": account, "folder": FOLDER, "uidvalidity": validity,
                 "run_id": run_id, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "flagged": targets, "already_read": [uid for uid in mine if uid not in unread], "failed": []}
        folder.atomic(path, entry)  # first, so an interrupted write can still be undone
        report["list"] = path.name
        if targets:
            _need(_select(client, readonly=False) == validity, "uidvalidity_changed")
            _store(client, targets, "+FLAGS.SILENT")
            unread = _unread(client)
        entry.update(state="done", flagged=[uid for uid in targets if uid not in unread],
                     failed=[uid for uid in targets if uid in unread])
        folder.atomic(path, entry)
        report.update(flagged=entry["flagged"], failed=entry["failed"], unread_after=len(unread))
    return report


def undo(project, config, path, *, apply=False, factory=imap_intake.default_client_factory):
    """Clear ``\\Seen`` on exactly the messages one list says were flagged. The list is kept, so they stay unread."""
    with _exclusive(project) if apply else contextlib.nullcontext():
        return _undo(project, config, path, apply, factory)


def _undo(project, config, path, apply, factory):
    entry = read_list(path, config["account_id"])
    # A copy elsewhere would leave the project's own list open, and the next run would mark the messages again.
    _need(Path(os.path.abspath(path)).parent == Path(os.path.abspath(_runs(project))), "list_not_in_project")
    report = {"schema": SCHEMA, "command": "undo", "applied": apply, "folder": FOLDER, "to_clear": entry["flagged"]}
    with _mailbox(config, factory) as client:
        _need(_select(client, readonly=not apply) == entry["uidvalidity"], "uidvalidity_changed")
        report["unread_before"] = len(_unread(client))
        if apply:
            folder.atomic(path, {**entry, "state": "undone"})  # first, so no later run marks them again
            _store(client, entry["flagged"], "-FLAGS.SILENT")
            unread = _unread(client)
            report.update(cleared=[uid for uid in entry["flagged"] if uid in unread], unread_after=len(unread))
    return report


def main(argv=None, *, factory=imap_intake.default_client_factory):
    parser = argparse.ArgumentParser(prog="records mail-seen", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("mark", "undo"))
    parser.add_argument("--project", required=True, help="records project directory")
    parser.add_argument("--config", required=True, help="owner-only IMAP config (docs/IMAP-CONFIG.md)")
    parser.add_argument("--apply", action="store_true", help="change the flags (default: dry run, read-only)")
    parser.add_argument("--list", help="undo: the list file that mark --apply wrote")
    parser.add_argument("--run-id", default="backfill", help="mark: name used in the list file")
    parser.add_argument("--list-id", help="mark: 8 hex characters that end the list file's name (default: random)")
    parser.add_argument("--after-backfill", action="store_true",
                        help="mark: refuse until a first mark --apply has finished (used by the records run)")
    args = parser.parse_args(argv)
    if (args.command == "undo") != bool(args.list):
        parser.error("--list is required with, and only with, undo")
    project = os.path.abspath(args.project)
    try:
        _need(not os.path.lexists(os.path.join(project, SANDBOX_MARKER)), "sandbox_project")
        config = imap_intake.load_config(args.config)
        if args.command == "undo":
            report = undo(project, config, args.list, apply=args.apply, factory=factory)
        else:
            report = mark(project, config, apply=args.apply, run_id=args.run_id, list_id=args.list_id,
                          after_backfill=args.after_backfill, factory=factory)
    except Exception as error:  # never str(error): only a reviewed code leaves this process
        code = error.args[0] if type(error) in (Refused, imap_intake.IntakeError, mail_adoption.AdoptionError) else "mail_seen_failed"
        print(json.dumps({"schema": SCHEMA, "command": args.command, "refused": code}, sort_keys=True))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 1 if report.get("failed") else 0
