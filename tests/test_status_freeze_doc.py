"""docs/STATUS.md: the live records engine stays named, and the removed hosted version is named once as removed, never offered."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADING = '## Hosted version: removed (G 2026-12-21)'
TAG = '`archive-hosted-version-1221`'
RETIRED = ('Organizer entry screen', 'Hosted path', 'Hosted send path', 'deploy scheduled', 'Offline-only, frozen',
           'No new features until a deploy is scheduled')


def section(text, heading):
    parts = text.split(heading + '\n')
    if len(parts) != 2:
        raise AssertionError(f'expected exactly one section: {heading}')
    return parts[1].split('\n## ', 1)[0]


def check_status(text):
    live = section(text, '## Live')
    for row in ('Records engine run', 'Records stages'):
        if row not in live:
            raise AssertionError(f'missing live records-engine row: {row}')
    removed = section(text, HEADING)
    for phrase in ('never switched on', 'removed on 2026-12-21', TAG):
        if phrase not in removed:
            raise AssertionError(f'missing removal statement: {phrase}')
    if 'Records engine run' in removed or '|' in removed:
        raise AssertionError('the removed section holds a status row')
    for old in RETIRED:
        if old in text:
            raise AssertionError(f'retired text remains: {old}')
    # Nothing outside the removal section may speak of the hosted parts as if they were here.
    rest = text.replace(removed, '')
    found = re.search(r'\bWorkers?\b|setup wizard|organizer workspace|`workers/|`runner/', rest)
    if found:
        raise AssertionError(f'hosted part offered outside the removal section: {found.group(0)}')


class StatusFreezeDocTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (ROOT / 'docs/STATUS.md').read_text(encoding='utf-8')

    def test_status_is_true(self):
        check_status(self.text)

    def test_live_records_rows_are_protected(self):
        for old, new in (('## Live\n', '## Former records\n'), ('Records engine run', 'Records'), ('Records stages', 'Stages')):
            with self.subTest(old=old), self.assertRaisesRegex(AssertionError, 'Live|live records-engine'):
                check_status(self.text.replace(old, new))

    def test_removal_statement_is_held(self):
        for old in (HEADING, 'never switched on', 'removed on 2026-12-21', TAG):
            with self.subTest(old=old), self.assertRaises(AssertionError):
                check_status(self.text.replace(old, 'x'))

    def test_a_new_hosted_promise_fails(self):
        for claim in ('The Workers are deployed.', 'Open the setup wizard.', 'See `runner/loop.py`.', '## Hosted path'):
            with self.subTest(claim=claim), self.assertRaisesRegex(AssertionError, 'hosted part offered|retired text'):
                check_status(self.text.replace('## Planned / not started\n', '## Planned / not started\n\n' + claim + '\n'))

    def test_readme_says_once_where_it_went(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertEqual((readme.count('hosted version'), readme.count(TAG)), (1, 1))


if __name__ == '__main__':
    unittest.main()
