"""Every page and every button of the console, held by literal lists against what a served copy answers and shows.

A page or button that is added or lost turns the first two tests red: one asks the addresses, the other reads the
buttons out of the pages. The rest loop over the lists, never over the product's own table, so they stay as they are
when that table changes. ``scripts/records/stage_console_tour.py --dump``
saves what this same console answers, to compare two versions word for word.
"""
import http.client
import json
import re
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from campaign_tool import phone_approval
from campaign_tool.records import approval_queue as aq, console_journal, console_pages, finding_review, site_prs
from campaign_tool.records.outcomes import unmatched
from tests.records import test_console_export_reads as reads, test_console_findings_list as findings
from tests.records import test_console_hosted_decisions as hosted, test_console_redactions as redactions
from tests.records.test_console_export import tree_state
from tests.records.test_console_journal import LINE
from tests.records.test_console_snapshot import OpenSpy
from tests.records.test_site_prs import REPO, pr

GET_PATHS = reads.GET_PATHS
GONE = {"/dashboard": "/?view=all"}  # an address of a page that left, and the page that opens instead
POST_PATHS = (
    "/approvals/approve", "/approvals/reject", "/approvals/edit", "/approvals/edit-click-approve",
    "/approvals/phone-approve", "/message-links/relink", "/packets/approve", "/packets/reject",
    "/public-updates/retract", "/public-updates/off", "/public-updates/kill", "/public-updates/approve-line",
    "/ocr-review/confirm", "/ocr-review/reject", "/findings/review/approve", "/findings/review/reject",
    "/redactions/signoff")
SWITCHED_OFF = ("/review/send", "/review/cancel-send")  # on no page without the file SEND-ON: test_letter_pages
REFUSED = (  # today and after
    ("GET", "/send", 404), ("POST", "/send", 404), ("POST", "/manual-event", 503),
    ("GET", "/phone/enrol", 404), ("GET", "/phone/enrol.js", 404), ("POST", "/phone/enrol", 404),
    ("POST", "/public-updates/on", 404), ("POST", "/public-updates/enable", 404), ("POST", "/public-updates/advance", 404),
    ("POST", "/approvals/other", 404), ("GET", "/approvals/approve", 404), ("GET", "/%2e%2e/etc/passwd", 404),
    ("PUT", "/", 405), ("DELETE", "/", 405), ("PATCH", "/", 405), ("OPTIONS", "/", 405), ("TRACE", "/", 405))
NOT_HTML = {"/calendar.ics": "text/calendar; charset=utf-8", "/phone-approve.js": "text/javascript; charset=utf-8"}
MESSAGE, OTHER = "ab" * 32, "f" * 64
PHONE = {"authenticator_data": "cGhvbmUtZGF0YQ", "client_data": "cGhvbmUtY2xpZW50", "signature": "cGhvbmUtc2lnbmF0dXJl"}
LETTER = ("/approvals/edit Save edit", "/approvals/approve Approve. It is not sent. Sending is not set up on this console.",
          "/approvals/phone-approve Approve with phone", "/approvals/reject Turn down")
UPDATE = ("/public-updates/retract Stop this update", "/public-updates/approve-line Approve this update")
STOP = "/public-updates/kill Emergency stop: stop all posting and every update not yet posted"


def shown(page):
    """[(the address and words of a button, the fields its form sends)] in the order of the page. A form without a
    button counts too."""
    found = []
    for form, inside in re.findall(r"(<form\b[^>]*>)(.*?)</form>", page, re.S):
        fields = frozenset(re.findall(r'<(?:input|textarea|select)\b[^>]* name="([^"]+)"', inside))
        for button, words in re.findall(r"(<button\b[^>]*>)(.*?)</button>", inside, re.S) or [("", "")]:
            found.append((re.search(r'action="([^"]*)"', button + form)[1] + " " + words, fields))  # formaction first
    return found


class Console(redactions.Redactions, reads.CopyReads):
    """The project of test_console_export_reads with something waiting for each button, served as the installed console
    is: a copy, a decision journal and a public address behind a sign-in."""
    walk, held, looked_for = reads.Guard.walk, reads.Guard.held, reads.Guard.looked_for

    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        mock.patch("os.fsync").start()  # made-up data need not outlive a crash; on a busy disk this is most of the time
        super().setUp()
        self.verify.return_value = self.signer.principal  # Redactions' stand-in for the check of a signature
        self.journal, key = self.j / console_journal.FILE, hosted.TestKey(1)
        self.sign_in, self.keys = key.token(), hosted.write_keys(self.tmp, key.jwk())
        unmatched.append_link(self.live, MESSAGE, "alpha-pd", "L-R-1", "operator")
        for slug in findings.ROWS:
            (self.analysis / "agencies" / slug).mkdir(parents=True)
            (self.analysis / "agencies" / slug / "review-config.json").write_text("{}")
        mock.patch.object(finding_review, "list_findings", findings.fake_list).start()
        (self.tmp / "captured.json").write_text(json.dumps([pr(7, title="Name ALPHA <i>PD</i>")]))
        site_prs.snapshot(str(self.tmp / "captured.json"), str(self.root), REPO)  # the one optional file beside the copies

    def fill(self, dest):
        """Also: a public line that can be signed, and an agency whose name is markup, wherever the copy names it."""
        super().fill(dest)
        path = dest / "console-model" / "public-updates.json"
        doc = json.loads(path.read_text())
        doc["lines"][0]["revision"], doc["line_payloads"] = MESSAGE, {LINE: "Policy released."}
        path.write_text(json.dumps(doc))
        for path in [p for p in dest.rglob("*") if p.suffix in (".json", ".tsv") and p.name != "EXPORT.json"]:
            path.write_text(re.sub("(ALPHA|MESA)-PD", r"\1 <i>PD</i>", path.read_text()))

    def up(self, **kw):
        super().up(flock_store=str(self.store), public_origin=hosted.PUBLIC, access_clock=lambda: hosted.NOW,
                   access_config=str(hosted.write_config(self.tmp)), access_keys=str(self.keys), **kw)

    def ask(self, method, target, fields=None, *, host=hosted.HOST, origin=hosted.PUBLIC, signed=True):
        """(status, headers, page), asked the way G's browser does unless a case says otherwise."""
        head = {"Host": host, "Origin": origin, "Content-Type": "application/x-www-form-urlencoded"}
        if signed:
            head[hosted.HDR] = self.sign_in
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(method, target, None if fields is None else urllib.parse.urlencode(fields), head)
            answer = connection.getresponse()
            return answer.status, answer.getheaders(), answer.read().decode()
        finally:
            connection.close()

    def request(self, method, path, fields=None):
        status, _, page = self.ask(method, path, fields)
        return status, page

    def targets(self):
        """Each path of GET_PATHS with the query it needs."""
        needs = {"/agency": "agency=alpha-pd", "/review": "id=" + self.pending_id, "/document": "id=" + "a" * 12,
                 "/page": "doc=%s&p=2" % ("a" * 12), "/run": "id=" + reads.RUN, "/manual-event": "agency=alpha-pd&request=R-1"}
        return {path: path + ("?" + needs[path] if path in needs else "") for path in GET_PATHS}

    def buttons(self):
        """[(path, fields of a good post, what an older page would send instead, status and address of the answer)].
        The tie of a message to a request is a form of its own on /approvals/approve."""
        rows = {row["id"]: row for row in aq.load_queue(self.live)}
        kinds = {row["kind"]: row["id"] for row in rows.values()}
        letter, phone, click, tie = self.pending_id, self.reply_id, kinds["correspondence-draft"], kinds["message_link"]
        signed, back, old = {"signature": redactions.SIGNATURE}, {"return": "review"}, {"expected_revision": "7"}
        seen = lambda ident: {"id": ident, "body": rows[ident]["body"], "expected_revision": "0"}  # noqa: E731
        packet, why = {"id": self.proposed, "revision": "0"}, {"reason": "not ours"}
        page = {"id": "a" * 64 + "-1", "derivative_sha256": "b" * 64, "confidence": "50"}
        found = findings.ROWS["alpha-pd"][0]
        finding = {key: found[key] for key in ("agency", "finding_id", "finding_sha256")}
        tap = phone_approval.envelope(phone, aq.approval_payload(self.live, phone), int(time.time()), "ab" * 16)
        return [
            ("/approvals/approve", {**seen(letter), **signed, **back}, old, 303, "/approve?done=" + letter),
            ("/approvals/approve", {"id": tie, "choice": "R-1", **signed, **back}, None, 303, "/review?id=" + tie),
            ("/approvals/reject", {"id": letter, **why, **back}, None, 303, "/review?id=" + letter),
            ("/approvals/edit", {**seen(letter), "body": "New words.\r\nSecond line.", **back}, old, 303, "/review?id=" + letter),
            ("/approvals/edit-click-approve", {**seen(click), **back, "signature": ""}, old, 303, "/approve?done=" + click),
            ("/approvals/phone-approve", {"id": phone, "expected_revision": "0", "envelope": tap, **PHONE}, old, 303,
             "/approve?done=" + phone),
            ("/message-links/relink", {"message_sha256": MESSAGE, "supersedes":
                                       unmatched.link_fingerprints(self.live)[MESSAGE]["line_sha256"]}, {"supersedes": OTHER}, 200, None),
            ("/packets/approve", {**packet, **signed}, {"revision": "9"}, 303, "/packets"),
            ("/packets/reject", {**packet, **why}, {"revision": "9"}, 303, "/packets"),
            ("/public-updates/retract", {"id": LINE}, None, 303, "/public-updates"),
            ("/public-updates/off", {}, None, 303, "/public-updates"),
            ("/public-updates/kill", {}, None, 303, "/public-updates"),
            ("/public-updates/approve-line", {"id": LINE, "revision": MESSAGE, **signed}, {"revision": OTHER}, 303, "/public-updates"),
            ("/ocr-review/confirm", {**page, "read": "1"}, {"derivative_sha256": OTHER}, 303, "/ocr-review"),
            ("/ocr-review/reject", page, {"derivative_sha256": OTHER}, 303, "/ocr-review"),
            ("/findings/review/approve", {**finding, **signed}, {"finding_sha256": OTHER}, 303, "/findings/review"),
            ("/findings/review/reject", {**finding, **why}, {"finding_sha256": OTHER}, 303, "/findings/review"),
            ("/redactions/signoff", {"slug": redactions.SLUG, "sha": self.sha, "proposal_sha256": self.digest, **signed},
             {"proposal_sha256": OTHER}, 303, "/redactions")]


class Routes(Console):
    def setUp(self):
        super().setUp()
        self.make_export(reads.RUN2, self.fill)
        self.up()
        self.token = {"csrf_token": self.server.csrf_token}

    def refused(self, expected, method, target, fields=None, **how):
        """Asks, and holds the status and that nothing was written."""
        before = self.kept()
        status, headers, page = self.ask(method, target, fields, **how)
        self.assertEqual((status, dict(headers).get("Location")), (expected, None), (method, target, fields, how))
        self.assertEqual(self.kept(), before, (target, fields, how))
        return page

    def test_the_two_lists_are_what_is_served(self):
        """Asks for every path that is written anywhere in the records code, as a page and as a button."""
        named = {*GET_PATHS, *POST_PATHS}
        for source in Path(aq.__file__).parent.glob("*.py"):
            named.update(re.findall(r"""["']((?:/[a-z0-9._-]+)+)["'?]""", source.read_text(encoding="utf-8")))
        self.assertGreater(len(named), len(GET_PATHS + POST_PATHS))
        before = self.kept()
        served = {method: {path for path in named if self.ask(method, path, fields)[0] != 404}
                  for method, fields in (("GET", None), ("POST", {}))}
        self.assertEqual(served, {"GET": {*GET_PATHS, *GONE}, "POST": {*POST_PATHS, *SWITCHED_OFF, "/manual-event"}})  # the last one: see REFUSED
        self.assertEqual({path for path, *_ in self.buttons()}, set(POST_PATHS))
        self.assertEqual({page.path for page in console_pages.PAGES}, {*GET_PATHS, *GONE})
        self.assertEqual(self.kept(), before)

    def test_a_refused_request_asks_no_table_and_opens_no_file(self):
        spy, own, forged = OpenSpy(self.root), self.sign_in, hosted.TestKey(2).token()  # right claims, another key
        with mock.patch("os.open", spy), mock.patch.object(console_pages, "find", side_effect=console_pages.find) as find:
            for path in (*GET_PATHS, *GONE, "/does-not-exist"):
                self.refused(403, "GET", path, host="other.example.test")
                self.refused(403, "GET", path, signed=False)
                self.sign_in = forged
                self.refused(403, "GET", path)
                self.sign_in = own
            find.assert_not_called()
            self.assertEqual(spy.opened, 0)
            self.get("/settings")
        find.assert_called_once_with("/settings")
        self.assertGreater(spy.opened, 0)

    def on_pages(self):
        """{page: its buttons in order}. The pages of targets() that are not in it show none."""
        review = {row["kind"]: "/review?id=" + row["id"] for row in aq.load_queue(self.live)}
        return {
            self.targets()["/agency"]: ["/message-links/relink Wrong request"],
            "/approve": ["/approvals/edit Save edit", "/approvals/approve Approve with pasted signature",
                         "/approvals/phone-approve Approve"],
            "/review?id=" + self.pending_id: [*LETTER],
            "/review?id=" + self.reply_id: [*LETTER],
            "/review?id=" + self.approved_id: ["/approvals/edit Revise; clears approval"],
            review["correspondence-draft"]: ["/approvals/edit-click-approve Save and approve", *LETTER[1:]],
            review["message_link"]: ["/approvals/reject Not a reply"],
            review["message_link"] + "&choice=R-1": ["/approvals/approve Approve: this is the request",
                                                     "/approvals/phone-approve Approve with phone", "/approvals/reject Not a reply"],
            "/findings/review": ["/findings/review/approve Approve", "/findings/review/reject Reject"] * 2,
            "/timeline": ["/timeline Show"],
            "/ocr-review?id=" + "a" * 64 + "-1": ["/ocr-review/confirm Confirm this page", "/ocr-review/reject Reject this page"],
            "/packets": ["/packets/approve Approve", "/packets/reject Turn down", "/packets/reject Turn down"],
            "/public-updates": [*UPDATE, STOP],
            "/redactions": ["/redactions/signoff Sign"]}

    def test_every_button_is_on_its_page(self):
        want, sent = self.on_pages(), set()
        for target in {*self.targets().values(), *self.pages, *want}:
            with self.subTest(target=target):
                page = self.get(target)
                self.assertEqual([words for words, _ in shown(page)], want.get(target, []))
                self.assertEqual(page.count("<button"), len(shown(page)))  # none outside a form
                sent.update((words.partition(" ")[0], fields) for words, fields in shown(page))
        self.make_export(reads.RUN3, self.posting_on)
        page = self.get("/public-updates")
        self.assertEqual([words for words, _ in shown(page)], [*UPDATE, "/public-updates/off Turn off automatic posting", STOP])
        sent.update((words.partition(" ")[0], fields) for words, fields in shown(page))
        for path, fields, *_ in self.buttons():  # what the next test posts is what a form on a page sends
            self.assertIn((path, frozenset({"csrf_token", *fields})), sent)

    def posting_on(self, dest):
        self.fill(dest)
        path = dest / "console-model" / "public-updates.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "switch": "ON"}))

    def test_every_page(self):
        spy, before, named = OpenSpy(self.root), tree_state(self.root), 0
        with mock.patch("os.open", spy):
            for path, target in self.targets().items():
                with self.subTest(path=path):
                    status, headers, page = self.ask("GET", target)
                    self.assertEqual(status, 200)
                    headers = dict(headers)
                    self.assertEqual(headers["Content-Type"], NOT_HTML.get(path, "text/html; charset=utf-8"))
                    self.assertEqual((headers["Cache-Control"], headers["X-Content-Type-Options"]), ("no-store", "nosniff"))
                    self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
                    if path not in NOT_HTML:
                        self.assertEqual(page.count("<h1"), 1)
                        self.assertEqual(page.count('<nav aria-label="Sections"'), 1)
                        self.assertNotIn("<i>PD", page)
                        self.assertNotIn("<script>alert", page)
                    named += "&lt;i&gt;PD" in page
        self.assertGreater(named, 10)  # pages that did show the name
        self.assertGreater(spy.opened, 100)
        self.assertEqual((spy.writes, tree_state(self.root)), ([], before))

    def test_every_button(self):
        self.assertEqual(self.ask("POST", "/public-updates/off", self.token)[0], 303)
        first, saved, lock = self.journal.read_bytes(), b"", self.j / console_journal.LOCK
        for path, fields, older, status, address in self.buttons():
            self.journal.write_bytes(first)
            good = {**self.token, **fields}
            letter = "return" in fields or path == "/approvals/edit-click-approve"  # keeps what G typed: the page again
            with self.subTest(path=path, fields=sorted(fields)):
                self.refused(403, "POST", path, good, origin="https://other.example.test")
                self.refused(403, "POST", path, good, host="other.example.test")
                self.refused(403, "POST", path, good, signed=False)
                self.refused(400 if letter else 403, "POST", path, {**good, "csrf_token": "x" * 43})
                self.refused(403, "POST", path, {**good, "csrf_token": ""})
                self.refused(400, "POST", path, {**good, "extra": "1"})
                for name in set(good) - {"return"}:
                    self.refused(403 if (path, name) == ("/approvals/phone-approve", "csrf_token") else 400, "POST", path,
                                 {key: value for key, value in good.items() if key != name})
                if older:
                    self.refused(409, "POST", path, {**good, **older})
                lock.unlink()
                lock.mkdir()
                try:  # the journal cannot be written
                    page = self.refused(503, "POST", path, good)
                finally:
                    lock.rmdir()
                for typed in ("BEGIN SSH", "not ours", "Second line", PHONE["signature"]):
                    self.assertNotIn(typed, page)
                answer, headers, _ = self.ask("POST", path, good)
                self.assertEqual((answer, dict(headers).get("Location")), (status, address))
                now = self.journal.read_bytes()
                self.assertTrue(now.startswith(first))
                self.assertEqual(now[len(first):].count(b"\n"), 1)
                self.assertEqual(self.lines()[1]["route"], path)
                saved += now[len(first):]
        self.journal.write_bytes(first + saved)  # every choice waits: a saved signature is on no page
        self.assertEqual([line["value"] for line in self.lines() if line["action"] == "edit"], ["New words.\nSecond line."])
        for target in (*self.targets().values(), *self.pages):
            page = self.get(target)
            self.assertNotIn("BEGIN SSH", page, target)
            self.assertNotIn(PHONE["signature"], page, target)

    def test_the_address_of_a_page_that_left_opens_another(self):
        for path, instead in GONE.items():
            status, headers, page = self.ask("GET", path)
            self.assertEqual((status, dict(headers)["Location"], page), (303, instead, ""))
            self.assertIn(console_pages.find(instead).path, GET_PATHS)
            self.assertEqual(self.ask("GET", instead)[0], 200)
            self.refused(403, "GET", path, host="other.example.test")
            self.refused(403, "GET", path, signed=False)
            for target in (*self.targets().values(), *self.pages):
                self.assertNotIn('href="%s' % path, self.get(target), target)

    def test_refused_paths_and_values(self):
        for method, path, status in REFUSED:
            with self.subTest(method=method, path=path):
                self.refused(status, method, path, self.token if method == "POST" else None)
        self.assertIn("Automatic posting is off", self.get("/public-updates"))
        packet = {**self.token, "id": self.proposed, "revision": "0"}
        for path, fields, status in (
                ("/approvals/approve", {"id": OTHER, "body": "x", "expected_revision": "0", "signature": "x"}, 404),
                ("/packets/approve", {**packet, "revision": "x", "signature": "x"}, 400),
                ("/packets/reject", {**packet, "revision": "x", "reason": "x"}, 400),
                ("/packets/reject", {**packet, "reason": ""}, 400)):
            self.refused(status, "POST", path, {**self.token, **fields})

    def test_what_the_forms_and_packets_say(self):
        self.assertIn('<input type="hidden" name="revision" value="%s">' % MESSAGE, self.get("/public-updates"))
        self.assertRegex(self.get("/packets"), r"<dt>source</dt><dd>f-proposed</dd>(?s:.*?)<dt>age_hours</dt><dd>0</dd>"
                                               r"<dt>expires_at</dt><dd>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ</dd>")


if __name__ == "__main__":
    unittest.main()
