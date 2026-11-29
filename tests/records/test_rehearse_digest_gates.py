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
