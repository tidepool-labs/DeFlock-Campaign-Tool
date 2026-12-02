"""Stage 8: historic done totals must not hide blocked work or qualify alone."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from campaign_tool.records import rehearse_digest_gates as driver, rehearsal_receipt


class DigestGatesRehearsalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()

    def test_full_stage_only(self):
        result = driver.run(self.root)
        now = datetime.now(timezone.utc)
        for steps, module, want in [(result['steps'], 'rehearse_digest_gates', True),
                                    (result['steps'][:-1], 'rehearse_digest_gates', False),
                                    (result['steps'], 'rehearse_catalog', False)]:
            with self.subTest(module=module, n=len(steps)):
                receipt = rehearsal_receipt.build(module, dict(result, steps=steps), self.root, now, now, 'a'*40)
                self.assertEqual(receipt['qualified'], want)

    def test_only_current_bound_production_transition_is_counted(self):
        # Replayed events, mismatched receipts/subjects and test-only validators
        # must not turn a nonzero historical inventory into a completion.
        import sqlite3
        from contextlib import closing
        from types import SimpleNamespace
        project = self.root / 'project'
        processing = project / 'processing-v1'
        processing.mkdir(parents=True)
        rid = 'run_20260101T000000Z_01234567'
        args = SimpleNamespace(project=project, run_id=rid)
        with closing(sqlite3.connect(processing / 'ledger.sqlite')) as db:
            db.executescript('''
              CREATE TABLE proposals(id);
              CREATE TABLE stage_state(original_sha256,stage,status,receipt_sha256,run_id);
              CREATE TABLE stage_events(sequence,original_sha256,stage,status,receipt_sha256,run_id);
              CREATE TABLE stage_transitions(event_sequence,subject_sha256,stage,status,receipt_sha256,run_id,validator_id);
              CREATE TABLE stage_validation_authority(receipt_sha256,run_id,validator_id,test_only);
              CREATE TABLE receipts(sha256,subject_sha256,stage);
            ''')
            row = ('a'*64,'catalog','done','b'*64,rid)
            db.execute('INSERT INTO stage_state VALUES (?,?,?,?,?)',row)
            db.execute('INSERT INTO stage_events VALUES (1,?,?,?,?,?)',row)
            db.execute("INSERT INTO stage_transitions VALUES (1,?,?,?,?,?,'validator')",row)
            db.execute("INSERT INTO stage_validation_authority VALUES (?,?,'validator',0)",(row[3],rid))
            db.execute('INSERT INTO receipts VALUES (?,?,?)',(row[3],row[0],row[1]))
            db.commit()
            result, rc = driver.run_stages.stage_digest_gates(args)
            self.assertEqual((rc,result['gate_event_run'],result['outcomes']),
                             (0,rid,[{'code':'GATE_COMPLETED_THIS_RUN','count':1}]))
            self._check_report_handoff(result, rid)
            for table, col, value in [('stage_events','run_id','prior'),('receipts','subject_sha256','other'),
                                      ('stage_events','receipt_sha256','different'),('stage_events','status','pending'),
                                      ('stage_validation_authority','test_only',1),('stage_transitions','event_sequence',2)]:
                with self.subTest(table=table, col=col):
                    db.execute(f'UPDATE {table} SET {col}=?', (value,))
                    self.assertEqual(driver.run_stages._gate_completions(db, rid), 0)
                    db.rollback()
            self.assertEqual(driver.run_stages._gate_completions(db, rid[:-1]+'9'), 0)

    def _check_report_handoff(self, result, rid):
        import json
        import time
        from campaign_tool.records import golive_ledger, run_orchestrator as orch
        # Only the child process is replaced. Exercise its real JSON parser,
        # report validator and proof reader, including a replay on a different run.
        parsed = orch.parse_stage_result(json.dumps(result).encode(), orch.load_stage_result_schema())
        self.assertEqual(parsed, result)
        assert parsed is not None
        config = dict(target='fixture', stages=[dict(name=n, enabled=n=='digest_gates', argv=['unused'],
                                                     timeout_seconds=5) for n in orch.WORK_STAGES])
        for invocation in [rid, rid[:-1]+'9']:
            report = self.root / 'synthetic-report.json'
            with patch.object(orch, 'run_stage', return_value=('ok', parsed['counts'], None, parsed, 0)):
                self.assertEqual(orch.execute(config, invocation, 'manual', orch.utc_now(), time.time()+10,
                                              report, self.root, env={}), 0)
            proof = golive_ledger._report_proofs([json.loads(report.read_text())])
            self.assertEqual(proof['8'], rid if invocation == rid else None)

    def test_dropped_blocked_receipt_refused(self):
        original = driver.run_stages.stage_digest_gates
        def omit(args):
            row, rc = original(args)
            row.pop('needs_g', None)
            return row, rc
        with patch.object(driver.run_stages, 'stage_digest_gates', omit):
            result = driver.run(self.root)
        self.assertEqual(result['codes'], ['GATE_OBSERVATION_MISMATCH'])
        self.assertEqual(result['steps'][-1]['name'], 'blocked_work_visible')
