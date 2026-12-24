"""Synthetic switch readback: both renderers bind every ordered table cell."""
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'deploy/records-runtime'))
from upgrade_host import golive_tables
from campaign_tool.records import console_page_golive, golive_ledger


def pages():
    rows = golive_ledger.build([], [], datetime(2026, 11, 24, tzinfo=timezone.utc))
    tables = ''.join(console_page_golive._table(title, [r for r in rows if r['pipeline'] == pipeline])
                     for title, pipeline in (('Pipeline stages', True), ('Console stages', False)))
    old = re.sub(r'<table class="golive-table" role="table" aria-labelledby="[^"]+">',
                 '<table style="min-width:48rem">', tables)
    old = re.sub(r'<caption id="[^"]+">', '<caption>', old)
    old = old.replace(' role="rowgroup"', '').replace(' role="row"', '')
    old = old.replace(' role="columnheader"', '').replace(' role="cell"', '')
    old = re.sub(r' data-label="[^"]+"', '', old)
    prefix = '<html><body><main><p role="status">' + golive_ledger._summary(rows) + '</p>'
    return [(prefix + table + '</main></body></html>').encode() for table in (old, tables)]


class SwitchTablesTest(unittest.TestCase):
    def test_renderer_attributes_do_not_change_fingerprint(self):
        old, new = pages()
        self.assertEqual(golive_tables(old), golive_tables(new))

    def test_older_engine_row_8_is_left_out(self):
        old, new = pages()
        live, total = map(int, re.search(rb'(\d+) of (\d+) pipeline', old).groups())
        for state, counted in ((b'LIVE', 1), (b'GATED', 0)):
            row = b''.join(b'<td>' + cell + b'</td>'
                           for cell in (b'8', b'Digest gates', b'yes', b'yes', b'yes', state, b'-'))
            before = old.replace(b'%d of %d pipeline' % (live, total), b'%d of %d pipeline' % (live + counted, total + 1))
            before = before.replace(b'<tr><td>9</td>', b'<tr>' + row + b'</tr><tr><td>9</td>')
            with self.subTest(state=state):
                self.assertEqual(golive_tables(before), golive_tables(new))
                for broken in (before.replace(b'<td>8</td>', b'<td>99</td>'),
                               before.replace(b'<tr>' + row + b'</tr>', (b'<tr>' + row + b'</tr>') * 2),
                               old.replace(b'<tr><td>9</td>', b'<tr>' + row + b'</tr><tr><td>9</td>')):
                    with self.assertRaises(ValueError):
                        golive_tables(broken)

    def test_every_cell_and_row_order_is_bound(self):
        old, _ = pages()
        original = golive_tables(old)
        row = re.search(rb'<tbody><tr>(.*?)</tr>', old).group(1)
        cells = re.findall(rb'<td>(.*?)</td>', row)
        self.assertEqual(len(cells), 7)
        for index, cell in enumerate(cells):
            changed_row = b''.join(b'<td>' + value + (b' changed' if i == index else b'') + b'</td>'
                                   for i, value in enumerate(cells))
            changed = old.replace(row, changed_row, 1)
            with self.subTest(cell=index):
                if index in (0, 5):
                    with self.assertRaises(ValueError):
                        golive_tables(changed)
                else:
                    self.assertNotEqual(original, golive_tables(changed))
        body = re.search(rb'<tbody>(.*?)</tbody>', old).group(1)
        rows = re.findall(rb'<tr>.*?</tr>', body)
        swapped = body.replace(rows[0] + rows[1], rows[1] + rows[0], 1)
        self.assertNotEqual(original, golive_tables(old.replace(body, swapped, 1)))

    def test_incomplete_or_malformed_refused(self):
        old, new = pages()
        row = re.search(rb'<tbody>(<tr>.*?</tr>)', old).group(1)
        for broken in (old.replace(row, b'', 1), old.replace(b'</td>', b'', 1),
                       old.replace(b'</table>', b'', 1), old[:-15],
                       new.replace(b'role="cell"', b'colspan="2"', 1), old + b'<table>'):
            with self.subTest(broken=broken[-40:]), self.assertRaises(ValueError):
                golive_tables(broken)


if __name__ == '__main__':
    unittest.main()