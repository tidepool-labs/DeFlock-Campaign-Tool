"""The deciding half of the sender, on the host: one letter goes out 30 minutes after G's tap. Installed switched off.

A timer starts this every minute. It asks ``records mail-send`` in the container (mail_send.py, which alone talks to the mail
server) about each letter that waits. Three lines in the console's decision journal hold all there is to know:

letter_send     G's tap: the letter's digest, his sign-in, test or live, and the time of the mail check his page showed
letter_sending  this program, under the journal's lock, the last thing before the mail server gets the letter
letter_end      cancelled (G), or sent, not_sent, unknown (this program, only on top of the line that it answers)

A line of any other kind on the letter ends the wait. ``letter_sending`` without an end reads "unknown". A letter that may
have left is never handed over again; after a clean refusal by the mail server G can tap again. The switch is the file SEND-ON beside the journal, with one word, test or live; without
it nothing goes out. The log has the first 12 characters of a letter's id and fixed words.

The console takes the tap and Cancel (``press``, ``cancel``) and asks ``views`` what each page says and offers.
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
from zoneinfo import ZoneInfo

from . import approval_queue, ask_gate, console_journal
from .console_snapshot import SnapshotError

SEND, SENDING, END = console_journal.LETTER_ACTIONS
DELAY, LATE, SILENT = timedelta(minutes=30), timedelta(minutes=60), timedelta(minutes=5)
FRESH, ANSWER = 20, 120  # seconds: how old READY may be at the lock (the container waits 30 for GO), and the wait for an answer
DAILY_LIMIT = 10
BUSY = ("waiting", "sending", "sent", "unknown")
CODES = ("changed", "new_mail", "sign_in", "refused", "record", "already", "nocopy")
PACIFIC = ZoneInfo("America/Los_Angeles")
AGAIN = ("late", "refused", "sign_in")  # after these G can tap again at once; after any other No with the next update
REASONS = {"late": "It could not go out by %s.", "new_mail": "New mail came in that may be about this letter. Read it first.",
           "changed": "This letter was changed or decided after you tapped. This page shows it after the next update.",
           "refused": "The mail server did not take it.", "sign_in": "The mail server did not accept our sign-in.",
           "record": "We could not write down that we send it."}
LIMIT = "The limit of %d letters in 24 hours is reached. Tap again later." % DAILY_LIMIT
INSTEAD = "This letter was waiting to go out. We cancelled it and did not send it. Your other choice was not saved."


def _now():
    return datetime.now(timezone.utc)


def _at(entry):
    return datetime.strptime(entry["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _due(entry):
    due = _at(entry) + DELAY
    return due + timedelta(seconds=-due.second % 60)  # the next full minute: the time a page can name


def _until(entry):
    """The last full minute at which it can still go: the 60 minutes run from the second of the tap."""
    end = _at(entry) + LATE
    return end - timedelta(seconds=end.second)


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
    """Which line of the letter is its newest, of any kind, "" for none: an old page never taps, and an old answer never lands.
    With its number, because two equal lines of one second have the same id; the journal only grows."""
    lines = [entry["entry_id"] for entry in entries if entry["target_id"] == ident]
    return "%d-%s" % (len(lines), lines[-1]) if lines else ""


def mode(journal):
    """"live", "test" or None (off) from the switch file; anything unexpected in it is off."""
    if journal is None:  # a console that takes no decisions
        return None
    try:
        with os.fdopen(os.open(os.path.join(journal, "SEND-ON"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            word = stream.read(16).removesuffix("\n")  # no strip: it could hide that more follows
    except (OSError, ValueError):
        return None
    return word if word in ("live", "test") else None


def full(known, now):
    """Whether the letters of 24 hours are used up. Tests, cancelled letters and those not sent do not count."""
    return DAILY_LIMIT <= sum(x["state"] in BUSY and x["mode"] == "live" and x["at"] > now - timedelta(hours=24) for x in known.values())


def limit_reached(journal, pin):
    return full(letters(console_journal.read(journal), pin.source_project_id, _now()), _now())


def press(journal, pin, actor, ident, revision, value, *, seen):
    """G's tap. ``value``: {letter, claims, mode, mail}; ``seen``: the letter's ``last_line`` when his page was made."""
    def check(entries):
        now = _now()
        known = letters(entries, pin.source_project_id, now)
        return (not console_journal.waits(journal, pin, ident) and mode(journal) == value["mode"]
                and last_line(entries, ident) == seen and known.get(ident, {}).get("state") not in BUSY and not full(known, now))
    return console_journal.append(journal, pin, actor, "/review", SEND, ident, revision, console_journal._canon(value), check=check)


def cancel(journal, pin, actor, ident, seen):
    """Taken only while the tap ``seen`` waits: of this line and ``letter_sending`` the second one is refused."""
    return console_journal.append(journal, pin, actor, "/review", END, ident, None, '{"state":"cancelled"}', check=lambda entries:
                                  last_line(entries, ident) == seen
                                  and letters(entries, pin.source_project_id, _now()).get(ident, {}).get("state") == "waiting")


def _clock(moment, now):
    """"3:42 PM", with the day when that is not today."""
    local = moment.astimezone(PACIFIC)
    day = "" if local.date() == now.astimezone(PACIFIC).date() else " on %s %d, %d" % (local.strftime("%b"), local.day, local.year)
    return "%d:%s%s" % (local.hour % 12 or 12, local.strftime("%M %p"), day)


def shown(letter, row, results):
    """The state that counts. The project's own rows of a hand-over come before the lines: they still know a letter that a
    journal put back from a backup does not. Only a letter that is being sent keeps its words until "sent" is there."""
    state = letter["state"] if letter else "ready"
    if results is None:  # nobody knows what went out
        return "unknown" if state in ("cancelled", "not_sent") else state
    went = {r.get("state") for r in results if r["queue_id"] == row["id"]} - {"failed", "refused"}
    return "sent" if "sent" in went else "unknown" if went and state not in ("sending", "sent") else state


def _words(state, letter, word, now, sent, again):
    """Section 5 and 6 of the design, word for word. ``sent``: when it went, for a letter that did."""
    if state == "sent":
        return "Sent at %s." % _clock(sent, now) + (
            " The copy in your Sent folder may be missing." if letter and letter.get("code") == "nocopy" else "")
    if state == "unknown":
        return ("We cannot tell if it went out. We do not send it again. Ask the office if they got it. If they did not, copy the "
                "letter below and send it from your mail app.")
    if state == "ready":
        return ""  # today's words
    test, until = letter["mode"] == "test", _clock(_until(letter["press"]), now)
    if state == "waiting":
        if word != letter["mode"]:
            return ("%s was switched off after you tapped. Nothing goes out while it is off. If it is switched on again before %s, the "
                    "letter goes." % ("Testing" if test else "Sending", until))
        if now >= letter["due"] + timedelta(minutes=2):
            return ("It has not gone out yet. It can still go until %s, for example once our mail is filed. After that nothing is sent."
                    % until)
        due = _clock(letter["due"], now)
        return ("The test goes to your test address at %s. The agency gets nothing." % due if test else
                "Goes out at %s. If it cannot go then, we keep trying until %s." % (due, until))
    if state == "sending":
        return "It is being sent now. It is too late to cancel."
    if state == "cancelled":
        return ("Cancelled. We did not send it. You can %scopy the letter below and send it from your mail app."
                % ("send it again here, or " if again else ""))
    if state == "tested":
        return ("We cannot tell if the test reached your test address. It did not go to the agency." if letter["code"] else
                "Test only: it went to your test address, not to the agency.")
    reason = REASONS.get(letter.get("code"), "")
    return ("We did not send it. " + (reason % until if letter.get("code") == "late" else reason)).strip()


def views(source, rows):
    """{queue id: view} of each letter that the button has to do with. A page works out nothing itself: it says ``words`` (or, for
    "ready", today's) and ``short`` in a list, and shows the buttons ``send`` and ``cancel`` (their hidden fields), the ``copy`` box,
    and Approve only, edit and "Turn down" while ``choices`` is true. A letter that is not here has today's page."""
    from .mail_send import MailSendError
    now, word, project_id = _now(), source.sending, source.pin.source_project_id
    entries = console_journal.read(source.journal)
    known = letters(entries, project_id, now)
    if not (word or known):
        return {}
    older = console_journal.pending_edit_ids(source.journal, source.pin, console_journal.QUEUE_ACTIONS)
    history = source.ask_history() or {}
    try:
        results = source.send_results()
    except MailSendError:
        results = None  # nobody knows what went out: no button, and no "not sent"
    try:
        exported = datetime.fromisoformat(source.pin.exported_at).astimezone(timezone.utc)
    except (TypeError, ValueError):
        exported = datetime.min.replace(tzinfo=timezone.utc)

    def tap(row, letter, state, marked, fresh):
        """The hidden fields of the button, None for no button."""
        if (not word or results is None or state in BUSY or row["id"] in older or row.get("approval_unverified")
                or state == "not_sent" and letter["code"] not in AGAIN and not fresh
                or not (marked or row["status"] == "pending" and ask_gate.eligible(history, row))):
            return None
        context = source.review_context(row["id"]) or {}
        if not (context.get("letter") and context.get("send_ready") and history.get("synced")):
            return None
        return {"letter": context["letter"], "mode": word, "seen": last_line(entries, row["id"]), "mail": history["synced"]}

    out = {}
    for row in rows:
        if row["kind"] != approval_queue.CORRESPONDENCE:
            continue
        letter = known.get(row["id"])
        state = shown(letter, row, results)
        newer = letter is not None and exported > letter["at"]
        marked = row["status"] == "approved" and (row.get("approval_evidence") or {}).get("send")
        if state not in BUSY and newer and (row["status"] == "rejected" or row["status"] == "approved" and not marked):
            continue  # decided elsewhere since, for Drafts or against the letter
        fresh = letter is None or newer or letter["mode"] == "test"  # else the copy may call pending what the sender approved
        send = tap(row, letter, state, marked, fresh)
        if state == "ready" and send is None:
            continue
        sent = letter["at"] if letter and letter["state"] == "sent" else next(
            (_at(r) for r in reversed(results or []) if r["queue_id"] == row["id"] and r.get("state") == "sent"), now)
        words = _words(state, letter, word, now, sent, send)
        out[row["id"]] = {"state": state, "words": words, "short": words.partition(". ")[0].rstrip("."), "send": send,
                          "cancel": {"seen": last_line(entries, row["id"])} if state == "waiting" else None, "choices": state not in BUSY and fresh,
                          "copy": state in ("cancelled", "not_sent", "unknown")}
    return out


def undecided(row):
    """Whether the page of this row offers a choice at all: not while its letter is under way, and not before the next update."""
    return (row.get("letter") or {}).get("choices", True)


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
    line = letter["line"]  # what the answer will answer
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
                return (mine.get("state") == "waiting" and last_line(entries, ident) == line and _now() >= mine["due"]
                        and mode(journal) == mine["mode"] and time.clock_gettime(time.CLOCK_BOOTTIME) - ready < FRESH)
            line = "%d-%s" % (int(line.partition("-")[0]) + 1, write(SENDING, tap["entry_id"], still))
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
        letter["line"] = last_line(entries, ident)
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
