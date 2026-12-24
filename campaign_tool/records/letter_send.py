"""The deciding half of the sender, on the host: one letter goes out 30 minutes after G's tap. Installed switched off.

A timer starts this every minute. It asks ``records mail-send`` in the container (mail_send.py, which alone talks to the mail
server) about each letter that waits. Three lines in the console's decision journal hold all there is to know:

letter_send     G's tap: the letter's digest, his sign-in, test or live, and the time of the mail check his page showed
letter_sending  this program, under the journal's lock, the last thing before the mail server gets the letter
letter_end      cancelled (G), or sent, not_sent, unknown (this program, only on top of the line that it answers)

A line of any other kind on the letter ends the wait. ``letter_sending`` without an end reads "unknown". A letter that may
have left is never handed over again; after a clean refusal by the mail server G can tap again. The switch is the file SEND-ON beside the journal, with one word, test or live; without
it nothing goes out. The log has the first 12 characters of a letter's id and fixed words.
"""
import argparse
import contextlib
import json
import os
import select
import subprocess
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from . import console_journal
from .console_snapshot import SnapshotError

SEND, SENDING, END = console_journal.LETTER_ACTIONS
DELAY, LATE, SILENT = timedelta(minutes=30), timedelta(minutes=60), timedelta(minutes=5)
FRESH, ANSWER = 20, 120  # seconds: how old READY may be at the lock (the container waits 30 for GO), and the wait for an answer
DAILY_LIMIT = 10
BUSY = ("waiting", "sending", "sent", "unknown")
CODES = ("changed", "new_mail", "sign_in", "refused", "record", "already", "nocopy")


def _now():
    return datetime.now(timezone.utc)


def _at(entry):
    return datetime.strptime(entry["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _due(entry):
    due = _at(entry) + DELAY
    return due + timedelta(seconds=-due.second % 60)  # the next full minute: the time a page can name


def letters(entries, project_id, now):
    """{queue id: {state, press, mode, due, at, code}} of each letter's latest tap, from the lines and the clock alone."""
    out = {}
    for entry in entries:
        if entry["source_project_id"] != project_id:
            continue
        letter = out.get(entry["target_id"])
        if entry["action"] == SEND:
            out[entry["target_id"]] = {"state": "waiting", "press": entry, "mode": json.loads(entry["value"])["mode"],
                                       "due": _due(entry), "at": _at(entry)}
        elif letter and entry["action"] == SENDING:
            letter.update(state="sending", at=_at(entry))
        elif letter and entry["action"] == END:
            letter.update(json.loads(entry["value"]), at=_at(entry))
        elif letter:
            del out[entry["target_id"]]
    for letter in out.values():
        if letter["state"] == "waiting" and now >= letter["at"] + LATE:  # from the tap, not from the rounded "due"
            letter.update(state="not_sent", code="late", at=letter["at"] + LATE)
        elif letter["state"] == "sending" and now >= letter["at"] + SILENT:
            letter["state"] = "unknown"
        if letter["mode"] == "test" and letter["state"] in ("sent", "unknown") and letter.get("code") != "already":
            letter.update(state="tested", code="unclear" if letter["state"] == "unknown" else "")  # the agency got nothing
    return out


def last_line(entries, ident):
    """The id of the letter's newest line of any kind, "" for none: an old page never taps, and an old answer never lands."""
    return next((entry["entry_id"] for entry in reversed(entries) if entry["target_id"] == ident), "")


def mode(journal):
    """"live", "test" or None (off) from the switch file; anything unexpected in it is off."""
    try:
        with os.fdopen(os.open(os.path.join(journal, "SEND-ON"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            word = stream.read(16).removesuffix("\n")  # no strip: it could hide that more follows
    except (OSError, ValueError):
        return None
    return word if word in ("live", "test") else None


def press(journal, pin, actor, ident, revision, value, *, seen):
    """G's tap. ``value``: {letter, claims, mode, mail}; ``seen``: the letter's ``last_line`` when his page was made."""
    def check(entries):
        now = _now()
        known = letters(entries, pin.source_project_id, now)
        busy = [x for x in known.values() if x["state"] in BUSY and x["mode"] == "live" and x["at"] > now - timedelta(hours=24)]
        return (not console_journal.waits(journal, pin, ident) and mode(journal) == value["mode"]
                and last_line(entries, ident) == seen and known.get(ident, {}).get("state") not in BUSY and len(busy) < DAILY_LIMIT)
    return console_journal.append(journal, pin, actor, "/review", SEND, ident, revision, console_journal._canon(value), check=check)


def cancel(journal, pin, actor, ident):
    """Taken only while the letter waits: of this line and ``letter_sending`` the second one is refused."""
    return console_journal.append(journal, pin, actor, "/review", END, ident, None, '{"state":"cancelled"}', check=lambda entries:
                                  letters(entries, pin.source_project_id, _now()).get(ident, {}).get("state") == "waiting")


def _ask(child, line):
    """Say one line to the container. -> its answer and code; ("", "") when it is gone, hangs or was refused."""
    try:
        child.stdin.write((line + "\n").encode())
        child.stdin.flush()
    except BrokenPipeError:
        return "", ""
    answer = child.stdout.readline() if select.select([child.stdout], [], [], ANSWER)[0] else b""
    return answer.decode("ascii", "replace").strip().partition(" ")[::2]


def deliver(journal, ident, letter, command):
    """One look at one letter and, when it is due, the hand-over. -> fixed words for the log"""
    tap, due = letter["press"], _now() >= letter["due"]
    line = tap["entry_id"]  # what the answer will answer
    pin = SimpleNamespace(source_project_id=tap["source_project_id"], run_id=tap["export_run_id"], name=tap["export_name"])

    def write(action, value, check):
        return console_journal.append(journal, pin, "sender", "/review", action, ident, None, value, check=check)

    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        answer, code = _ask(child, json.dumps({"press": tap, "due": due}))
        ready = time.clock_gettime(time.CLOCK_BOOTTIME)  # runs on while the host sleeps, and nobody can set it back
        if answer == "READY" and due:
            def still(entries):
                mine = letters(entries, pin.source_project_id, _now()).get(ident, {})
                return (mine.get("state") == "waiting" and mine["press"] == tap and _now() >= mine["due"]
                        and mode(journal) == mine["mode"] and time.clock_gettime(time.CLOCK_BOOTTIME) - ready < FRESH)
            line = write(SENDING, line, still)
            answer, code = _ask(child, "GO")
            state = "sent" if answer == "SENT" else "not_sent" if answer == "NO" and code in ("refused", "record") else "unknown"
        elif answer == "NO":
            state = "not_sent"
        else:  # nothing is written, and the next minute looks again
            return {"READY": "not due yet", "LATER": "not filed yet"}.get(answer, "no answer")
        if code == "already":  # the project knows of a hand-over that this journal does not
            state = "unknown"
        code = code if code in CODES else ""  # a stray line of the container must not carry its text into the journal
        write(END, console_journal._canon({"state": state, "code": code}), lambda entries: last_line(entries, ident) == line)
        return (state + " " + code).strip()
    except (console_journal.JournalError, OSError):
        return "the journal did not take it"
    finally:
        with contextlib.suppress(OSError):
            child.stdin.close()
        try:
            child.wait(5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        child.stdout.close()


def run(journal, command):
    """Every letter that waits, once. The journal and the switch are read anew for each: a look can take minutes."""
    asked = set()
    while word := mode(journal):
        entries = console_journal.read(journal)
        ident, letter = next(((ident, letter) for project_id in dict.fromkeys(entry["source_project_id"] for entry in entries)
                              for ident, letter in letters(entries, project_id, _now()).items()
                              if letter["state"] == "waiting" and letter["mode"] == word and letter["press"]["entry_id"] not in asked), (None, None))
        if ident is None:
            return
        asked.add(letter["press"]["entry_id"])
        print("letter-send: %s %s" % (ident[:12], deliver(journal, ident, letter, command)), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="letter_send", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--decisions-dir", required=True)
    parser.add_argument("command", nargs="+", help="after --: what starts `records mail-send` in the container")
    args = parser.parse_args(argv)
    try:
        run(args.decisions_dir, args.command)
    except (console_journal.JournalError, SnapshotError, OSError, LookupError, TypeError, ValueError) as error:
        print("letter-send: " + type(error).__name__, flush=True)
    return 0  # also then: a failed unit would count against an engine install


if __name__ == "__main__":
    raise SystemExit(main())
