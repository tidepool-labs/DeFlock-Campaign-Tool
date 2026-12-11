"""A click-approved Drafts copy does not authorize the separate outbound send."""
import contextlib
import io
import json

from campaign_tool.records import approval_queue as aq, draft_import as di, mail_drafts as md
from tests.records.test_draft_import import document
from tests.records.test_mail_send import SendBase


class ClickSendBoundaryTests(SendBase):
    def test_click_proof_cannot_satisfy_send_one(self):
        path = self.root / 'click-draft.json'
        path.write_text(json.dumps(document()), encoding='utf-8')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(di.main(['--project', str(self.project), '--file', str(path), '--apply']), 0)
        ident = json.loads(out.getvalue())['id']
        claims = {'sub': 'test', 'email': 'test@example.invalid', 'iat': 123, 'token_sha256': 'a' * 64}
        approved = aq.edit_and_click_approve(self.project, ident, 'test via Access', 'Synthetic edited draft', claims,
                                              expected_revision=0, placement_date='2026-12-10T12:00:00Z')
        self.assertEqual(approved['status'], 'approved')
        self.place()
        self.on()
        info = self.prepared(ident)
        result = self.click(ident, sign=False, signature='', fingerprint=info['fingerprint'])
        self.assertEqual((result['state'], result['code']), ('refused', 'signature_required'))
        self.assertEqual(self.smtp.connections, 0)
        self.assertIn(ident, [p['queue_id'] for p in md.placements(self.project)])
