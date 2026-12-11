"""The hosted click requires verified Access and journals one stale-safe Drafts decision."""
import contextlib
import io
import json
from unittest import mock

from campaign_tool.records import console_snapshot, draft_import, host_send_claim, host_scheduled_sender, mail_drafts, schedule_content, send_receipts
from tests.records.test_draft_import import document
from tests.records.test_console_hosted_decisions import HostedDecisions
from tests.records.test_console_model import RUN


class HostedClickTests(HostedDecisions):
    def test_disabled_scheduling_preserves_drafts_approval_and_records_no_intent(self):
        path = self.tmp / 'synthetic-disabled-schedule.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        self.up()
        token = self.key.token()
        status, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertEqual(status, 200)
        self.assertIn('action="/approvals/edit-click-approve"', page)
        self.assertNotIn('action="/review/schedule"', page)
        fields = {'id': ident, 'body': 'Edited synthetic letter', 'expected_revision': '0',
                  'to': 'custodian@agency.example', 'cc': '', 'subject': 'Records follow-up'}
        self.assertEqual(self.public('POST', '/review/schedule', token, **fields)[0], 403)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.public('POST', '/approvals/edit-click-approve', token,
                                    id=ident, body=fields['body'], expected_revision='0')[0], 303)
        self.assertEqual([entry['action'] for entry in self.lines()], ['edit_click_approve'])
        self.server.schedule_authorized = True  # synthetic later authorization; no old schedule exists
        pin = console_snapshot.Pinner(str(self.root)).pin()
        self.assertEqual(host_send_claim.claimed_schedules(self.lines(), pin), [])

    def test_schedule_click_binds_verified_display_and_refuses_stale_headers(self):
        doc = document()
        doc['envelope']['cc'] = ['copy@agency.example']
        path = self.tmp / 'synthetic-schedule.json'
        path.write_text(json.dumps(doc), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        self.up(schedule_authorized=True)
        fields = {'id': ident, 'body': 'Edited synthetic letter', 'expected_revision': '0',
                  'to': 'custodian@agency.example', 'cc': 'copy@agency.example', 'subject': 'Records follow-up'}
        route = '/review/schedule'
        token = self.key.token()
        self.assertEqual(self.public('POST', route, None, **fields)[0], 403)
        self.assertEqual(self.public('POST', route, token, **{**fields, 'cc': 'other@agency.example'})[0], 409)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.public('POST', route, token, **fields)[0], 303)
        entry = self.lines()[0]
        self.assertEqual(entry['action'], 'draft_schedule')
        value = host_send_claim.schedule_value(entry)
        self.assertEqual(value['content_sha256'], schedule_content.digest(
            ident, 0, ('custodian@agency.example',), ('copy@agency.example',),
            'Records follow-up', fields['body']))
        self.assertEqual(self.public('POST', route, token, **fields)[0], 409)
        self.assertEqual(len(self.lines()), 1)
        original = self.row(ident)
        self.assertEqual(self.apply(), ['SCHEDULE_CONTROL'])
        current = self.row(ident)
        self.assertEqual((current['status'], current['body'], current['revision']),
                         ('pending', original['body'], original['revision']))
        self.assertEqual(self.public('POST', '/cancel-send', None, schedule_id=entry['entry_id'])[0], 403)
        self.assertEqual(self.public('POST', '/cancel-send', token, schedule_id=entry['entry_id'])[0], 303)
        self.assertEqual(self.lines()[-1]['action'], host_send_claim.CANCEL)

    def test_terminal_schedule_refusal_is_visible_on_review_page(self):
        path = self.tmp / 'synthetic-refusal.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        self.up()
        refusal = {'reason': 'recipient_unknown', 'address': 'cc@agency.example'}
        with mock.patch.object(host_send_claim, 'latest_refusal', return_value=refusal):
            status, _, page = self.public('GET', '/review?id=' + ident, self.key.token())
        self.assertEqual(status, 200)
        self.assertIn('cc@agency.example', page)
        self.assertIn('edit and approve again', page.lower())

    def test_cc_is_visible_on_hosted_review_before_click(self):
        doc = document()
        doc['envelope']['cc'] = ['copy@agency.example']
        path = self.tmp / 'synthetic-cc.json'
        path.write_text(json.dumps(doc), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        self.up()
        status, _, page = self.public('GET', '/review?id=' + ident, self.key.token())
        self.assertEqual(status, 200)
        self.assertIn('Cc: copy@agency.example', page)
        self.assertIn('Save edit and approve', page)

    def test_review_exposes_schedule_and_cancel_until_host_claim(self):
        path = self.tmp / 'synthetic-review-schedule.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        self.up(schedule_authorized=True)
        token = self.key.token()
        _, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertIn('action="/review/schedule"', page)
        self.assertIn('Sent from the campaign mailbox, in this request&#x27;s thread', page)
        fields = {'id': ident, 'body': 'Edited synthetic letter', 'expected_revision': '0',
                  'to': 'custodian@agency.example', 'cc': '', 'subject': 'Records follow-up'}
        self.assertEqual(self.public('POST', '/review/schedule', token, **fields)[0], 303)
        _, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertIn('action="/cancel-send"', page)
        self.assertIn('Cancel send', page)
        self.assertIn('id="send-countdown"', page)
        self.assertIn('src="/send-countdown.js"', page)
        status, headers, script = self.public('GET', '/send-countdown.js', token)
        self.assertEqual(status, 200)
        self.assertIn('setInterval', script)
        self.assertIn('Sending may start now', script)
        self.assertNotIn('action="/review/schedule"', page)
        entry = self.lines()[0]
        self.assertEqual(self.public('POST', '/cancel-send', token, schedule_id=entry['entry_id'])[0], 303)
        _, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertIn('Send cancelled', page)

    def test_placed_refusal_offers_new_review_without_reviving_old_claim(self):
        path = self.tmp / 'synthetic-placed-refusal.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(draft_import.main(['--project', str(self.live), '--file', str(path), '--apply']), 0)
        ident = json.loads(output.getvalue())['id']
        self.make_export()
        self.up(schedule_authorized=True)
        token = self.key.token()
        fields = {'id': ident, 'body': 'First synthetic letter', 'expected_revision': '0',
                  'to': 'custodian@agency.example', 'cc': '', 'subject': 'Records follow-up'}
        self.assertEqual(self.public('POST', '/review/schedule', token, **fields)[0], 303)
        entry = self.lines()[0]
        pin = console_snapshot.Pinner(str(self.root)).pin()
        due = host_send_claim._instant(host_send_claim.schedule_value(entry)['due_at'])
        host_send_claim.claim(str(self.j), pin, entry['entry_id'], due)
        approved = host_scheduled_sender.apply_claimed_edit(self.live, entry)
        with mail_drafts._Journal(self.live, True) as journal:
            journal.append([mail_drafts._row(approved, 'placed', due)])
        def refuse(_entry):
            raise ValueError('changed_since_approval')
        receipts = send_receipts.consume(self.live, self.lines(), pin, None, clock=lambda: due,
            prepare=refuse, deferred_errors=(ValueError,), terminal_refusal=lambda exc: {'reason': str(exc)})
        host_send_claim.record_refusal(str(self.j), pin, receipts[entry['entry_id']])
        self.make_export(RUN + '-2')
        status, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertEqual(status, 200)
        self.assertIn('edit and approve again', page.lower())
        self.assertIn('action="/review/schedule"', page)
        revised = {**fields, 'body': 'Revised synthetic letter', 'expected_revision': str(approved['revision'])}
        for state in ('sent', 'attempt'):
            results = [{'queue_id': ident, 'revision': approved['revision'], 'state': state}]
            with mock.patch.object(console_snapshot.SnapshotSource, 'send_results', return_value=results):
                self.assertNotIn('action="/review/schedule"', self.public('GET', '/review?id=' + ident, token)[2])
                self.assertEqual(self.public('POST', '/review/schedule', token, **revised)[0], 409)
        self.assertEqual(self.public('POST', '/review/schedule', token,
                                    **{**revised, 'expected_revision': '0'})[0], 409)
        self.assertEqual(self.public('POST', '/review/schedule', token, **revised)[0], 303)
        schedules = [item for item in self.lines() if item['action'] == host_send_claim.SCHEDULE]
        self.assertEqual(len(schedules), 2)
        self.assertNotEqual(schedules[0]['entry_id'], schedules[1]['entry_id'])
        self.assertIsNone(host_send_claim.latest_refusal(self.lines(), pin, ident))
        self.assertEqual(self.row(ident)['body'], 'First synthetic letter')
        fake_send = mock.Mock()
        replay = send_receipts.consume(self.live, self.lines(), pin, fake_send, clock=lambda: due)
        self.assertEqual(replay[entry['entry_id']]['state'], 'refused')
        fake_send.assert_not_called()
        self.assertEqual(self.public('POST', '/cancel-send', token,
                                    schedule_id=schedules[1]['entry_id'])[0], 303)
        _, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertIn('action="/review/schedule"', page)
        self.assertEqual(self.public('POST', '/review/schedule', token, **revised)[0], 303)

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
        self.assertIn('Save edit and approve', page[2])
        self.assertEqual(self.public('POST', route, None, **fields)[0], 403)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.public('POST', route, token, **fields)[0], 303)
        self.assertEqual(self.public('POST', route, token, **fields)[0], 409)
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.row(ident)['status'], 'pending')
        self.assertEqual(self.apply(), ['APPLIED'])
        self.assertEqual((self.row(ident)['status'], self.row(ident)['body']), ('approved', fields['body']))
        self.make_export(RUN + '-2')
        status, _, page = self.public('GET', '/review?id=' + ident, token)
        self.assertEqual(status, 200)
        self.assertIn('Approved for Drafts placement, not sent', page)
