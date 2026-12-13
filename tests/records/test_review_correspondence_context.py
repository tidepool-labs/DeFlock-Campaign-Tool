"""Synthetic request isolation and calendar contracts for review pages."""
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace

from campaign_tool.records import ask_ledger, console_home, console_page_approve, console_review


class ReviewCorrespondenceContextTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 10)
        self.row = {'agency_id': 'agency-a', 'request_id': 'ledger-a', 'kind': 'reminder-no-response'}
        self.request = {'agency_key': 'agency-a', 'agency': 'Sample Agency', 'request_id': 'request-a',
                        'ledger_request_id': 'ledger-a', 'overdue_marks': [{'kind': 'statutory', 'date': '2026-11-12'}],
                        'events': [
                            {'type': 'sent', 'date': '2026-11-01', 'correspondence_date': '2026-11-01',
                             'source': {'kind': 'outbox_receipt'}},
                            {'type': 'extension notice', 'date': '2026-11-02', 'correspondence_date': '2026-11-02',
                             'source': {'kind': 'received_item'}},
                            {'type': 'promised date', 'date': '2026-12-01', 'source': {'kind': 'received_item'}},
                            {'type': 'sent', 'date': '2026-11-03', 'source': {'kind': 'manual'}, 'superseded': True}]}
        self.model = {'timeline': {'doc': {'requests': [self.request]}}}

    def test_request_scope_and_superseded(self):
        self.model['timeline']['doc']['requests'].append(
            {'agency_key': 'agency-b', 'request_id': 'ledger-a', 'events': [{'type': 'sent', 'date': '2026-01-01'}]})
        self.assertEqual(console_review.correspondence_context(self.model, self.row),
                         ('Sample Agency', [{'date': '2026-11-01', 'type': 'sent'},
                                            {'date': '2026-11-02', 'type': 'received'}]))
        self.model['timeline']['doc']['requests'].append(dict(self.request))
        self.assertEqual(console_review.correspondence_context(self.model, self.row), ('agency-a', None))

    def test_calendar_zero_one_eight_and_missing(self):
        messages = [{'type': 'sent' if i % 2 else 'received', 'date': '2026-12-%02d' % (i + 1)} for i in range(8)]
        for count in (0, 1, 8):
            with self.subTest(count=count):
                page = console_review.correspondence_calendar(messages[:count], self.today)
                self.assertEqual(page.count('<li'), count + 1)
                self.assertEqual(page.count('class="today"'), 1)
                for message in messages[:count]:
                    self.assertIn(message['date'], page)
        self.assertIn('history unavailable', console_review.correspondence_calendar(None, self.today))
        self.assertIn('unknown date', console_review.correspondence_calendar([{'type': 'sent'}], self.today))

    def test_subtitle_uses_shared_computation(self):
        days = console_home._overdue(self.model, 'agency-a', 'ledger-a', self.today)[0]
        text = console_review.correspondence_subtitle(self.row, self.model, self.today, 'Sample Agency')
        self.assertIn('respond to our request', text)
        self.assertIn('%d days overdue on our records' % days, text)

    def test_calendar_uses_pacific_day_for_timestamped_messages(self):
        page = console_review.correspondence_calendar(
            [{'type': 'received', 'date': '2026-12-10T01:30:00Z'}], self.today)
        self.assertIn('<time datetime="2026-12-09">2026-12-09</time>', page)
        self.assertNotIn('unknown date', page)

    def test_generated_timeline_preserves_pacific_day_for_correspondence(self):
        from campaign_tool.records.outcomes import timeline
        from tests.records.test_timeline import reg, row

        incoming = {'item_id': 'i1', 'agency_id': 'ag1', 'request_id': 'L-1', 'kind': 'response',
                    'received_at': '2026-11-05T01:30:00Z', 'deadlines': []}
        sent = {'idempotency_key': 'k1', 'kind': 'send_request', 'request_id': 'L-1', 'agency_id': 'ag1',
                'sent_at': '2026-11-05T02:00:00Z', 'state': 'sent', 'message_id': '<m@example.test>'}
        report = timeline.build_timeline(reg(row()), {'items': [incoming]}, [], [sent], [], run_id='run1')
        model = {'timeline': {'doc': report}}
        target = {'agency_id': 'ag1', 'request_id': 'L-1', 'kind': 'reminder-no-response'}
        _, messages = console_review.correspondence_context(model, target)
        page = console_review.correspondence_calendar(messages, self.today)
        self.assertEqual(page.count('datetime="2026-11-04"'), 2)
        self.assertNotIn('datetime="2026-11-05"', page)

    def test_old_timeline_does_not_assert_an_unrecoverable_local_day(self):
        self.request['events'] = [{'type': 'sent', 'date': '2026-11-05', 'source': {'kind': 'outbox_receipt'}}]
        _, messages = console_review.correspondence_context(self.model, self.row)
        self.assertEqual(messages, [{'date': None, 'type': 'sent'}])
        self.assertIn('unknown date', console_review.correspondence_calendar(messages, self.today))

    def test_manual_correspondence_is_included_but_noncontact_events_are_not(self):
        self.request['events'] = [
            {'type': 'acknowledged', 'date': '2026-12-01', 'source': {'kind': 'manual'}},
            {'type': 'our follow-up sent', 'date': '2026-12-02', 'source': {'kind': 'manual'}},
            {'type': 'promised date', 'date': '2026-12-03', 'source': {'kind': 'manual'}},
            {'type': 'hand note', 'date': '2026-12-04', 'source': {'kind': 'manual'}},
        ]
        _, messages = console_review.correspondence_context(self.model, self.row)
        self.assertEqual(messages, [{'date': '2026-12-01', 'type': 'received'},
                                    {'date': '2026-12-02', 'type': 'sent'}])

    def test_ambiguous_request_never_borrows_overdue_clock(self):
        self.model['timeline']['doc']['requests'].append(dict(self.request))
        agency, messages = console_review.correspondence_context(self.model, self.row)
        self.assertIsNone(messages)
        text = console_review.correspondence_subtitle(self.row, self.model, self.today, agency)
        self.assertIn('overdue date is unknown on our records', text)
        self.assertNotIn('28 days overdue', text)

    def test_split_request_only_uses_verified_recipient_for_calendar_and_priority(self):
        envelope = {'to': 'other@example.test'}
        row = dict(self.row, id='a', status='pending', evidence={'envelope': envelope})
        other = dict(row, id='b', agency_id='agency-b', request_id='other', created_at='2026-12-01T12:00:00Z')
        choice = {'envelope': ask_ledger.digest(envelope), 'agency': 'agency-b'}
        data = {'agencies': {'agency-b': {'name': 'Other Office'}}, 'custodians': {'a': choice}}
        rows = [row, other]
        self.model.update(now=datetime(2026, 12, 10, tzinfo=timezone.utc), queue={'rows': rows},
                          sends={}, public={}, packets={}, ready_mail={'a', 'b'})
        self.assertEqual(console_page_approve.pending(rows, self.model, self.today)[0], row)
        for current in (envelope, {'to': 'changed@example.test'}, {}, None):
            with self.subTest(current=current):
                row['evidence']['envelope'] = current
                context = ask_ledger.mail_context(SimpleNamespace(ask_history=lambda: data), rows)
                self.assertFalse(context['ready_mail'])  # Office identity alone cannot clear a draft.
                offices = context['mail_offices']
                key, name = offices['a']
                self.assertEqual((key, name), ('agency-b', 'Other Office') if current == envelope else
                                 ('', 'Unconfirmed office'))
                draft = dict(row, agency_id=key)
                self.assertIsNone(console_review.correspondence_context(self.model, draft)[1])
                self.assertIn('overdue date is unknown', console_review.correspondence_subtitle(
                    draft, self.model, self.today, name))
                self.model['mail_offices'] = offices
                self.assertEqual(console_page_approve.pending(rows, self.model, self.today)[0], other)
                card = next(r for r in console_home.decision_rows(self.model, self.today) if r['id'] == 'a')
                self.assertEqual((card['agency'], card['overdue_days']), (key, None))
                self.assertEqual(row['agency_id'], 'agency-a')


if __name__ == '__main__':
    unittest.main()
