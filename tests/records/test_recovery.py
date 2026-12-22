"""Synthetic recovery acceptance; no network, host services or publication."""
import hashlib
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from campaign_tool.records.recovery import backup as b
from contextlib import closing


class RecoveryFixtures(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        for name in ('socket','getaddrinfo'):
            guard=patch.object(socket,name,side_effect=AssertionError('network forbidden'))
            guard.start();self.addCleanup(guard.stop)
        self.source=self.root/'source';self.source.mkdir(mode=0o700)
        self.entries=[]
        for category,name,raw in [('originals','original.txt',b'synthetic agency record'),('rules','rule.json',b'{"synthetic":true}'),('receipts','review.json',b'{"review":"synthetic fixture, not substantive review"}')]:
            file=self.source/name;file.write_bytes(raw)
            self.entries.append(dict(category=category,name=name,source=file))
        self.database=self.source/'ledger.sqlite'
        with closing(sqlite3.connect(self.database)) as c, c:
            c.execute('CREATE TABLE originals(sha256 TEXT, status TEXT)')
            c.execute('INSERT INTO originals VALUES(?,?)',(hashlib.sha256(b'synthetic agency record').hexdigest(),'pending'))
        self.entries.append(dict(category='ledger',name='ledger.sqlite',source=self.database))
    def backup(self):
        result=b.backup(self.root/'backup',self.entries)
        return result
    def restore(self,result):
        return b.restore(self.root/'backup',self.root/'restored',manifest_sha256=result['manifest_sha256'])


class BackupTests(RecoveryFixtures):
    def test_exact_selected_backup_restore(self):
        result=self.backup();receipt=self.restore(result)
        self.assertEqual(result['files'],4)
        self.assertEqual(receipt['hash_reconciliation'],'exact')
        self.assertEqual((self.root/'restored/originals/original.txt').read_bytes(),b'synthetic agency record')
        with closing(sqlite3.connect(self.root/'restored/ledger/ledger.sqlite')) as c, c:
            self.assertEqual(c.execute('SELECT status FROM originals').fetchone()[0],'pending')
        self.assertEqual(receipt['sends'],0);self.assertEqual(receipt['deployments'],0)
        self.assertEqual(receipt['scope'],'explicit_selected_files')

    def test_wal_transaction_included(self):
        live=sqlite3.connect(self.database)
        try:
            live.execute('PRAGMA journal_mode=WAL')
            live.execute('INSERT INTO originals VALUES(?,?)',('synthetic-wal-row','pending'));live.commit()
            result=self.backup();self.restore(result)
            with closing(sqlite3.connect(self.root/'restored/ledger/ledger.sqlite')) as c, c:
                self.assertEqual(c.execute('SELECT count(*) FROM originals').fetchone()[0],2)
        finally:live.close()

    def test_missing_file_no_complete_restore_receipt(self):
        result=self.backup();(self.root/'backup/rules/rule.json').unlink()
        with self.assertRaises(OSError):self.restore(result)
        self.assertFalse((self.root/'restored/RESTORE-RECEIPT.json').exists())

    def test_tampered_file_fails_exact_hash(self):
        result=self.backup();path=self.root/'backup/originals/original.txt';path.chmod(0o600);path.write_bytes(b'tampered')
        with self.assertRaisesRegex(b.RecoveryError,'hash_or_size'):self.restore(result)
        self.assertFalse((self.root/'restored/RESTORE-RECEIPT.json').exists())

    def test_tampered_manifest_fails_trusted_anchor(self):
        result=self.backup();path=self.root/'backup/manifest.json';path.chmod(0o600);path.write_bytes(b'{}')
        with self.assertRaisesRegex(b.RecoveryError,'manifest_hash'):self.restore(result)
        self.assertFalse((self.root/'restored').exists())

    def test_source_symlink_rejected(self):
        link=self.source/'link';link.symlink_to(self.source/'original.txt')
        self.entries[0]['source']=link
        with self.assertRaises(OSError):self.backup()
        self.assertFalse((self.root/'backup/manifest.json').exists())

    def test_ancestor_symlink_rejected(self):
        link=self.root/'linked';link.symlink_to(self.source,target_is_directory=True)
        self.entries[0]['source']=link/'original.txt'
        with self.assertRaises(OSError):self.backup()

    def test_restore_member_symlink_rejected(self):
        result=self.backup();path=self.root/'backup/receipts/review.json';path.unlink();path.symlink_to(self.source/'review.json')
        with self.assertRaises(OSError):self.restore(result)

    def test_existing_destination_never_overwritten(self):
        result=self.backup();self.restore(result)
        with self.assertRaises(FileExistsError):self.restore(result)
        self.assertEqual((self.root/'restored/originals/original.txt').read_bytes(),b'synthetic agency record')

    def test_isolation_and_traversal(self):
        result=self.backup()
        with self.assertRaisesRegex(b.RecoveryError,'isolated'):
            b.restore(self.root/'backup',self.root/'backup/nested',manifest_sha256=result['manifest_sha256'])
        self.entries[0]['name']='../escape'
        with self.assertRaisesRegex(b.RecoveryError,'entry_identity'):b.backup(self.root/'other',self.entries)

    def test_snapshot_failure_leaves_no_complete_manifest(self):
        with patch.object(b.sqlite3,'connect',side_effect=sqlite3.OperationalError('synthetic interrupted backup')):
            with self.assertRaises(sqlite3.Error):self.backup()
        self.assertFalse((self.root/'backup/manifest.json').exists())

    def test_source_change_during_copy_fails(self):
        actual=b.os.read;changed=False
        source=self.source/'original.txt'
        def mutating(fd,size):
            nonlocal changed
            raw=actual(fd,size)
            if raw and not changed:
                changed=True;source.write_bytes(b'changed synthetic record')
            return raw
        with patch.object(b.os,'read',side_effect=mutating):
            with self.assertRaisesRegex(b.RecoveryError,'source_changed'):
                b.copy_exact(source,self.root/'copied.txt')

    def test_bounds_are_explicit(self):
        with patch.object(b,'MAX_FILE',3):
            with self.assertRaisesRegex(b.RecoveryError,'bound'):self.backup()
        self.assertFalse((self.root/'backup/manifest.json').exists())
