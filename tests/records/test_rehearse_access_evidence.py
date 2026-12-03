"""A4 must preserve the anonymous-only limit and actually reject an exposed board."""
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from campaign_tool.records import rehearse_access_evidence as driver, rehearsal_receipt


class AccessEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()

    def test_only_complete_offline_receipt_qualifies(self):
        with patch.object(driver.edge, '_connect', side_effect=AssertionError('network not permitted')):
            result = driver.run(self.root)
        self.assertEqual(result['codes'], [])
        steps = result['steps']
        out, = steps[-1]['outputs']
        self.assertIs(json.loads((self.root / out['path']).read_bytes())['phone_checked'], False)
        clock = datetime.now(timezone.utc)
        for name, subset, ok in [('rehearse_access_evidence', steps, True), ('rehearse_access_evidence', steps[:-1], False),
                                 ('rehearse_console', steps, False)]:
            receipt = rehearsal_receipt.build(name, dict(result, steps=subset), self.root, clock, clock, 'a'*40)
            self.assertEqual(receipt['qualified'], ok)

    def test_adapter_losing_anonymous_only_limit_refused(self):
        with patch.object(driver.adapter, 'records', return_value=dict(stage='A4', result='pass', codes=[])):
            self.assertEqual(driver.run(self.root)['codes'], ['ANONYMOUS_SCOPE_LOST'])

    def test_missing_exposure_control_refused(self):
        with patch.object(driver, '_interpret', return_value=dict(stage='A4', result='pass', codes=[driver.adapter.ANONYMOUS_ONLY])):
            self.assertEqual(driver.run(self.root)['codes'], ['EXPOSURE_NOT_DETECTED'])
