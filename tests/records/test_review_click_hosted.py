"""The hosted click requires verified Access and journals one stale-safe Drafts decision."""
import contextlib
import email
import html
import io
import json
import re
from email import policy
from unittest import mock

from campaign_tool.records import approval_queue, console_journal, console_snapshot, draft_import, mail_drafts, mail_poll
from tests.records.test_console_journal import set_manifest
from tests.records.test_draft_import import document
from tests.records.test_mail_drafts import FakeIMAP
from tests.records import test_console_hosted_decisions as home  # module import only: a HostedDecisions bound here would run a third time
from tests.records.test_console_model import RUN


class HostedClickTests(home.HostedDecisions):
    def import_letter(self, **changes):
        path = self.tmp / 'inline.json'
        path.write_text(json.dumps(document() | changes), encoding='utf-8')
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        return json.loads(output.getvalue())['id']

    def test_sign_in_opens_the_first_ready_letter_unless_home_has_a_warning(self):
        from campaign_tool.records import approval_queue, console_home
        from tests.records.test_console_calendar import put, register, tl

        outcomes = self.live / 'run-outputs' / RUN / 'outcomes'
        put(outcomes / 'timeline.json', tl.build_timeline(register([]), {'items': []}, [], [], [], run_id=RUN))
        put(outcomes / 'received-items.json', {'schema': 'records-received-item-v1', 'run_id': RUN, 'items': []})
        approval_queue.reject(self.live, self.pending_id, 'operator', 'fixture')
        ident = self.import_letter()
        other = self.import_letter(draft_key='second', agency_id='another-office', request_id='req-2',
                                   body='Please supply the second set of records.')
        self.make_export()
        self.up()
        token = self.key.token()
        self.assertEqual(self.public('GET', '/')[0], 403)
        code, _, task = self.public('GET', '/', token)
        self.assertEqual(code, 200)
        self.assertIn('>2 left<', task)
        self.assertEqual(task.count('>Save and approve</button>'), 1)
        self.assertNotIn('/review/send', task)
        # This client sends neither Sec-Fetch-Site nor a referrer. Follow the rendered
        # links while the letters are still waiting, including a refusal's way back.
        review = self.public('GET', '/review?id=' + ident, token)[2]
        error = self.public('GET', '/not-a-page', token)[2]
        for label, page in (('Home', task), ('All tasks', task), ('Back', review),
                            ('All drafts', review), ('Back to Home', error)):
            with self.subTest(link=label):
                link = re.search(r'<a href="([^"]+)"[^>]*>(?:<svg.*?</svg>)?' + label + r'</a>', page)
                self.assertIsNotNone(link)
                code, _, view = self.public('GET', html.unescape(link[1]), token, origin=None)
                self.assertEqual(code, 200)
                self.assertTrue('<h1>Home</h1>' in view)
                self.assertNotIn('>Save and approve</button>', view)
        code, location, _ = self.public('GET', '/dashboard', token)
        self.assertEqual(code, 303)
        self.assertTrue('<h1>Home</h1>' in self.public('GET', location, token, origin=None)[2])
        with mock.patch.object(console_home, 'render_home', wraps=console_home.render_home) as show:
            self.assertIn('<h1>Home</h1>', self.public('GET', '/?view=all', token)[2])
            model = show.call_args.args[0]
        for change in ({'approval_anchor': 'unavailable'}, {'timeline': {'state': 'unavailable'}},
                       {'health': {'report': {'checks': [{'check': 'agency_mail', 'state': 'stop'}]}}}):
            with mock.patch.object(console_home, 'load', return_value=model | change):
                self.assertIn('<h1>Home</h1>', self.public('GET', '/', token)[2])
        self.assertEqual(self.lines(), [])
        waiting = {ident, other}
        while waiting:
            self.assertIn('>%d left<' % len(waiting), task)
            form = re.search(r'<form class="letter-task".*?</form>', task, re.S)[0]
            item = re.search(r'name="id" value="([^"]+)"', form)[1]
            waiting.remove(item)
            body = html.unescape(re.search(r'<textarea[^>]*name="body"[^>]*>\n(.*?)</textarea>', form, re.S)[1])
            fields = {'id': item, 'body': body, 'expected_revision': '0', 'return': 'review', 'signature': ''}
            status, location, _ = self.public('POST', '/approvals/edit-click-approve', token, **fields)
            self.assertEqual((status, location), (303, '/approve?done=' + item))
            task = self.public('GET', location, token)[2]
        self.assertNotIn('Save and approve</button>', task)
        self.assertIn('href="/?view=all">See all tasks</a>', task)
        self.assertIn('<h1>Home</h1>', self.public('GET', '/', token)[2])
        self.assertEqual(len(self.lines()), 2)

    def test_inline_edit_waits_for_its_own_check_and_never_approves_the_previous_words(self):
        approval_queue.reject(self.live, self.pending_id, 'operator', 'fixture')
        ident = self.import_letter()
        other = self.import_letter(draft_key='next', agency_id='next-office', request_id='req-2',
                                   body='The next letter has different words.')
        self.make_export()
        self.up()
        token = self.key.token()
        route = '/approvals/edit-click-approve'
        for url in ('/approve?id=' + ident, '/review?id=' + ident):
            status, _, page = self.public('GET', url, token)
            self.assertEqual(status, 200)
            self.assertEqual(page.count('name="body"'), 1)
            form = re.search(r'<form[^>]*action="/approvals/edit-click-approve"[^>]*>(.*?)</form>', page, re.S)[1]
            editor = re.search(r'<textarea[^>]*name="body"[^>]*>\n(.*?)</textarea>', form, re.S)
            self.assertEqual(html.unescape(editor[1]), document()['body'])
            self.assertLess(editor.end(), form.index('>Save and approve</button>'))
            self.assertNotIn('/review/send', page)
        changed = '\nA new <request> & café.\n'
        fields = {'id': ident, 'body': changed.replace('\n', '\r\n'), 'expected_revision': '0',
                  'return': 'review', 'signature': ''}
        for bad, code in (({'expected_revision': '1'}, 409), ({'signature': 'pasted'}, 400), ({'body': '  '}, 400)):
            self.assertEqual(self.public('POST', route, token, **(fields | bad))[0], code)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.public('POST', route, token, **fields)[:2], (303, '/approve?done=' + ident))
        self.assertEqual(self.public('POST', route, token, **fields)[0], 409)
        entry, = self.lines()
        self.assertEqual((entry['action'], json.loads(entry['value'])['body'], entry['revision_seen']),
                         (console_journal.DRAFTS_EDIT, changed, 0))
        receipt = self.public('GET', '/approve?done=' + ident, token)[2]
        self.assertIn('Edit and approval saved', receipt)
        self.assertNotIn('Open the letter you just approved', receipt)
        self.assertIn('The next letter has different words.', receipt)
        self.assertIn(other, receipt)
        self.assertEqual(self.apply(), ['DEFERRED'])
        row = self.row(ident)
        self.assertEqual((row['status'], row['body'], row['revision']), ('pending', changed, 1))
        self.assertFalse(row.get('approval_evidence'))
        # The next synthetic export carries a new review bound to the changed words.
        self.make_export(RUN + '-2')
        status, _, stale = self.public('POST', route, token, **fields)
        self.assertEqual(status, 409)
        self.assertIn(html.escape(changed), stale)
        self.assertNotIn('<form', stale)
        self.assertEqual(self.apply(), ['APPLIED'])
        self.assertEqual(self.apply(), ['ALREADY'])
        row = self.row(ident)
        self.assertEqual((row['status'], row['body'], row['revision']), ('approved', changed, 2))
        self.assertFalse(row['approval_evidence'].get('send'))
        fake = FakeIMAP()
        with mock.patch.object(mail_poll, 'connect', return_value=fake):
            result = mail_drafts.place(self.live, {'folder': 'Drafts', 'from_addr': 'owner@example.test'},
                                       only_id=ident, only_revision=row['revision'])
        self.assertEqual(result['placed'], 1)
        copy, = fake.messages
        self.assertEqual(copy['folder'], '"Drafts"')
        message = email.message_from_bytes(copy['raw'], policy=policy.default)
        self.assertEqual(message['To'], document()['envelope']['to'])
        self.assertEqual(message['Subject'], document()['envelope']['subject'])
        self.assertEqual(message.get_content().replace('\r\n', '\n'), changed)
        self.make_export(RUN + '-3')
        receipt = self.public('GET', '/approve?done=' + ident, token)[2]
        self.assertIn('In your Drafts. Send it when ready.', receipt)
        self.assertIn('The next letter has different words.', receipt)

    def test_refused_choice_and_failed_drafts_copy_keep_the_letter_in_focus(self):
        approval_queue.reject(self.live, self.pending_id, 'operator', 'fixture')
        ident = self.import_letter()
        other = self.import_letter(draft_key='next', agency_id='next-office', request_id='req-2',
                                   body='Read this other letter next.')
        self.make_export()
        self.up()
        token = self.key.token()
        route = '/approvals/edit-click-approve'
        fields = {'id': ident, 'body': self.row(ident)['body'], 'expected_revision': '0', 'return': 'review', 'signature': ''}
        status, receipt_url, _ = self.public('POST', route, token, **fields)
        self.assertEqual(status, 303)
        changed = 'The later version is ready for a decision.'
        approval_queue.edit(self.live, ident, 'operator', changed, expected_revision=0)
        self.assertEqual(self.apply(), ['STALE_REVISION'])
        self.make_export(RUN + '-2')
        refusal = self.public('GET', receipt_url, token)[2]
        self.assertIn('It changed after you decided. Decide again if you still want it.', refusal)
        self.assertIn(changed, refusal)
        self.assertNotIn('Read this other letter next.', refusal)
        other_page = self.public('GET', '/approve?id=' + other, token)[2]
        self.assertIn('Choice declined', other_page)
        self.assertIn('href="' + receipt_url + '"', other_page)
        self.assertEqual(self.public('POST', route, token, **(fields | {'body': changed, 'expected_revision': '1'}))[0], 303)
        self.assertEqual(self.apply(), ['ALREADY', 'APPLIED'])
        fake = FakeIMAP()
        with (mock.patch.object(fake, 'append', return_value=('NO', [])),
              mock.patch.object(mail_poll, 'connect', return_value=fake)):
            result = mail_drafts.place(self.live, {'folder': 'Drafts', 'from_addr': 'owner@example.test'},
                                       only_id=ident, only_revision=self.row(ident)['revision'])
        self.assertEqual(result['failed'], 1)
        self.assertEqual(fake.messages, [])
        self.make_export(RUN + '-3')
        failure = self.public('GET', receipt_url, token)[2]
        self.assertIn('Saving it to your mail Drafts failed. Check Drafts first', failure)
        self.assertIn('The mail service declined the save.', failure)
        self.assertNotIn('In your Drafts. Send it when ready.', failure)
        self.assertNotIn('Read this other letter next.', failure)
        self.assertIn('href="/review?id=' + ident + '">Open the letter', failure)
        self.assertIn('href="/approve?id=' + other + '">Continue to next letter', failure)
        other_page = self.public('GET', '/approve?id=' + other, token)[2]
        self.assertIn('Drafts save failed', other_page)
        self.assertIn('href="' + receipt_url + '"', other_page)
        self.assertIn('Read this other letter next.', other_page)

        # While the first result remains open, the next letter can fail too. With no ready letters,
        # refreshing either receipt must still offer a route to the other's outcome.
        status, other_receipt, _ = self.public('POST', route, token, **(fields | {'id': other, 'body': self.row(other)['body']}))
        self.assertEqual(status, 303)
        self.assertEqual(self.apply(), ['ALREADY', 'ALREADY', 'APPLIED'])
        with (mock.patch.object(fake, 'append', return_value=('NO', [])),
              mock.patch.object(mail_poll, 'connect', return_value=fake)):
            result = mail_drafts.place(self.live, {'folder': 'Drafts', 'from_addr': 'owner@example.test'},
                                       only_id=other, only_revision=self.row(other)['revision'])
        self.assertEqual(result['failed'], 1)
        self.make_export(RUN + '-4')
        for here, next_result in ((receipt_url, other_receipt), (other_receipt, receipt_url)):
            focused = self.public('GET', here, token)[2]
            self.assertIn('The mail service declined the save.', focused)
            self.assertNotIn('Continue to next letter', focused)
            self.assertIn('href="' + next_result + '"', focused)
            self.assertEqual(focused.count('Drafts save failed'), 1)

    def test_old_and_inline_editors_cannot_both_save_the_same_revision(self):
        old, inline = '/approvals/edit', '/approvals/edit-click-approve'
        cases = [(first, second, race) for first, second in ((old, inline), (inline, old)) for race in (False, True)]
        letters = [self.import_letter(draft_key='letter-%d' % i, agency_id='office-%d' % i, request_id='req-%d' % i,
                                      body='Please provide record %d.' % i) for i in range(len(cases))]
        self.make_export()
        self.up()
        token = self.key.token()
        # The old editor still enforces its revision and byte limit before joining the common writer.
        for rev, text, expected in (('1', 'A different version', 409), ('0', 'x' * 65537, 400)):
            self.assertEqual(self.public('POST', old, token, id=letters[0], expected_revision=rev, body=text)[0], expected)
        self.assertEqual(self.lines(), [])
        append = console_journal.append
        for ident, (first, second, race) in zip(letters, cases):
            with self.subTest(first=first, race=race):
                fields = {'id': ident, 'expected_revision': '0', 'return': 'review', 'signature': ''}

                def first_finishes(journal, pin, actor, *args, **kwargs):
                    # The first tab commits after the second tab read its snapshot, just before it takes the lock.
                    append(journal, pin, actor, first, 'edit', ident, 0, 'First edit')
                    return append(journal, pin, actor, *args, **kwargs)

                if not race:
                    self.assertEqual(self.public('POST', first, token, body='First edit', **fields)[0], 303)
                with mock.patch.object(console_journal, 'append', side_effect=first_finishes if race else append):
                    code, _, page = self.public('POST', second, token, body='Second <edit>', **fields)
                self.assertEqual(code, 409)
                self.assertIn('Second &lt;edit&gt;', page)
                self.assertNotIn('Second <edit>', page)
                saved = [e for e in self.lines() if e['target_id'] == ident]
                entry, = saved
                text = json.loads(entry['value'])['body'] if entry['action'] == console_journal.DRAFTS_EDIT else entry['value']
                self.assertEqual((entry['route'], text, entry['revision_seen']), (first, 'First edit', 0))
        self.assertEqual(self.apply(), ['APPLIED', 'APPLIED', 'DEFERRED', 'APPLIED'])
        for ident in letters:
            row = self.row(ident)
            self.assertEqual((row['status'], row['body'], row['revision']), ('pending', 'First edit', 1))

    def test_a_letter_edit_and_a_decision_only_apply_the_first_choice(self):
        from campaign_tool.records import console_phone
        from tests.phone_signing import Phone

        # Use the same throwaway signer and phone as the normal decisions-apply tests.
        phone = Phone()
        signers = self.tmp / 'with-phone'
        signers.write_text(self.signer.signers.read_text() + phone.signers_line())
        self.enterContext(self.signer.trust(signers))
        cases = [(choice, order) for choice in ('reject', 'approve', 'phone_approve', 'edit_click_approve')
                 for order in ('edit first', 'choice first', 'edit during submit')]
        letters = [self.import_letter(draft_key='letter-%d' % i, agency_id='office-%d' % i, request_id='req-%d' % i,
                                      body='Please provide record %d.' % i) for i in range(len(cases))]
        self.make_export()
        self.up()
        token = self.key.token()
        inline = '/approvals/edit-click-approve'
        append = console_journal.append
        for ident, (choice, order) in zip(letters, cases):
            with self.subTest(choice=choice, order=order):
                edit = {'id': ident, 'body': 'First edit', 'return': 'review', 'signature': '', 'expected_revision': '0'}
                if choice == 'reject':
                    route, fields = '/approvals/reject', {'id': ident, 'reason': 'No'}
                elif choice == 'approve':
                    route = '/approvals/approve'
                    fields = {'id': ident, 'signature': self.sign(self.exported('queue.json', ident))}
                elif choice == 'phone_approve':
                    page = self.public('GET', '/review?id=' + ident, token)[2]
                    envelope = html.unescape(re.search(r'name="envelope" value="([^"]*)"', page)[1])
                    route, fields = console_phone.ROUTE, {'id': ident, 'expected_revision': '0', **phone.tap(envelope)}
                else:
                    route, fields = inline, edit | {'body': self.row(ident)['body']}

                def concurrent_edit(journal, pin, actor, *args, **kwargs):
                    # Interleave after the POST's snapshot, eligibility, signature fields and pending-edit reads.
                    append(journal, pin, actor, inline, 'edit', ident, 0, 'First edit')
                    return append(journal, pin, actor, *args, **kwargs)

                if order == 'choice first':
                    self.assertEqual(self.public('POST', route, token, **fields)[0], 303)
                    self.assertEqual(self.public('POST', inline, token, **edit)[0], 409)
                else:
                    if order == 'edit first':
                        self.assertEqual(self.public('POST', inline, token, **edit)[0], 303)
                    writer = concurrent_edit if order == 'edit during submit' else append
                    with mock.patch.object(console_journal, 'append', side_effect=writer):
                        self.assertEqual(self.public('POST', route, token, **fields)[0], 409)
                saved = [e['action'] for e in self.lines() if e['target_id'] == ident]
                expected = {'choice first': choice, 'edit first': console_journal.DRAFTS_EDIT, 'edit during submit': 'edit'}
                self.assertEqual(saved, [expected[order]])
        self.assertEqual(self.apply(), ['DEFERRED' if order == 'edit first' else 'APPLIED' for _, order in cases])
        for ident, (choice, order) in zip(letters, cases):
            row = self.row(ident)
            if order == 'choice first':
                self.assertEqual(row['status'], 'rejected' if choice == 'reject' else 'approved')
                self.assertNotEqual(row['body'], 'First edit')
            else:
                self.assertEqual((row['status'], row['body']), ('pending', 'First edit'))

    def test_an_old_turn_down_cannot_reject_a_new_version_after_an_update(self):
        ident = self.import_letter()
        self.make_export()
        self.up()
        token = self.key.token()
        self.assertEqual(self.public('POST', '/approvals/edit', token, id=ident, body='Revised',
                                     expected_revision='0', signature='', **{'return': 'review'})[0], 303)
        self.assertEqual(self.apply(), ['APPLIED'])
        self.make_export(RUN + '-2')
        page = self.public('GET', '/review?id=' + ident, token)[2]
        form = re.search(r'<form[^>]*action="/approvals/reject"[^>]*>(.*?)</form>', page, re.S)[1]
        for old in ({}, {'expected_revision': '0'}):
            self.assertEqual(self.public('POST', '/approvals/reject', token, id=ident, reason='No', **old)[0], 409)
        self.assertEqual(self.public('POST', '/approvals/reject', token, id=ident, reason='No', expected_revision='')[0], 400)
        self.assertEqual(len(self.lines()), 1)
        self.assertIn('name="expected_revision" value="1"', form)
        self.assertEqual(self.public('POST', '/approvals/reject', token, id=ident, reason='No', expected_revision='1')[0], 303)
        self.assertEqual(self.apply(), ['ALREADY', 'APPLIED'])
        self.assertEqual(self.row(ident)['status'], 'rejected')

    def test_missing_independent_review_withholds_click_and_refuses_even_authenticated_post(self):
        ident = self.import_letter()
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
        fields = {'id': ident, 'body': 'My <changed> words', 'expected_revision': '0', 'return': 'review', 'signature': ''}
        status, _, page = self.public('POST', '/approvals/edit-click-approve', token, **fields)
        self.assertEqual(status, 409)
        self.assertIn('The letter needs a fresh check before approval', page)
        self.assertIn('My &lt;changed&gt; words', page)
        self.assertNotIn('>Save and approve</button>', page)
        self.assertEqual(self.lines(), [])

    def test_authenticated_click_journals_and_applies_once(self):
        ident = self.import_letter()
        self.make_export()
        self.up()
        token = self.key.token()
        route = '/approvals/edit-click-approve'
        fields = {'id': ident, 'body': 'Edited synthetic letter', 'expected_revision': '0'}
        page = self.public('GET', '/review?id=' + ident, token)
        self.assertEqual(page[0], 200)
        self.assertIn('>Save and approve</button>', page[2])
        self.assertEqual(re.search(r'</h1><p role="status">(.*?)</p>', page[2]).group(1),
                         'Operator checked source.')
        self.assertNotIn('Waiting for you.', page[2])
        # Only one visible decision. The check, alternate signature and history remain accessible.
        shown, folded = page[2].split('<summary>Check of the saved letter</summary>', 1)
        shown = re.sub(r'<[^>]+>', ' ', shown)
        self.assertIn('Ready for your review', folded)
        self.assertEqual(len(re.findall(r'(?i)does not send|nothing is sent|not sent', shown)), 1, shown)
        self.assertNotIn('Read the letter before you decide', page[2])
        self.assertNotIn('href="#draft-editor"', page[2])
        self.assertNotIn('>Save edit</button>', page[2])
        self.assertIn('formaction="/approvals/approve"', folded)
        self.assertIn('Approving does not send or publish anything.', folded)
        self.assertIn('For your mail Drafts only. Nothing is sent.', shown)
        order = [page[2].index(mark) for mark in ('<div class="ask-pair">', '<dt>To</dt>', '<dt>Subject</dt>',
                                                  'id="body"', 'Save and approve</button>', 'id="office-history"')]
        self.assertEqual(order, sorted(order), order)
        for once in ('class="envelope"', 'Save and approve</button>', 'For your mail Drafts only.'):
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
        fields.update({'return': 'review', 'signature': ''})
        approve = self.public('GET', '/approve?id=' + ident, token)
        self.assertEqual(approve[0], 200)
        self.assertIn('Save and approve</button>', approve[2])
        self.assertIn('For your mail Drafts only. Nothing is sent.', approve[2])
        self.assertLess(approve[2].index(' left</span>'), approve[2].index('id="body"'))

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
        ident = self.import_letter()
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
