"""Requests board search and read-only detail, using invented run outputs."""
import html
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock, patch

from campaign_tool.records import console_board as cb, console_pages
from tests.records.test_console_board import RUN, build


class BoardSearch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        build(self.project)
        self.model = cb.load(self.project, RUN)
        self.model['aliases'] = {'state': 'ok', 'map': {'Invented Station': 'alpha-pd'}}

    def get(self, path):
        handler = Mock(path=path, options={'project': self.project, 'run_id': RUN, 'source': Mock()})
        handler.options['source'].queue_rows.return_value = []
        with patch.object(cb, 'load', return_value=self.model):
            self.assertTrue(cb.serve(handler))
        handler._send.assert_called_once()
        code, body = handler._send.call_args.args
        self.assertEqual(code, 200)
        return body

    def cards(self, page):
        cards = re.findall(r'<li>(.*?)</li>', page.split('<ul class="board-cards"', 1)[1], re.S)
        for card in cards:
            self.assertRegex(card, r'^<a .*?</a>$')
            self.assertEqual(card.count('<a '), 1)
            self.assertNotIn('<button', card)
        return cards

    def test_search_matches_alias_name_and_request_id(self):
        # Searching only the display label misses aliases and request IDs.
        for query, count in [('nTeD StAt', 2), ('BETA SHERIFF', 2), ('r-2', 1), ('', 4)]:
            with self.subTest(query=query):
                page = self.get('/board?' + urlencode({'q': query}))
                self.assertEqual(len(self.cards(page)), count)

    def test_search_is_escaped_and_combines_with_overdue(self):
        query = 'A "&< B'
        page = self.get('/board?' + urlencode({'q': query}))
        self.assertIn(html.escape(query, quote=True), page)
        self.assertIn('No request matches', page)
        page = self.get('/board?overdue=1&q=alpha')
        self.assertEqual(len(self.cards(page)), 1)
        self.assertIn('R-1', self.cards(page)[0])
        self.assertNotIn('Approve', page.split('<main', 1)[1])
        self.assertIn('/board?filter=all&amp;q=alpha', page)

    def test_detail_uses_optional_routes_without_losing_the_legacy_review_link(self):
        view = cb.agency_view(self.model, 'alpha-pd')[0]
        reply = {'id': 'right', 'status': 'pending', 'kind': 'reply-extension',
                 'agency_id': 'Invented Station', 'request_id': 'L-R-1'}
        misleading = [{**reply, 'agency_id': 'beta', 'id': 'wrong-agency'},
                      {**reply, 'approval_unverified': 'untrusted', 'id': 'untrusted'}]
        for available, path in ((True, '/approve'), (False, '/review')):
            with patch.object(console_pages, 'has_path', return_value=available):
                page = cb.render_request(self.model, 'alpha-pd', view, misleading + [reply])
            self.assertIn(f'href="{path}?id=right"', page)
            self.assertNotIn('id=wrong-agency', page)
            self.assertNotIn('id=untrusted', page)
            self.assertEqual('/messages#received-i-1' in page, available)
            self.assertEqual('/messages#sent-k1' in page, available)
        self.assertIn('Could not check whether a draft is ready', cb.render_request(self.model, 'alpha-pd', view, None))

    def next_step(self, view, drafts=()):
        with patch.object(console_pages, 'has_path', return_value=True):
            page = cb.render_request(self.model, 'alpha-pd', view, None if drafts is None else list(drafts))
        return page.split('<h2>Next step</h2>', 1)[1].split('</section>', 1)[0]

    def test_unreadable_queue_still_shows_the_recorded_action(self):
        # G113 N2: an unreadable approval queue must not hide who acts next.
        view = cb.agency_view(self.model, 'alpha-pd')[0]
        card = self.next_step(view, None)
        self.assertIn('Could not check whether a draft is ready', card)
        self.assertIn('coordinator: draft a cited follow-up for review', card)

    def test_overdue_agency_wait_is_not_nothing_needed_and_no_past_check(self):
        # G113 N3/N4: a passed agency promise is overdue on the board; the detail must agree, never a past date.
        view = dict(cb.agency_view(self.model, 'alpha-pd')[0], promised=['2026-11-02'],
                    extension_chain={'new_dates': []}, clocks={'due': '2026-11-10'},
                    next_action={'owner': 'agency', 'action': 'wait for the agency; the determination period is running'},
                    overdue_marks=[{'kind': 'promised_date_passed', 'date': '2026-11-02', 'label': 'past the promised date'}])
        card = self.next_step(view)
        self.assertNotIn('Nothing needed', card)
        self.assertIn('Overdue', card)
        self.assertNotIn('Next check 2026-11-02', card)
        waiting = dict(view, overdue_marks=[])
        self.assertIn('Nothing needed. Next check 2026-11-10.', self.next_step(waiting))

    def test_every_draft_approve_serves_is_linked(self):
        # G113 N5/N6: /approve serves every verified pending mail kind; the detail links the same rows.
        view = cb.agency_view(self.model, 'alpha-pd')[0]
        for kind, word in (('reply-extension', 'Reply'), ('followup-missing-records', 'Reply'),
                           ('followup-playbook', 'Draft'), ('reminder-promised-date', 'Draft')):
            with self.subTest(kind=kind):
                card = self.next_step(view, [{'id': 'd-1', 'status': 'pending', 'kind': kind,
                                              'agency_id': 'Invented Station', 'request_id': 'L-R-1'}])
                self.assertIn('href="/approve?id=d-1"', card)
                self.assertIn('%s ready to approve' % word, card)
                recorded = self.next_step(view, [{'id': 'd-1', 'status': 'pending', 'kind': kind,
                                                  'pending_apply': 'pending apply: approve',
                                                  'agency_id': 'Invented Station', 'request_id': 'L-R-1'}])
                self.assertNotIn('/approve?id=d-1', recorded)

    def test_detail_shows_the_coordinators_recorded_next_action(self):
        # An open request assigned to the coordinator is not a no-action request.
        page = self.get('/agency?agency=alpha-pd&request=R-1')
        next_step = page.split('<h2>Next step</h2>', 1)[1].split('</section>', 1)[0]
        self.assertIn('coordinator: draft a cited follow-up for review', next_step)
        self.assertNotIn('Nothing needed', next_step)

    def test_detail_is_scoped_and_merges_sent_and_received(self):
        # A card must open its request, not show the other requests for this agency.
        card = self.cards(self.get('/board?q=R-1'))[0]
        match = re.search(r'href="([^"]+)"', card)
        assert match is not None
        page = self.get(html.unescape(match[1]))
        self.assertNotIn('Request R-2', page)
        self.assertLess(page.index('Next step'), page.index('What happened'))
        self.assertEqual(page.count('What happened'), 1)
        history = page.split('What happened', 1)[1].split('</ol>', 1)[0]
        self.assertLess(history.index('2026-10-01'), history.index('2026-09-20'))
        self.assertIn('Received', history)
        self.assertIn('Sent', history)
        self.assertNotIn('Mark done', page)
        self.assertNotIn('Events, oldest first', page)
