"""The approval tab is not a second signing or delivery workflow."""
from unittest import mock

from campaign_tool.records import approval_queue as aq
from tests.records.test_admin_panel import ServerCase


class ApproveQueue(ServerCase):
    def get(self, route):
        return self.http.send('GET', route, headers={'Content-Length': None, 'Content-Type': None})

    def test_single_item_escapes_reply_and_skip_does_not_write(self):
        base = self.draft_row
        old = base | {'id': 'a' * 64, 'kind': 'reminder-no-response', 'request_id': 'R-2', 'body': 'Old overdue follow-up'}
        reply = base | {'kind': 'reply-extension', 'request_id': 'R-1', 'body': 'Fresh reply'}
        link = base | {'id': 'c' * 64, 'kind': 'message_link', 'body': 'Never show the match'}
        withheld = base | {'id': 'b' * 64, 'approval_unverified': 'untrusted'}
        project = self.project
        timeline = {'timeline': {'doc': {'requests': [{'agency_key': old['agency_id'], 'request_id': 'R-2',
                      'overdue_marks': [{'kind': 'statutory_date_passed', 'date': '2020-01-01'}]}]}},
                    'received': {'doc': {'items': [{'item_id': reply['item_id'], 'agency_id': reply['agency_id'],
                       'request_id': 'R-1', 'text': 'Hello <office>\nSecond line\nThird line'}]}}}
        before = aq.load_queue(project)
        with (mock.patch('campaign_tool.records.console_page_approve.console_board.load', return_value=timeline),
              mock.patch.object(aq, 'load_queue', return_value=[reply, withheld, link, old]),
              mock.patch.object(aq, 'history', return_value=aq.history(project, base['id'])),
              mock.patch('campaign_tool.records.console_snapshot.LiveSource.queue_payload', return_value=b'Exact signing text')):
            status, _, page = self.get('/approve')
            self.assertEqual(status, 200)
            self.assertIn('1 of 2', page)
            self.assertIn('Old overdue follow-up', page)
            self.assertNotIn('Fresh reply', page)
            self.assertNotIn('Never show the match', page)
            self.assertNotIn('They wrote', page)
            self.assertIn('action="/approvals/edit"', page)
            self.assertIn('formaction="/approvals/approve">Approve</button>', page)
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
        self.assertEqual(aq.load_queue(project), before)

    def test_empty_unknown_and_receipt_are_distinct(self):
        from campaign_tool.records.console_page_approve import receipt
        row = self.draft_row | {'status': 'approved', 'revision': 3}
        source = mock.Mock()
        source.send_results.return_value = []
        source.mail_drafts.return_value = [{'queue_id': row['id'], 'revision': 2, 'state': 'placed'}]
        self.assertIn('Not yet in Drafts', receipt(source, row))
        source.mail_drafts.return_value += [{'queue_id': row['id'], 'revision': 3, 'state': 'found_existing'}]
        self.assertIn('In Drafts', receipt(source, row))
        source.mail_drafts.return_value += [{'queue_id': row['id'], 'revision': 3, 'state': 'superseded'}]
        self.assertNotIn('In Drafts', receipt(source, row))
        source.mail_drafts.side_effect = OSError
        self.assertIn('could not confirm', receipt(source, row))
        with mock.patch.object(aq, 'load_queue', return_value=[]):
            self.assertIn('All caught up', self.get('/approve')[2])
        with mock.patch.object(aq, 'load_queue', side_effect=OSError):
            status, _, page = self.get('/approve')
            self.assertEqual(status, 503)
            self.assertNotIn('All caught up', page)
        for query in ('?id=', '?id=//example.invalid', '?done=one&id=two', '?next=elsewhere'):
            self.assertEqual(self.get('/approve' + query)[0], 400)
