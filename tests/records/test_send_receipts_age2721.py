"""Host claim replay and crash-safe, at-most-once fake SMTP callback."""
import concurrent.futures
import contextlib
import fcntl
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from campaign_tool.records import console_journal as journal, host_send_claim as host, send_receipts

class ClaimedSendReceiptsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / 'approvals').mkdir(mode=0o700)
        self.host = self.root / 'host'
        self.host.mkdir(mode=0o700)
        self.pin = SimpleNamespace(source_project_id='synthetic', run_id='r', name='n')
        self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.ident = host.schedule(str(self.host), self.pin, {'id': 'q1', 'status': 'pending', 'revision': 1},
                                   'owner@example.invalid', 'synthetic draft', 'a' * 64, 'b' * 64,
                                   {'sub': 'synthetic', 'email': 'owner@example.invalid',
                                    'iat': 1, 'token_sha256': 'c' * 64}, self.now, self.now)
        self.sent = []

    def tick(self, callback=None):
        return send_receipts.consume(self.project, journal.read(str(self.host)), self.pin,
                                     callback or self.mailer, clock=lambda: self.now)

    def mailer(self, schedule):
        self.sent.append(schedule['entry_id'])
        return {'state': 'sent', 'message_id': '<synthetic@example.invalid>'}

    def claim(self):
        self.now += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, self.ident, self.now)

    def test_unclaimed_and_cancelled_never_call_mailer(self):
        self.assertEqual(self.tick(), {})
        host.cancel(str(self.host), self.pin, self.ident, 'owner@example.invalid')
        self.assertEqual(self.tick(), {})
        self.assertEqual(self.sent, [])

    def test_claim_replayed_after_host_crash_and_repeated_ticks(self):
        self.claim()
        result = self.tick()
        self.assertEqual(result[self.ident]['state'], 'sent')
        self.assertEqual(result[self.ident]['message_id'], '<synthetic@example.invalid>')
        self.tick()
        self.assertEqual(self.sent, [self.ident])

    def test_claimed_snapshot_stream_replays_without_duplicate_send(self):
        self.now += timedelta(minutes=30)
        for _ in range(2):
            raw = host.claim_and_snapshot(str(self.host), self.pin, self.now)
            result = send_receipts.consume(self.project, journal.parse(raw), self.pin,
                                           self.mailer, clock=lambda: self.now)
            self.assertEqual(result[self.ident]['state'], 'sent')
        self.assertEqual(self.sent, [self.ident])

    def test_activation_boundary_excludes_old_claim_on_receipt_replay(self):
        self.claim()
        boundary = host.activation_boundary(journal.read(str(self.host)), self.pin)
        new = host.schedule(str(self.host), self.pin, {'id': 'q2', 'status': 'pending', 'revision': 1},
                            'owner@example.invalid', 'new synthetic draft', 'a' * 64, 'b' * 64,
                            {'sub': 'synthetic', 'email': 'owner@example.invalid',
                             'iat': 1, 'token_sha256': 'c' * 64}, self.now, self.now)
        self.now += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, new, self.now, boundary=boundary)
        entries = journal.read(str(self.host))
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            send_receipts.consume(self.project, entries, self.pin, self.mailer,
                                  boundary=dict(boundary, count=999), clock=lambda: self.now)
        for _ in range(2):
            result = send_receipts.consume(self.project, entries, self.pin, self.mailer,
                                           boundary=boundary, clock=lambda: self.now)
        self.assertEqual(self.sent, [new])
        self.assertNotIn(self.ident, result)
        self.assertEqual(result[new]['state'], 'sent')

    def test_crash_after_sending_receipt_is_never_retried(self):
        self.claim()
        def crash(_schedule):
            raise RuntimeError('synthetic crash after receipt')
        with self.assertRaisesRegex(RuntimeError, 'synthetic crash'):
            self.tick(crash)
        self.assertEqual(self.tick()[self.ident]['state'], 'sending')
        self.assertEqual(self.sent, [])

    def test_crash_after_fake_smtp_acceptance_is_not_resent(self):
        self.claim()
        def crash_after_delivery(schedule):
            self.sent.append(schedule['entry_id'])
            raise RuntimeError('synthetic crash after SMTP acceptance')
        with self.assertRaisesRegex(RuntimeError, 'SMTP acceptance'):
            self.tick(crash_after_delivery)
        self.assertEqual(self.tick()[self.ident]['state'], 'sending')
        self.assertEqual(self.sent, [self.ident])

    def test_ambiguous_result_and_bad_message_id_never_retry(self):
        self.claim()
        with self.assertRaises(send_receipts.ReceiptError):
            self.tick(lambda _: {'state': 'sent', 'message_id': 'bad\nheader'})
        self.assertEqual(self.tick()[self.ident]['state'], 'sending')
        self.assertEqual(self.sent, [])

    def test_concurrent_ticks_call_mailer_once(self):
        self.claim()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(self.tick)
            b = pool.submit(self.tick)
            self.assertEqual(a.result()[self.ident]['state'], 'sent')
            self.assertEqual(b.result()[self.ident]['state'], 'sent')
        self.assertEqual(self.sent, [self.ident])

    def test_corrupt_or_partial_receipt_fails_closed(self):
        self.claim()
        (self.project / 'approvals' / send_receipts.FILE).write_bytes(b'{"partial":')
        with self.assertRaisesRegex(send_receipts.ReceiptError, 'invalid_receipts'):
            self.tick()
        self.assertEqual(self.sent, [])

    def test_preflight_refusal_is_before_receipt_and_can_be_retried(self):
        self.claim()
        entries = journal.read(str(self.host))
        def refused(_schedule):
            raise ValueError('not_configured')
        with self.assertRaisesRegex(ValueError, 'not_configured'):
            send_receipts.consume(self.project, entries, self.pin, self.mailer,
                                  clock=lambda: self.now, prepare=refused)
        self.assertFalse((self.project / 'approvals' / send_receipts.FILE).exists())
        self.assertEqual(self.sent, [])
        result = send_receipts.consume(self.project, entries, self.pin, self.mailer,
                                       clock=lambda: self.now,
                                       prepare=lambda schedule: lambda: self.mailer(schedule))
        self.assertEqual(result[self.ident]['state'], 'sent')
        self.assertEqual(self.sent, [self.ident])

    def test_invalid_preflight_never_calls_mailer_or_creates_receipt(self):
        self.claim()
        with self.assertRaisesRegex(send_receipts.ReceiptError, 'invalid_preflight'):
            send_receipts.consume(self.project, journal.read(str(self.host)), self.pin, self.mailer,
                                  clock=lambda: self.now, prepare=lambda _: None)
        self.assertFalse((self.project / 'approvals' / send_receipts.FILE).exists())
        self.assertEqual(self.sent, [])

    def test_terminal_preflight_refusal_is_durable_and_never_retried(self):
        self.claim()
        entries = journal.read(str(self.host))
        def refused(_schedule):
            raise ValueError('changed_since_approval')
        result = send_receipts.consume(
            self.project, entries, self.pin, self.mailer, clock=lambda: self.now,
            prepare=refused, deferred_errors=(ValueError,),
            terminal_refusal=lambda exc: {'reason': str(exc)} if str(exc) == 'changed_since_approval' else None)
        self.assertEqual(result[self.ident]['state'], 'refused')
        self.assertEqual(result[self.ident]['reason'], 'changed_since_approval')
        result = send_receipts.consume(self.project, entries, self.pin, self.mailer,
                                       clock=lambda: self.now,
                                       prepare=lambda schedule: lambda: self.mailer(schedule))
        self.assertEqual(result[self.ident]['state'], 'refused')
        self.assertEqual(self.sent, [])

    def test_read_receipts_reports_refusal_and_fails_closed_on_partial_data(self):
        self.assertEqual(send_receipts.read(self.project), {})
        self.claim()
        def refused(_schedule):
            raise ValueError('unknown')
        send_receipts.consume(
            self.project, journal.read(str(self.host)), self.pin, self.mailer,
            clock=lambda: self.now, prepare=refused, deferred_errors=(ValueError,),
            terminal_refusal=lambda exc: {'reason': 'recipient_unknown', 'address': 'cc@example.invalid'})
        result = send_receipts.read(self.project)
        self.assertEqual(result[self.ident]['state'], 'refused')
        self.assertEqual(result[self.ident]['address'], 'cc@example.invalid')
        with (self.project / 'approvals' / send_receipts.FILE).open('ab') as stream:
            stream.write(b'{"partial":')
        with self.assertRaisesRegex(send_receipts.ReceiptError, 'invalid_receipts'):
            send_receipts.read(self.project)
        self.assertEqual(self.sent, [])

    def test_refusal_export_contains_only_validated_terminal_refusals(self):
        self.claim()
        def refused(_schedule):
            raise ValueError('unknown')
        send_receipts.consume(
            self.project, journal.read(str(self.host)), self.pin, self.mailer,
            clock=lambda: self.now, prepare=refused, deferred_errors=(ValueError,),
            terminal_refusal=lambda _: {'reason': 'recipient_unknown', 'address': 'cc@example.invalid'})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(send_receipts.main(['--project', str(self.project)]), 0)
        values = json.loads(output.getvalue())
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]['schedule_id'], self.ident)
        self.assertEqual(values[0]['address'], 'cc@example.invalid')
        with (self.project / 'approvals' / send_receipts.FILE).open('ab') as stream:
            stream.write(b'{broken')
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(send_receipts.main(['--project', str(self.project)]), 1)
        self.assertEqual(output.getvalue(), '')

    def test_reader_waits_for_sender_receipt_lock(self):
        send_receipts.read(self.project)
        fd = os.open(self.project / 'approvals' / send_receipts.LOCK, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(send_receipts.read, self.project)
                try:
                    with self.assertRaises(concurrent.futures.TimeoutError):
                        future.result(timeout=0.1)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                self.assertEqual(future.result(timeout=5), {})
        finally:
            os.close(fd)

    def test_unknown_recipient_receipt_preserves_valid_address_and_rejects_bad_payload(self):
        self.claim()
        entries = journal.read(str(self.host))
        def refused(_schedule):
            raise ValueError('unknown')
        for payload in ({'reason': 'recipient_unknown', 'address': 'bad\nheader'},
                        {'reason': 'changed_since_approval', 'state': 'sent'}):
            with self.assertRaises(send_receipts.ReceiptError):
                send_receipts.consume(self.project, entries, self.pin, self.mailer, clock=lambda: self.now,
                                      prepare=refused, deferred_errors=(ValueError,),
                                      terminal_refusal=lambda exc: payload)
        result = send_receipts.consume(self.project, entries, self.pin, self.mailer, clock=lambda: self.now,
                                       prepare=refused, deferred_errors=(ValueError,),
                                       terminal_refusal=lambda exc: {'reason': 'recipient_unknown',
                                                                     'address': 'cc@example.invalid'})
        self.assertEqual(result[self.ident]['address'], 'cc@example.invalid')
        self.assertEqual(result[self.ident]['state'], 'refused')
        self.assertEqual(self.sent, [])

    def test_refused_preflight_does_not_starve_another_claim(self):
        other = host.schedule(str(self.host), self.pin, {'id': 'q2', 'status': 'pending', 'revision': 1},
                              'owner@example.invalid', 'another synthetic draft', 'd' * 64, 'b' * 64,
                              {'sub': 'synthetic', 'email': 'owner@example.invalid',
                               'iat': 1, 'token_sha256': 'c' * 64}, self.now, self.now)
        self.claim()
        host.claim(str(self.host), self.pin, other, self.now)
        entries = journal.read(str(self.host))

        def prepare(schedule):
            if schedule['entry_id'] == self.ident:
                raise ValueError('draft_changed')
            return lambda: self.mailer(schedule)

        with self.assertRaisesRegex(ValueError, 'draft_changed'):
            send_receipts.consume(self.project, entries, self.pin, self.mailer,
                                  clock=lambda: self.now, prepare=prepare,
                                  deferred_errors=(ValueError,))
        self.assertEqual(self.sent, [other])
        result = send_receipts.consume(self.project, entries, self.pin, self.mailer,
                                       clock=lambda: self.now,
                                       prepare=lambda schedule: lambda: self.mailer(schedule),
                                       deferred_errors=(ValueError,))
        self.assertEqual(result[other]['state'], 'sent')
        self.assertEqual(result[self.ident]['state'], 'sent')
        self.assertEqual(self.sent, [other, self.ident])


if __name__ == '__main__':
    unittest.main()
