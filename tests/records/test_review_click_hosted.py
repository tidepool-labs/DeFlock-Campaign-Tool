"""The hosted click requires verified Access and journals one stale-safe Drafts decision."""
import contextlib
import io
import json
import re

from campaign_tool.records import console_journal, console_snapshot, draft_import
from tests.records.test_console_journal import set_manifest
from tests.records.test_draft_import import document
from tests.records import test_console_hosted_decisions as home  # module import only: a HostedDecisions bound here would run a third time
from tests.records.test_console_model import RUN


class HostedClickTests(home.HostedDecisions):
    def test_missing_independent_review_withholds_click_and_refuses_even_authenticated_post(self):
        path = self.tmp / 'synthetic-click.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export(mutate=lambda dest: (dest / 'console-model' / 'ask-ledger.json').unlink())
        self.up()
        token = self.key.token()
        page = self.public('GET', '/review?id=' + ident, token)
        self.assertIn('Draft check · HOLD', page[2])
        self.assertNotIn('action="/approvals/edit-click-approve"', page[2])
        # With no button to press, the status line never points G at one.
        self.assertNotIn('approve it below', re.search(r'</h1><p role="status">(.*?)</p>', page[2]).group(1))
        self.assertEqual(self.public('POST', '/approvals/edit-click-approve', token, id=ident,
                                     body=self.row(ident)['body'], expected_revision='0')[0], 409)
        self.assertEqual(self.lines(), [])

    def test_authenticated_click_journals_and_applies_once(self):
        path = self.tmp / 'synthetic-click.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        self.up()
        token = self.key.token()
        route = '/approvals/edit-click-approve'
        fields = {'id': ident, 'body': 'Edited synthetic letter', 'expected_revision': '0'}
        page = self.public('GET', '/review?id=' + ident, token)
        self.assertEqual(page[0], 200)
        self.assertIn('<button type="submit">Approve this letter</button>', page[2])
        # AGE-3184 live census 12-18 (390 px): the letter page's status line read "Waiting for you." over the letter,
        # and the one button G presses sits under it. With that button on the page the line says what to do.
        self.assertEqual(re.search(r'</h1><p role="status">(.*?)</p>', page[2]).group(1),
                         'Read the letter, then approve it below.')
        self.assertNotIn('Waiting for you.', page[2])
        # AGE-3184 live census 12-15: the draft check box and the button line both said approving does not send.
        # Contract: said once on the open page, under the button G presses; the closed "Review notes and other
        # actions" box keeps its own line for its own controls. Census 12-16: the check box no longer says "Read the
        # letter before you decide." under the letter G has just read, and Edit draft is not a second filled button.
        shown, folded = page[2].split('<summary>Review notes and other actions</summary>', 1)
        shown = re.sub(r'<[^>]+>', ' ', shown)
        self.assertIn('Ready for your review', shown)
        self.assertEqual(len(re.findall(r'(?i)does not send|nothing is sent|not sent', shown)), 1, shown)
        self.assertNotIn('Read the letter before you decide', page[2])
        editor = re.search(r'main a\.draft-editor-link\{([^}]*)\}', page[2])
        self.assertIsNotNone(editor)
        editor = editor.group(1) if editor else ''
        self.assertIn('background:transparent', editor)
        self.assertNotIn('background:var(--ink)', editor)
        self.assertIn('min-height:44px', editor)
        self.assertIn('<a class="draft-editor-link" href="#draft-editor">Edit draft</a>', page[2])
        self.assertIn('Approving does not send or publish anything.', folded)
        # AGE-3184: one line under the button; no "request a new review" (there is none to request) and no
        # "Drafts placement". Terra RETURN on #2417: the click is only recorded, so the line never promises the letter
        # is in Drafts; it says where to check.
        self.assertIn('<p>Approving is for your mail Drafts only. Nothing is sent. The Approve page then says whether '
                      'it got there.</p></form>', page[2])
        # AGE-3184 one journey (census 12-16: on a phone the button sat 1,363 px below the letter's end): who it goes
        # to and the button follow the letter and its check, in the letter's column, before the office's history;
        # each is on the page once.
        order = [page[2].index(mark) for mark in ('<div class="ask-pair">', 'class="ask-text"', 'Ready for your review',
                                                  '<p>To: ', 'Approve this letter</button>', 'id="office-history"')]
        self.assertEqual(order, sorted(order), order)
        for once in ('<p>To: ', 'Approve this letter</button>', 'Approving is for your mail Drafts only.'):
            self.assertEqual(page[2].count(once), 1, once)
        self.assertNotIn('puts it in your Drafts', page[2])
        # AGE-3184 live census 12-15: this synthetic letter is a first letter to its office (no messages on record,
        # no request on the timeline). The page says so once, in the office history, with no past-due guess, no
        # "Past questions (0)" link and no empty history lists; the draft check does not say it again.
        self.assertNotIn('First contact', page[2])
        self.assertEqual(len(re.findall(r'No earlier (?:questions or )?messages', page[2])), 1, page[2])
        self.assertIn('<p>No earlier questions or messages for this office.</p>', page[2])
        for empty in ('We cannot tell if it is past due', 'This letter is about our request', 'Past questions (0)',
                      'Questions we asked · 0', 'Messages · 0'):
            self.assertNotIn(empty, page[2])
        for old_words in ('Approve reviewed draft', 'request a new review', 'Drafts placement'):
            self.assertNotIn(old_words, page[2])
        self.assertEqual(self.public('POST', route, None, **fields)[0], 403)
        # AGE-3184 P0 (G 12-16 14:07): a console restart gives a new form token. The open page's click shows the
        # letter page again with the typed text and the current token, records nothing, and one more press works.
        status, _, stale = self.public('POST', route, token, csrf_token='from-before-the-restart', **fields)
        self.assertEqual(status, 400)
        self.assertIn('The console was updated while this page was open.', stale)
        self.assertIn('Edited synthetic letter', stale)
        self.assertIn(self.server.csrf_token, stale)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.public('POST', route, token, **fields)[0], 409)
        self.assertEqual(self.lines(), [])
        fields['body'] = self.row(ident)['body']
        # AGE-3184 census of main 6678b5a6 (12-18): on Approve itself the line under the button said "The Approve page
        # then says whether it got there." Fails if Approve names itself as another page; the letter page above keeps
        # "The Approve page".
        approve = self.public('GET', '/approve?id=' + ident, token)
        self.assertEqual(approve[0], 200)
        self.assertIn('Approve this letter</button>', approve[2])
        self.assertIn('<p>Approving is for your mail Drafts only. Nothing is sent. This page then says whether it '
                      'got there.</p></form>', approve[2])
        self.assertNotIn('The Approve page then says', approve[2])
        # AGE-3184 one journey: the click goes on to Approve with the saved note on top, not back to this letter.
        self.assertEqual(self.public('POST', route, token, **fields)[:2], (303, '/approve?done=' + ident))
        self.assertEqual(self.public('POST', route, token, **fields)[0], 409)
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.row(ident)['status'], 'pending')
        self.assertEqual(self.apply(), ['APPLIED'])
        self.assertEqual((self.row(ident)['status'], self.row(ident)['body']), ('approved', fields['body']))
        self.make_export(RUN + '-2')
        status, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertEqual(status, 200)
        self.assertIn('Approved for Drafts placement, not sent', page)

    def test_a_turn_down_that_the_hourly_run_put_off_refuses_the_click_also_under_a_newer_refused_line(self):
        path = self.tmp / 'synthetic-click.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        pin = console_snapshot.Pinner(str(self.root)).pin()
        console_journal.append(str(self.j), pin, 'G', '/approvals/reject', 'reject', ident, 0, 'not now')
        newer = console_journal.append(str(self.j), pin, 'G', '/approvals/approve', 'approve', ident, 0, 'no signature')
        refused = {newer: {'outcome': 'SIGNATURE_REFUSED', 'refusal': 'SIGNATURE_REFUSED'}}  # and no word on the older one
        self.make_export(RUN + '-2', set_manifest(apply_outcomes=refused))
        self.up()
        before = (self.j / console_journal.FILE).read_bytes()
        click = {'id': ident, 'body': self.row(ident)['body'], 'expected_revision': '0'}
        self.assertEqual(self.public('POST', '/approvals/edit-click-approve', self.key.token(), **click)[0], 409)
        self.assertEqual((self.j / console_journal.FILE).read_bytes(), before)
