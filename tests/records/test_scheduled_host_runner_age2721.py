"""Host runner streams only claimed journal snapshots to a fake container."""
import fcntl
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import cli, scheduled_host_runner as runner

class ScheduledHostRunnerTests(unittest.TestCase):
    def test_sender_commands_are_dispatched_without_starting_a_sender(self):
        targets = {
            'scheduled-host-runner': 'scheduled_host_runner',
            'scheduled-send': 'host_scheduled_sender',
            'scheduled-refusals': 'send_receipts',
            'scheduled-claim': 'host_send_claim',
        }
        for command, module in targets.items():
            with self.subTest(command=command), \
                 mock.patch('sys.argv', ['records', command, '--example']), \
                 mock.patch('campaign_tool.records.writer_lease.worker_admission'), \
                 mock.patch.object(cli.importlib, 'import_module') as load:
                load.return_value.main.return_value = 0
                self.assertEqual(cli.main(), 0)
                load.assert_called_once_with('.' + module, 'campaign_tool.records')
                load.return_value.main.assert_called_once_with()

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.kwargs = dict(decisions_dir=str(self.directory), export_root='/synthetic/export',
                           docker='/synthetic/docker', container='records', user='records',
                           engine='/synthetic/engine', python='/synthetic/python',
                           project='/synthetic/project')

    def run_fake(self, *, claim=b'validated snapshot\n', result=0):
        with mock.patch.object(runner.journal, 'check_dir') as checked, \
             mock.patch.object(runner.journal.snap, 'Pinner') as pinner, \
             mock.patch.object(runner.host_send_claim, 'claim_and_snapshot', return_value=claim) as snapshot, \
             mock.patch.object(runner.subprocess, 'run', return_value=SimpleNamespace(returncode=result)) as execute:
            pinner.return_value.pin.return_value = 'pinned project'
            outcome = runner.run(**self.kwargs)
        return outcome, checked, snapshot, execute

    def test_snapshot_streamed_to_exact_existing_sender(self):
        outcome, checked, snapshot, execute = self.run_fake()
        self.assertEqual(outcome, 0)
        checked.assert_called_once_with(str(self.directory), '/synthetic/export')
        self.assertEqual(snapshot.call_args.args[:2], (str(self.directory), 'pinned project'))
        args, opts = execute.call_args
        self.assertEqual(args[0], ['/synthetic/docker', 'exec', '-i', '-u', 'records', '-w',
                                   '/synthetic/engine', 'records', '/synthetic/python', '-B', '-m',
                                   'campaign_tool.records', 'scheduled-send', '--project',
                                   '/synthetic/project', '--config', '/synthetic/project/approvals/send.json'])
        self.assertEqual(opts['input'], b'validated snapshot\n')
        self.assertEqual(opts['stdout'], subprocess.DEVNULL)
        self.assertEqual(opts['stderr'], subprocess.DEVNULL)

    def test_container_failure_is_not_reported_as_success(self):
        self.assertNotEqual(self.run_fake(result=1)[0], 0)

    def test_own_lock_is_nonblocking_and_no_claim_when_busy(self):
        path = self.directory / runner.LOCK
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(runner.journal, 'check_dir'), \
             mock.patch.object(runner.host_send_claim, 'claim_and_snapshot') as snapshot, \
             mock.patch.object(runner.subprocess, 'run') as execute:
            self.assertNotEqual(runner.run(**self.kwargs), 0)
        snapshot.assert_not_called()
        execute.assert_not_called()

    def test_claim_failure_never_invokes_container(self):
        with mock.patch.object(runner.journal, 'check_dir'), \
             mock.patch.object(runner.journal.snap, 'Pinner'), \
             mock.patch.object(runner.host_send_claim, 'claim_and_snapshot', side_effect=ValueError('private')), \
             mock.patch.object(runner.subprocess, 'run') as execute:
            with self.assertRaises(ValueError):
                runner.run(**self.kwargs)
        execute.assert_not_called()
