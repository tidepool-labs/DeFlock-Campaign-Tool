"""DF2007-08: the console lists redactions waiting for sign-off and journals a pasted signature (``records panel --flock-store``).

Synthetic store and values only. The console verifies nothing: the verifier is patched in the test process for the replay step
(``flock_redact.py signoff-apply``), which is where a signature is checked.
"""
import contextlib
import html
import http.client
import io
import json
import os
import re
import urllib.parse
from pathlib import Path
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import admin_panel as ap
from campaign_tool.records import console_journal as cj
from tests.flock.test_redact import SIGNATURE, VALUES, redact, scan
from tests.records.test_console_apply import Apply
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_export import tree_state
from tests.records.test_console_journal import OpenSpy

SLUG = "synthetic"


class Redactions(Apply):
    def setUp(self):
        super().setUp()
        self.store = self.tmp / "flock-store"
        (self.store / "originals").mkdir(parents=True, mode=0o700)
        self.store.chmod(0o700)
        self.source = self.store / "originals" / "original.txt"
        self.raw = ("\n".join(VALUES) + "\n").encode()
        self.source.write_bytes(self.raw)
        self.source.chmod(0o600)
        self.sha = redact.digest(self.raw)
        receipt = self.store / "scan.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scan.main([str(self.source), "--json-out", str(receipt)]), 3)
        self.cli("propose", "--scan-receipt", receipt)
        self.folder = redact.record.record_dir(self.store, SLUG, self.sha)
        self.proposal = (self.folder / "PROPOSAL.json").read_bytes()
        self.digest = redact.digest(self.proposal)
        self.verify = mock.patch.object(approval, "verify", return_value="synthetic-reviewer").start()
        self.addCleanup(mock.patch.stopall)
        self.make_export()

    def cli(self, command, *extra, expected=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = redact.main([command, str(self.store), SLUG, self.sha, str(self.source), *map(str, extra)])
        self.assertEqual((code, [v for v in VALUES if v in out.getvalue()]), (expected, []), out.getvalue())
        return out.getvalue()

    def up_store(self, **kw):
        self.up(flock_store=str(self.store), **kw)

    def form(self):
        page = self.get("/redactions")
        (body,) = re.findall(r'<form method="post" action="/redactions/signoff">(.*?)</form>', page, re.S)
        return {n: html.unescape(v) for n, v in re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', body)}

    def post(self, **fields):
        form = {k: v for k, v in self.form().items() if k != "csrf_token"}
        form.update(fields)
        return self.decide("/redactions/signoff", **{k: v for k, v in form.items() if v is not None})

    def replay(self, expected=0):
        return self.cli("signoff-apply", "--decisions", self.j, expected=expected)


class ListingPage(Redactions):
    def test_pending_proposal_exact_payload(self):
        self.up_store()
        page = self.get("/redactions")
        text = html.unescape(page)
        for want in (SLUG, self.sha[:12], self.sha, "1 document to sign", "email", "phone", "plate", "not exhaustive"):
            self.assertIn(want, text)
        (pre,) = re.findall(r"<pre>(.*?)</pre>", page, re.S)
        self.assertEqual(html.unescape(pre).encode(), redact.payload(self.proposal, self.sha))  # byte for byte what payload prints
        form = self.form()
        self.assertTrue(form.pop("csrf_token"))
        self.assertEqual(form, {"slug": SLUG, "sha": self.sha, "proposal_sha256": self.digest})
        for value in VALUES:
            self.assertNotIn(value, page)
        self.assertEqual(self.cli("payload").encode(), redact.payload(self.proposal, self.sha))

    def test_a_not_required_proposal_is_listed_and_a_signed_one_is_not(self):
        self.up_store()
        self.assertIn("1 document to sign", self.get("/redactions"))
        self.cli("signoff", "--signature", self.write_signature())
        page = self.get("/redactions")
        self.assertIn("No redactions are waiting for you.", page)
        self.assertNotIn("<form", page)

    def write_signature(self):
        path = self.tmp / "signature"
        path.write_text(SIGNATURE)
        path.chmod(0o600)
        return path

    def test_a_dangling_signoff_link_disables_the_action(self):
        self.up_store()
        os.symlink(self.folder / "nowhere", self.folder / "SIGNOFF.json")
        self.assertNotIn("<form", self.get("/redactions"))

    def test_no_flag_opens_nothing_and_an_empty_store_is_honest(self):
        self.up()
        page = self.get("/redactions")
        self.assertIn("needs configuration", page)  # under Technical details
        self.assertIn("<h2>Not turned on</h2><p>This console is not set up to show redactions.</p>", page)
        self.assertEqual(banned_words(page), [])
        self.assertNotIn("<form", page)

    def test_an_empty_store_is_honest(self):
        empty = self.tmp / "empty-store"
        empty.mkdir(mode=0o700)
        self.up(flock_store=str(empty))
        self.assertIn("<h2>Nothing to sign</h2><p>No redactions are waiting for you.</p>", self.get("/redactions"))

    def test_an_unreadable_proposal_is_said_and_has_no_form(self):
        self.up_store()
        self.folder.joinpath("PROPOSAL.json").write_bytes(self.proposal + b" ")
        page = self.get("/redactions")
        self.assertIn('<section class="task"><h2>Could not open everything</h2><p>1 document could not be opened, so we '
                      "cannot tell if it needs your signature. The team checks it.</p></section>", page)
        self.assertNotIn("Nothing to sign", page)
        self.assertNotIn("No redactions are waiting", page)
        self.assertEqual(visible_text(page).count("could not be opened"), 1)  # said once, in the task box
        self.assertEqual(banned_words(page), [])
        self.assertNotIn("<form", page)

    def test_a_list_cut_short_never_says_nothing_is_waiting(self):
        # AGE-3184 #2303 review: a document that could not be opened may be an unsigned proposal, and more documents
        # wait behind a full list of already signed ones. Fails if either reads as "Nothing to sign" or "Nothing is
        # waiting", signed or read-only, or if the page tells G to sign documents that are already signed.
        from campaign_tool.records import console_redactions as cr

        def doc(rows, refused=0, overflow=False):
            return {"state": "ok", "rows": rows, "refused": refused, "overflow": overflow}

        saved = {"agency": "saved-office", "sha": "a" * 64, "prefix": "a" * 12, "required": False, "note": "",
                 "proposed": [], "payload": "text", "digest": "c" * 64}
        held = frozenset({("saved-office:" + "a" * 64, "c" * 64)})
        cases = (
            ("unreadable only", doc([], refused=2), "token",
             "<h2>Could not open everything</h2><p>2 documents could not be opened, so we cannot tell if they need your "
             "signature. The team checks them.</p></section>"),
            ("held and unreadable", doc([saved], refused=1), "token",
             "<h2>Could not open everything</h2><p>Your signature is saved for 1 document. 1 document could not be "
             "opened, so we cannot tell if it needs your signature. The team checks it.</p></section>"),
            ("held and overflow", doc([saved], overflow=True), "token",
             "<h2>More waiting</h2><p>Your signature is saved for 1 document. More documents are waiting. They show "
             "here once the team checks your signatures.</p></section>"),
            ("read-only unreadable", doc([], refused=1), None,
             "<h2>Read-only copy</h2><p>1 document could not be opened, so we cannot tell if it is waiting. You cannot "
             "sign on this copy.</p></section>"),
            ("read-only overflow", doc([saved], overflow=True), None,
             "<h2>Read-only copy</h2><p>1 document waiting, and more not shown here. You cannot sign on this copy.</p>"
             "</section>"))
        for name, page_doc, token, box in cases:
            with self.subTest(name):
                body = cr.render_body(page_doc, token, held)
                self.assertIn(box, body)
                for wrong in ("Nothing to sign", "Nothing is waiting", "No redactions are waiting", "Sign these first"):
                    self.assertNotIn(wrong, body)
                self.assertNotIn('class="task-primary"', body)
                self.assertNotIn("<form", body)
                self.assertEqual(banned_words(body), [])
        # A waiting document beside a signed one, in both orders, on a list cut short both ways: the box counts the
        # waiting one with one button to it, and the page says once each why the list is short.
        waiting = dict(saved, agency="waiting-office", sha="b" * 64, digest="d" * 64)
        for rows, number in (([saved, waiting], 2), ([waiting, saved], 1)):
            with self.subTest(order=number):
                body = cr.render_body(doc(rows, refused=1, overflow=True), "token", held)
                self.assertIn('<h2>1 document to sign</h2><p>Check what we would cover, then sign.</p><a '
                              'class="task-primary" href="#redaction-%d">Check it</a></section>' % number, body)
                self.assertEqual(body.count("1 more document could not be opened. The team checks it."), 1)
                self.assertEqual(body.count("More documents are waiting than are shown here. Sign these first."), 1)
                self.assertEqual(re.findall(r'name="slug" value="([^"]*)"', body), ["waiting-office"])

    def test_a_missing_store_after_start_is_unavailable_not_empty(self):
        self.up_store()
        os.rename(self.store, self.tmp / "moved-store")
        page = self.get("/redactions")
        self.assertNotIn("No redactions are waiting", page)
        self.assertNotIn("Nothing to sign", page)
        self.assertIn("We could not load the redactions waiting for you. This does not mean there are none.", page)
        self.assertIn("flock_store_unavailable", page)  # the code stays, under Technical details
        self.assertEqual(banned_words(page), [])

    def test_the_page_is_read_only_without_a_journal(self):
        from tests.records.test_console_snapshot import Panel
        Panel.up(self, flock_store=str(self.store))
        page = self.get("/redactions")
        self.assertIn("Read-only", page)
        self.assertNotIn("<form", page)
        self.assertEqual(self.decide_plain()[0], 503)

    def decide_plain(self):
        port = self.server.server_port
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("POST", "/redactions/signoff", urllib.parse.urlencode({"csrf_token": self.server.csrf_token}),
                               {"Origin": "http://127.0.0.1:%d" % port, "Content-Type": "application/x-www-form-urlencoded"})
            return connection.getresponse().status, None
        finally:
            connection.close()

    def test_unsafe_stores_are_refused_before_the_server_starts(self):
        link = self.tmp / "store-link"
        link.symlink_to(self.store)
        loose = self.tmp / "loose"
        loose.mkdir(mode=0o755)
        loose.chmod(0o755)
        for bad in (str(link), "relative/store", str(self.tmp / "missing"), str(loose), str(self.root), str(self.j),
                    str(self.root / "inside"), str(Path(ap.__file__).resolve().parents[2])):
            with self.assertRaises(ap.PanelError) as caught:
                ap.build_server(export_root=str(self.root), run_id="auto", actor="operator", system=False,
                                decisions_dir=str(self.j), flock_store=bad)
            self.assertEqual(caught.exception.code, "flock_store_invalid", bad)

    def test_page_says_in_plain_words_what_would_be_covered_with_one_button(self):
        # AGE-3184: G reads how many documents wait for his signature, what each would cover in words, and has one
        # button to the first. The believable bug: a document id, byte offset, category code or tool name in the
        # visible text, or a button to a document that is not on the page. The exact text to sign stays byte for byte.
        self.up_store()
        page = self.get("/redactions")
        self.assertIn('<section class="task"><h2>1 document to sign</h2><p>Check what we would cover, then sign.</p>'
                      '<a class="task-primary" href="#redaction-1">Check it</a></section>', page)
        self.assertEqual(page.count('class="task-primary"'), 1)
        self.assertEqual(page.count('id="redaction-1"'), 1)
        shown = visible_text(page)
        self.assertIn("Document 1 from Synthetic We would cover 1 email address, 1 phone number and 1 license plate. "
                      "The check finds email addresses, phone numbers and license plates only.", shown)
        self.assertIn("license plates only. Names, home addresses and words in pictures still need a person to read the "
                      "original. Sign the text above, then paste your signature here Sign", shown)  # both boxes folded
        for hidden in (self.sha[:12], "byte offset", "flock_redact", "signoff-apply"):
            self.assertNotIn(hidden, shown)
        self.assertEqual(banned_words(page), [])
        (pre,) = re.findall(r'<details class="tech sign"><summary>Text to sign</summary><pre>(.*?)</pre></details>',
                            page, re.S)
        self.assertEqual(html.unescape(pre).encode(), redact.payload(self.proposal, self.sha))
        from campaign_tool.records import console_redactions as cr
        row = {"proposed": [{"category": "email"}, {"category": "email"}, {"category": "phone"}]}
        self.assertEqual(cr._covers(row), "We would cover 2 email addresses and 1 phone number.")
        self.assertEqual(cr._covers({"proposed": [{"category": "face_photo"}]}), "We would cover 1 face photo.")
        self.assertEqual(cr._covers({"proposed": []}), "The check found no email addresses, phone numbers or license plates.")
        # A saved signature and a waiting document, in both orders: only the waiting one gets the button and a form.
        def synthetic(agency, sha):
            return {"agency": agency, "sha": sha, "prefix": sha[:12], "required": False, "note": "", "proposed": [],
                    "payload": "text " + agency, "digest": sha[::-1]}
        saved, waiting = synthetic("saved-office", "a" * 64), synthetic("waiting-office", "b" * 64)
        held = frozenset({("saved-office:" + "a" * 64, "a" * 64)})
        for rows, button in (([saved, waiting], 2), ([waiting, saved], 1)):
            body = cr.render_body({"state": "ok", "rows": rows, "refused": 0, "overflow": False}, "token", held)
            self.assertIn('<h2>1 document to sign</h2><p>Check what we would cover, then sign.</p><a class="task-primary" '
                          'href="#redaction-%d">Check it</a>' % button, body)
            self.assertEqual(re.findall(r'name="slug" value="([^"]*)"', body), ["waiting-office"])
            self.assertEqual(body.count("Your signature is saved. It counts once the team checks it."), 1)

    def test_get_with_a_query_is_refused(self):
        self.up_store()
        self.get("/redactions?x=1", 400)


class SignoffForm(Redactions):
    entries = Redactions.lines

    def test_console_get_post_never_mutate_store(self):
        self.up_store()
        before, spy = tree_state(self.store), OpenSpy(self.store)
        with mock.patch.object(os, "open", spy), mock.patch.object(os, "mkdir") as mkdir, mock.patch.object(os, "chmod") as chmod, \
                mock.patch.object(os, "link") as link, mock.patch.object(os, "rename") as rename:
            self.get("/redactions")
            status, location, _ = self.post(signature=SIGNATURE)
            self.get("/redactions")
        self.assertEqual((status, location), (303, "/redactions"))
        self.assertEqual((spy.writes, mkdir.called, chmod.called, link.called, rename.called), ([], False, False, False, False))
        self.assertEqual(tree_state(self.store), before)  # paths, bytes, modes and times
        self.assertFalse((self.folder / "SIGNOFF.json").exists())
        self.assertFalse((self.folder / "ELIGIBILITY.json").exists())
        self.assertFalse(self.source.with_name(self.sha + ".redacted.txt").exists())

    def test_post_journals_the_signature_and_the_page_says_awaiting_apply(self):
        self.up_store()
        self.assertEqual(self.post(signature=SIGNATURE.replace("\n", "\r\n"))[0], 303)  # a browser submits CRLF
        (entry,) = self.entries()
        self.assertEqual((entry["action"], entry["route"], entry["target_id"], entry["revision_seen"], entry["actor"]),
                         ("redaction_signoff", "/redactions/signoff", f"{SLUG}:{self.sha}", self.digest, "operator"))
        self.assertNotIn("kind", entry)
        self.assertEqual(json.loads(entry["value"]), {"store_id": redact.store_id(self.store), "signature": SIGNATURE})
        self.assertEqual(entry["value"], cj._canon(json.loads(entry["value"])))
        self.assertEqual(entry["source_project_id"], self.pid)
        page = self.get("/redactions")
        self.assertIn("<h2>Nothing to sign</h2><p>Your signature is saved for 1 document. It counts once the team checks "
                      "it.</p>", page)  # saved, never "signed": signoff-apply checks it later
        self.assertIn('<p role="status">Your signature is saved. It counts once the team checks it.</p>', page)
        self.assertIn("until then the proposal is unsigned", page)  # the operator note, under Run details
        self.assertNotIn('class="task-primary"', page)
        self.assertNotIn("<form", page)
        before = self.kept(), tree_state(self.store)
        self.assertEqual(self.repeat()[0], 409)  # a pending sign-off for the same proposal is refused
        self.assertEqual((self.kept(), tree_state(self.store)), before)
        self.assertEqual(len(self.entries()), 1)
        for path in ("/", "/drafts", "/next-steps", "/review?id=" + self.pending_id):  # not another page's pending note
            self.assertNotIn("pending apply: redaction_signoff", self.get(path), path)

    def repeat(self):
        return self.decide("/redactions/signoff", slug=SLUG, sha=self.sha, proposal_sha256=self.digest, signature=SIGNATURE)

    def test_the_generic_replayer_skips_it_and_signoff_apply_signs_once(self):
        self.up_store()
        self.post(signature=SIGNATURE)
        journal_before, live_before = self.journal_bytes(), tree_state(self.live)
        (line,) = self.apply()
        self.assertTrue(line.endswith("SIGNOFF_APPLY_REQUIRED"), line)
        self.assertEqual((self.journal_bytes(), tree_state(self.live)), (journal_before, live_before))  # no generic receipt
        self.assertIn("APPLIED", self.replay())
        self.assertIn("ALREADY", self.replay())
        self.assertEqual(json.loads((self.folder / "SIGNOFF.json").read_bytes())["signed_by"], "synthetic-reviewer")
        self.assertEqual(sum(1 for line in (self.j / redact.RECEIPTS).read_text().splitlines()), 1)
        self.assertIn("No redactions are waiting for you.", self.get("/redactions"))
        self.assertFalse((self.folder / "ELIGIBILITY.json").exists())  # the console builds no derivative; apply stays manual

    def test_a_forged_signature_is_journaled_and_refused_only_at_replay(self):
        self.up_store()
        self.post(signature=SIGNATURE)
        self.verify.side_effect = approval.ApprovalError("synthetic forged")
        before = tree_state(self.store)
        self.assertIn("SIGNATURE_REFUSED", self.replay(expected=1))
        self.assertEqual(tree_state(self.store), before)
        page = self.get("/redactions")
        self.assertIn("<dt>Last sign-off outcome</dt><dd>SIGNATURE_REFUSED</dd>", page)  # under Technical details
        self.assertIn('<p class="diag" role="status">Your last signature did not match this text. Sign it again.</p>', page)
        self.assertIn('<a class="task-primary" href="#redaction-1">Check it</a>', page)
        self.assertEqual(banned_words(page), [])
        self.assertIn("<form", page)  # a refused entry is final; the person may submit another

    def test_a_proposal_changed_after_listing_is_refused_as_stale(self):
        self.up_store()
        form = {k: v for k, v in self.form().items() if k != "csrf_token"}
        value = json.loads(self.proposal)
        value["created_at"] = "2020-01-01T00:00:00Z"
        self.folder.joinpath("PROPOSAL.json").write_bytes(redact.encode(value))
        self.assertEqual(self.decide("/redactions/signoff", signature=SIGNATURE, **form)[0], 409)
        self.assertEqual(self.entries(), [])

    def test_a_proposal_changed_after_journaling_is_stale_at_replay(self):
        self.up_store()
        self.post(signature=SIGNATURE)
        value = json.loads(self.proposal)
        value["created_at"] = "2020-01-01T00:00:00Z"
        self.folder.joinpath("PROPOSAL.json").write_bytes(redact.encode(value))
        self.assertIn("STALE_PROPOSAL", self.replay(expected=1))
        self.assertFalse((self.folder / "SIGNOFF.json").exists())

    def test_a_signoff_that_appeared_after_listing_is_refused(self):
        self.up_store()
        form = {k: v for k, v in self.form().items() if k != "csrf_token"}
        self.cli("signoff", "--signature", self.write_sig())
        self.assertEqual(self.decide("/redactions/signoff", signature=SIGNATURE, **form)[0], 409)
        self.assertEqual(self.entries(), [])

    def write_sig(self):
        path = self.tmp / "signature"
        path.write_text(SIGNATURE)
        path.chmod(0o600)
        return path

    def test_form_security_and_bad_fields_refuse_before_append(self):
        self.up_store()
        good = {k: v for k, v in self.form().items() if k != "csrf_token"}
        port = self.server.server_port
        cases = [({**good}, 400),  # missing signature
                 ({**good, "signature": SIGNATURE, "extra": "1"}, 400),
                 ({**good, "signature": "   "}, 400),
                 ({**good, "signature": "not armored"}, 400),
                 ({**good, "signature": SIGNATURE + "x" * 9000}, 400),
                 ({**good, "signature": SIGNATURE, "sha": "zz"}, 400),
                 ({**good, "signature": SIGNATURE, "slug": "Bad Slug"}, 400),
                 ({**good, "signature": SIGNATURE, "slug": "../x"}, 400),
                 ({**good, "signature": SIGNATURE, "proposal_sha256": "f" * 64}, 409),
                 ({**good, "signature": SIGNATURE, "sha": "e" * 64}, 409)]
        for fields, code in cases:
            self.assertEqual(self.decide("/redactions/signoff", **fields)[0], code, fields.keys())
        for headers, status in (({"Origin": "http://127.0.0.1:%d" % port, "Content-Type": "text/plain"}, 415),
                                ({"Origin": "http://evil.example", "Content-Type": "application/x-www-form-urlencoded"}, 403)):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/redactions/signoff", urllib.parse.urlencode({"csrf_token": self.server.csrf_token, **good, "signature": SIGNATURE}), headers)
            self.assertEqual(conn.getresponse().status, status)
            conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)  # a wrong CSRF token
        conn.request("POST", "/redactions/signoff", urllib.parse.urlencode({"csrf_token": "wrong", **good, "signature": SIGNATURE}),
                     {"Origin": "http://127.0.0.1:%d" % port, "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()
        self.assertEqual(self.entries(), [])
