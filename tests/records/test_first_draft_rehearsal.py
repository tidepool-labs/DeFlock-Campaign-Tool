"""F17: exercising the real plan -> queue -> fake Drafts -> sealed join on a copy."""
import io
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from campaign_tool.records import approval_queue as aq, followup_clock as fc, first_draft_rehearsal as rehearsal, run_stages
from tests.records import test_followup_clock_tie_guard as ties
from tests.records.test_followup_clock import Base, row


class FirstDraft(Base):
    ledger = ties.QueueTieHold.ledger
    queue_tie = ties.QueueTieHold.queue_tie

    def setUp(self):
        super().setUp()
        self.put_register([ties.ledger_row('ag1', 'R-1', 'r1'), row('tracker:alias', 'R-1'),
                           ties.ledger_row('ag2', 'R-2', 'r2')])
        self.ledger(sender='Desk <someone@unrelated.example>')
        marker = self.root / run_stages.SANDBOX_MARKER
        marker.write_text('{"sandbox_marker_version":1}\n')
        marker.chmod(0o600)
        self.files = lambda: {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def enable_all(self):
        self.settings({'schema': fc.SETTINGS_SCHEMA, 'default': {'autonomy': 'draft'}})

    def test_r1_wrong_pin_refuses_before_copy_or_workspace(self):
        # Wrong HEAD must fail even when the project path would otherwise be accepted.
        engine = Path(rehearsal.__file__).resolve().parents[2]
        results = [subprocess.CompletedProcess([], 0, str(engine)), subprocess.CompletedProcess([], 0, 'a' * 40)]
        out = io.StringIO()
        with patch.object(rehearsal.subprocess, 'run', side_effect=results), \
                patch.object(rehearsal, 'run', side_effect=AssertionError('workspace opened')), redirect_stdout(out):
            code = rehearsal.main(['--engine', str(engine), '--expect-engine', 'b' * 40,
                                   '--project-copy', str(self.root), '--run-id', ties.RUN, '--agency', 'ag1'])
        self.assertEqual((code, out.getvalue()), (2, 'r1 REFUSED PIN_MISMATCH\n'))

    def test_r2_alias_and_tie_are_held(self):
        # A tracker alias or a pending tie must not inflate the new candidate count.
        self.enable_all()
        self.queue_tie([{'agency_id': 'ag2', 'request_id': 'r2', 'why': 'fictional choice'}])
        new, existing, held = rehearsal.plan(self.root, ties.RUN)
        self.assertEqual(([c['agency_key'] for _, c in new], existing), (['ag1'], []))
        self.assertEqual({(h['agency_key'], h['reason']) for h in held},
                         {('tracker:alias', fc.TRACKER_ALIAS), ('ag2', fc.TIE_PENDING)})

    def test_r2_existing_pending_or_rejected_is_not_a_new_candidate(self):
        # Existing statuses are not eligible again; the rehearsal stops before the queue writer.
        self.enable('ag1')
        self.assertEqual(fc.queue_followups(self.root, ties.RUN)['created'], 1)
        ident = self.queued()[0]['id']
        for state, code in [('pending', 'ALREADY_PENDING'), ('rejected', 'ALREADY_QUEUED')]:
            if state == 'rejected':
                aq.reject(self.root, ident, 'fixture reviewer', 'not wanted')
            before = self.files()
            with patch.object(fc, 'queue_followups', side_effect=AssertionError('queue writer called')):
                with self.assertRaisesRegex(rehearsal.Refused, '^' + code + '$'):
                    rehearsal.run(self.root, ties.RUN, 'ag1')
            self.assertEqual(self.files(), before)

    def test_r2_unmarked_project_is_not_read_as_a_copy(self):
        # Mistaking a project for a copy must stop before copying any input bytes.
        (self.root / run_stages.SANDBOX_MARKER).unlink()
        with patch.object(rehearsal.shutil, 'copyfile', side_effect=AssertionError('input read')):
            with self.assertRaisesRegex(rehearsal.Refused, '^PROJECT_COPY_MARKER_REQUIRED$'):
                rehearsal.run(self.root, ties.RUN, 'ag1')

    def test_half_a_checks_actual_text_without_signing_or_placement(self):
        # A signature-assisted pass must never count as the no-name queue rehearsal.
        from campaign_tool.records import draft_templates, rehearse_anchor
        before = self.files()
        signed = 'Thank you,\n\n' + draft_templates.SIGNOFF  # the project has no campaign.json: neutral sign-off
        for body, valid in [('Status?\n\n' + signed, True), ('Status?\n\nThank you.', False),
                            ('Status?\nThank you.\nDesk', False), ('[EDIT ME: request]\n' + signed, False)]:
            with self.subTest(body=body), patch.object(draft_templates, 'render_followup', return_value=body) as render, \
                    patch.object(rehearse_anchor, 'make_signer', side_effect=AssertionError('signed')):
                lines = []
                if valid:
                    rehearsal.run(self.root, ties.RUN, 'ag1', lines.append, thankyou_queue_only=True)
                    self.assertEqual(lines[-1], 'half-A OK THANKYOU pending revision=0; replay unchanged; not placed')
                else:
                    with self.assertRaisesRegex(rehearsal.Refused, 'DRAFT_TEXT_CHECK_FAILED'):
                        rehearsal.run(self.root, ties.RUN, 'ag1', lines.append, thankyou_queue_only=True)
                self.assertIsNone(render.call_args.kwargs['signature'])
                self.assertEqual(self.files(), before)

    def test_r3_r4_r5_exact_draft_replay_and_twin_refusal(self):
        # The place/join must use the exact revision actually queued, not a fixture row.
        self.queue_tie([{'agency_id': 'ag2', 'request_id': 'r2', 'why': 'fictional choice'}])
        before, out = self.files(), []
        # Keep the disposable copy within this test's reviewed-mail fixture.
        with patch.object(rehearsal.tempfile, 'tempdir', str(self.root.parent)), \
                patch('smtplib.SMTP', side_effect=AssertionError('SMTP opened')), \
                patch('imaplib.IMAP4_SSL', side_effect=AssertionError('IMAP opened')):
            rehearsal.run(self.root, ties.RUN, 'ag1', out.append)
        self.assertEqual(self.files(), before)
        self.assertEqual(out, ['r2 OK new=1', 'r3 OK created=1 then created=0 existing=1',
                              'r4 OK placed -> skipped; interrupted receipt -> found_existing',
                              'r5 OK sealed join PASS; twin refused; ledger SHA-256 unchanged'])
