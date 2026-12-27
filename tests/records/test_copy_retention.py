"""Synthetic coverage of the reader snapshot and interrupted-retirement journal."""
import mmap
import os
from pathlib import Path
import re
import stat
import tempfile
import unittest
from unittest import mock

from campaign_tool.records import copy_retention as retention


class CopyRetentionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.copy = self.root / 'old'
        self.copy.mkdir()
        self.member = self.copy / 'member'
        self.member.write_bytes(b'generated')
        self.member.chmod(0o400)
        self.copy.chmod(0o500)
        self.addCleanup(lambda: self.copy.chmod(0o700) if self.copy.exists() else None)

    def retire(self):
        with retention.directory(None, self.root) as parent, retention.directory(parent, 'old') as fd:
            mount_id = retention.mount(parent)
            return retention.retire(parent, 'old', fd, retention.tree(fd, mount_id), mount_id)

    def restored(self):
        self.assertEqual(self.member.read_bytes(), b'generated')
        self.assertEqual(stat.S_IMODE(self.copy.stat().st_mode), 0o500)
        self.assertEqual(stat.S_IMODE(self.member.stat().st_mode), 0o400)
        self.assertEqual(list(self.root.iterdir()), [self.copy])

    def test_regular_file_open_or_mapped_keeps_copy(self):
        with self.member.open('rb') as stream:
            self.assertFalse(self.retire())
            mapping = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
        self.restored()
        with mapping:
            self.assertFalse(self.retire())
            self.assertEqual(mapping[:], b'generated')
        self.restored()

    def test_same_process_directory_at_snapshot_keeps_copy(self):
        with retention.directory(None, self.copy) as reader:
            self.assertFalse(self.retire())
            self.assertTrue(os.path.samestat(os.fstat(reader), self.copy.stat()))
        self.restored()

    def test_same_process_cwd_at_snapshot_keeps_copy(self):
        with retention.directory(None, '.') as previous:
            os.chdir(self.copy)
            try:
                self.assertFalse(self.retire())
                self.assertTrue(os.path.samestat(os.stat('.'), self.copy.stat()))
            finally:
                os.fchdir(previous)
        self.restored()

    def test_opaque_directory_only_holder_is_accepted_under_ruling_one(self):
        with retention.directory(None, self.copy) as reader:
            opaque = mock.Mock()
            opaque.stat.side_effect = PermissionError
            with mock.patch.object(retention, 'reader_links', return_value=[opaque]):
                self.assertTrue(self.retire())
            self.assertEqual(os.fstat(reader).st_nlink, 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_late_directory_holder_is_accepted_under_ruling_two_but_read_is_refused(self):
        readers = []

        def snapshot(_inodes, *, retirement_fd):
            (parked,) = self.root.glob('.retention-*.copy')
            # Model acquisition just after the snapshot: an O_PATH handle needs no read permission.
            fd = os.open(parked, os.O_PATH | os.O_DIRECTORY)
            readers.append(fd)
            self.addCleanup(os.close, fd)
            with self.assertRaises(PermissionError):
                os.open('member', os.O_RDONLY, dir_fd=fd)
            return False

        with mock.patch.object(retention, 'directory_held', side_effect=snapshot):
            self.assertTrue(self.retire())
        self.assertEqual(len(readers), 1)
        self.assertEqual(os.fstat(readers[0]).st_nlink, 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_error_before_unlink_restores(self):
        with mock.patch.object(retention, 'directory_held', side_effect=OSError('scan failed')):
            with self.assertRaisesRegex(OSError, 'scan failed'):
                self.retire()
        self.assertEqual(self.member.read_bytes(), b'generated')
        with retention.directory(None, self.root) as fd:
            retention.recover(fd, re.compile('old'))
        self.restored()

    def test_half_done_rename_recovers_on_next_run(self):
        child = os.fork()
        if child == 0:
            try:
                with mock.patch.object(retention, 'directory_held', side_effect=lambda *a, **kw: os._exit(43)):
                    self.retire()
            finally:
                os._exit(2)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 43)
        self.assertFalse(self.copy.exists())
        (parked,) = self.root.glob('.retention-*.copy')
        self.assertEqual(stat.S_IMODE((parked / 'member').stat().st_mode), 0)
        with retention.directory(None, self.root) as fd:
            retention.recover(fd, re.compile('old'))
        self.restored()
