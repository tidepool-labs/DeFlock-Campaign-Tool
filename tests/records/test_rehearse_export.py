"""A2 must certify the snapshot consumed, not just a successful build."""
from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from campaign_tool.records import rehearse_export as driver, rehearsal_receipt


class ExportRehearsalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()

    def test_complete_receipt_only(self):
        result = driver.run(self.root)
        now = datetime.now(timezone.utc)
        for module, steps, expected in [("rehearse_export", result['steps'], True),
                                        ("rehearse_export", result['steps'][:-1], False),
                                        ("rehearse_console", result['steps'], False)]:
            with self.subTest(module=module, count=len(steps)):
                receipt = rehearsal_receipt.build(module, dict(result, steps=steps), self.root, now, now, 'a'*40)
                self.assertEqual(receipt['qualified'], expected)

    def test_writable_or_wrong_bytes_not_proof(self):
        # A successful import alone could hide a writable or mismatched model file.
        build = driver._build_export
        for label, code in [('mode', 'EXPORT_NOT_SEALED'), ('content', 'EXPORT_FILES_MISMATCH')]:
            dest = self.root / label
            dest.mkdir(mode=0o700)
            def faulty(sandbox):
                root, manifest = build(sandbox)
                model = manifest.parent / 'console-model' / 'queue.json'
                model.chmod(0o600)
                if label == 'content':
                    model.write_bytes(b'{}')
                    model.chmod(0o400)
                return root, manifest
            with patch.object(driver, '_build_export', faulty):
                self.assertEqual(driver.run(dest)['codes'], [code])
