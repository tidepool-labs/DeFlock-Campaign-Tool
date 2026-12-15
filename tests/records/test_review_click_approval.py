"""Click decisions bind the edited revision and can only approve Drafts placement."""
import json

from campaign_tool.records import approval_queue as aq, console_apply
from tests.records import test_correspondence_delegated as home  # module import only: a DelegatedDraftTests bound here would run a third time


class ClickApprovalTests(home.DelegatedDraftTests):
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
