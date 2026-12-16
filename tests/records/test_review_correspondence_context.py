"""Synthetic request isolation and calendar contracts for review pages."""
import re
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
        self.assertIn('<p>We could not match this letter to one request, so its messages are not shown here.</p>',
                      console_review.correspondence_calendar(None, self.today))
        self.assertIn('<p>1 message has no date.</p>', console_review.correspondence_calendar([{'type': 'sent'}], self.today))

    def test_calendar_reads_in_plain_words(self):
        # AGE-3184 copy rule (G 12-12): no ISO dates, no "Correspondence", no "message(s)". Contract: each date reads
        # as words with the machine date kept only in the time tag; the empty, unmatched and undated cases say so in
        # a sentence. Fails if an ISO date is shown as text or an old phrase comes back.
        from tests.records.test_console_copy import banned_words

        messages = [{'type': 'sent', 'date': '2026-12-01'}, {'type': 'received', 'date': '2026-12-03'},
                    {'type': 'received'}, {'type': 'sent', 'date': None}]
        page = console_review.correspondence_calendar(messages, self.today)
        self.assertIn('<h2>Messages about this request</h2>', page)
        self.assertIn('<span>Sent</span><br><time datetime="2026-12-01">Dec 1, 2026</time>', page)
        self.assertIn('<span>Received</span><br><time datetime="2026-12-03">Dec 3, 2026</time>', page)
        self.assertIn('<li class="today"><span>Today</span><br><time datetime="2026-12-10">Dec 10, 2026</time>', page)
        self.assertIn('<p>2 messages have no date.</p>', page)
        self.assertEqual(page.count('<br>No date</li>'), 2)
        shown = re.sub(r'<[^>]+>', ' ', page)
        self.assertIsNone(re.search(r'\d{4}-\d{2}-\d{2}', shown), shown)
        for old in ('Correspondence', 'message(s)', 'unknown date', 'Unknown date', 'unavailable'):
            self.assertNotIn(old, page)
        self.assertEqual(banned_words(page), [])
        self.assertIn('<p>No messages about this request on our records yet.</p>',
                      console_review.correspondence_calendar([], self.today))

    def test_subtitle_uses_shared_computation(self):
        days = console_home._overdue(self.model, 'agency-a', 'ledger-a', self.today)[0]
        text = console_review.correspondence_subtitle(self.row, self.model, self.today, 'Sample Agency')
        self.assertEqual(text, 'This letter reminds Sample Agency to answer our request. It is %d days past due on '
                               'our records.' % days)

    def test_subtitle_says_not_past_due_only_when_the_records_show_it(self):
        # AGE-3184 live census 12-15: a first request that was not past due read "the overdue date is unknown on our
        # records", which says it is past due. Contract: one matched request whose every past-due mark is dated and
        # still ahead reads "not past due"; a mark of unknown kind or with no usable date reads "cannot tell"; a past
        # mark still gives the days. Fails if a missing or unknown mark is read as "not past due", or the old words
        # come back.
        row = dict(self.row, kind='first-request')
        self.request['clocks'] = {'due': '2026-12-20'}  # still ahead of today (Dec 10)
        cases = [([{'kind': 'statutory', 'date': '2026-12-20'}], 'It is not past due on our records.'),
                 ([], 'It is not past due on our records.'),
                 ([{'kind': 'unknown', 'date': None}], 'We cannot tell if it is past due.'),
                 ([{'kind': 'statutory', 'date': None}], 'We cannot tell if it is past due.'),
                 ([{'kind': 'statutory', 'date': 'soon'}], 'We cannot tell if it is past due.'),
                 ([{'kind': 'unknown', 'date': None}, {'kind': 'statutory', 'date': '2026-12-08'}],
                  'It is 2 days past due on our records.'),
                 ([{'kind': 'statutory', 'date': '2026-12-09'}], 'It is 1 day past due on our records.')]
        for marks, words in cases:
            with self.subTest(marks=marks):
                self.request['overdue_marks'] = marks
                text = console_review.correspondence_subtitle(row, self.model, self.today, 'Sample Agency')
                self.assertEqual(text, 'This letter is about our request to Sample Agency. ' + words)
                self.assertNotIn('overdue', text)
        self.request['overdue_marks'] = []
        promised = dict(self.row, kind='reminder-promised-date')
        self.assertEqual(console_review.correspondence_subtitle(promised, self.model, self.today, 'Sample Agency'),
                         'This letter asks Sample Agency about the reply they promised. It is not past due on our '
                         'records.')

    def test_a_timeline_made_before_a_deadline_never_reads_as_not_past_due_after_it(self):
        # Terra RETURN on #2417: past-due marks are made on the records update day, so a real timeline built on Nov 5
        # for a reply due Nov 9 has no mark. Viewed on Nov 6 it is not past due; viewed on Nov 12 it must never read
        # "not past due". Same for a promised date that passed after the update, unless a later one is still ahead.
        # A closed request says so. Fails if the all-clear comes from the missing mark alone.
        from campaign_tool.records.outcomes import timeline
        from tests.records.test_timeline import reg, row

        report = timeline.build_timeline(reg(row()), {'items': []}, [], [], [], run_id='run1')
        self.assertEqual(report['requests'][0]['overdue_marks'], [])
        model = {'timeline': {'doc': report}}
        letter = {'agency_id': 'ag1', 'request_id': 'L-1', 'kind': 'first-request'}

        def words(today):
            return console_review.correspondence_subtitle(letter, model, today, 'Agency One').split('. ', 1)[1]

        self.assertEqual(words(date(2026, 11, 6)), 'It is not past due on our records.')
        self.assertEqual(words(date(2026, 11, 9)), 'It is not past due on our records.')
        self.assertEqual(words(date(2026, 11, 12)), 'We cannot tell if it is past due.')
        request = report['requests'][0]
        request['events'].append({'type': 'promised date', 'date': '2026-11-03', 'new_dates': ['2026-11-07'],
                                  'source': {'kind': 'manual'}})
        self.assertEqual(words(date(2026, 11, 6)), 'It is not past due on our records.')
        self.assertEqual(words(date(2026, 11, 8)), 'We cannot tell if it is past due.')
        request['events'].append({'type': 'extension notice', 'date': '2026-11-04', 'new_dates': ['2026-11-08'],
                                  'source': {'kind': 'manual'}})
        self.assertEqual(words(date(2026, 11, 8)), 'It is not past due on our records.')  # a later date still ahead
        request['events'][-1]['superseded'] = True
        self.assertEqual(words(date(2026, 11, 8)), 'We cannot tell if it is past due.')
        request['events'][-1] = {'type': 'promised date', 'new_dates': ['soon'], 'source': {'kind': 'manual'}}
        self.assertEqual(words(date(2026, 11, 6)), 'We cannot tell if it is past due.')
        request['clocks']['due'] = None
        request['events'] = []
        self.assertEqual(words(date(2026, 11, 6)), 'We cannot tell if it is past due.')
        request['closed'] = True
        self.assertEqual(words(date(2026, 11, 12)), 'This request is closed.')

    def test_calendar_uses_pacific_day_for_timestamped_messages(self):
        page = console_review.correspondence_calendar(
            [{'type': 'received', 'date': '2026-12-10T01:30:00Z'}], self.today)
        self.assertIn('<time datetime="2026-12-09">Dec 9, 2026</time>', page)
        self.assertNotIn('No date', page)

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
        self.assertIn('<p>1 message has no date.</p>', console_review.correspondence_calendar(messages, self.today))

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

    def test_first_letter_with_no_matched_request_says_nothing_about_past_due(self):
        # AGE-3184 live census 12-15: a first letter to an office (no earlier messages, no request on our records
        # yet) read "This letter is about our request to ... We cannot tell if it is past due." A letter not sent yet
        # cannot be past due, so the sentence is left out. Nearest allowed results: a reminder, an office whose
        # history is not known, or a matched request keep their sentence. Fails if any of those lose it.
        first = dict(self.row, kind='first-request', request_id='not-on-record')
        self.assertIsNone(console_review.correspondence_subtitle(first, self.model, self.today, 'Sample Agency', True))
        # AGE-3184 census 12-16: with earlier messages (or history not known), a letter no request on our records
        # matches (a new request) read "This letter is about our request to ...". It is not our request; the doubt
        # about a due date stays, in words that say what we know.
        self.assertEqual(console_review.correspondence_subtitle(first, self.model, self.today, 'Sample Agency', False),
                         'No request on our records matches this letter, so we cannot check a due date.')
        reminder = dict(self.row, request_id='not-on-record')
        self.assertEqual(console_review.correspondence_subtitle(reminder, self.model, self.today, 'Sample Agency', True),
                         'This letter reminds Sample Agency to answer our request. We cannot tell if it is past due.')
        days = console_home._overdue(self.model, 'agency-a', 'ledger-a', self.today)[0]
        self.assertEqual(console_review.correspondence_subtitle(dict(self.row, kind='first-request'), self.model,
                                                                self.today, 'Sample Agency', True),
                         'This letter is about our request to Sample Agency. It is %d days past due on our records.'
                         % days)

    def test_first_letter_with_two_matching_requests_keeps_past_due_doubt(self):
        # Terra RETURN on #2429: two records matching the same request (with past-due marks) and an office with no
        # earlier messages must still say the deadline is unresolved; only zero matches drops the sentence.
        self.model['timeline']['doc']['requests'].append(dict(self.request))
        first = dict(self.row, kind='first-request')
        self.assertEqual(console_review.correspondence_subtitle(first, self.model, self.today, 'Sample Agency', True),
                         'This letter is about our request to Sample Agency. We cannot tell if it is past due.')

    def test_ambiguous_request_never_borrows_overdue_clock(self):
        self.model['timeline']['doc']['requests'].append(dict(self.request))
        agency, messages = console_review.correspondence_context(self.model, self.row)
        self.assertIsNone(messages)
        text = console_review.correspondence_subtitle(self.row, self.model, self.today, agency)
        self.assertEqual(text, 'This letter reminds agency-a to answer our request. We cannot tell if it is past due.')
        self.assertNotIn('28 days', text)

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
                self.assertIn('We cannot tell if it is past due.', console_review.correspondence_subtitle(
                    draft, self.model, self.today, name))
                self.model['mail_offices'] = offices
                self.assertEqual(console_page_approve.pending(rows, self.model, self.today)[0], other)
                card = next(r for r in console_home.decision_rows(self.model, self.today) if r['id'] == 'a')
                self.assertEqual((card['agency'], card['overdue_days']), (key, None))
                self.assertEqual(row['agency_id'], 'agency-a')


if __name__ == '__main__':
    unittest.main()
