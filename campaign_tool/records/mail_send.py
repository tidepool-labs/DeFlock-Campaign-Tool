"""The record of letters sent from the console, ``approvals/mail-send.jsonl``, and the half of the sender beside the project.

``records mail-send`` looks at the one letter that letter_send.py on the host names on standard input, and answers with fixed
words: LATER (not yet) or NO with a code, or READY. All that can fail comes before READY: the letter, its approval, the mailbox,
the sign-in to the mail server. Only the host decides: without its GO within 30 seconds nothing is sent. After GO: SENT, NO or
UNKNOWN. A fault that may pass is silence, and the host asks again a minute later. No answer holds text, an address or a name.
"""
import argparse
import contextlib
import fcntl
import json
import os
import select
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email import policy
from email.errors import MessageError
from email.parser import BytesParser

from . import approval_queue, draft_import, draft_residue, mail_drafts, mail_poll
from .intake import imap_intake

SCHEMA = "records-mail-send-v1"
RESULTS = "mail-send.jsonl"
MAX_RESULTS = 16 * 1024 * 1024
TZ = "America/Los_Angeles"
FIELDS = {"smtp_host", "smtp_port", "imap_config", "test_recipient"}
GO_SECONDS = 30


class MailSendError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _need(condition, code):
    if not condition:
        raise MailSendError(code)


class No(Exception):
    """A plain, final "not sent" with a fixed code."""


class _Dir:
    """Project root + approvals dir fds (no symlinks, owner-only)."""

    def __init__(self, project):
        self.project, self.fds, self.dir_fd = os.path.abspath(project), [], None

    def __enter__(self):
        try:
            root = approval_queue._open_chain(self.project)
            self.fds.append(root)
            self.dir_fd = approval_queue._open_approvals(root, False)
            _need(self.dir_fd is not None, "approvals_missing")
            self.fds.append(self.dir_fd)
            return self
        except approval_queue.ApprovalQueueError:
            self.__exit__()
            raise MailSendError("send_io") from None
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc):
        for fd in reversed(self.fds):
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []
        return False


def results(project, *, strict=False):
    """Latest log row per (queue_id, revision), oldest first. Read-only; a missing log is empty."""
    try:
        with _Dir(project) as d:
            fd = approval_queue._open_file(d.dir_fd, RESULTS, os.O_RDONLY)
            if fd is None:
                return []
            try:
                raw = os.read(fd, MAX_RESULTS + 1)
            finally:
                os.close(fd)
    except (MailSendError, approval_queue.ApprovalQueueError, OSError) as error:
        if strict:  # approvals_missing keeps its name: a project without approvals/ has never logged a send
            raise error if isinstance(error, MailSendError) else MailSendError("send_io") from None
        return []
    if strict and (len(raw) > MAX_RESULTS or (raw and not raw.endswith(b"\n"))):
        raise MailSendError("send_results_invalid")
    latest = {}
    for line in raw.split(b"\n"):
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            if strict:
                raise MailSendError("send_results_invalid") from None
            continue
        if strict and not (isinstance(row, dict) and row.get("schema") == SCHEMA and isinstance(row.get("queue_id"), str)):
            raise MailSendError("send_results_invalid")
        if isinstance(row, dict) and row.get("schema") == SCHEMA and isinstance(row.get("queue_id"), str):
            latest[(row["queue_id"], row.get("revision"))] = row
    return list(latest.values())


def load_config(project):
    """``approvals/send.json``, owner-only, over the mailbox settings it names. The password stays in its file until sign-in."""
    path = os.path.join(os.path.abspath(project), "approvals", "send.json")
    mail_poll._owner_only(path, "send_config")
    raw = imap_intake._read_owner_json(path, "send_config")
    _need(set(raw) == FIELDS, "send_config_fields")
    _need(type(raw["smtp_port"]) is int and 0 < raw["smtp_port"] <= 65535, "send_config:smtp_port")
    _need(isinstance(raw["smtp_host"], str) and raw["smtp_host"].strip(), "send_config:smtp_host")
    _need(isinstance(raw["test_recipient"], str) and mail_drafts._ADDR.fullmatch(raw["test_recipient"]), "send_config:test_recipient")
    return {**mail_drafts.load_config(raw["imap_config"]), **raw}


def _handed_over(project, ident):
    """Whether this letter may have left before, in any revision. Only a clean refusal by the mail server says it did not."""
    return any(r["queue_id"] == ident and r["state"] not in ("refused", "failed") for r in results(project, strict=True))


def _log(project, row, now, *, first=False):
    """Append one row, one writer at a time. ``first``: the row before the hand-over. After a journal put back from a backup two
    looks may both have a GO; the second one finds the row of the first here."""
    row = {"schema": SCHEMA, "at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "code": None, **row}
    with _Dir(project) as d:
        fcntl.flock(d.dir_fd, fcntl.LOCK_EX)
        if first and _handed_over(project, row["queue_id"]):
            raise No("already")
        approval_queue._append_atomic(d.dir_fd, RESULTS, (approval_queue._canon(row) + "\n").encode("utf-8"), MAX_RESULTS)


def _office_wrote(imap, to, msg, since):
    """Whether somebody at this office, or anybody in this thread, wrote after ``since``. Asks the mailbox itself."""
    mail_drafts._imap_ok(imap.select("INBOX", readonly=True), "imap_select_failed")
    keys = [("FROM", '"@%s"' % domain) for domain in sorted({address.rsplit("@", 1)[1].casefold() for address in to})]
    keys += [("HEADER", name, imap_intake._quote(parent)) for name in ("References", "In-Reply-To")
             for parent in mail_drafts._MSGID.findall(str(msg["In-Reply-To"] or ""))]
    day = (since - timedelta(days=1)).strftime("%d-%b-%Y")  # SINCE knows days only, in the server's own zone
    for key in keys:
        found = mail_drafts._imap_ok(imap.uid("SEARCH", None, "SINCE", day, *key), "imap_search_failed")
        for uid in (found[0] or b"").split():
            dated = mail_drafts._imap_ok(imap.uid("FETCH", uid.decode(), "(INTERNALDATE)"), "imap_fetch_failed")
            if mail_drafts._filed({"internaldate": dated[0].decode("ascii", "replace").split('"')[1].strip()}) > since:
                return True
    return False


def _hand_over(smtp, sender, to, raw):
    """sent, failed (refused before the text was handed over) or unknown."""
    try:
        return "unknown" if smtp.sendmail(sender, to, raw) else "sent"  # one of two addresses refused is not a clean "sent"
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPHeloError):
        return "failed"
    except (smtplib.SMTPException, OSError):
        return "unknown"


def _keep_copy(project, imap, row, raw, message_id, thread, reason, now):
    """The bytes that went out into Sent, and one placement line: the synced copy is then matched as a letter G sent himself."""
    try:
        found = mail_drafts._imap_ok(imap.uid("SEARCH", None, "HEADER", "Message-ID", imap_intake._quote(message_id)), "imap_search_failed")
        if not (found and found[0] and found[0].split()):
            mail_drafts._imap_ok(imap.append("Sent", "(\\Seen)", now, raw), "imap_append_failed")
        with mail_drafts._Journal(project, True) as journal:
            journal.append([mail_drafts._row(row, "placed", now, message_id=message_id, folder="Sent",
                                             fingerprint=mail_drafts.fingerprint(raw), threaded=thread is not None, thread_reason=reason)])
        return "SENT"
    except Exception:  # the letter is out, whatever went wrong here
        return "SENT nocopy"


def _reviewed_to(project, row, thread):
    """The independently checked audience; neither source authorizes Cc or Bcc."""
    if row["kind"] == approval_queue.CORRESPONDENCE:
        try:
            envelope, current, _ = mail_drafts.correspondence_envelope(project, row)
        except mail_drafts.MailDraftError:
            raise No("changed") from None
        if current != thread:
            raise No("changed")
        # The validated envelope joins only literal addr-specs with this delimiter.
        return envelope["to"].split(", ")
    if thread is None:
        raise No("changed")
    item = row["evidence"]["thread_item_id"] if row["kind"] == "followup-playbook" else row["item_id"]
    current, reason = mail_drafts.find_thread(project, item, strict=True)
    if current is None or reason is not None or any(current[k] != thread[k] for k in ("message_id", "reply_to")):
        raise No("changed")
    return [current["reply_to"]]


def _checked_audience(raw, expected_to):
    """Check roles in the exact rendered bytes before using them for transport."""
    try:
        msg = BytesParser(policy=policy.SMTP).parsebytes(raw)
        headers = msg.get_all("To", [])
        # An empty Cc/Bcc is still an unreviewed recipient header. Never flatten roles.
        if (msg.defects or len(headers) != 1
                or any(name in msg for name in ("Cc", "Bcc", "Resent-To", "Resent-Cc", "Resent-Bcc"))):
            raise No("changed")
        header, = headers
        if header.defects or any(group.display_name is not None for group in header.groups):
            raise No("changed")
        to = [address.addr_spec for address in header.addresses]
    except (MessageError, ValueError, IndexError, RecursionError):
        raise No("changed") from None
    if (not to or any(not draft_import.ADDRESS.fullmatch(a) for a in to)
            or len({a.casefold() for a in to}) != len(to) or set(to) != set(expected_to)):
        raise No("changed")
    return msg, to


def send(project, order, hear, say, *, config, imap_factory, smtp_factory, now):
    """One look at the letter of one tap; with the host's GO, one hand-over. ``order``: the tap's line, and whether it is due."""
    from .console_apply import NOT_FINAL  # not above: that module imports this one
    press = order["press"]
    ident, seen, value = press["target_id"], press["revision_seen"], json.loads(press["value"])
    live, since = value["mode"] == "live", datetime.fromisoformat(value["mail"]).astimezone(timezone.utc)
    _need(press["source_project_id"] == approval_queue._project_id(project), "project_mismatch")
    if _handed_over(project, ident):
        raise No("already")
    row = next((r for r in approval_queue.load_queue(project) if r["id"] == ident), None)
    if row is None or draft_residue.codes(row["body"]):
        raise No("changed")
    try:
        thread, reason = mail_drafts._thread_for(project, row)
    except mail_drafts.MailDraftError as error:
        if error.code in ("envelope_invalid", "recipient_invalid", "thread_provenance_invalid", "thread_provenance_contradiction"):
            raise No("changed") from None
        raise  # A mail history nobody can read just now still yields silence.
    if mail_drafts.letter_digest(row, thread) != value["letter"]:
        raise No("changed")
    held = False
    if live and not (row["status"] == "approved" and row["approval_evidence"].get("send")):
        if (row["status"], row["revision"]) != ("pending", seen):
            raise No("changed")
        try:
            row = approval_queue.edit_and_click_approve(project, ident, press["actor"], row["body"], value["claims"],
                                                        expected_revision=seen, send=True)
        except approval_queue.ApprovalQueueError as error:
            if error.code not in NOT_FINAL | {"stale_revision"}:  # stale: another look approved it since we read the row
                raise No("changed") from None
            held = True
    if not (held or order["due"]):
        return say("READY")
    expected_to = _reviewed_to(project, row, thread)
    raw = mail_drafts.build_message(row, thread, config["from_addr"], now=now)
    msg, office_to = _checked_audience(raw, expected_to)
    to = office_to
    if not live:
        del msg["To"]
        msg["To"] = config["test_recipient"]
        raw = msg.as_bytes()
        _, to = _checked_audience(raw, [config["test_recipient"]])
    imap = mail_poll.connect(config, imap_factory)
    try:
        if _office_wrote(imap, office_to, msg, since):
            raise No("new_mail")
        if held:
            return say("LATER")
        mail_drafts._imap_ok(imap.select("Sent"), "imap_select_failed")

        with contextlib.closing(smtp_factory()) as smtp:  # no QUIT: an odd answer to it must not change ours
            smtp.starttls(context=ssl.create_default_context())
            try:
                smtp.login(config["user"], mail_poll._secret(config))
            except smtplib.SMTPAuthenticationError:  # the mailbox took this sign-in a moment ago: waiting does not help
                raise No("sign_in") from None
            say("READY")
            if hear() != "GO":
                return
            try:
                there = smtp.noop()[0] == 250
            except (smtplib.SMTPException, OSError):  # the server hung up while we waited
                there = False
            if not there:
                raise No("refused")
            base = {"queue_id": ident, "revision": row["revision"], "actor": press["actor"]}
            if live:
                try:
                    _log(project, {**base, "state": "attempt"}, now, first=True)
                except (MailSendError, approval_queue.ApprovalQueueError, OSError):
                    raise No("record") from None
            state = _hand_over(smtp, config["from_addr"], to, raw)  # these bytes, and no other form of them, go into Sent
            answer = {"sent": "SENT", "failed": "NO refused", "unknown": "UNKNOWN"}[state]
            if live:
                with contextlib.suppress(Exception):  # the row "attempt" stands then, and reads "unknown"
                    _log(project, {**base, "state": state, "message_id": msg["Message-ID"]}, now)
                if state == "sent":
                    answer = _keep_copy(project, imap, row, raw, msg["Message-ID"], thread, reason, now)
            say(answer)
    finally:
        with contextlib.suppress(Exception):
            imap.logout()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records mail-send", description="One look at one letter, for letter_send.py on the host, "
                                     "which decides. It writes the order to standard input; by itself this command sends nothing.")
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)

    def say(word):
        print(word, flush=True)

    def hear():
        return sys.stdin.readline().strip() if select.select([sys.stdin], [], [], GO_SECONDS)[0] else ""

    try:
        config = load_config(args.project)
        send(args.project, json.loads(sys.stdin.readline()), hear, say, config=config, imap_factory=mail_poll.default_connect,
             smtp_factory=lambda: smtplib.SMTP(config["smtp_host"], config["smtp_port"], timeout=config["timeout"]),
             now=datetime.now(timezone.utc))
    except No as no:
        say("NO " + str(no))
    except Exception as error:  # silence for the host; its kind for whoever runs this by hand
        print(type(error).__name__, getattr(error, "code", ""), file=sys.stderr)
        return 1
    return 0
