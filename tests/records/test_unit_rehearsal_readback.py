"""A rehearsal prerequisite is not a gate, an install, or a live clearance."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from campaign_tool.records import golive_record, unit_rehearsal_readback as reader


class ReadbackTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.evd = self.root / 'rows'
        self.evd.mkdir(mode=0o700)
        self.engine = 'a' * 40
        self.at = datetime(2026, 11, 29, 10, tzinfo=timezone.utc)
        self.since = '2026-11-29T09:59:00Z'
        self.paths = []
        for stage, (module, steps) in reader.DRIVERS.items():
            path = self.root / (module + '.json')
            value = dict(schema='records-rehearsal-v1', engine=self.engine, stages=[stage], module=module,
                         started_at=self.since, finished_at=self.since, manual_steps=[], codes=[],
                         result='pass', qualified=True, qualify_codes=[],
                         steps=[dict(name=n, code='OK', outputs=[dict(path=n, sha256='b' * 64)]) for n in steps])
            path.write_text(json.dumps(value))
            self.paths.append(path)

    def record(self, i):
        row = golive_record.from_rehearsal(self.paths[i], ('3', '18')[i], self.at)
        golive_record.append(row, self.evd)

    def check(self):
        reader.check(self.evd, self.paths[0], self.paths[1], self.engine, self.since, self.at)

    def test_literal_cut_points(self):
        # No fixture pre-seeds the ledger. The fourth cut used to loop on GATED.
        for i in range(2):
            with self.assertRaises(ValueError):
                self.check()
            self.record(i)
        self.check()
        for stage in ('3', '18'):
            gate = golive_record._record(stage, 'gate', True, self.at, None, 'records-golive-gate-v1',
                                         'f' * 64, 's8-units.json', 'operator', [])
            golive_record.append(gate, self.evd)
        before = {p.name: p.read_bytes() for p in self.evd.iterdir()}
        self.check()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.evd.iterdir()})

    def test_older_or_different_proof_cannot_fill_the_slot(self):
        for i in range(2):
            self.record(i)
        self.check()
        for engine, since, at in [('b' * 40, self.since, self.at),
                                  (self.engine, '2026-11-29T10:00:00Z', self.at),
                                  (self.engine, self.since, self.at + timedelta(days=8))]:
            with self.subTest(engine=engine, since=since, at=at), self.assertRaises(ValueError):
                reader.check(self.evd, self.paths[0], self.paths[1], engine, since, at)
        # Even an otherwise equivalent receipt must be the one actually recorded.
        self.paths[1].write_text(self.paths[1].read_text() + '\n')
        with self.assertRaises(ValueError):
            self.check()

    def test_live_arrival_does_not_supersede_either_rehearsal(self):
        for i in range(2):
            self.record(i)
        # S4: partial live capture changes the display, not the rehearsal slot.
        live = golive_record.live_row('3', None, 'records-systemd-v1', 'c' * 64,
                                      'units.json', self.at + timedelta(seconds=1))
        golive_record.append(live, self.evd)
        self.at += timedelta(seconds=2)
        before = {p.name: p.read_bytes() for p in self.evd.iterdir()}
        self.check()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.evd.iterdir()})

    def test_future_row_cannot_confirm_an_otherwise_matching_receipt(self):
        # S7: only the recorder clock is ahead; the source itself is in-window.
        self.record(0)
        future = self.at + timedelta(seconds=1)
        golive_record.append(golive_record.from_rehearsal(self.paths[1], '18', future), self.evd)
        with self.assertRaisesRegex(ValueError, '18: outside attempt'):
            self.check()
        self.at = future
        self.check()

    def test_wrong_driver_or_truncated_steps_even_if_recorded(self):
        self.record(0)
        path = self.paths[1]
        receipt = json.loads(path.read_text())
        for override in ({'module': 'rehearse_arrival'}, {'steps': receipt['steps'][:1]}):
            with self.subTest(override=override):
                path.write_text(json.dumps(dict(receipt, **override)))
                self.record(1)
                with self.assertRaises(ValueError):
                    self.check()
                self.at += timedelta(seconds=1)
