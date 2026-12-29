"""The approval tab is not a second signing or delivery workflow."""
from contextlib import contextmanager
from datetime import date
from unittest import mock

from campaign_tool.records import approval_queue as aq, ask_ledger, console_journal, console_snapshot
from tests.records.test_admin_panel import ServerCase


class ApproveQueue(ServerCase):
    def get(self, route):
        return self.http.send('GET', route, headers={'Content-Length': None, 'Content-Type': None})

    @contextmanager
    def letters(self, rows):
        """The console's reader gives the pages these letters, each with its reading."""
        with mock.patch.object(aq, 'load_queue', return_value=rows):
            asks = ask_ledger.model(self.project)
        answers = {'queue_rows': rows, 'ask_history': asks, 'queue_payload': b'Exact text',
                   'queue_history': aq.history(self.project, self.draft_row['id'])}
        with mock.patch.multiple(console_snapshot.SnapshotSource, **{k: mock.Mock(return_value=v) for k, v in answers.items()}):
            yield

    def test_single_item_escapes_reply_and_skip_does_not_write(self):
        base = self.draft_row
        old = base | {'id': 'a' * 64, 'kind': 'reminder-no-response', 'request_id': 'R-2', 'body': 'Old overdue follow-up'}
        reply = base | {'kind': 'reply-extension', 'request_id': 'R-1', 'body': 'Fresh reply'}
        link = base | {'id': 'c' * 64, 'kind': 'message_link', 'body': 'Never show the match'}
        withheld = base | {'id': 'b' * 64, 'approval_unverified': 'untrusted'}
        timeline = {'timeline': {'doc': {'requests': [{'agency_key': old['agency_id'], 'request_id': 'R-2',
                      'overdue_marks': [{'kind': 'statutory_date_passed', 'date': '2020-01-01'}]}]}},
                    'received': {'doc': {'items': [{'item_id': reply['item_id'], 'agency_id': reply['agency_id'],
                       'request_id': 'R-1', 'text': 'Hello <office>\nSecond line\nThird line'}]}}}
        before = self.server.kept()
        with (mock.patch('campaign_tool.records.console_page_approve.console_board.load', return_value=timeline),
              self.letters([reply, withheld, link, old])):
            status, _, page = self.get('/approve')
            self.assertEqual(status, 200)
            self.assertIn('1 of 2', page)
            self.assertIn('<p id="approve-queue">Letter 1 of 2. Most overdue first, then the oldest.</p>', page)
            self.assertIn('Old overdue follow-up', page)
            self.assertNotIn('Fresh reply', page)
            self.assertNotIn('Never show the match', page)
            self.assertNotIn('They wrote', page)
            self.assertIn('action="/approvals/edit"', page)
            self.assertIn('formaction="/approvals/approve">Approve with pasted signature</button>', page)
            self.assertNotIn('action="/send"', page)
            skip = '/approve?id=' + reply['id']
            self.assertIn(f'href="{skip}">Skip</a>', page)
            status, _, page = self.get(skip)
            self.assertEqual(status, 200)
            self.assertIn('2 of 2', page)
            self.assertIn('They wrote', page)
            self.assertIn('Hello &lt;office&gt;', page)
            self.assertIn('Read all', page)
            self.assertNotIn('Old overdue follow-up', page)
            self.assertEqual(self.get('/approve?id=' + link['id'])[0], 404)
        self.assertEqual(self.server.kept(), before)

    def test_approve_copy_speaks_plain_words(self):
        # Contract (AGE-3184, G 12-12): the Approve page's own sentences (guide, send-it-yourself box, hold note,
        # what they wrote, every receipt) use no internal words or codes. Bug caught: "records run", "Drafts
        # placement", "revision", the request code in "In Drafts ✓ office / R-1" and an ISO date in the heading.
        from campaign_tool.records import console_page_approve as cpa
        from tests.records.test_console_copy import banned_words, visible_text
        held = [self.draft_row | {'id': c * 64, 'kind': 'reminder-no-response', 'status': 'pending'} for c in 'ab']
        texts = [cpa.GUIDE, cpa.send_yourself(), cpa.held_note(held, []), cpa.held_note(held[:1], [])]
        # RETURN #2324: after Approve, /approve?done= shows the NEXT letter, so the guide (one string, the same on
        # every letter's page) must send G back to the same approved letter, never to "copy the letter from here".
        self.assertIn('reopen this same letter (Draft history lists it)', cpa.GUIDE)
        self.assertNotIn('from here', cpa.GUIDE)
        self.assertIn('2 drafts are on hold, so not shown here.', texts[2])
        self.assertIn('1 draft is on hold, so not shown here.', texts[3])
        row = self.draft_row | {'status': 'approved', 'revision': 3, 'request_id': 'R-1', 'agency_id': 'alpha-city-pd'}
        source = mock.Mock()
        receipts = {}
        for name, change, sends, placed in (
                ('unchecked', {'approval_unverified': 'untrusted'}, [], []),
                ('recorded', {'status': 'pending', 'pending_apply': 'pending apply: approve'}, [], []),
                ('not approved', {'status': 'pending'}, [], []),
                ('sent', {}, [{'queue_id': row['id'], 'state': 'sent'}], []),
                ('unknown send', {}, [{'queue_id': row['id'], 'state': 'attempt'}], []),
                ('in drafts', {}, [], ['placed']), ('failed', {}, [], ['failed']), ('refused', {}, [], ['refused']),
                ('replaced', {}, [], ['superseded']), ('not saved', {}, [], [])):
            source.send_results.return_value = sends
            source.mail_drafts.return_value = [{'queue_id': row['id'], 'revision': 3, 'state': s} for s in placed]
            receipts[name] = cpa.receipt(source, row | change)[0]
        source.mail_drafts.side_effect = OSError
        receipts['unreadable'] = cpa.receipt(source, row)[0]
        self.assertEqual(receipts['in drafts'], 'In your Drafts. Send it when ready. (Alpha city pd, at the last check.)')
        self.assertEqual(receipts['not approved'], 'This letter is not approved yet.')
        self.assertEqual(len(set(receipts.values())), len(receipts))  # each outcome reads differently
        reply = self.draft_row | {'kind': 'reply-extension', 'request_id': 'R-1'}
        model = {'received': {'doc': {'items': [{'item_id': reply['item_id'], 'agency_id': reply['agency_id'],
                                                 'request_id': 'R-1', 'received_at': '2026-11-04T18:00:00Z',
                                                 'text': 'Hello'}]}}}
        texts.append(cpa.inbound(reply, model))
        self.assertIn('<h2>They wrote on Nov 4, 2026</h2>', texts[-1])
        for text in texts + ['<p>%s</p>' % r for r in receipts.values()]:
            with self.subTest(text=text[:60]):
                self.assertEqual(banned_words(text), [])
                self.assertNotIn('R-1', visible_text(text))
        with mock.patch.object(console_journal.JournalSource, 'queue_rows', return_value=[]):
            page = self.get('/approve')[2]
            self.assertIn('All caught up. No letters wait for your approval.', page)
            self.assertNotIn('Nothing to approve', page)  # nothing on hold: the one plain line, no empty box

    def test_edit_and_approve_reads_as_an_approval_never_as_on_hold(self):
        # Live 12-14 (AGE-4824): G pressed Edit and approve on two letters. Until the next records update used his
        # choice, /approve counted both among "drafts on hold" and Draft history offered no way on. A saved
        # Edit and approve is G's approval, like Approve: counted once, never re-offered, never "on hold".
        from campaign_tool.records import console_page_approve as cpa
        from campaign_tool.records.console_review import queue_return_link
        base = self.draft_row | {'kind': 'reminder-no-response', 'status': 'pending'}
        held = base | {'id': 'a' * 64}
        edited = base | {'id': 'b' * 64, 'pending_apply': 'pending apply: edit_click_approve'}
        saved_edit = base | {'id': 'c' * 64, 'pending_apply': 'pending apply: edit'}
        rows = [held, edited, saved_edit]
        self.assertIn('2 drafts are on hold', cpa.held_note(rows, []))  # the held letter and the plain saved edit
        self.assertEqual(cpa.held_note([edited], []), '')
        model = {'ready_mail': {row['id'] for row in rows}, 'timeline': {}}
        today = date(2026, 12, 14)
        self.assertEqual([row['id'] for row in cpa.pending(rows, model, today)], [held['id'], saved_edit['id']])
        source = mock.Mock()
        self.assertEqual(cpa.receipt(source, edited), cpa.receipt(source, base | {'pending_apply': 'pending apply: approve'}))
        self.assertEqual(cpa.receipt(source, saved_edit), ('This letter is not approved yet.', True))
        self.assertIn('/approve?done=%s' % edited['id'], queue_return_link(edited))
        self.assertEqual(queue_return_link(saved_edit), '')

    def test_approved_letters_are_named_on_approve_and_their_own_page(self):
        # AGE-3184 live 12-18 08:1x: after G approved two letters (the letter check then held both, so no records
        # update used them), /approve read only "Nothing to approve" over the On hold list and each letter's page read
        # "Not ready to approve yet. Your choice is saved but not used yet." Contract: with nothing to approve, the
        # page names each approval no records update has used (office, link, the check's reason when it holds one);
        # the letter just approved (?done=) is named once, by its receipt; with a letter to approve the page stays on
        # that letter. The letter's own status line says G approved it, never whether it is in Drafts; a saved edit
        # or a turned-down choice keeps its old words. Fails on main: no such box, and the held status line.
        from campaign_tool.records import ask_ledger, console_page_approve as cpa, console_review as cr
        from tests.records.test_console_copy import banned_words
        base = self.draft_row | {'kind': 'reminder-no-response', 'status': 'pending'}
        held = base | {'id': 'a' * 64}
        first = base | {'id': 'b' * 64, 'agency_id': 'alpha-pd', 'pending_apply': 'pending apply: edit_click_approve'}
        second = base | {'id': 'c' * 64, 'agency_id': 'beta-so', 'pending_apply': 'pending apply: approve'}
        context = {'mail_offices': {}, 'ready_mail': set(),
                   'held_mail': {held['id']: 'Some files still need to be checked.',
                                 first['id']: '1 message from this office still to check.'}}
        with (mock.patch.object(console_snapshot.SnapshotSource, 'queue_rows', return_value=[held, first, second]),
              mock.patch.object(ask_ledger, 'mail_context', return_value=context)):
            page = self.get('/approve')[2]
            done = self.get('/approve?done=' + first['id'])[2]
        self.assertIn('<h2>Nothing to approve</h2>', page)
        box = page.split('<section class="approved-waiting" role="status">')[1].split('</section>')[0]
        self.assertEqual(box, '<h2>Approved by you</h2><p>You approved 2 letters. A records update checks '
                              'each one before it goes to your Drafts folder. Some may be there already, so look in '
                              'Drafts before you make another copy.</p><ul class="named">'
                              '<li><a href="/review?id=%s">Alpha pd</a>: 1 message from this office still to check.</li>'
                              '<li><a href="/review?id=%s">Beta so</a></li></ul>' % (first['id'], second['id']))
        self.assertEqual(banned_words(box), [])
        self.assertLess(page.index('Nothing to approve'), page.index('approved-waiting'))
        named = done.split('<section class="approved-waiting" role="status">')[1].split('</section>')[0]
        self.assertNotIn(first['id'], named)
        self.assertIn('You approved 1 other letter.', named)
        self.assertIn('You approved 2 letters.', cpa.saved_note([first, second], skip=held['id']))
        self.assertIn('You approved 2 other letters.', cpa.saved_note(
            [first, second, second | {'id': 'd' * 64}], skip=first['id']))
        self.assertIn('Open the letter you just approved', done)
        # A letter to approve: the page stays on it.
        context['ready_mail'] = {held['id']}
        with (mock.patch.object(console_snapshot.SnapshotSource, 'queue_rows', return_value=[held, first, second]),
              mock.patch.object(ask_ledger, 'mail_context', return_value=context)):
            self.assertNotIn('approved-waiting', self.get('/approve')[2])
        self.assertEqual(cpa.saved_note([held]), '')
        # The letter's own status line.
        self.assertEqual(cr.saved_status(first, 'Not ready to approve yet.'), cr.esc(cr.APPROVED_WAITING))
        self.assertEqual(cr.saved_status(second, 'Waiting for you.'), cr.esc(cr.APPROVED_WAITING))
        self.assertEqual(banned_words('<p>%s</p>' % cr.APPROVED_WAITING), [])
        edit = base | {'pending_apply': 'pending apply: edit'}
        self.assertEqual(cr.saved_status(edit, 'Waiting for you.'), 'Waiting for you. ' + cr.esc(cr.SAVED_WAITING))
        unchecked = first | {'approval_unverified': 'untrusted'}
        self.assertEqual(cr.saved_status(unchecked, 'X.'), 'X. ' + cr.esc(cr.SAVED_WAITING))

    def test_held_letters_are_listed_by_office_with_their_reason(self):
        # AGE-4824 (persona runs 12-14): "See the drafts not decided" opened every undecided draft (42 live), not the
        # letters on hold, and nothing said why each waits. With reasons known, each held letter is named with its
        # one plain reason and a link to it; a missing reason never yields a partial list.
        from campaign_tool.records import console_page_approve as cpa
        from tests.records.test_console_copy import banned_words
        base = self.draft_row | {'kind': 'reminder-no-response', 'status': 'pending'}
        first, second = base | {'id': 'a' * 64, 'agency_id': 'alpha-pd'}, base | {'id': 'b' * 64, 'agency_id': 'beta-so'}
        ready = base | {'id': 'c' * 64}
        held = {first['id']: 'We could not read the independent check of this letter, so it cannot be approved yet.',
                second['id']: 'The letter needs changes. Open it to see what to fix.'}
        offices = {second['id']: ('beta-so', 'Beta Sheriff')}
        for rows in ([first, second, ready], [ready, second, first]):
            with self.subTest(first=rows[0]['id'][0]):
                note = cpa.held_note(rows, [ready], held, offices)
                # AGE-3184 live census 12-15: the list shows each held draft, so its line never says "not shown here".
                self.assertIn('<p>2 drafts are on hold:</p><ul class="named">', note)
                self.assertNotIn('not shown here', note)
                self.assertIn('<li><a href="/review?id=%s">Alpha pd</a>: %s</li>' % (first['id'], held[first['id']]), note)
                self.assertIn('<li><a href="/review?id=%s">Beta Sheriff</a>: %s</li>' % (second['id'], held[second['id']]),
                              note)
                self.assertNotIn(ready['id'], note)
                self.assertNotIn('/drafts?state=pending', note)
                self.assertEqual(banned_words(note), [])
        partial = cpa.held_note([first, second, ready], [ready], {first['id']: held[first['id']]}, offices)
        self.assertIn('/drafts?state=pending', partial)
        self.assertNotIn('<li>', partial)
        self.assertIn('2 drafts are on hold, so not shown here.', partial)  # nearest allowed: no list, so it says so
        self.assertIn('<p>1 draft is on hold:</p><ul class="named"><li>', cpa.held_note([first, ready], [ready], held, offices))

    def test_held_drafts_with_the_same_office_and_reason_are_one_line(self):
        # AGE-3184 census 12-16: Home's held list read "Santa Maria Police: A later letter replaced this draft. Keep it
        # in history." twice, word for word. Contract: drafts with the same office and the same reason are one line
        # that says how many and links each draft in list order. Nearest allowed: the same office with another
        # reason, or another office with the same reason, keep their own lines. Fails if a line repeats or a link is
        # lost.
        from campaign_tool.records import console_page_approve as cpa
        from tests.records.test_console_copy import banned_words
        base = self.draft_row | {'kind': 'reminder-no-response', 'status': 'pending'}
        a, b, c, d = (base | {'id': x * 64, 'agency_id': 'alpha-pd'} for x in 'abcd')
        e = base | {'id': 'e' * 64, 'agency_id': 'beta-so'}
        ready = base | {'id': 'f' * 64}
        replaced = 'A later letter replaced this draft. Keep it in history.'
        files = 'Some files still need to be checked.'
        held = {a['id']: replaced, b['id']: files, c['id']: replaced, d['id']: replaced, e['id']: replaced}
        for rows in ([a, b, c, d, e, ready], [ready, e, d, c, b, a]):
            with self.subTest(first=rows[0]['id'][0]):
                note = cpa.held_note(rows, [ready], held)
                self.assertIn('<p>5 drafts are on hold:</p>', note)
                self.assertEqual(note.count('<li>'), 3)
                self.assertEqual(note.count(replaced), 2)  # Alpha pd's three, Beta so's own
                order = [r['id'] for r in rows if r['id'] in (a['id'], c['id'], d['id'])]
                self.assertIn('<li>Alpha pd, 3 drafts. For each: %s <span class="each">%s</span></li>' % (
                    replaced, ' · '.join('<a href="/review?id=%s">Draft %d</a>' % (i, n)
                                         for n, i in enumerate(order, 1))), note)
                self.assertIn('<li><a href="/review?id=%s">Alpha pd</a>: %s</li>' % (b['id'], files), note)
                self.assertIn('<li><a href="/review?id=%s">Beta so</a>: %s</li>' % (e['id'], replaced), note)
                for row in (a, b, c, d, e):
                    self.assertEqual(note.count('/review?id=%s"' % row['id']), 1)
                self.assertNotIn(ready['id'], note)
                self.assertEqual(banned_words(note), [])

    def test_replaced_drafts_of_several_offices_are_one_last_line(self):
        # AGE-3184 census of main 12-17 (throwaway copy, GET only): Approve read "5 drafts are on hold:" over four
        # lines, two of them (three drafts, two offices) "A later letter replaced this draft. Nothing to do." between
        # the two that need something. Contract: drafts that later letters replaced, from two or more offices, are one
        # line after the others, naming each office once and linking each draft. Nearest allowed: replaced drafts of
        # one office keep their own line (as before), and the count stays the drafts on hold. Fails if a replaced
        # draft sits above one that needs something, an office repeats, or a link is lost.
        from campaign_tool.records import console_page_approve as cpa
        from campaign_tool.records.console_page_asks import REPLACED
        from tests.records.test_console_copy import banned_words
        base = self.draft_row | {'kind': 'reminder-no-response', 'status': 'pending'}
        files = 'Some files still need to be checked.'
        a, b = (base | {'id': x * 64, 'agency_id': 'alpha-pd'} for x in 'ab')
        c = base | {'id': 'c' * 64, 'agency_id': 'beta-so'}
        d = base | {'id': 'd' * 64, 'agency_id': 'gamma-pd'}
        ready = base | {'id': 'f' * 64}
        held = {a['id']: REPLACED, b['id']: REPLACED, c['id']: files, d['id']: REPLACED}
        for rows in ([a, b, c, d, ready], [ready, d, c, b, a]):
            with self.subTest(first=rows[0]['id'][0]):
                note = cpa.held_note(rows, [ready], held)
                self.assertIn('<p>4 drafts are on hold:</p>', note)
                self.assertEqual(note.count('<li'), 2)
                self.assertEqual(note.lower().count('nothing to do'), 1)
                self.assertLess(note.index(files), note.index('nothing to do'))
                self.assertIn('<li><a href="/review?id=%s">Beta so</a>: %s</li>' % (c['id'], files), note)
                order = [r['id'] for r in rows if r['id'] in (a['id'], b['id'])]
                alpha = 'Alpha pd <span class="each">%s</span>' % ' · '.join(
                    '<a href="/review?id=%s">Draft %d</a>' % (i, n) for n, i in enumerate(order, 1))
                gamma = '<a href="/review?id=%s">Gamma pd</a>' % d['id']
                first, second = (alpha, gamma) if rows[0] is a else (gamma, alpha)
                self.assertIn('<li>Later letters replaced 3 drafts, so there is nothing to do: %s, %s</li>' % (
                    first, second), note)
                # A line that ends with its links has no stop after them: at 390 px it wrapped alone (12-18).
                self.assertNotIn('</a>.</li>', note)
                self.assertNotIn('</span>.</li>', note)
                for row in (a, b, c, d):
                    self.assertEqual(note.count('/review?id=%s"' % row['id']), 1)
                self.assertEqual(banned_words(note), [])
        # Nearest allowed: one office's replaced drafts keep the existing line.
        one = cpa.held_note([a, b, c, ready], [ready], held)
        self.assertIn('<li>Alpha pd, 2 drafts. For each: %s <span class="each">' % REPLACED, one)
        self.assertNotIn('Later letters replaced', one)

    def test_only_replaced_drafts_are_one_line_with_no_count_on_hold(self):
        # AGE-3184 census of main 23a63583 (12-18, throwaway copy, GET only): under "Needs you" Home read "3 drafts are
        # on hold:" over one line, "Later letters replaced 3 drafts, so there is nothing to do: ...". Contract: when
        # later letters replaced every draft that waits, the box is that one line, ending with its links, and never
        # says "on hold" (with or without the heading's count form). Nearest allowed: a draft that waits on something
        # else keeps the count "on hold" and its own line. Fails if the count line comes back or a link is lost.
        from campaign_tool.records import console_page_approve as cpa
        from campaign_tool.records.console_page_asks import REPLACED
        from tests.records.test_console_copy import banned_words
        base = self.draft_row | {'kind': 'reminder-no-response', 'status': 'pending'}
        a, b = (base | {'id': x * 64, 'agency_id': 'alpha-pd'} for x in 'ab')
        d = base | {'id': 'd' * 64, 'agency_id': 'gamma-pd'}
        ready = base | {'id': 'f' * 64}
        held = {a['id']: REPLACED, b['id']: REPLACED, d['id']: REPLACED}
        alpha = 'Alpha pd <span class="each"><a href="/review?id=%s">Draft 1</a> · <a href="/review?id=%s">Draft 2</a>' \
                '</span>' % (a['id'], b['id'])
        gamma = '<a href="/review?id=%s">Gamma pd</a>' % d['id']
        cases = (([d], 'A later letter replaced a draft, so there is nothing to do: %s</p>' % gamma),
                 ([a, b], 'Later letters replaced 2 drafts, so there is nothing to do: %s</p>' % alpha),
                 ([a, b, d], 'Later letters replaced 3 drafts, so there is nothing to do: %s, %s</p>' % (alpha, gamma)))
        for drafts, line in cases:
            for titled in (False, True):
                with self.subTest(drafts=len(drafts), titled=titled):
                    note = cpa.held_note(drafts + [ready], [ready], held, titled=titled)
                    self.assertIn(line, note)
                    self.assertIn(cpa.REPLACED_ONLY, note)
                    self.assertNotIn('on hold', note)
                    self.assertNotIn('<li', note)
                    self.assertNotIn('drafts:', note)
                    self.assertEqual(note.lower().count('nothing to do'), 1)
                    for row in drafts:
                        self.assertEqual(note.count('/review?id=%s"' % row['id']), 1)
                    self.assertEqual(banned_words(note), [])
        # Nearest allowed: one draft that waits on something else keeps the count and its own line.
        files = 'Some files still need to be checked.'
        c = base | {'id': 'c' * 64, 'agency_id': 'beta-so'}
        mixed = cpa.held_note([a, b, c, d, ready], [ready], held | {c['id']: files})
        self.assertIn('<p>4 drafts are on hold:</p>', mixed)
        self.assertNotIn(cpa.REPLACED_ONLY, mixed)
        self.assertIn('<li><a href="/review?id=%s">Beta so</a>: %s</li>' % (c['id'], files), mixed)

    def test_empty_unknown_and_receipt_are_distinct(self):
        from campaign_tool.records.console_page_approve import receipt
        row = self.draft_row | {'status': 'approved', 'revision': 3}
        source = mock.Mock()
        source.send_results.return_value = []
        source.mail_drafts.return_value = [{'queue_id': row['id'], 'revision': 2, 'state': 'placed'}]
        unknown = 'Approved. We do not know yet whether it is in your mail Drafts. Look there before you save or send another copy.'
        self.assertEqual((unknown, False), receipt(source, row))  # only an older version was saved: not known
        source.mail_drafts.return_value += [{'queue_id': row['id'], 'revision': 3, 'state': 'found_existing'}]
        self.assertIn('In your Drafts. Send it when ready.', receipt(source, row)[0])
        source.mail_drafts.return_value += [{'queue_id': row['id'], 'revision': 3, 'state': 'attempt'}]
        self.assertEqual((unknown, False), receipt(source, row))
        source.mail_drafts.return_value.pop()
        source.mail_drafts.return_value += [{'queue_id': row['id'], 'revision': 3, 'state': 'superseded'}]
        self.assertEqual(('Approved. A newer version replaced the copy in your mail Drafts.', True), receipt(source, row))
        source.mail_drafts.return_value = [{'queue_id': row['id'], 'revision': 3, 'state': 'failed'}]
        text, stay = receipt(source, row)
        self.assertTrue(stay)
        self.assertIn('Saving it to your mail Drafts failed. Check Drafts first', text)
        source.mail_drafts.return_value = []
        self.assertEqual((unknown, False), receipt(source, row))  # an interrupted save stays uncertain
        recorded, stay = receipt(source, row | {'status': 'pending', 'pending_apply': 'pending apply: approve'})
        self.assertFalse(stay)
        self.assertIn('we do not know yet whether it is in your mail Drafts', recorded)
        for text in (unknown, recorded):
            self.assertNotIn('not in your mail Drafts', text)
        source.mail_drafts.side_effect = OSError
        self.assertEqual(('Approved. We could not check whether it is in your mail Drafts.', True), receipt(source, row))
        with mock.patch.object(console_journal.JournalSource, 'queue_rows', return_value=[]):
            self.assertIn('All caught up', self.get('/approve')[2])
        with mock.patch.object(console_journal.JournalSource, 'queue_rows', side_effect=OSError):
            status, _, page = self.get('/approve')
            self.assertEqual(status, 503)
            self.assertNotIn('All caught up', page)
        for query in ('?id=', '?id=//example.invalid', '?done=one&id=two', '?next=elsewhere'):
            self.assertEqual(self.get('/approve' + query)[0], 400)

    def test_oversight_links_only_the_letters_approve_opens(self):
        # Contract (RETURN #2326): What needs attention counts and links as "letters to approve" exactly the
        # letters /approve opens. Bug caught: it counted every pending row and linked each to /approve?id=, a 404
        # for a non-mail item and for a letter whose approval is unverified or already recorded.
        base = self.draft_row
        ready = base | {'id': 'a' * 64, 'kind': 'reminder-no-response', 'request_id': 'R-2'}
        unverified = base | {'id': 'b' * 64, 'approval_unverified': 'untrusted'}
        recorded = base | {'id': 'd' * 64, 'pending_apply': 'pending apply: approve'}
        link = base | {'id': 'c' * 64, 'kind': 'message_link'}
        rows = [ready, unverified, recorded, link]
        for order in (rows, rows[::-1]):  # the letter before and after the items Approve cannot open
            with self.subTest(first=order[0]['id'][0]):
                self.check_oversight_letters(order, ready, (unverified, recorded, link))

    def check_oversight_letters(self, rows, ready, refused):
        import re
        with self.letters(rows):
            status, _, page = self.get('/oversight')
            self.assertEqual(status, 200)
            self.assertEqual(re.findall(r'href="/approve\?id=([0-9a-f]{64})"', page), [ready['id']])
            self.assertIn('<h2>1 letter waits for your approval</h2>', page)
            self.assertIn('<summary>Letters to approve</summary>', page)  # the count is in the heading above
            self.assertIn('<p>1 message to match to a request. <a href="/drafts?kind=message_link&amp;state=pending">'
                          'See the messages to match</a></p>', page)  # census 12-16: not called a draft
            self.assertIn('1 other draft is also waiting, but not ready to approve here yet. '
                          '<a href="/drafts?state=pending">', page)  # the recorded one; the
            # unverified letter is not ready mail at all, so it is neither counted nor linked
            self.assertEqual(self.get('/approve?id=' + ready['id'])[0], 200)
            for row in refused:  # why they are not linked: the real route refuses them
                self.assertEqual(self.get('/approve?id=' + row['id'])[0], 404)
