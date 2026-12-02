"""A new empty checkpoint cannot lend its source to older proposals."""
import json
import unittest
from unittest.mock import patch

from campaign_tool.records import console_link_intake as intake


class SourceTest(unittest.TestCase):
    name = '20260101T000000Z-run_fixture'

    def setUp(self):
        names = ('console-model/queue.json', 'run-outputs/run_fixture/CURRENT-REQUEST-REGISTER.json',
                 'run-outputs/run_fixture/outcomes/received-items.json', 'run-outputs/run_fixture/outcomes/unmatched-messages.json')
        self.files = dict.fromkeys(names, 'd' * 64)
        self.batch: dict = dict(schema='deflock-local-link-proposals-v1', source_export=self.name, run_id='run_fixture',
                          proposals=[], counts={'pending_already_proposed': 44}, source_file_hashes=self.files.copy())
        link = patch.object(intake.os, 'readlink', return_value='exports/' + self.name)
        self.link = link.start()
        self.addCleanup(link.stop)
        pin = intake.cs.Pin('unused', 'run_fixture', '0' * 16, self.name, 'unused')
        sealed = patch.object(intake.cs.Pinner, 'historical_sealed', return_value=(pin, json.dumps({'files': self.files}).encode()))
        sealed.start()
        self.addCleanup(sealed.stop)

    def receipt(self):
        return intake.source_receipt(self.batch, 'unused')

    def test_no_rows_inherited(self):
        self.assertEqual(self.receipt()['rows_in_this_file'], 0)
        self.batch['proposals'].append({})
        self.assertEqual(self.receipt()['rows_in_this_file'], 1)

    def test_wrong_missing_or_substituted_pin(self):
        for broken in ['d' * 61, 'a' * 64, None]:
            with self.subTest(broken=broken), self.assertRaisesRegex(intake.IntakeError, 'INPUTS_CHANGED'):
                self.batch['source_file_hashes']['console-model/queue.json'] = broken
                self.receipt()
        self.batch['source_file_hashes'].pop('console-model/queue.json')
        self.batch['source_file_hashes']['different'] = 'd' * 64
        with self.assertRaisesRegex(intake.IntakeError, 'INPUTS_CHANGED'):
            self.receipt()

    def test_stale_at_open_or_during_validation(self):
        for values, code in [(['exports/old'], 'STALE_BATCH'), (['exports/' + self.name, 'exports/new'], 'EXPORT_CHANGED')]:
            self.link.side_effect = values
            with self.assertRaisesRegex(intake.IntakeError, code):
                self.receipt()
