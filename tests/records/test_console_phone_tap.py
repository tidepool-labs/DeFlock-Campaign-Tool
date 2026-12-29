"""A6 PR 2: the console's "Approve with phone" tap in journal mode (synthetic passkey only; no browser, no network).

Contract: the review page of a pending row offers a server-built envelope over the pinned export's exact approval payload
(text, hash prefix, expiry, challenge) and one same-origin script; POST /approvals/phone-approve journals one
``phone_approve`` entry only when CSRF, row, revision, envelope binding, validity window and nonce all check out, and
nothing otherwise. The console verifies no signature; ``records decisions-apply`` does. The typed form is unchanged.
"""
import base64
import hashlib
import html
import http.client
import json
import re
import time
import unittest
from unittest import mock

from campaign_tool import phone_approval
from campaign_tool.records import approval_queue as aq, console_journal, console_page_decisions, console_phone, console_snapshot
from campaign_tool.records.outcomes import unmatched
from tests.phone_signing import Phone
from tests.records.test_console_apply import Apply
from tests.records.test_console_copy import banned_words
from tests.records.test_console_model import RUN

ROUTE = console_phone.ROUTE


class PhoneTap(Apply):
    def test_missing_agency_evidence_withholds_both_controls_and_refuses_direct_posts(self):
        self.make_export(mutate=lambda dest: (dest / "console-model" / "ask-ledger.json").unlink())
        self.up()
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("Draft check · HOLD", page)
        self.assertIn("Save edit", page)
        self.get("/approve?id=" + self.pending_id, 404)
        queue = self.get("/approve")
        # AGE-4824: the held letter is named with its reason and its own link, not a link to every undecided draft.
        self.assertIn('<a href="/review?id=%s">' % self.pending_id, queue)
        self.assertIn("We could not check this letter against past messages", queue)
        self.assertNotIn("/drafts?state=pending", queue)
        self.assertNotIn("All caught up", queue)
        for page in (page, queue):
            for control in ('id="approval-payload"', 'id="phone-approval"', 'formaction="/approvals/approve"'):
                self.assertNotIn(control, page)
        status, _, page = self.tap(self.pending_id, self.envelope(self.pending_id))
        self.assertEqual(status, 409)
        self.assertIn("ask_review_required", page)
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature="example")[0], 409)
        self.assertEqual(self.lines(), [])

    def setUp(self):
        super().setUp()
        self.phone = Phone()
        signers = self.tmp / "signers-with-phone"
        signers.write_text(self.signer.signers.read_text() + self.phone.signers_line())
        trust = self.signer.trust(signers)  # the typed key and the enrolled phone, one trust file
        trust.__enter__()
        self.addCleanup(trust.__exit__, None, None, None)
        self.other_id = aq.add_draft(self.live, item_id="9" * 64, kind="reply-extension", agency_id="caltrans",
                                     request_id="req-2", body="Another draft.", evidence={"source": "test"},
                                     source_run_id=RUN)["id"]

    def fetch(self, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            connection.close()

    def offered(self, path):
        """(envelope, challenge) the page offers for signing, or None when it offers nothing signable by phone."""
        page = self.get(path)
        envelope = re.search(r'name="envelope" value="([^"]*)"', page)
        challenge = re.search(r'data-challenge="([^"]*)"', page)
        self.assertEqual(envelope is None, challenge is None)
        return None if envelope is None else (html.unescape(envelope.group(1)), html.unescape(challenge.group(1)))

    def tap(self, ident, envelope, revision="0", **extra):
        fields = {"id": ident, "expected_revision": revision, **self.phone.tap(envelope), **extra}
        return self.decide(ROUTE, **fields)

    def envelope(self, ident, issued=None, nonce="ab" * 16, choice=None):
        payload = aq.approval_payload(self.live, ident, choice=choice)  # equal to the exported bytes (test_console_model)
        return phone_approval.envelope(ident, payload, int(time.time()) if issued is None else issued, nonce)

    # Bug caught: a page that offers no binding (or another text) to sign, an inline script the CSP would have to allow,
    # or a signable envelope on a row that is not pending.
    def test_page_shows_envelope_text_hash_prefix_and_challenge_for_a_pending_row_only(self):
        self.make_export()
        self.up()
        payload = aq.approval_payload(self.live, self.pending_id)
        status, headers, page = self.fetch("/review?id=" + self.pending_id)
        self.assertEqual(status, 200)
        envelope, challenge = self.offered("/review?id=" + self.pending_id)
        parsed = phone_approval.parse_envelope(envelope)
        self.assertEqual((parsed["decision"], parsed["payload_sha256"]), (self.pending_id, hashlib.sha256(payload).hexdigest()))
        self.assertEqual(parsed["expires"] - parsed["issued"], phone_approval.DEFAULT_TTL)
        self.assertEqual(challenge, base64.urlsafe_b64encode(phone_approval.challenge(envelope)).rstrip(b"=").decode())
        text = html.unescape(page)
        self.assertIn(payload.decode(), text)  # the full text being approved
        self.assertIn('id="phone-payload-sha256">%s<' % hashlib.sha256(payload).hexdigest()[:12], page)
        self.assertRegex(page, r'id="phone-expires">[A-Z][a-z]{2} \d{1,2} at \d{1,2}:\d\d [AP]M P[SD]T<')
        # AGE-3184 copy check: the phone box reads in words; the envelope and the text fingerprint above stay whole
        # in its closed Technical details box.
        section = re.search(r'<section id="phone-approval">.*?</section>', page, re.S)[0]
        self.assertEqual(banned_words(section), [])
        self.assertIn('<details class="tech"><summary>Technical details</summary>', section)
        # A tap can still be refused when the next update applies it (a stale revision), so it is never promised.
        self.assertNotIn("takes effect", section)
        self.assertIn("A later records update may use it "
                      "or turn it down.", section)
        self.assertNotIn("says why it could not", section)  # a deferred tap waits with no reason (AGE-3184 RETURN)
        self.assertNotEqual(self.offered("/review?id=" + self.pending_id)[0], envelope)  # a fresh nonce per page
        self.assertIn('<script src="/phone-approve.js"></script>', page)
        self.assertEqual(page.count("<script"), 1)  # no inline script
        self.assertTrue(headers["Content-Security-Policy"].endswith("; script-src 'self'"))
        status, headers, script = self.fetch(console_phone.SCRIPT)
        self.assertEqual((status, headers["Content-Type"], headers["X-Content-Type-Options"]),
                         (200, "text/javascript; charset=utf-8", "nosniff"))
        for needle in ("navigator.credentials.get", 'userVerification: "required"', "timeout: 120000",
                       "rpId: window.location.hostname"):
            self.assertIn(needle, script)
        _, headers, approved = self.fetch("/review?id=" + self.approved_id)
        self.assertIsNone(self.offered("/review?id=" + self.approved_id))
        self.assertNotIn("<script", approved)
        self.assertNotIn("script-src", headers["Content-Security-Policy"])
        self.assertEqual(self.lines(), [])

    def test_approve_queue_keeps_the_same_phone_binding_and_continues_without_claiming_placement(self):
        self.make_export()
        self.up()
        path = '/approve?id=' + self.pending_id
        status, headers, page = self.fetch(path)
        self.assertEqual(status, 200)
        self.assertTrue(headers['Content-Security-Policy'].endswith("; script-src 'self'"))
        self.assertIn('id="phone-approve-button" disabled>Approve</button>', page)
        # AGE-894: the phone page says how sending works; Approve is one tap away.
        guide = page.index('id="approve-guide"')
        self.assertLess(guide, page.index('id="phone-approval"'))
        self.assertNotIn('Nothing is ever sent from this console.', page)  # AGE-8477: no longer true once the button is on
        self.assertIn('reopen this same letter (Draft history lists it)', page)  # RETURN #2324: not "from here"
        self.assertNotIn('copy the letter from here', page)
        self.assertIn('<a href="#phone-approval">Approve</a>', page)
        self.assertNotIn('id="approve-guide"', self.get('/review?id=' + self.pending_id))  # Full review keeps its layout
        offered = self.offered(path)
        assert offered is not None
        envelope, _ = offered
        parsed = phone_approval.parse_envelope(envelope)
        payload = aq.approval_payload(self.live, self.pending_id)
        self.assertEqual((parsed['decision'], parsed['payload_sha256']),
                         (self.pending_id, hashlib.sha256(payload).hexdigest()))
        status, location, recorded = self.tap(self.pending_id, envelope)
        done = '/approve?done=' + self.pending_id
        # AGE-3184 one journey: the approved letter goes away and the next thing shows, with no extra tap.
        self.assertEqual((status, location, recorded), (303, done, ''))
        continued = self.get(done)
        self.assertIn('The system has not checked it yet, and we do not know yet whether it is in your mail Drafts.',
                      continued)
        self.assertNotIn('In your Drafts. Send it when ready.', continued)
        # RETURN #2324: the done page shows the second pending letter with its guide, and sends G back to the
        # letter he just approved (not "this same letter" on screen) before any copying.
        self.assertIn('Another draft.', continued)
        self.assertIn('Letter 1 of 1.', continued)
        nxt = self.offered(done)
        assert nxt is not None
        self.assertEqual(phone_approval.parse_envelope(nxt[0])['decision'], self.other_id)
        back = continued.index(f'<a href="/review?id={self.pending_id}">Open the letter you just approved</a>')
        self.assertLess(back, continued.index('id="approve-guide"'))
        self.assertIn('reopen this same letter (Draft history lists it)', continued)
        self.assertNotIn(path, continued)
        self.assertEqual(self.get(path, status=404).count('phone-approve-button'), 0)
        self.assertEqual(len(self.lines()), 1)
        # Variant: approving the second letter empties the list; the link back names that second letter.
        status, location, _ = self.tap(self.other_id, nxt[0])
        self.assertEqual((status, location), (303, '/approve?done=' + self.other_id))
        last = self.get('/approve?done=' + self.other_id)
        self.assertIn('All caught up', last)
        self.assertIn(f'<a href="/review?id={self.other_id}">Open the letter you just approved</a>', last)
        # AGE-3184 live 12-18: the first letter, approved and not used by a records update yet, is named once, in the
        # "Approved by you" box, never as the letter just approved.
        self.assertNotIn(f'href="/review?id={self.pending_id}">Open the letter', last)
        waiting = last.split('<section class="approved-waiting" role="status">')[1].split('</section>')[0]
        self.assertEqual(last.count(f'href="/review?id={self.pending_id}"'), 1)
        self.assertIn(f'href="/review?id={self.pending_id}"', waiting)
        self.assertNotIn(self.other_id, waiting)
        self.assertEqual(len(self.lines()), 2)

    # Bug caught: a good tap not journaled (or journaled twice), the CRLF a browser form sends breaking the envelope,
    # the console touching the live project, or a journaled tap that decisions-apply cannot apply.
    def test_a_good_tap_is_journaled_once_and_then_applies_through_decisions_apply(self):
        self.make_export()
        self.up()
        envelope, _ = self.offered("/review?id=" + self.pending_id)
        tap = self.phone.tap(envelope)
        posted = {**tap, "envelope": envelope.replace("\n", "\r\n")}
        status, location, _ = self.decide(ROUTE, id=self.pending_id, expected_revision="0", **posted)
        self.assertEqual((status, location), (303, "/approve?done=" + self.pending_id))
        (entry,) = self.lines()
        self.assertEqual((entry["action"], entry["target_id"], entry["revision_seen"], entry["value"], entry["route"]),
                         ("phone_approve", self.pending_id, 0, console_journal._canon(tap), ROUTE))
        self.assertNotIn("choice", entry)
        self.assertEqual(self.row(self.pending_id)["status"], "pending")  # journaled, not applied
        self.assertIn("pending apply: phone_approve", self.get("/review?id=" + self.pending_id))
        status, _, page = self.decide(ROUTE, id=self.pending_id, expected_revision="0", **tap)
        self.assertEqual(status, 409)  # the same nonce again
        self.assertIn("phone_replay", page)
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.apply(), ["APPLIED"])
        row = self.row(self.pending_id)
        self.assertEqual((row["status"], row["approved_by"]), ("approved", self.phone.principal))
        self.assertEqual(console_page_decisions.ACTIONS["phone_approve"][0], "Approve draft (phone)")

    def test_an_approval_used_after_the_served_copy_is_never_called_missing_from_drafts(self):
        # AGE-3184 RETURN at f1a9f9d9: the console serves the pinned copy plus its own saved choices
        # (console_journal.overlay), so once a records update has used an approval (and may have put the letter in
        # Drafts) the served copy still shows it as only saved. Contract: Home, Approve, Draft history and the
        # letter's own page name the letter as approved by G and say it may be in Drafts already; none says it is
        # not there or not used. Fails at f1a9f9d9: "Approved, not in Drafts yet" and "It is not in your Drafts folder
        # yet" on the older copy after the apply.
        from campaign_tool.records import console_review
        self.make_export()
        self.up()
        envelope, _ = self.offered("/review?id=" + self.pending_id)
        self.assertEqual(self.decide(ROUTE, id=self.pending_id, expected_revision="0", **self.phone.tap(envelope))[0], 303)
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(self.row(self.pending_id)["status"], "approved")  # used; the served copy is the older one
        nxt = self.offered("/approve")
        assert nxt is not None
        self.assertEqual(self.decide(ROUTE, id=self.other_id, expected_revision="0", **self.phone.tap(nxt[0]))[0], 303)
        pages = {path: self.get(path) for path in ("/", "/approve", "/drafts", "/review?id=" + self.pending_id)}
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertIn("may be there already", page)
                self.assertIn("Approved by you" if path != "/review?id=" + self.pending_id else
                              html.escape(console_review.APPROVED_WAITING, quote=False), page)
                for claim in ("not in Drafts", "not in your Drafts", "not used yet", "· Not decided"):
                    self.assertNotIn(claim, page)
        self.assertIn('href="/review?id=%s"' % self.pending_id, pages["/approve"].split("approved-waiting")[1])

    # AGE-893 (#2371 RETURN): a tap the draft check holds waits; it never outlives its envelope. Inside the window it lands
    # once the check clears; past the expiry it is refused (phone_expired, "Tap again" on the Decisions page), never applied.
    def test_a_held_tap_waits_inside_its_window_and_is_refused_after_it(self):
        self.make_export()
        self.up()
        envelope, _ = self.offered("/review?id=" + self.pending_id)
        self.assertEqual(self.decide(ROUTE, id=self.pending_id, expected_revision="0", **self.phone.tap(envelope))[0], 303)
        expires = phone_approval.parse_envelope(envelope)["expires"]
        held = aq.ApprovalQueueError("ask_review_required")
        real, clock = phone_approval.verify_tap, [expires - 60]

        def at_clock(tap, decision, payload, now=None):  # the apply's clock, read when the queue verifies the tap
            return real(tap, decision, payload, now=clock[0])
        with mock.patch("campaign_tool.records.ask_gate.require_clear", side_effect=held), \
                mock.patch.object(phone_approval, "verify_tap", at_clock):
            self.assertEqual(self.apply(), ["DEFERRED"])
            self.assertEqual(self.row(self.pending_id)["status"], "pending")
            clock[0] = expires + 1
            self.assertEqual(self.apply(), ["REFUSED phone_expired"])
        self.assertEqual(self.apply(), ["ALREADY"])  # final: the check clearing later does not revive it
        self.assertEqual(self.row(self.pending_id)["status"], "pending")
        self.assertIn("Tap again", console_page_decisions.REFUSALS["REFUSED phone_expired"])

    def test_a_held_tap_lands_when_the_check_clears_inside_its_window(self):
        self.make_export()
        self.up()
        envelope, _ = self.offered("/review?id=" + self.pending_id)
        self.assertEqual(self.decide(ROUTE, id=self.pending_id, expected_revision="0", **self.phone.tap(envelope))[0], 303)
        with mock.patch("campaign_tool.records.ask_gate.require_clear", side_effect=aq.ApprovalQueueError("ask_review_required")):
            self.assertEqual(self.apply(), ["DEFERRED"])
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(self.row(self.pending_id)["status"], "approved")

    # Bug caught: a tap accepted for another row, an older revision, outside its window, with a used nonce, without the
    # CSRF token or without an assertion; or a refusal that still journals something.
    def test_refused_taps_journal_nothing(self):
        self.make_export()
        self.up()
        mine = self.envelope(self.pending_id)
        now = int(time.time())
        cases = (
            ("another row", self.tap(self.other_id, mine), 409, "phone_mismatch"),
            ("another text", self.tap(self.pending_id, phone_approval.envelope(self.pending_id, b"other", now, "cd" * 16)),
             409, "phone_mismatch"),
            ("stale revision", self.tap(self.pending_id, mine, revision="1"), 409, "Draft changed"),
            ("expired", self.tap(self.pending_id, self.envelope(self.pending_id, issued=now - 2 * 86400)), 409, "phone_expired"),
            ("future", self.tap(self.pending_id, self.envelope(self.pending_id, issued=now + 3600)), 409, "phone_expired"),
            ("approved row", self.tap(self.approved_id, self.envelope(self.approved_id)), 409, "Not possible right now"),
            ("bad envelope", self.tap(self.pending_id, mine.replace("nonce", "nonse")), 400, "Something was missing"),
            ("no assertion", self.decide(ROUTE, id=self.pending_id, expected_revision="0", envelope=mine,
                                         authenticator_data="", client_data="", signature=""), 400, "Something was missing"),
            ("wrong csrf", self.tap(self.pending_id, mine, csrf_token="x" * 43), 403, "Not allowed"),
        )
        for name, (status, _, page), code, text in cases:
            self.assertEqual(status, code, name)
            self.assertIn(text, page, name)
        fields = {"id": self.pending_id, "expected_revision": "0", **self.phone.tap(mine)}
        self.assertEqual(self.request("POST", ROUTE, fields)[0], 403)  # no CSRF token at all
        self.assertEqual(self.lines(), [])
        console_journal.append(str(self.j), console_snapshot.Pinner(str(self.root)).pin(), "operator", ROUTE, "phone_approve",
                               self.other_id, 0,
                               console_journal._canon(self.phone.tap(self.envelope(self.other_id, nonce="ee" * 16))))
        status, _, page = self.tap(self.pending_id, self.envelope(self.pending_id, nonce="ee" * 16))
        self.assertEqual((status, "phone_replay" in page), (409, True))  # a nonce journaled for any row approves once
        self.assertEqual(len(self.lines()), 1)
        with mock.patch.object(console_phone, "_now", return_value=now + phone_approval.DEFAULT_TTL + 1):
            self.assertEqual(self.tap(self.pending_id, mine)[0], 409)  # the page's own envelope, after it expired
        self.assertEqual(len(self.lines()), 1)

    # Bug caught: offering or taking a tap over text that an edit waiting in the journal is about to replace.
    def test_an_edit_waiting_to_apply_withholds_the_tap(self):
        self.make_export()
        self.up()
        self.assertEqual(self.decide("/approvals/edit", id=self.pending_id, body="new words", expected_revision="0")[0], 303)
        self.assertIsNone(self.offered("/review?id=" + self.pending_id))
        status, _, page = self.tap(self.pending_id, self.envelope(self.pending_id))
        self.assertEqual(status, 409)
        self.assertIn("approve_edit_pending", page)
        self.assertEqual([e["action"] for e in self.lines()], ["edit"])

    # Bug caught: the phone path breaking or replacing the typed (pasted SSH signature) path beside it.
    def test_the_typed_form_still_journals_approve(self):
        self.make_export()
        self.up()
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn('formaction="/approvals/approve"', page)
        self.assertIn('<textarea id="signature" name="signature">', page)
        signature = self.sign(aq.approval_payload(self.live, self.pending_id).decode())
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=signature)[0], 303)
        (entry,) = self.lines()
        self.assertEqual((entry["action"], entry["value"]), ("approve", signature))
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(self.row(self.pending_id)["approved_by"], self.signer.principal)

    # Bug caught: a tie tap that does not carry (or bind) the chosen request, or links another one.
    def test_a_message_tie_tap_binds_the_chosen_request(self):
        sha = "ab" * 32
        options = [{"request_id": "req-b", "agency_id": "caltrans"}, {"request_id": "req-a", "agency_id": "caltrans"}]
        aq.queue_message_links(self.live, RUN, [unmatched._draft(
            {"message_sha256": sha, "received_date": "2026-11-09", "sender_domain": "caltrans.example",
             "attachment_count": 1, "candidates": options, "agency_id": "caltrans"})])
        ident = aq.draft_id(sha, "message_link")
        self.make_export()
        self.up()
        self.assertIsNone(self.offered("/review?id=" + ident))  # nothing signable before a selection
        envelope, _ = self.offered("/review?id=%s&choice=req-a" % ident)
        self.assertEqual(phone_approval.parse_envelope(envelope)["payload_sha256"],
                         hashlib.sha256(aq.approval_payload(self.live, ident, choice="req-a")).hexdigest())
        self.assertEqual(self.tap(ident, envelope, choice="req-b")[0], 409)  # signed for req-a, posted as req-b
        self.assertEqual(self.tap(ident, envelope)[0], 400)  # a tie needs its choice
        self.assertEqual(self.lines(), [])
        with mock.patch.object(console_snapshot.SnapshotSource, "ask_history", side_effect=ValueError):  # only a letter needs it
            status, _, page = self.tap(ident, envelope, choice="req-a")
        self.assertEqual(status, 200)  # a message is not a letter: its own saved page, in plain words, no promise
        self.assertIn(console_phone.RECORDED, page)
        self.assertEqual(banned_words(page.split("<main", 1)[1]), [])
        for promise in ("next records run", "trust file", "applied"):
            self.assertNotIn(promise, page)
        (entry,) = self.lines()
        self.assertEqual((entry["action"], entry["choice"]), ("phone_approve", "req-a"))
        self.assertEqual(self.apply(), ["APPLIED"])
        (line,) = unmatched.links_path(self.live).read_text().splitlines()
        self.assertEqual(json.loads(line)["request_id"], "req-a")


if __name__ == "__main__":
    unittest.main()
