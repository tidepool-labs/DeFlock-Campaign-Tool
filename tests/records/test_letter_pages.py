"""The button "Send this letter" on the served console: what every state says and offers, and which posts are refused.

Nothing here can send: no container half is started, and the journal and the export are made up. The lines of the sender are
written as letter_send.py writes them; ``clock`` moves the console and its journal, not the export.
"""
import contextlib
import html
import io
import json
import re
import sys
import unittest
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_journal as cj, console_page_motion, console_phone, console_settings, console_snapshot
from campaign_tool.records import draft_import, letter_send as ls, mail_drafts as md
from campaign_tool.records.outcomes import timeline
from tests.records import letter_world, test_console_apply, test_console_hosted_decisions as hosted
from tests.records.letter_world import ACTOR, CLAIMS, clock, later
from tests.records.test_console_model import RUN
from tests.records.test_draft_import import document

SEND, CANCEL, APPROVE = "Send this letter", "Cancel", "Approve only, I send it myself"
TODAY = {APPROVE, "Save and approve", "Save edit", "Turn down", "Approve. It is not sent.", "Approve with phone"}
UNDER_WAY = ("send it yourself", "from your mail app", "not sent", "did not send", "from your own email", "Approved for Drafts",
             "Check your Drafts", "no record of it being sent", "1 letter to approve", "All caught up. Nothing needs you")


def time_of(minute, viewed_at, *, up=False):
    """Round from the tap, then show the day relative to when the page is viewed."""
    moment = later(minute).replace(microsecond=0)
    shown = moment + timedelta(seconds=-moment.second % 60) if up else moment - timedelta(seconds=moment.second)
    return ls._clock(shown, later(viewed_at))


def words(page):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(style|script).*?</\1>", "", page, flags=re.S))).split())


def buttons(page):
    return {html.unescape(b) for b in re.findall(r"<button[^>]*>([^<]*)</button>", page)}


class Console(test_console_apply.Apply):
    """The hosted console over an export with one letter that its draft check lets go."""
    public = hosted.HostedDecisions.public
    compare, bare, ident = False, None, None

    def setUp(self):
        super().setUp()
        self.key = hosted.TestKey(1)
        self.cfg, self.keys = hosted.write_config(self.tmp), hosted.write_keys(self.tmp, self.key.jwk())
        self.make_export()
        super().up(public_origin=hosted.PUBLIC, access_config=str(self.cfg), access_clock=lambda: hosted.NOW, access_keys=str(self.keys))
        self.token = self.key.token()
        self.bare = self.said() if self.compare else {}
        self.ident = self.letter()
        self.make_export(RUN + "-2")
        self.switch("live")

    def letter(self, **changes):
        path = self.tmp / "synthetic-letter.json"
        path.write_text(json.dumps({**document(), **changes}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(draft_import.main(["--project", str(self.live), "--file", str(path), "--apply"]), 0)
        return json.loads(out.getvalue())["id"]

    def switch(self, word):
        path = self.j / "SEND-ON"
        path.unlink(missing_ok=True) if word is None else path.write_text(word)

    def page(self, path, minute=0, status=200):
        with clock(minute):
            code, _, page = self.public("GET", path.replace("ID", self.ident or ""), self.token)
        self.assertEqual(code, status, (path, words(page)[:300]))
        return page

    def said(self, minute=0):
        """{page: how often it says what no page may say of a letter that waits, is being sent or was sent}"""
        pages = {path: words(self.page(path, minute)).casefold() for path in PAGES if "ID" not in path or self.bare}
        return {path: [text.count(w.casefold()) for w in UNDER_WAY] for path, text in pages.items()}

    def fields(self, action, page):
        """What the browser would send with this form of the page."""
        form = re.search(r'<form[^>]* action="%s".*?</form>' % re.escape(action), page, re.S).group(0)
        return {html.unescape(k): html.unescape(v) for k, v in re.findall(r'name="([^"]*)" value="([^"]*)"', form)}

    def post(self, path, minute=0, **fields):
        with clock(minute):
            return self.public("POST", path, self.token, **fields)

    def rows(self, *states, revision=0):
        """The export as if the project had these rows of a hand-over."""
        def mutate(dest):
            path = dest / "console-model" / "sends.json"
            doc = json.loads(path.read_text())
            doc["rows"] = [{"queue_id": self.ident, "revision": revision, "state": state, "at": "2026-12-21T23:42:10Z"} for state in states]
            path.write_text(json.dumps(doc))
        return mutate

    def journal(self):
        path = self.j / cj.FILE
        return path.read_bytes() if path.exists() else b""

    def write(self, *steps, mode="live", ident=None):
        """The journal anew: (minute, action, value) lines on the letter; "tap" stands for G's own."""
        (self.j / cj.FILE).unlink(missing_ok=True)
        self.add(*steps, mode=mode, ident=ident)

    def add(self, *steps, mode="live", ident=None):
        pin = console_snapshot.Pinner(str(self.root)).pin()
        for minute, action, value in steps:
            if action == "tap":
                action, value = ls.SEND, {"letter": "0" * 64, "claims": CLAIMS, "mode": mode, "mail": later(minute).isoformat()}
            with clock(minute):
                cj.append(str(self.j), pin, ACTOR if action not in (ls.SENDING, ls.END) or value == {"state": "cancelled"} else "sender",
                          "/review", action, ident or self.ident, 0, value if isinstance(value, str) else cj._canon(value))


def end(minute, state, code=""):
    return minute, ls.END, {"state": state, "code": code} if state != "cancelled" else {"state": state}


TAP, GO = (0, "tap", None), (31, ls.SENDING, "0")
LATE = "It could not go out by {until}."
NOT = "We did not send it. "
CANNOT = ("We cannot tell if it went out. We do not send it again. Ask the office if they got it. If they did not, copy the letter below "
          "and send it from your mail app.")
OFF = "{0} was switched off after you tapped. Nothing goes out while it is off. If it is switched on again before {until}, the letter goes."
STATES = [  # name, mode of the tap, the switch now, lines, minute of looking, words, buttons, copy box
    ("waiting", "live", "live", [TAP], 5, "Goes out at {due}. If it cannot go then, we keep trying until {until}.", {CANCEL}, False),
    ("waiting, a test", "test", "test", [TAP], 5, "The test goes to your test address at {due}. The agency gets nothing.", {CANCEL}, False),
    ("still waiting", "live", "live", [TAP], 34, "It has not gone out yet. It can still go until {until}, for example once our mail is "
     "filed. After that nothing is sent.", {CANCEL}, False),
    ("switched off", "live", None, [TAP], 5, OFF.replace("{0}", "Sending"), {CANCEL}, False),
    ("the other word", "test", "live", [TAP], 5, OFF.replace("{0}", "Testing"), {CANCEL}, False),
    ("being sent", "live", "live", [TAP, GO], 33, "It is being sent now. It is too late to cancel.", set(), False),
    ("sent", "live", "live", [TAP, GO, end(31, "sent")], 45, "Sent at {sent}.", set(), False),
    ("sent, no copy", "live", "live", [TAP, GO, end(31, "sent", "nocopy")], 45,
     "Sent at {sent}. The copy in your Sent folder may be missing.", set(), False),
    ("cancelled", "live", "live", [TAP, end(9, "cancelled")], 10, "Cancelled. We did not send it. You can send it again here, or copy the "
     "letter below and send it from your mail app.", {SEND}, True),
    ("cancelled, then switched off", "live", None, [TAP, end(9, "cancelled")], 10,
     "Cancelled. We did not send it. You can copy the letter below and send it from your mail app.", set(), True),
    ("tested", "test", "test", [TAP, GO, end(31, "sent")], 45, "Test only: it went to your test address, not to the agency.",
     {"Send a test"} | TODAY, False),
    ("tested, then live", "test", "live", [TAP, GO, end(31, "sent")], 45, "Test only: it went to your test address, not to the agency.",
     {SEND} | TODAY, False),
    ("tested, no known end", "test", "test", [TAP, GO], 45,
     "We cannot tell if the test reached your test address. It did not go to the agency.", {"Send a test"} | TODAY, False),
    ("late", "live", "live", [TAP], 61, NOT + LATE, {SEND}, True),
    ("refused", "live", "live", [TAP, GO, end(31, "not_sent", "refused")], 45, NOT + "The mail server did not take it.", {SEND}, True),
    ("sign-in", "live", "live", [TAP, end(31, "not_sent", "sign_in")], 45, NOT + "The mail server did not accept our sign-in.", {SEND}, True),
    ("new mail", "live", "live", [TAP, end(3, "not_sent", "new_mail")], 5,
     NOT + "New mail came in that may be about this letter. Read it first.", set(), True),
    ("changed", "live", "live", [TAP, end(3, "not_sent", "changed")], 5,
     NOT + "This letter was changed or decided after you tapped. This page shows it after the next update.", set(), True),
    ("no record", "live", "live", [TAP, GO, end(31, "not_sent", "record")], 45, NOT + "We could not write down that we send it.", set(), True),
    ("a code without a sentence", "live", "live", [TAP, end(3, "not_sent", "")], 5, NOT.strip(), set(), True),
    ("unknown", "live", "live", [TAP, GO, end(33, "unknown")], 45, CANNOT, set(), True),
    ("unknown, already", "live", "live", [TAP, end(3, "unknown", "already")], 5, CANNOT, set(), True),
    ("no end after 5 minutes", "live", "live", [TAP, GO], 37, CANNOT, set(), True),
]
PAGES = ("/", "/board", "/agency?agency=agency-1", "/approve", "/approve?done=ID", "/review?id=ID", "/drafts", "/decisions", "/next-steps",
         "/settings", "/motion", "/timeline")


class Pages(Console):
    compare = True

    def status(self, page):
        return html.unescape(re.search(r'</h1><p role="status">(.*?)</p>', page).group(1))

    def test_each_state_says_its_words_and_offers_its_buttons_alone(self):
        # Start after the export. The send and the deadline straddle Pacific midnight.
        tomorrow = later(0).astimezone(ls.PACIFIC) + timedelta(days=1)
        tap = tomorrow.replace(hour=23, minute=24, second=30, microsecond=0).astimezone(timezone.utc)

        def at(minute):
            return tap + timedelta(minutes=minute)

        self.enterContext(mock.patch.object(letter_world, "later", at))
        self.enterContext(mock.patch.object(sys.modules[__name__], "later", at))
        for name, mode, word, lines, minute, said, offered, copy in STATES:
            with self.subTest(name):
                self.switch(word)
                self.write(*lines, mode=mode)
                said = said.format(due=time_of(30, minute, up=True), until=time_of(60, minute), sent=time_of(31, minute))
                page = self.page("/review?id=ID", minute)
                self.assertEqual((self.status(page), buttons(page)), (said, offered))
                self.assertEqual('id="approved-message"' in page, copy)
                self.assertEqual('id="send-yourself"' in page, copy and said != CANNOT)
                self.assertEqual(page.count('style="width:100%"'), len(offered & {SEND, "Send a test", CANCEL, APPROVE}))
                done = self.page("/approve?done=ID", minute)
                self.assertIn(said, words(done))
                self.assertEqual(self.ident in self.page("/next-steps", minute), APPROVE in offered)
                short = said.partition(". ")[0].rstrip(".")
                for path in ("/", "/approve"):
                    self.assertEqual(": %s " % short in words(self.page(path, minute)),
                                     name not in ("cancelled", "cancelled, then switched off") and not name.startswith(("sent", "tested")), path)
                drafts, decisions = self.page("/drafts", minute), self.page("/decisions", minute)
                self.assertIn(short, words(drafts))
                self.assertEqual("2 letters not decided yet" in words(drafts), APPROVE in offered)
                self.assertIn(short, words(decisions))
                self.assertEqual(decisions.count('<li class="decision">'), 1 + name.startswith("cancelled"))  # none of the sender's lines
                if not copy and "test" not in name:  # waits, is being sent or was sent
                    zero = [0] * len(UNDER_WAY)
                    self.assertEqual(self.said(minute), {path: self.bare.get(path, zero) for path in PAGES})

    @mock.patch.object(console_phone, "_now", lambda: hosted.NOW)
    @mock.patch.object(console_phone.secrets, "token_hex", lambda size: "0" * 2 * size)
    def test_ready_in_live_and_test_and_off(self):
        self.switch(None)
        off = self.page("/review?id=ID")
        self.assertEqual(buttons(off), {"Save and approve", "Approve. It is not sent. Sending is not set up on this console."}
                         | TODAY - {APPROVE, "Save edit", "Approve. It is not sent."})
        for word in ("", "on", "LIVE", "live test"):
            self.switch(word)
            self.assertEqual(self.page("/review?id=ID"), off)
        for word, button, line in (("live", SEND, "It goes out 30 minutes after you tap. You can cancel until then."),
                                   ("test", "Send a test", "It goes only to your test address. The agency gets nothing.")):
            self.switch(word)
            for path in ("/review?id=ID", "/approve?id=ID"):
                page = self.page(path)
                self.assertIn(line, words(page))
                self.assertLessEqual({button, APPROVE}, buttons(page))
                self.assertLess(page.index(">%s<" % button), page.index(">%s<" % APPROVE))
            self.assertIn("Sending: " + {"live": "on", "test": "test"}[word], words(self.page("/settings")))
            self.assertIn("Sending approved letters", words(self.page("/jobs")))

    def test_after_the_next_update(self):
        """The sender has approved the letter with its mark, and the console serves a newer copy than its lines."""
        aq.edit_and_click_approve(self.live, self.ident, ACTOR, document()["body"], CLAIMS, expected_revision=0, send=True)
        self.make_export(RUN + "-3")
        revise = "Revise; clears approval"
        for name, lines, minute, offered in (
                ("waiting", [(-20, "tap", None)], 0, {CANCEL}), ("cancelled", [(-20, "tap", None), end(-10, "cancelled")], 0, {SEND, revise}),
                ("new mail", [(-20, "tap", None), end(-10, "not_sent", "new_mail")], 0, {SEND, revise}),
                ("unknown", [(-20, "tap", None), end(-10, "unknown")], 0, set()), ("no line", [], 0, {SEND, revise})):
            with self.subTest(name):
                self.write(*lines)
                page = self.page("/review?id=ID", minute)
                self.assertEqual(buttons(page), offered)
                self.assertEqual('id="approved-message"' in page, name in ("cancelled", "new mail", "unknown"))
                self.assertNotIn("Send it yourself", page)
                self.assertNotIn("Check Drafts and continue", page)
        self.write((-20, "tap", None), end(-10, "cancelled"))
        fields = self.fields("/review/send", self.page("/review?id=ID"))
        self.assertEqual(self.post("/review/send", 1, **fields)[0], 303)
        self.assertIn("Goes out at", self.page("/review?id=ID", 2))
        self.make_export(RUN + "-4", self.rows("attempt", revision=self.row(self.ident)["revision"]))
        self.write(TAP, GO)
        home = self.page("/", 33)
        self.assertIn(": It is being sent now", words(home))
        self.assertNotIn("Review delivery", home)  # that card would say "we cannot tell"

    def test_the_rows_of_the_project_count_before_the_lines(self):
        for number, (states, said, copy) in enumerate(((["sent"], "Sent at 3:42 PM on Dec 21, 2026.", False), (["attempt"], CANNOT, True))):
            self.make_export("%s-%d" % (RUN, 3 + number), self.rows(*states))
            for lines in ([], [TAP], [TAP, end(3, "cancelled")]):
                self.write(*lines)
                page = self.page("/review?id=ID", 5)
                self.assertEqual((self.status(page), buttons(page), 'id="approved-message"' in page), (said, set(), copy))

    def test_without_the_rows_of_the_project_nobody_knows_what_went_out(self):
        self.make_export(RUN + "-3", lambda dest: (dest / "console-model" / "sends.json").unlink())
        self.assertNotIn(SEND, buttons(self.page("/review?id=ID")))
        for lines, minute in (([TAP, end(3, "cancelled")], 5), ([TAP], 63)):  # cancelled, and too late: neither can say "not sent"
            self.write(*lines)
            page = self.page("/review?id=ID", minute)
            self.assertEqual((self.status(page), buttons(page), 'id="approved-message"' in page), (CANNOT, set(), True))

    def test_decisions_says_done_only_of_a_cancel(self):
        def taps(minute):
            page = self.page("/decisions", minute)
            return [words(item) for item in re.findall(r'<li class="decision">.*?</li>', page, re.S) if "Send a letter" in item], page
        self.write((0, "tap", None), (62, "tap", None))
        rows, page = taps(63)  # the first tap was too late, the second waits
        self.assertEqual((["Goes out at" in row for row in rows], ["A later choice counts now" in row for row in rows]),
                         ([True, False], [False, True]), rows)
        self.write((-30, "tap", None), end(-28, "cancelled"))
        aq.reject(self.live, self.ident, "tester", "not now")
        self.make_export(RUN + "-3")
        rows, page = taps(1)
        self.assertEqual(["A later choice counts now" in row for row in rows], [True], rows)
        self.assertNotIn("All done", page)
        self.write(TAP)
        with mock.patch.object(ls, "views", side_effect=OSError):
            rows, page = taps(5)
        self.assertEqual(["Not known yet" in row for row in rows], [True], rows)

    def test_a_held_letter_has_no_button(self):
        self.make_export(RUN + "-3", lambda dest: (dest / "console-model" / "ask-ledger.json").unlink())
        self.assertEqual(buttons(self.page("/review?id=ID")) & {SEND, APPROVE, "Approve this letter", "Save and approve"}, set())

    def test_an_older_choice_keeps_its_words_and_hides_both_buttons(self):
        for action, value, said in (
                ("reject", "not now", "You turned this letter down. Your choice is saved but not used yet. A later records update may use it "
                 "or turn it down."),
                ("edit_click_approve", cj._canon({"body": "x", "claims": CLAIMS}), "You approved this letter. "),
                ("edit", "Other words", "Your choice is saved but not used yet.")):
            for word in ("live", None):
                with self.subTest(action=action, word=word):
                    self.switch(word)
                    self.write((0, action, value))
                    page = self.page("/review?id=ID", 1)
                    self.assertIn(said, self.status(page))
                    self.assertEqual(buttons(page) & {SEND, APPROVE, "Approve this letter", "Save and approve"}, set())
        self.write(TAP, end(3, "cancelled"), (5, "reject", "not now"))  # also over what the button had to say
        self.assertTrue(self.status(self.page("/review?id=ID", 6)).startswith("You turned this letter down."))


class Posts(Console):
    def queue(self):
        return (self.live / "approvals" / "queue.jsonl").read_bytes()

    def refused(self, label, call, status, said=""):
        before = self.journal(), self.queue()
        with self.subTest(label):
            code, _, page = call()
            self.assertEqual(code, status, words(page)[:400])
            self.assertIn(said, words(page))
            self.assertEqual((self.journal(), self.queue()), before)

    def test_the_tap_and_cancel_go_through_the_checks_of_approve(self):
        old = self.fields("/review/send", self.page("/review?id=ID"))
        self.write((0, "tap", None), end(1, "cancelled"))
        now = self.fields("/review/send", self.page("/review?id=ID", 2))
        self.assertNotEqual(now["seen"], old["seen"])
        changed = "This draft changed after your page was loaded."
        loop = "127.0.0.1:%d" % self.server.server_port

        def attempts(path, good, minute):
            token, more = self.token, {k: v for k, v in good.items() if k != "body"}
            def send(fields=good, token=token, **kw):
                with clock(minute):
                    return self.public("POST", path, token, **kw, **fields)
            other = self.pending_id
            yield "wrong Host", lambda: send(host="evil.example.test"), 403, ""
            yield "loopback", lambda: send(host=loop, origin="http://" + loop), 403, "need your console sign-in"
            yield "wrong Origin", lambda: send(origin="https://evil.example.test"), 403, ""
            yield "no Origin", lambda: send(origin=None), 403, ""
            yield "no sign-in", lambda: send(token=None), 403, ""
            yield "a forged sign-in", lambda: send(token=hosted.TestKey(2).token()), 403, ""
            yield "a sign-in without its subject", lambda: send(token=self.key.token(sub="")), 403, ""
            yield "wrong form token", lambda: send({**good, "csrf_token": "x" * 43}), 400, "The console was updated"
            yield "no form token", lambda: send({**good, "csrf_token": ""}), 403, ""
            yield "an extra field", lambda: send({**good, "to": "x"}), 400, ""
            yield "a missing field", lambda: send(more), 400, ""
            yield "a wrong id", lambda: send({**good, "id": "x"}), 400, ""
            yield "an unknown letter", lambda: send({**good, "id": "f" * 64}), 409, changed
            yield "another kind", lambda: send({**good, "id": other}), 409, changed

        for case in attempts("/review/send", now, 2):
            self.refused("send: " + case[0], *case[1:])
        for label, fields, status, said in (
                ("wrong digest", {"letter": "f" * 64}, 409, changed), ("a stale last line", {"seen": old["seen"]}, 409, changed),
                ("the other mode", {"mode": "test"}, 409, changed), ("another revision", {"expected_revision": "1"}, 409, changed),
                ("another text", {"body": "Other words"}, 409, changed), ("a later mail check", {"mail": later(9).isoformat()}, 409, changed),
                ("no time", {"mail": "soon"}, 400, ""), ("a time without its zone", {"mail": "2026-12-21T10:00:00"}, 400, "")):
            self.refused(label, lambda: self.post("/review/send", 2, **{**now, **fields}), status, said)
        for name, status in (("letter", 409), ("mode", 409), ("seen", 409), ("mail", 400)):
            without = {k: v for k, v in now.items() if k != name}
            self.refused("without " + name, lambda: self.post("/review/send", 2, **without), status)
        for word in (None, "", "on", "LIVE", "test", "live test"):
            self.switch(word)
            self.refused("SEND-ON %r" % word, lambda: self.post("/review/send", 2, **now), 409, changed)
            self.refused("Cancel, SEND-ON %r" % word, lambda: self.post("/review/cancel-send", 2, csrf_token=now["csrf_token"], id=self.ident,
                                                                        body=now["body"], expected_revision="0"), 409, "Cancelled. We did not send it.")
        self.refused("nothing to cancel", lambda: self.post("/review/cancel-send", 2, csrf_token=now["csrf_token"], id=self.ident,
                                                            body=now["body"], expected_revision="0"), 409, "Cancelled. We did not send it.")
        self.switch("live")
        self.add((3, "reject", "not now"))
        self.refused("an older choice", lambda: self.post("/review/send", 4, **now), 409, changed)

        self.write(TAP)
        cancel = self.fields("/review/cancel-send", self.page("/review?id=ID", 2))
        for case in attempts("/review/cancel-send", cancel, 2):
            self.refused("cancel: " + case[0], *case[1:])
        self.refused("a second tap", lambda: self.post("/review/send", 2, **now), 409, "Goes out at")
        self.add(GO)
        self.refused("cancel too late", lambda: self.post("/review/cancel-send", 32, **cancel), 409, "It is too late to cancel.")
        self.refused("a tap while it is being sent", lambda: self.post("/review/send", 32, **now), 409, "It is being sent now.")

    def test_a_letter_without_an_address(self):
        def mutate(dest):
            path = dest / "console-model" / "queue.json"
            doc = json.loads(path.read_text())
            doc["review_context"][self.ident]["send_ready"] = False
            path.write_text(json.dumps(doc))
        fields = self.fields("/review/send", self.page("/review?id=ID"))
        self.make_export(RUN + "-3", mutate)
        self.assertEqual(buttons(self.page("/review?id=ID")) & {SEND, APPROVE, "Approve this letter"}, {"Approve this letter"})
        self.refused("no address", lambda: self.post("/review/send", **fields), 409, "This draft changed")

    def test_tap_cancel_and_tap_again(self):
        page = self.page("/review?id=ID")
        fields = self.fields("/review/send", page)
        self.assertEqual(self.post("/review/send", **fields)[:2], (303, "/review?id=" + self.ident))
        tap, = self.lines()
        synced = json.loads((self.root / "current" / "console-model" / "ask-ledger.json").read_text())["synced"]
        value = json.loads(tap["value"])
        self.assertEqual((tap["action"], tap["actor"], tap["target_id"], tap["revision_seen"]), (ls.SEND, hosted.ap.access_actor(hosted.EMAIL), self.ident, 0))
        self.assertEqual((set(value), value["letter"], value["mode"], value["mail"]),
                         ({"letter", "claims", "mode", "mail"}, md.letter_digest(self.row(self.ident), None), "live", synced))
        self.assertEqual(value["claims"]["email"], hosted.EMAIL)
        done = self.page("/review?id=ID", 1)
        self.assertLess(done.index("Goes out at"), done.index(">Cancel<"))
        self.assertLess(done.index(">Cancel<"), done.index("Draft letter"))
        self.assertEqual(self.post("/review/cancel-send", 1, **self.fields("/review/cancel-send", done))[:2], (303, "/review?id=" + self.ident))
        self.assertEqual(json.loads(self.lines()[-1]["value"]), {"state": "cancelled"})
        self.assertEqual(self.post("/review/send", 2, **fields)[0], 409)
        self.assertEqual(self.post("/review/send", 2, **self.fields("/review/send", self.page("/review?id=ID", 2)))[0], 303)
        self.assertEqual([line["action"] for line in self.lines()], [ls.SEND, ls.END, ls.SEND])
        before = self.queue()
        self.assertEqual(set(self.apply()), {"LETTER_SENDER_ONLY"})  # the hourly run passes them by
        self.assertEqual(self.queue(), before)

    def test_save_and_approve_is_one_tap_beside_the_send_buttons(self):
        """AGE-4824: with Testing or Sending on, an edited letter still needs one tap for Drafts, and it sends nothing."""
        saved = self.row(self.ident)["body"]
        for word in ("test", "live"):
            self.switch(word)
            self.write()
            for path in ("/review?id=ID", "/approve?id=ID"):
                page = self.page(path)
                editor = re.search(r'<form method="post" action="/approvals/edit">.*?</form>', page, re.S).group(0)
                self.assertEqual(page.count(">Save and approve</button>"), 1)
                self.assertIn('formaction="/approvals/edit-click-approve">Save and approve</button>', editor)
            fields = {**self.fields("/approvals/edit", page), "signature": ""}
            for body, action in ((saved, "edit_click_approve"), (saved + "\nThank you.", cj.DRAFTS_EDIT)):
                with self.subTest(word=word, action=action):
                    self.write()
                    self.assertEqual(self.post("/approvals/edit-click-approve", **fields, body=body)[0], 303)
                    self.assertEqual([line["action"] for line in self.lines()], [action])

    def test_a_late_cancel_of_an_older_tap_leaves_the_newer_one(self):
        self.write(TAP)
        first = self.fields("/review/cancel-send", self.page("/review?id=ID", 1))
        self.assertEqual(self.post("/review/cancel-send", 1, **first)[0], 303)
        self.assertEqual(self.post("/review/send", 2, **self.fields("/review/send", self.page("/review?id=ID", 2)))[0], 303)
        self.refused("the other copy of the page", lambda: self.post("/review/cancel-send", 3, **first), 409, "Goes out at")
        self.refused("no tap named", lambda: self.post("/review/cancel-send", 3, **{k: v for k, v in first.items() if k != "seen"}), 409, "Goes out at")
        self.assertEqual(self.post("/review/cancel-send", 3, **self.fields("/review/cancel-send", self.page("/review?id=ID", 3)))[0], 303)

    def test_a_newer_tap_between_the_look_and_the_cancel_stays(self):
        for path, more in (("/approvals/reject", {"reason": "not now"}), ("/review/cancel-send", None)):
            with self.subTest(path):
                self.write(TAP)
                fields = more or self.fields(path, self.page("/review?id=ID", 1))
                cancel = ls.cancel

                def slow(*args):
                    self.add(end(2, "cancelled"), (3, "tap", None))
                    return cancel(*args)
                with mock.patch.object(ls, "cancel", slow):
                    code, _, page = self.post(path, 4, **{"id": self.ident, **fields})
                self.assertEqual((code, "Goes out at" in page), (409, True))
                self.assertEqual([line["action"] for line in self.lines()], [ls.SEND, ls.END, ls.SEND])

    def test_equal_taps_of_one_second_are_two_taps(self):
        """Their lines are the same byte for byte, and so are their ids."""
        moment = later(0).replace(microsecond=0)
        with mock.patch.object(letter_world, "later", lambda minute: moment), mock.patch.object(sys.modules[__name__], "later", lambda minute: moment):
            self.write()
            self.assertEqual(self.post("/review/send", **self.fields("/review/send", self.page("/review?id=ID")))[0], 303)
            first = self.fields("/review/cancel-send", self.page("/review?id=ID"))
            self.assertEqual(self.post("/review/cancel-send", **first)[0], 303)
            self.assertEqual(self.post("/review/send", **self.fields("/review/send", self.page("/review?id=ID")))[0], 303)
            self.assertEqual(self.lines()[0], self.lines()[2])
            self.refused("a delayed Cancel", lambda: self.post("/review/cancel-send", **first), 409, "Goes out at")
            for path, more in (("/approvals/reject", {"reason": "not now"}), ("/review/cancel-send", None)):
                with self.subTest(path):
                    self.write(TAP)
                    fields = more or self.fields(path, self.page("/review?id=ID"))
                    cancel = ls.cancel

                    def slow(*args):
                        self.add(end(0, "cancelled"), TAP)
                        return cancel(*args)
                    with mock.patch.object(ls, "cancel", slow):
                        code, _, page = self.post(path, **{"id": self.ident, **fields})
                    self.assertEqual((code, "Goes out at" in page), (409, True))
                    self.assertEqual(self.lines()[0], self.lines()[2])
                    self.assertEqual([line["action"] for line in self.lines()], [ls.SEND, ls.END, ls.SEND])

    def test_the_eleventh_letter_of_a_day(self):
        self.write()
        for number in range(10):
            self.add(TAP, ident="%064x" % number)
        fields = self.fields("/review/send", self.page("/review?id=ID", 1))
        self.refused("limit", lambda: self.post("/review/send", 1, **fields), 409, "The limit of 10 letters in 24 hours is reached. Tap again later.")
        self.add(end(2, "cancelled"), ident="%064x" % 0)
        self.assertEqual(self.post("/review/send", 3, **fields)[0], 303)

    def test_a_choice_from_a_page_opened_before_the_tap(self):
        page = self.page("/review?id=ID")
        phone = {**self.fields("/approvals/phone-approve", page), "authenticator_data": "AAAA", "client_data": "AAAA", "signature": "AAAA"}
        body = {"body": document()["body"], "expected_revision": "0"}
        choices = {"Turn down": ("/approvals/reject", {"reason": "not now", "return": "review"}),
                   "edit": ("/approvals/edit", {"body": "Other words", "expected_revision": "0", "return": "review"}),
                   "Approve only": ("/approvals/edit-click-approve", body),
                   "typed": ("/approvals/approve", {**body, "signature": "x", "return": "review"}), "phone": ("/approvals/phone-approve", phone)}
        for exported in (False, True):
            if exported:  # the sender's first look approved it and a newer copy is served
                aq.edit_and_click_approve(self.live, self.ident, ACTOR, body["body"], CLAIMS, expected_revision=0, send=True)
                self.make_export(RUN + "-3")
            for name, (path, fields) in choices.items():
                fields = {"id": self.ident, **fields}
                self.write(TAP)
                before = self.journal()
                self.assertIn(self.post(path, 5, **{**fields, "csrf_token": "x" * 43})[0], (400, 403, 409), name)
                self.assertEqual(self.journal(), before, name)
                code, _, said = self.post(path, 5, **fields)
                self.assertEqual((code, "This letter was waiting to go out. We cancelled it and did not send it. Your other choice was not saved."
                                  in words(said)), (409, True), (name, words(said)))
                self.assertEqual([line["action"] for line in self.lines()], [ls.SEND, ls.END], name)
                self.assertIn("Cancelled. We did not send it.", self.page("/review?id=ID", 6))
                if not exported:
                    self.refused(name + " after Cancel", lambda: self.post(path, 6, **fields), 409, "Cancelled. We did not send it.")
                self.write(TAP, GO)
                self.refused(name + " while it is being sent", lambda: self.post(path, 32, **fields), 409, "It is being sent now.")
                self.write(TAP, GO, end(31, "sent"))
                self.refused(name + " after it was sent", lambda: self.post(path, 45, **fields), 409, "Sent at")

    def test_a_look_that_failed_once_lets_no_old_choice_through(self):
        real = ls.views
        for steps in ([TAP, GO], [TAP, GO, end(33, "sent")]):
            with self.subTest(steps=len(steps)):
                self.write(*steps)
                before, calls = self.journal(), []

                def once(*args):
                    calls.append(1)
                    if len(calls) == 1:
                        raise OSError
                    return real(*args)
                with mock.patch.object(ls, "views", once):
                    code = self.post("/approvals/edit", 34, id=self.ident, body="Other words", expected_revision="0", **{"return": "review"})[0]
                self.assertIn(code, (400, 503))
                self.assertEqual(self.journal(), before)

    def test_the_sender_was_faster_than_the_other_choice(self):
        self.write(TAP)
        cancel = ls.cancel

        def slow(*args):
            self.add(GO)
            return cancel(*args)
        with mock.patch.object(ls, "cancel", slow):
            code, _, page = self.post("/approvals/reject", 31, id=self.ident, reason="not now")
        self.assertEqual((code, "It is being sent now." in page, [line["action"] for line in self.lines()]), (409, True, [ls.SEND, ls.SENDING]))


MARKED = {"status": "approved", "approval_evidence": {"click": {}, "send": True}}
PLAIN, GONE = {"status": "approved", "approval_evidence": {"click": {}}}, {"status": "rejected"}
AFTER_GO = [TAP, GO]
PAIRS = [  # the lines, the minute of looking, the project's rows, the row of the queue, what the page reads (None: today's words)
    ([], 45, [], MARKED, "ready"), ([], 45, ["sent"], MARKED, "sent"), ([], 45, ["attempt"], MARKED, "unknown"), ([], 45, ["unknown"], MARKED, "unknown"),
    ([TAP], 20, [], MARKED, "waiting"), ([TAP], 20, ["failed"], MARKED, "waiting"), ([TAP], 20, ["sent"], MARKED, "sent"),
    ([TAP], 20, ["attempt"], MARKED, "unknown"), ([TAP], 20, ["unknown"], MARKED, "unknown"),
    ([TAP], 70, [], MARKED, "not_sent"), ([TAP], 70, ["sent"], MARKED, "sent"), ([TAP], 70, ["attempt"], MARKED, "unknown"),
    ([TAP], 70, ["unknown"], MARKED, "unknown"),
    (AFTER_GO, 33, ["attempt"], MARKED, "sending"), (AFTER_GO, 33, ["sent"], MARKED, "sent"),
    (AFTER_GO, 45, [], MARKED, "unknown"), (AFTER_GO, 45, ["attempt"], MARKED, "unknown"), (AFTER_GO, 45, ["sent"], MARKED, "sent"),
    (AFTER_GO, 45, ["failed"], MARKED, "unknown"),
    (AFTER_GO + [end(31, "sent")], 45, ["sent"], MARKED, "sent"), (AFTER_GO + [end(31, "sent")], 45, ["attempt"], MARKED, "sent"),
    (AFTER_GO + [end(31, "sent")], 45, [], MARKED, "sent"),
    ([TAP, end(9, "cancelled")], 45, [], MARKED, "cancelled"), ([TAP, end(9, "cancelled")], 45, ["failed"], MARKED, "cancelled"),
    ([TAP, end(9, "cancelled")], 45, ["sent"], MARKED, "sent"), ([TAP, end(9, "cancelled")], 45, ["attempt"], MARKED, "unknown"),
    ([TAP, end(9, "cancelled")], 45, [], PLAIN, None), ([TAP, end(9, "cancelled")], 45, [], GONE, None),
    ([TAP, end(31, "not_sent", "new_mail")], 45, [], MARKED, "not_sent"), ([TAP, end(31, "not_sent", "new_mail")], 45, ["sent"], MARKED, "sent"),
    ([TAP, end(31, "not_sent", "new_mail")], 45, [], PLAIN, None),
    (AFTER_GO + [end(31, "not_sent", "refused")], 45, ["failed"], MARKED, "not_sent"),
    (AFTER_GO + [end(31, "not_sent", "refused")], 45, ["attempt"], MARKED, "unknown"),
    (AFTER_GO + [end(33, "unknown")], 45, ["attempt"], MARKED, "unknown"), (AFTER_GO + [end(33, "unknown")], 45, ["unknown"], MARKED, "unknown"),
    (AFTER_GO + [end(33, "unknown")], 45, ["sent"], MARKED, "sent"), (AFTER_GO + [end(33, "unknown")], 45, ["failed"], MARKED, "unknown"),
    ([TAP, end(1, "unknown", "already")], 45, ["sent"], MARKED, "sent"), ([TAP, end(1, "unknown", "already")], 45, ["attempt"], MARKED, "unknown"),
    (["test", TAP, end(1, "unknown", "already")], 45, ["sent"], MARKED, "sent"),
    (["test", TAP, end(1, "unknown", "already")], 45, ["unknown"], MARKED, "unknown"),
    (["test", TAP, GO, end(31, "sent")], 45, [], MARKED, "tested"), (["test", TAP, GO, end(31, "sent")], 45, ["sent"], MARKED, "sent"),
    (["test", TAP, GO], 45, [], MARKED, "tested"), (["test", TAP, GO, end(31, "sent")], 45, [], PLAIN, None),
    ([TAP, end(9, "cancelled"), (15, "edit_click_approve", "{}")], 45, [], PLAIN, None),
]


class Readers(unittest.TestCase):
    def test_what_the_lines_and_the_rows_say_together(self):
        """v5-pairs.md of the design: a letter that went out, or may have, never reads "not sent" and offers no button."""
        context = {"letter": "0" * 64, "send_ready": True}
        for lines, minute, states, row, want in PAIRS:
            mode = "test" if lines[:1] == ["test"] else "live"
            entries = []
            for at, action, value in lines[mode == "test":]:
                action, value = (ls.SEND, {"mode": mode}) if action == "tap" else (action, value)
                entries.append({"source_project_id": "p", "target_id": "c", "action": action, "entry_id": str(len(entries)),
                                "value": value if isinstance(value, str) else cj._canon(value), "at": later(at).strftime("%Y-%m-%dT%H:%M:%SZ")})
            source = SimpleNamespace(
                journal="j", sending="live", pin=SimpleNamespace(source_project_id="p", exported_at=later(minute).isoformat()),
                ask_history=lambda: {"synced": later(-9).isoformat()}, review_context=lambda ident: context,
                send_results=lambda: [{"queue_id": "c", "state": state, "at": "2026-12-21T23:42:10Z"} for state in states])
            row = {"id": "c", "kind": aq.CORRESPONDENCE, "revision": 0, **row}
            with self.subTest(lines=lines, minute=minute, rows=states, want=want), clock(minute), \
                    mock.patch.object(cj, "read", lambda journal: entries), mock.patch.object(cj, "pending_edit_ids", lambda *args: set()):
                view = ls.views(source, [row]).get("c", {"state": None, "words": "", "send": None, "copy": False})
                self.assertEqual(view["state"], want)
                if "sent" in states or "attempt" in states or "unknown" in states or want in ("sent", "unknown", "sending"):
                    self.assertIsNone(view["send"])
                    self.assertNotIn("did not send", view["words"])
                self.assertEqual(view["send"] is not None, want in ("ready", "cancelled", "not_sent", "tested"))
                self.assertEqual(ls.views(source, [{**row, "kind": "followup-playbook"}]), {})  # the rows of the old outbox

    def test_until_is_the_last_full_minute(self):
        for tap, until in (("23:11:40", "00:11"), ("23:11:00", "00:11"), ("23:11:01", "00:11")):
            entry = {"at": "2026-12-21T%sZ" % tap}
            self.assertEqual(ls._until(entry).strftime("%H:%M"), until)
            self.assertLessEqual(ls._until(entry), ls._at(entry) + ls.LATE)

    def test_the_timeline_does_not_tell_him_to_send_a_letter_of_the_button(self):
        def step(**evidence):
            draft = {"id": "d", "revision": 0, "kind": aq.CORRESPONDENCE, "agency_id": "a", "request_id": "r", "status": "approved",
                     "created_at": "2026-12-01T00:00:00Z", "approval_evidence": {"click": {}, **evidence}}
            register = {"as_of": "2026-12-21", "requests": [{"agency_key": "a", "request_id": "r", "ledger_request_id": "r", "agency": "A"}]}
            return timeline.build_timeline(register, {"items": []}, [draft], [], [], run_id="run")["requests"][0]["next_action"]["action"]
        self.assertIn("yourself", step())
        self.assertNotIn("yourself", step(send=True))

    def test_the_step_of_a_waiting_letter(self):
        row = {"next_action": "approve, edit or reject the pending correspondence-draft draft", "owner": "G", "agency_key": "a",
               "request_id": "r", "ledger_request_id": "r"}
        letter = {"id": "c", "kind": aq.CORRESPONDENCE, "agency_id": "a", "request_id": "r", "status": "pending"}
        for choices, decided in ((True, False), (False, True)):
            queue = {"state": "ok", "rows": [{**letter, "letter": {"choices": choices}}]}
            self.assertEqual(console_page_motion._step(row, queue, {"c"}) == console_page_motion.DECIDED, decided)

    def test_settings_does_not_count_the_copy_in_sent(self):
        rows = [{"state": "placed", "folder": "Sent", "at": "2026-12-21T23:42:10Z"}]
        self.assertEqual(console_settings._drafts_text(SimpleNamespace(mail_drafts=lambda: rows)), console_settings.NO_DRAFTS)


if __name__ == "__main__":
    unittest.main()
