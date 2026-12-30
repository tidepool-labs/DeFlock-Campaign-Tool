"""Click decisions bind the edited revision and can only approve Drafts placement."""
import json

from campaign_tool.records import approval_queue as aq, console_apply, console_journal as cj
from tests.records import letter_world, test_correspondence_delegated as home


class ClickApprovalTests(home.DelegatedDraftTests):
    def new_edit_tap(self):
        world = letter_world.World()
        self.addCleanup(world.close)
        row = world.rows[0]
        body = row['body'] + '\nThank you.\n'
        data = {'body': body, 'claims': letter_world.CLAIMS, 'letter_sha256': aq.drafts_edit_digest(row, body)}
        entry = dict(action=cj.DRAFTS_EDIT, target_id=row['id'], revision_seen=row['revision'],
                     actor=letter_world.ACTOR, route='/approvals/edit-click-approve', entry_id='d' * 64,
                     value=cj._canon(data))
        return world, entry, data

    def test_edit_tap_waits_for_a_fresh_independent_review_and_survives_receipt_loss(self):
        world, entry, data = self.new_edit_tap()
        case = world.case

        def apply():
            return console_apply.outcome(world.project, entry)

        # A valid check of identical words *before this tap* is not a fresh review.
        case.row = world.rows[0] | {'body': data['body']}
        case.make_receipt()
        case.file()
        self.assertIsNone(apply())
        saved = world.row(world.ident)
        self.assertEqual((saved['status'], saved['body'], saved['revision']), ('pending', data['body'], 1))
        self.assertIsNone(apply())
        self.assertEqual(world.row(world.ident), saved)
        case.row = saved
        case.make_receipt()
        case.file()
        self.assertEqual(apply(), 'APPLIED')
        placed = world.row(world.ident)
        self.assertEqual((placed['status'], placed['revision'], placed['approval_evidence']['signed_revision']),
                         ('approved', 2, 1))
        self.assertNotIn('send', placed['approval_evidence'])
        self.assertEqual(apply(), 'APPLIED')
        self.assertEqual(world.row(world.ident), placed)

    def test_edit_tap_refuses_another_envelope_a_later_edit_or_a_failed_review(self):
        world, entry, data = self.new_edit_tap()
        row = world.rows[0]
        for header, value in [('to', 'different@example.test'), ('subject', 'Different subject')]:
            envelope = row['evidence']['envelope'] | {header: value}
            different = row | {'evidence': row['evidence'] | {'envelope': envelope}}
            other = data | {'letter_sha256': aq.drafts_edit_digest(different, data['body'])}
            self.assertEqual(console_apply.outcome(world.project, entry | {'value': cj._canon(other)}), 'STALE_REVISION')
        self.assertEqual(world.row(world.ident), row)
        self.assertIsNone(console_apply.outcome(world.project, entry))
        self.assertEqual(console_apply.outcome(world.project, entry | {'entry_id': 'e' * 64}), 'STALE_REVISION')
        case = world.case
        case.row = world.row(world.ident)
        case.make_receipt('FIX')
        case.file()
        self.assertEqual(console_apply.outcome(world.project, entry), 'REFUSED ask_review_required')
        self.assertEqual(world.row(world.ident)['status'], 'pending')
        aq.edit(world.project, world.ident, 'editor', 'Another edit')
        aq.edit(world.project, world.ident, 'editor', data['body'])
        self.assertEqual(console_apply.outcome(world.project, entry), 'STALE_REVISION')
        self.assertEqual(world.row(world.ident)['status'], 'pending')

    def test_click_edit_is_atomic_stale_safe_and_replayable(self):
        row = self.imported('click-letter')
        proof = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123,
                 'token_sha256': 'a' * 64}
        before = self.queue_bytes()
        with self.assertRaisesRegex(aq.ApprovalQueueError, 'approve_unsaved_text'):
            aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', 'Edited synthetic letter',
                                      proof, expected_revision=0)
        self.assertEqual(self.queue_bytes(), before)
        body = row['body']
        done = aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', body, proof,
                                         expected_revision=0)
        self.assertEqual((done['status'], done['body'], done['revision']), ('approved', body, 2))
        self.assertEqual(done['approval_evidence']['click'], proof)
        before = self.queue_bytes()
        self.assertEqual(aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', body, proof,
                                                  expected_revision=0), done)
        with self.assertRaises(aq.ApprovalQueueError) as caught:
            aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', 'stale', proof,
                                      expected_revision=0)
        self.assertEqual(caught.exception.code, 'stale_revision')
        self.assertEqual(self.queue_bytes(), before)

    def test_invalid_audit_proof_does_not_write(self):
        row = self.imported('invalid-click')
        before = self.queue_bytes()
        with self.assertRaises(aq.ApprovalQueueError):
            aq.edit_and_click_approve(self.project, row['id'], 'actor', 'Synthetic', {}, expected_revision=0)
        self.assertEqual(self.queue_bytes(), before)

    def test_journal_apply_replay_and_stale_refusal(self):
        row = self.imported('apply-click')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        entry = {'action': 'edit_click_approve', 'target_id': row['id'], 'revision_seen': 0,
                 'actor': 'actor via Access', 'value': json.dumps({'body': row['body'], 'claims': claims})}
        self.assertEqual(console_apply.outcome(self.project, entry), 'APPLIED')
        self.assertTrue(console_apply._landed(self.project, entry, 0))
        self.assertEqual(console_apply.outcome(self.project, entry), 'APPLIED')
        entry['value'] = json.dumps({'body': 'Different stale letter', 'claims': claims})
        self.assertFalse(console_apply._landed(self.project, entry, 0))
        self.assertEqual(console_apply.outcome(self.project, entry), 'STALE_REVISION')

    def test_an_approval_with_the_mark_send_is_its_own_kind_and_never_goes_to_drafts(self):
        row = self.imported('button-click')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}

        def approve(**mark):
            return aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', row['body'], claims,
                                             expected_revision=0, **mark)
        done = approve(send=True)
        self.assertEqual((done['status'], done['approval_evidence']['send'], done['approval_evidence']['click']), ('approved', True, claims))
        self.assertEqual(approve(send=True), done)
        with self.assertRaisesRegex(aq.ApprovalQueueError, 'stale_revision'):
            approve()  # the same click, but for Drafts
        self.assertEqual((self.place()['placed'], self.fake.messages), (0, []))
        kept = self.queue_bytes()
        for other in (b'"send":false', b'"send":"yes"', b'"sent":true'):
            self.assertEqual(kept.count(b'"send":true'), 1)
            (self.project / 'approvals' / 'queue.jsonl').write_bytes(kept.replace(b'"send":true', other))
            read = next(r for r in aq.load_queue(self.project) if r['id'] == row['id'])
            self.assertEqual((read['status'], read['approval_unverified']), ('pending', 'untrusted'), other)
