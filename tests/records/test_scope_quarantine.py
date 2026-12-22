"""H1 regressions using the real intake CLI and synthetic schema-producing inputs."""
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from contextlib import closing, redirect_stdout
from unittest import mock

from campaign_tool.records.intake import scope_quarantine
from campaign_tool.records.ledger import store
from campaign_tool.records.run import root_lock

REPO = Path(__file__).resolve().parents[2]
INTAKE_SCRIPT = REPO / 'campaign_tool/records/intake/folder.py'
QUARANTINE_SCRIPT = INTAKE_SCRIPT.with_name('scope_quarantine.py')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def archive(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for name, raw in members.items():
            z.writestr(zipfile.ZipInfo(name, (2024, 1, 1, 0, 0, 0)), raw)
    return buf.getvalue()


class ScopeQuarantineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / 'originals'
        self.root.mkdir()
        self.out = self.base / 'out'
        self.originals = {}

    def add(self, name, raw):
        path = self.root / name
        path.write_bytes(raw)
        self.originals[path] = raw
        return path

    def cli(self, script, *args):
        proc = subprocess.run([sys.executable, '-B', str(script), *map(str, args)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def intake(self):
        self.cli(INTAKE_SCRIPT, 'run', '--root', self.root, '--output', self.out)

    def quarantine(self, *paths):
        result = self.cli(QUARANTINE_SCRIPT, '--output', self.out, *paths)
        for path, raw in self.originals.items():
            self.assertEqual(path.read_bytes(), raw, 'original changed: ' + str(path))
        return json.loads(result.stdout.splitlines()[-1])

    def rows(self, sql, args=()):
        with closing(sqlite3.connect(self.out / 'intake.sqlite')) as db, db:
            return db.execute(sql, args).fetchall()

    def snapshot(self, raw):
        ident = sha(raw)
        derived = self.out / 'derived' / ident
        return {
            'blob': (self.out / 'blobs' / ident).read_bytes(),
            'derived': {str(p.relative_to(derived)): p.read_bytes()
                        for p in derived.rglob('*') if p.is_file()},
            'docs': self.rows('SELECT * FROM docs WHERE sha=?', (ident,)),
            'units': self.rows('SELECT * FROM units WHERE sha=? ORDER BY ordinal', (ident,)),
            'preservations': self.rows('SELECT * FROM preservations WHERE sha=?', (ident,)),
        }

    def assert_retained(self, raw, before):
        ident = sha(raw)
        self.assertTrue((self.out / 'blobs' / ident).is_file(), 'retained blob missing: ' + ident)
        self.assertTrue((self.out / 'derived' / ident).is_dir(), 'retained derived directory missing: ' + ident)
        self.assertEqual(self.snapshot(raw), before)
        self.assertEqual(self.rows('SELECT * FROM scope_exclusions WHERE sha=?', (ident,)), [])
        self.assertFalse((self.out / 'quarantine' / ident).exists())

    def assert_quarantined(self, raw):
        ident = sha(raw)
        self.assertEqual(self.rows('SELECT stage,digest FROM docs WHERE sha=?', (ident,)),
                         [('out_of_scope', None)])
        self.assertEqual(self.rows('SELECT * FROM units WHERE sha=?', (ident,)), [])
        self.assertEqual(self.rows('SELECT * FROM preservations WHERE sha=?', (ident,)), [])
        self.assertTrue(self.rows('SELECT * FROM scope_exclusions WHERE sha=?', (ident,)))
        self.assertFalse((self.out / 'blobs' / ident).exists())
        self.assertFalse((self.out / 'derived' / ident).exists())
        self.assertEqual((self.out / 'quarantine' / ident / 'blob').read_bytes(), raw)
        self.assertTrue((self.out / 'quarantine' / ident / 'derived').is_dir())

    def assert_retained_named(self, result, expected):
        """Named bytes that stay active must be reported, never silently counted as success."""
        report = [dict(path=str(p), sha256=[sha(raw)]) for p, raw in sorted(expected.items())]
        self.assertEqual(result['retained_named_paths'], len(expected))
        self.assertEqual(result['retained_named_hashes'], len({sha(raw) for raw in expected.values()}))
        self.assertEqual(result['retained_named'], report)
        event = json.loads((self.out / 'scope-event.json').read_text())
        self.assertEqual(event['retained_named'], report)
        self.assertEqual(event['retained_named_paths'], len(expected))
        for p, raw in expected.items():
            self.assertEqual(self.rows('SELECT sha,reason FROM scope_exclusions WHERE path=?', (str(p),)),
                             [('', 'unrelated_personal_record_shared_bytes_retained')])
            self.assertEqual(self.rows("SELECT path,sha FROM events WHERE code='named_hash_retained_shared' AND path=?",
                                       (str(p),)), [(str(p), sha(raw))])

    def shared_fixture(self, shared=b'synthetic shared logo'):
        personal_note = b'synthetic personal note'
        contract = b'synthetic agency contract'
        a = archive({'logo.txt': shared, 'note.txt': personal_note})
        b = archive({'logo.txt': shared, 'contract.txt': contract})
        path_a = self.add('personal.zip', a)
        path_b = self.add('records.zip', b)
        self.intake()
        return path_a, path_b, a, b, shared, personal_note, contract

    def test_shared_child_and_unrelated_units_survive_replay_and_inventory(self):
        for shared in (b'synthetic shared logo', b''):
            with self.subTest(shared=shared):
                # Each case needs a fresh intake, not a previous successful receipt.
                if self.originals:
                    self.out = self.base / 'out-empty'
                    self.root = self.base / 'originals-empty'
                    self.root.mkdir()
                    self.originals = {}
                pa, pb, a, b, child, note, contract = self.shared_fixture(shared)
                before = {raw: self.snapshot(raw) for raw in (b, child, contract)}
                result = self.quarantine(pa)
                self.assertEqual(result['quarantined_hashes'], 2)
                self.assert_quarantined(a)
                self.assert_quarantined(note)
                for raw, snap in before.items():
                    self.assert_retained(raw, snap)
                self.assertEqual(self.rows('SELECT parent FROM edges WHERE child=?', (sha(child),)),
                                 [(sha(b),)])
                self.quarantine(pa)
                self.intake()
                for raw, snap in before.items():
                    self.assert_retained(raw, snap)
                queue = [json.loads(line)['sha256'] for line in
                         (self.out / 'all-agency-document-queue.jsonl').read_text().splitlines()]
                self.assertIn(sha(b), queue)
                self.assertNotIn(sha(a), queue)

    def test_all_named_parents_release_shared_child_in_either_order(self):
        pa, pb, a, b, child, note, contract = self.shared_fixture()
        result = self.quarantine(pb, pa)
        self.assertEqual(result['quarantined_hashes'], 5)
        for raw in (a, b, child, note, contract):
            self.assert_quarantined(raw)

    def test_sequential_quarantine_releases_last_parent_shared_child(self):
        pa, pb, a, b, child, note, contract = self.shared_fixture()
        self.quarantine(pa)
        self.assertTrue((self.out / 'blobs' / sha(child)).is_file())
        self.quarantine(pb)
        for raw in (a, b, child, note, contract):
            self.assert_quarantined(raw)

    def test_exclusive_nested_descendants_quarantine_but_shared_subtree_survives(self):
        leaf = b'synthetic nested leaf'
        nested = archive({'leaf.txt': leaf})
        a = archive({'inner.zip': nested, 'exclusive.txt': b'only personal'})
        b = archive({'inner.zip': nested, 'contract.txt': b'only agency'})
        pa = self.add('personal.zip', a)
        pb = self.add('records.zip', b)
        self.intake()
        before = {raw: self.snapshot(raw) for raw in (b, nested, leaf)}
        self.quarantine(pa)
        self.assert_quarantined(a)
        self.assert_quarantined(b'only personal')
        for raw, snap in before.items():
            self.assert_retained(raw, snap)
        self.quarantine(pb)
        for raw in (b, nested, leaf, b'only agency'):
            self.assert_quarantined(raw)

    def test_named_leaf_adds_direct_container_not_unrelated_shared_sibling_parent(self):
        pa, pb, a, b, child, note, contract = self.shared_fixture()
        named = self.add('named-note.txt', note)
        self.intake()
        before = {raw: self.snapshot(raw) for raw in (b, child, contract)}
        self.quarantine(named)
        self.assert_quarantined(a)
        self.assert_quarantined(note)
        for raw, snap in before.items():
            self.assert_retained(raw, snap)

    def test_nested_direct_container_with_outside_parent_is_not_moved_or_hash_excluded(self):
        leaf = b'synthetic named leaf'
        nested = archive({'leaf.txt': leaf, 'sibling.txt': b'synthetic sibling'})
        outer = archive({'nested.zip': nested})
        self.add('outer.zip', outer)
        named = self.add('named-leaf.txt', leaf)
        self.intake()
        before = {raw: self.snapshot(raw) for raw in (outer, nested, leaf, b'synthetic sibling')}
        edges = self.rows('SELECT * FROM edges ORDER BY parent,locator')
        result = self.quarantine(named)
        self.assertEqual(result['quarantined_hashes'], 0)
        for raw, snap in before.items():
            self.assert_retained(raw, snap)
        self.assertEqual(self.rows('SELECT * FROM edges ORDER BY parent,locator'), edges)
        self.assertEqual(self.rows('SELECT sha FROM scope_exclusions WHERE path=?', (str(named),)), [('',)])
        self.assertEqual(json.loads((self.out / 'scope-excluded-hashes.json').read_text()), [])
        self.assert_retained_named(result, {named: leaf})
        self.quarantine(named)
        self.intake()
        self.assert_retained(leaf, before[leaf])

    def test_eml_direct_container_and_exclusive_zip_descendants(self):
        leaf = b'synthetic private attachment'
        nested = archive({'leaf.txt': leaf})
        msg = EmailMessage()
        msg['From'] = 'sender@example.invalid'
        msg['Subject'] = 'synthetic container'
        msg.set_content('synthetic body')
        msg.add_attachment(nested, maintype='application', subtype='zip', filename='nested.zip')
        mail = msg.as_bytes()
        self.add('mail.eml', mail)
        named = self.add('named-archive.zip', nested)
        self.intake()
        result = self.quarantine(named)
        self.assertEqual(result['quarantined_hashes'], 3)
        for raw in (mail, nested, leaf):
            self.assert_quarantined(raw)

    def test_unnamed_top_level_copy_of_container_child_is_not_moved(self):
        # The standalone copy has no container, so it has no edge parent; it is
        # still an in-scope use of the shared bytes and must keep them active.
        note = b'synthetic personal note'
        contract = b'synthetic agency contract also attached in personal archive'
        personal = archive({'note.txt': note, 'contract.txt': contract})
        pa = self.add('personal.zip', personal)
        standalone = self.add('agency-contract.txt', contract)
        self.intake()
        before = self.snapshot(contract)
        result = self.quarantine(pa)
        self.assertEqual(result['quarantined_hashes'], 2)
        self.assertEqual(result['retained_named_paths'], 0)
        self.assert_quarantined(personal)
        self.assert_quarantined(note)
        self.assert_retained(contract, before)
        self.assertEqual(self.rows('SELECT * FROM scope_exclusions WHERE path=?', (str(standalone),)), [])
        self.assertNotIn(sha(contract), json.loads((self.out / 'scope-excluded-hashes.json').read_text()))
        self.intake()
        self.assert_retained(contract, before)
        queue = [json.loads(line)['sha256'] for line in
                 (self.out / 'all-agency-document-queue.jsonl').read_text().splitlines()]
        self.assertIn(sha(contract), queue)
        self.assertNotIn(sha(personal), queue)
        # Naming the last top-level use as well releases the shared bytes.
        self.quarantine(standalone)
        self.assert_quarantined(contract)

    def test_unnamed_top_level_use_protects_nested_descendants(self):
        leaf = b'synthetic nested leaf also kept at top level'
        nested = archive({'leaf.txt': leaf})
        personal = archive({'inner.zip': nested, 'exclusive.txt': b'only personal'})
        pa = self.add('personal.zip', personal)
        self.add('inner-copy.zip', nested)
        self.intake()
        before = {raw: self.snapshot(raw) for raw in (nested, leaf)}
        self.assertEqual(self.quarantine(pa)['quarantined_hashes'], 2)
        self.assert_quarantined(personal)
        self.assert_quarantined(b'only personal')
        for raw, snap in before.items():
            self.assert_retained(raw, snap)

    def test_empty_unknown_and_invalid_paths_do_not_spread(self):
        raw = b'synthetic retained record'
        path = self.add('records.txt', raw)
        self.intake()
        before = self.snapshot(raw)
        missing = self.quarantine(self.root / 'missing.txt')
        self.assertEqual(missing['quarantined_hashes'], 0)
        self.assertEqual((missing['unmatched_paths'], missing['retained_named_paths'], missing['retained_named']), (1, 0, []))
        self.assertEqual(self.rows('SELECT reason FROM scope_exclusions'), [('unrelated_personal_record',)])
        self.assertEqual(self.rows('SELECT path,sha FROM scope_exclusions'), [(str(self.root / 'missing.txt'), '')])
        proc = subprocess.run([sys.executable, '-B', str(QUARANTINE_SCRIPT), '--output', str(self.out),
                               str(path), 'relative.txt'], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('exact absolute source paths required', proc.stderr)
        self.assert_retained(raw, before)
        self.assertEqual(self.rows('SELECT path,sha FROM scope_exclusions'), [(str(self.root / 'missing.txt'), '')])

    MESSAGE = 'acct/INBOX/7/ab12/message.eml'
    ATTACHMENT = 'acct/INBOX/7/ab12/cd34-lease.pdf'
    FILE = {'format': None, 'bytes': 1, 'sha256': sha(b'1')}
    MAIL = {**FILE, 'format': 'eml', 'path': MESSAGE}
    PART = {**FILE, 'part': '2', 'path': ATTACHMENT}
    NATIVE = {'part': '3', 'source_original_sha256': sha(b'1'), 'manifest_path': 'n/native-1', 'streams': [{'path': 'n/stream-1'}]}
    OLDEST = {'complete': True, 'account_id': 'acct', 'folder': 'INBOX', 'uidvalidity': 7, 'uid': 1, 'bytes': 1,
              'original_eml': MAIL, 'attachments': [PART]}
    RECEIPT = {**OLDEST, 'schema': 'mail-wire-receipt-v2', 'native_items': [NATIVE]}

    def run_saves(self, content, meanwhile=lambda: None):
        """What a records run does under its lock: make a missing ledger, keep the receipt, commit the mail row."""
        raw = json.dumps(content).encode()
        receipt = self.out / 'verification-receipts' / sha(raw)
        with root_lock(self.base):
            meanwhile()
            if not (self.base / 'ledger.sqlite').exists():
                store.initialize(self.base / 'ledger.sqlite')
            receipt.parent.mkdir(exist_ok=True)
            receipt.write_bytes(raw)
            receipt.chmod(0o600)
            with closing(sqlite3.connect(self.base / 'ledger.sqlite')) as db, db:
                db.execute('INSERT INTO originals(sha256,bytes,role,scope,preservation_status,provenance_json) '
                           "VALUES(?,1,'mail','in_scope','preserved','{}')", (sha(b'mail' + raw),))
                db.execute("INSERT INTO occurrences VALUES(?,?,'mail','{}',NULL,NULL,'verified_mail_export',?)",
                           (receipt.name, sha(b'mail' + raw), json.dumps({'receipt_sha256': receipt.name})))
        return receipt

    def saved_mail(self):
        """One local file in the intake, one saved message in the ledger beside it."""
        path = self.add('personal.txt', b'synthetic personal note')
        self.intake()
        return path, self.run_saves(self.RECEIPT)

    def tree(self):
        return {str(p.relative_to(self.base)): p.read_bytes() for p in self.base.rglob('*') if p.is_file()}

    def refused(self, *paths):
        before = self.tree()
        proc = subprocess.run([sys.executable, '-B', str(QUARANTINE_SCRIPT), '--output', str(self.out), *map(str, paths)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual((proc.returncode, proc.stdout), (2, ''), proc.stderr)
        self.assertEqual(self.tree(), before)
        for path in paths:
            self.assertNotIn(str(path), proc.stderr)
        return proc.stderr

    def test_saved_message_attachment_and_native_files_refuse_and_change_nothing(self):
        path, _ = self.saved_mail()
        for held in (self.MESSAGE, self.ATTACHMENT, 'n/native-1', 'n/stream-1'):
            for named in (Path('/mail-export') / held, Path('/elsewhere/copy') / held, Path(held)):
                with self.subTest(named=str(named)):
                    self.assertIn('path_held_by_ledger: 1 of 2 named paths belong to saved mail (argument 2)',
                                  self.refused(path, named))

    def test_the_older_kinds_of_receipt_are_read_too(self):
        path = self.add('personal.txt', b'synthetic personal note')
        self.intake()
        for n, more in enumerate(({}, {'schema': 'rfc822-wire-receipt-v1', 'attachments': [{**self.PART, 'kind': 'mime'}]})):
            message = 'acct/INBOX/7/old-%d/message.eml' % n
            self.run_saves({**self.OLDEST, **more, 'original_eml': {**self.MAIL, 'path': message}})
            self.assertIn('path_held_by_ledger', self.refused('/mail-export/' + message))
        self.assertEqual(self.quarantine(path)['quarantined_hashes'], 1)

    def test_other_paths_still_quarantine_beside_a_ledger(self):
        path, _ = self.saved_mail()
        # Same file name in another folder, and a folder name that only ends in the same letters.
        for near in ('/mail-export/acct/INBOX/7/other/message.eml', '/mail-export/xacct/INBOX/7/ab12/message.eml'):
            self.assertEqual(self.quarantine(near)['unmatched_paths'], 1)
        with closing(sqlite3.connect(self.base / 'ledger.sqlite')) as db, db:  # as the old import writes it: no receipt, no path
            db.execute("INSERT INTO occurrences VALUES('m2',?,'mail','{\"uid\": 1}',NULL,NULL,'captured_legacy_mail','{\"projection_id\": \"p\"}')",
                       (sha(b'mail'),))
        self.assertIn('path_held_by_ledger', self.refused(self.MESSAGE))
        proc = self.cli(QUARANTINE_SCRIPT, '--output', self.out, path)
        self.assertEqual(json.loads(proc.stdout.splitlines()[-1])['quarantined_hashes'], 1)
        self.assertIn('note: 1 older mail rows name no receipt; their paths were not compared', proc.stderr)
        self.assert_quarantined(b'synthetic personal note')

    def test_unreadable_or_busy_ledger_refuses(self):
        path, receipt = self.saved_mail()
        (self.base / 'run.lock').unlink()  # where no run has made it yet, a refusal must not make it either
        self.assertIn('path_held_by_ledger', self.refused(self.MESSAGE))
        with closing(sqlite3.connect(self.base / 'ledger.sqlite')) as writer:
            writer.execute("UPDATE occurrences SET source_ref='{\"changed\": 1}'")
            writer.commit()
            self.assertIn('ledger_busy', self.refused(path))
        receipt.write_bytes(b'{')
        self.assertIn('ledger_mail_unreadable', self.refused(path))
        receipt.unlink()
        self.assertIn('ledger_mail_unreadable', self.refused(path))
        (self.base / 'ledger.sqlite').write_bytes(b'not a database, but long enough to be read as one')
        self.assertIn('ledger_mail_unreadable', self.refused(path))

    def each_ledger(self):
        """A new message to name and its receipt: first without a ledger, then beside one that holds other mail."""
        self.add('personal.txt', b'synthetic personal note')
        self.intake()
        for ledger in (False, True):
            message = 'acct/INBOX/7/new-%d/message.eml' % ledger
            if ledger:
                self.run_saves(self.RECEIPT)
            yield ledger, '/mail-export/' + message, {**self.RECEIPT, 'original_eml': {**self.MAIL, 'path': message}}

    def test_command_refuses_while_a_run_is_saving_the_mail(self):
        for ledger, named, content in self.each_ledger():
            with self.subTest(ledger=ledger):
                self.run_saves(content, lambda: self.assertIn('ledger_busy', self.refused(named)))
                self.assertIn('path_held_by_ledger', self.refused(named))

    def test_run_cannot_save_the_mail_until_the_command_has_ended(self):
        report, runs = scope_quarantine.intake.report, []
        for ledger, named, content in self.each_ledger():
            def last_step(*args):
                with ThreadPoolExecutor() as run:
                    runs.append(run.submit(self.run_saves, content).exception())
                return report(*args)
            with self.subTest(ledger=ledger), redirect_stdout(io.StringIO()), \
                    mock.patch.object(scope_quarantine.intake, 'report', last_step):
                scope_quarantine.quarantine(str(self.out), [named])
                self.assertEqual(str(runs.pop()), 'root_locked')

    def test_a_run_between_the_look_and_the_new_lock_refuses(self):
        self.add('personal.txt', b'synthetic personal note')
        self.intake()
        named, link = '/mail-export/' + self.MESSAGE, os.link

        def late(source, target, **kwargs):
            if Path(target).name == 'run.lock':
                self.run_saves(self.RECEIPT)
            return link(source, target, **kwargs)
        with mock.patch.object(os, 'link', late), self.assertRaisesRegex(scope_quarantine.Refused, 'ledger_busy'):
            scope_quarantine.quarantine(str(self.out), [named])
        self.assertEqual([p.name for p in self.base.glob('run.lock*')], ['run.lock'])  # the one of the run
        self.assertIn('path_held_by_ledger', self.refused(named))

    def test_a_failure_around_the_new_lock_file_leaves_nothing(self):
        path, _ = self.saved_mail()
        (self.base / 'run.lock').unlink()
        before, unlink = sorted(self.base.rglob('*')), os.unlink

        def stuck(name, **kwargs):
            if 'run.lock' in str(name):
                raise PermissionError(name)
            return unlink(name, **kwargs)
        with mock.patch.object(os, 'unlink', stuck):
            with mock.patch.object(os, 'link', side_effect=PermissionError), \
                    self.assertRaisesRegex(scope_quarantine.Refused, 'PermissionError.; nothing changed'):
                scope_quarantine.quarantine(str(self.out), [str(path)])
            self.assertEqual(sorted(self.base.rglob('*')), before)
            with redirect_stdout(io.StringIO()):  # and there is no draft whose removal could fail
                scope_quarantine.quarantine(str(self.out), [str(path)])
        self.assert_quarantined(b'synthetic personal note')
        self.assertEqual([p.name for p in self.base.glob('run.lock*')], ['run.lock'])

    def test_without_a_lock_file_nothing_is_read_after_it_is_made(self):
        path, _ = self.saved_mail()
        (self.base / 'run.lock').unlink()
        snapshot, reads = scope_quarantine.snapshot_ro, []

        def once(name):
            reads.append(name)
            if len(reads) > 1:
                raise scope_quarantine.LedgerBusy('a second look could refuse and leave the new lock file behind')
            return snapshot(name)
        with mock.patch.object(scope_quarantine, 'snapshot_ro', once), redirect_stdout(io.StringIO()):
            scope_quarantine.quarantine(str(self.out), [str(path)])
        self.assert_quarantined(b'synthetic personal note')
        self.assertEqual([p.name for p in self.base.glob('run.lock*')], ['run.lock'])

    def test_changed_or_incomplete_receipt_refuses(self):
        _, receipt = self.saved_mail()
        good, named = receipt.read_bytes(), '/mail-export/' + self.MESSAGE
        for changed in (b'{}', b'null', good.replace(b'ab12', b'ab13')):
            with self.subTest(changed=changed):
                receipt.write_bytes(changed)
                self.assertIn('ledger_mail_unreadable', self.refused(named))
        receipt.write_bytes(good)
        # Stored under its own digest, so only what it lacks can stop the command. None takes a part out.
        for part in ({'complete': False}, {'schema': None}, {'schema': 'mail-wire-receipt-v3'}, {'uid': None},
                     {'original_eml': {**self.MAIL, 'path': None}}, {'original_eml': {**self.MAIL, 'path': ''}},
                     {'attachments': None}, {'attachments': [{**self.PART, 'path': None}]}, {'native_items': None},
                     *({'native_items': [{**self.NATIVE, **wrong}]}
                       for wrong in ({'manifest_path': None}, {'streams': None}, {'streams': {}}, {'streams': [{}]}))):
            with self.subTest(part=part):
                broken = self.run_saves({k: v for k, v in {**self.RECEIPT, **part}.items() if v is not None})
                self.assertIn('ledger_mail_unreadable', self.refused('/mail-export/acct/INBOX/7/lost/message.eml'))
                with closing(sqlite3.connect(self.base / 'ledger.sqlite')) as db, db:
                    db.execute('DELETE FROM occurrences WHERE id=?', (broken.name,))

    def test_failed_look_at_the_ledger_refuses_without_its_path(self):
        path, _ = self.saved_mail()
        before, connect = self.tree(), sqlite3.connect
        for late in (False, True):  # the look before the read, and the one after it
            opened = []

            def failing(real):
                def look(name, *args, **kwargs):
                    if 'ledger.sqlite' in str(name) and (opened or not late):
                        raise PermissionError(13, 'Permission denied', str(name))
                    return real(name, *args, **kwargs)
                return look
            with self.subTest(late=late):
                with mock.patch.object(os, 'stat', failing(os.stat)), mock.patch.object(os, 'lstat', failing(os.lstat)), \
                        mock.patch.object(sqlite3, 'connect', lambda *a, **k: opened.append(1) or connect(*a, **k)), \
                        self.assertRaises(scope_quarantine.Refused) as refusal:
                    scope_quarantine.quarantine(str(self.out), [str(path)])
                self.assertNotIn(str(self.base), str(refusal.exception))
                self.assertEqual(self.tree(), before)
        (self.base / 'ledger.sqlite').unlink()
        (self.base / 'ledger.sqlite').symlink_to('ledger.sqlite')  # there, but it cannot be followed
        self.assertNotIn(str(self.base), self.refused(path))
        self.out = self.base / 'originals' / 'mistyped'  # no such folder: no lock file is left beside it
        self.assertNotIn(str(self.base), self.refused(path))


if __name__ == '__main__':
    unittest.main()
