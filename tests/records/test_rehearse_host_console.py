"""A1 is a readback of the selected board, not just a listening socket."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from campaign_tool.records import rehearse_host_console as driver, rehearsal_receipt


class HostConsoleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()

    def test_stage_specific_complete_receipt(self):
        result = driver.run(self.root)
        self.assertEqual(result['codes'], [])
        steps = result['steps']
        out, = next(s for s in steps if s['name'] == 'selected_board')['outputs']
        raw = (self.root / out['path']).read_bytes()
        self.assertEqual(out['sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(json.loads(raw)['run_id'], driver._RUN_ID)
        clock = datetime.now(timezone.utc)
        for name, subset, ok in [('rehearse_host_console', steps, True),
                                 ('rehearse_host_console', steps[:-1], False), ('rehearse_console', steps, False)]:
            with self.subTest(module=name, steps=len(subset)):
                receipt = rehearsal_receipt.build(name, dict(result, steps=subset), self.root, clock, clock, 'a'*40)
                self.assertEqual(receipt['qualified'], ok)

    def test_unrelated_ok_page_and_non_ok_status_do_not_count(self):
        for i, response in enumerate([(200, b'<h1>Login</h1>'), (503, f'<p>Run {driver._RUN_ID}.'.encode())]):
            dest = self.root / str(i)
            dest.mkdir(mode=0o700)
            with patch.object(driver, '_board', return_value=response):
                self.assertEqual(driver.run(dest)['codes'], ['HOST_BOARD_MISMATCH'])
            self.assertFalse((dest / 'host-board.json').exists())
