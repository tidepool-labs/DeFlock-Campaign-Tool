"""The container half of the sender as its own process: the real ``records mail-send`` with a made-up mailbox and mail server.

    python -B -m tests.records.letter_container PROJECT ROOT HOW MINUTE

Nothing leaves the process: the mailbox is two files in ROOT, the mail server a thread behind a socket pair, and Python's own
smtplib talks to it. HOW is "ok" or the point where this process or the server breaks; MINUTE sets the clock on.
"""
import json
import os
import smtplib
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

RealSMTP = smtplib.SMTP


def note(root, name, text):
    fd = os.open(os.path.join(root, name), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.write(fd, (text + "\n").encode())
    os.close(fd)


class Box:
    """INBOX is ROOT/inbox.json, [[sender, ISO time, References], ...]; what is put into Sent goes to ROOT/copies."""

    def __init__(self, root, how="ok"):
        self.root, self.how, self.at = root, how, None
        path = Path(root, "inbox.json")
        self.inbox = json.loads(path.read_text()) if path.exists() else []

    def __call__(self, config, password):
        note(self.root, "mailbox", "in")
        return self

    def select(self, folder, readonly=False):
        assert folder == "Sent" or (folder, readonly) == ("INBOX", True)
        self.at = folder
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "FETCH":
            stamp = datetime.fromisoformat(self.inbox[int(args[0]) - 1][1]).strftime("%d-%b-%Y %H:%M:%S +0000")
            return "OK", [('1 (UID %s INTERNALDATE "%s")' % (args[0], stamp)).encode()]
        if self.at == "Sent":
            return "OK", [b""]
        field = 2 if args[3] == "HEADER" else 0
        return "OK", [b" ".join(str(n).encode() for n, m in enumerate(self.inbox, 1) if args[-1].strip('"') in (m + [""])[field])]

    def append(self, folder, flags, date, raw):
        if self.how == "no_copy":
            return "NO", [b"full"]
        note(self.root, "copies", raw.decode())
        return "OK", [b""]

    def logout(self):
        return "BYE", []


def serve(sock, how, took, seen):
    """One mail server's side of the talk. auth: sign-in refused; idle: hangs up after the sign-in; bye: 421 at NOOP; rcpt: address
    refused; one_of_two: only the second one; cut: breaks inside the text; took_cut: takes it, then breaks."""
    stream = sock.makefile("rb")
    fixed = {"STARTTLS": "220 go", "MAIL": "250 ok", "RSET": "250 ok", "NOOP": "421 bye" if how == "bye" else "250 ok",
             "AUTH": "535 5.7.8 no" if how == "auth" else "235 ok", "EHLO": "250-made-up\r\n250-STARTTLS\r\n250 AUTH PLAIN LOGIN"}
    rcpt = []
    with sock, stream:
        sock.sendall(b"220 made-up\r\n")
        for line in stream:
            word = line.split()[0].upper().decode()
            seen.append(word)
            if word == "RCPT":
                bad = how == "rcpt" or how == "one_of_two" and len(rcpt) == 1
                rcpt += [] if bad else [line.split(b"<")[1].split(b">")[0].decode()]
                sock.sendall(b"550 no\r\n" if bad else b"250 ok\r\n")
            elif word == "DATA":
                sock.sendall(b"354 go on\r\n")
                raw = stream.readline()
                if how == "cut":
                    return
                while not raw.endswith(b"\r\n.\r\n"):
                    raw += stream.readline()
                took(rcpt, raw[:-3])
                if how == "took_cut":
                    return
                sock.sendall(b"250 taken\r\n")
            else:
                sock.sendall(fixed[word].encode() + b"\r\n")
                if how == "idle" and word == "AUTH":
                    return


class Smtp(RealSMTP):
    def __init__(self, how="ok", took=lambda rcpt, raw: None):
        self.how, self.took, self.seen = how, took, []

    def __call__(self, host="mail.example.invalid", port=587, timeout=5):
        assert (host, port) == ("mail.example.invalid", 587)
        super().__init__(host, port, local_hostname="test.example.invalid", timeout=5)
        return self

    def _get_socket(self, host, port, timeout):
        ours, theirs = socket.socketpair()
        ours.settimeout(timeout)
        threading.Thread(target=serve, args=(theirs, self.how, self.took, self.seen), daemon=True).start()
        return ours

    def starttls(self, *, context=None):
        """The one thing that is not real: the talk goes on in the clear."""
        self.ehlo_or_helo_if_needed()
        assert context.check_hostname and self.has_extn("starttls") and self.docmd("STARTTLS")[0] == 220
        self.helo_resp = self.ehlo_resp = None


class Stdin:
    def __init__(self, how):
        self.how, self.fileno = how, sys.__stdin__.fileno

    def readline(self):
        line = sys.__stdin__.readline()
        if line == "GO\n" and self.how == "after_go":
            os._exit(7)
        if line == "GO\n" and self.how.startswith("stray"):
            print({"stray": "notice: ", "stray_no": "NO "}[self.how] + "synthetic-secret for custodian@agency.example", flush=True)
        return line


def main(project, root, how, minute):
    if how == "before_ready":
        os._exit(7)
    from campaign_tool.records import cli, mail_poll, mail_send as ms

    def took(rcpt, raw):
        note(root, "outbox", json.dumps([rcpt, raw.decode()]))
        if how == "after_send":
            os._exit(7)

    def say(word, file=None, flush=True, *more):
        if file is None and word == "READY" and how == "at_ready":  # approved in the project, and nobody hears about it
            os._exit(7)
        note(root, "answers", str(word))
        while os.path.exists(os.path.join(root, "hold")):  # the test does something while this look is under way
            time.sleep(0.01)
        print(word, file=file, flush=True)
        if word == "READY" and how == "orphan":  # the container was restarted under us
            os._exit(7)

    def log(where, row, now, **kw):
        if how == "no_row":
            raise OSError("disk full")
        if how == "slow_attempt" and row["state"] == "attempt":
            time.sleep(1.5)
        real(where, row, now, **kw)
        if how == "after_%s_row" % row["state"]:
            os._exit(7)
    server, real = Smtp(how, took), ms._log
    ms._log, ms.print, sys.stdin = log, lambda *a, **kw: say(a[0], kw.get("file")), Stdin(how)
    ms.smtplib.SMTP, mail_poll.default_connect = server, Box(root, how)
    ms.datetime = type("Clock", (datetime,), {"now": classmethod(
        lambda cls, tz=None: datetime.now(timezone.utc) + timedelta(minutes=float(minute)))})
    sys.argv = ["records", "mail-send", "--project", project]
    code = cli.main()
    note(root, "server", " ".join(server.seen))
    return code


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
