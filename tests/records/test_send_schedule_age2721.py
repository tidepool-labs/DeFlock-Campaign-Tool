"""Synthetic journal tests: delay, cancellation races, exact evidence, corruption."""
import concurrent.futures
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from campaign_tool import outbox
from campaign_tool.records import send_schedule as schedule

SCRATCH = Path('/home/user/agent-work/scratch/age-2721')


class JournalTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'approvals').mkdir(mode=0o700)
        self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.journal = schedule.Journal(self.root, lambda: self.now)

    def add(self):
        return self.journal.schedule('q1', 3, 'a' * 64, 'G', self.provenance(), 'c' * 64, clicked_at=self.now)

    def provenance(self):
        return {'sub': 'synthetic-subject', 'email': 'G', 'iat': 1, 'token_sha256': 'b' * 64}

    def test_due_exactly_at_30_and_only_once(self):
        row = self.add()
        self.assertEqual(row['send_after'], '2026-12-10T00:30:00.000000Z')
        seen = []
        self.now += timedelta(minutes=30, microseconds=-1)
        self.assertEqual(self.journal.run_due('timer', seen.append), 0)
        self.now += timedelta(microseconds=1)
        self.assertEqual(self.journal.run_due('timer', seen.append), 1)
        self.assertEqual(self.journal.run_due('timer', seen.append), 0)
        self.assertEqual(seen[0]['id'], row['id'])
        self.assertEqual((self.root / 'approvals' / schedule.FILE).stat().st_mode & 0o777, 0o600)
        with self.assertRaises(schedule.ScheduleError):
            self.journal.cancel(row['id'], 'G')
        with self.assertRaises(schedule.ScheduleError):
            self.add()

    def test_cancel_then_new_decision(self):
        row = self.add()
        self.journal.cancel(row['id'], 'G')
        self.now += timedelta(hours=1)
        self.assertIsNone(self.journal.claim_due('timer'))
        self.add()
        self.assertEqual(len(self.journal.rows()), 2)

    def test_cancel_at_29_minutes_and_actor_mismatch(self):
        row = self.add()
        self.now += timedelta(minutes=29)
        with self.assertRaisesRegex(schedule.ScheduleError, 'actor mismatch'):
            self.journal.cancel(row['id'], 'other')
        self.assertEqual(self.journal.rows()[0]['state'], 'scheduled')
        self.journal.cancel(row['id'], 'g')
        self.now += timedelta(minutes=1)
        self.assertIsNone(self.journal.claim_due('timer'))

    def test_concurrent_cancel_claim_one_winner(self):
        row = self.add()
        self.now += timedelta(minutes=30)
        def cancel():
            try:
                self.journal.cancel(row['id'], 'G')
                return 'cancelled'
            except schedule.ScheduleError:
                return 'lost'
        def claim():
            return 'attempt' if self.journal.claim_due('timer') else 'lost'
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(cancel), pool.submit(claim)
            outcomes = [a.result(), b.result()]
        self.assertIn(outcomes, [['cancelled', 'lost'], ['lost', 'attempt']])
        self.assertIn(self.journal.rows()[0]['state'], ('attempt', 'cancelled'))

    def test_callback_crash_consumes(self):
        self.add()
        self.now += timedelta(hours=1)
        def fail(_):
            raise RuntimeError('synthetic crash')
        with self.assertRaises(RuntimeError):
            self.journal.run_due('timer', fail)
        self.assertIsNone(self.journal.claim_due('timer'))

    def test_attestation_requires_exact_matching_and_attempt(self):
        row = self.add()
        evidence = {'kind': 'gateway', 'schedule_id': row['id']}
        match = lambda ob, r: ob == {'state': 'approved', 'queue_id': r['queue_id'], 'revision': r['revision'], 'fingerprint': r['fingerprint']}
        exact = {'state': 'approved', 'queue_id': 'q1', 'revision': 3, 'fingerprint': 'a' * 64}
        with self.assertRaises(outbox.OutboxError):
            self.journal.attest(exact, evidence, match)
        self.now += timedelta(minutes=30)
        self.journal.claim_due('timer')
        self.assertEqual(self.journal.attest(exact, evidence, match), 'G')
        with self.assertRaises(outbox.OutboxError):
            self.journal.attest({**exact, 'revision': 4}, evidence, match)
        with self.assertRaises(outbox.OutboxError):
            self.journal.attest(exact, {**evidence, 'extra': 1}, match)
        self.now -= timedelta(minutes=1)
        with self.assertRaises(outbox.OutboxError):
            self.journal.attest(exact, evidence, match)

    def test_invalid_inputs_and_unsafe_or_corrupt_store_refused(self):
        for revision in (True, 0, '3'):
            with self.assertRaises(schedule.ScheduleError):
                self.journal.schedule('q', revision, 'a' * 64, 'G', self.provenance(), 'c' * 64, clicked_at=self.now)
        self.add()
        path = self.root / 'approvals' / schedule.FILE
        os.chmod(path, 0o644)
        with self.assertRaises(schedule.ScheduleError):
            self.journal.rows()
        os.chmod(path, 0o600)
        with path.open('ab') as f:
            f.write(b'{bad')
        with self.assertRaises(schedule.ScheduleError):
            self.journal.claim_due('timer')

    def test_symlink_refused(self):
        (self.root / 'approvals' / schedule.FILE).symlink_to('elsewhere')
        with self.assertRaises(schedule.ScheduleError):
            self.add()

    def test_unbound_provenance_refused(self):
        for proof in (None, {}, {**self.provenance(), 'email': 'other'},
                      {**self.provenance(), 'iat': True}, {**self.provenance(), 'token_sha256': 'bad'}):
            with self.assertRaises(schedule.ScheduleError):
                self.journal.schedule('q', 1, 'a' * 64, 'G', proof, 'c' * 64, clicked_at=self.now)

    def test_missing_recipient_binding_refused(self):
        for digest in (None, '', 'a' * 63, 'not-a-digest'):
            with self.subTest(digest=digest), self.assertRaises(schedule.ScheduleError):
                self.journal.schedule('q', 1, 'a' * 64, 'G', self.provenance(), digest, clicked_at=self.now)

    def test_due_time_uses_click_not_later_apply(self):
        clicked = self.now
        self.now += timedelta(minutes=12)
        row = self.journal.schedule('q', 1, 'a' * 64, 'G', self.provenance(), 'c' * 64, clicked_at=clicked)
        self.assertEqual(row['send_after'], '2026-12-10T00:30:00.000000Z')
        self.now += timedelta(minutes=18)
        self.assertEqual(self.journal.claim_due('timer')['id'], row['id'])

    def test_expired_or_future_click_cannot_create_schedule(self):
        for clicked in (self.now - timedelta(minutes=30), self.now + timedelta(seconds=1), None):
            with self.subTest(clicked=clicked), self.assertRaises(schedule.ScheduleError):
                self.journal.schedule('q', 1, 'a' * 64, 'G', self.provenance(), 'c' * 64, clicked_at=clicked)
        self.assertEqual(self.journal.rows(), [])

    def test_outbox_gateway_with_fake_transport(self):
        scheduled = self.add()
        self.now += timedelta(minutes=30)
        self.journal.claim_due('timer')
        draft = outbox.RequestDraft('request', 'agency', 3, 'email', 'subject', 'body',
                                    'to@example.test', 'from@example.test')
        def matches(row, decision):
            return (row['draft_json'] == draft.to_json() and decision['queue_id'] == 'q1'
                    and decision['revision'] == 3 and decision['fingerprint'] == 'a' * 64)
        def attest(row, evidence):
            return self.journal.attest(row, evidence, matches)
        box = outbox.Outbox(self.root / 'box' / 'outbox.sqlite', attestor=attest,
                            clock=lambda: self.now.isoformat().replace('+00:00', 'Z'))
        self.addCleanup(box.close)
        row = box.propose(draft)
        evidence = {'kind': 'gateway', 'schedule_id': scheduled['id']}
        box.approve(row['idempotency_key'], evidence)
        calls = []
        def fake_transport(value):
            calls.append(value)
            return outbox.ProviderReceipt('email', 'synthetic')
        sent = box.send(row['idempotency_key'], fake_transport)
        self.assertEqual(sent['state'], 'sent')
        self.assertEqual(len(calls), 1)
        box.send(row['idempotency_key'], fake_transport)
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
