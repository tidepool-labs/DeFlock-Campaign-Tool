"""Private rendered bytes never enter this suite. Exercise real file replacement and flock."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import importlib
import json
import os

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from campaign_tool.records import arrival, writer_lease

TOOLS = Path(__file__).resolve().parents[1] / 'deploy/records-runtime'
previous = sys.path[:]
try:
    sys.path.insert(0, str(TOOLS))
    upgrade = importlib.import_module('upgrade')
    files = importlib.import_module('upgrade_files')
finally:
    sys.path[:] = previous


class RuntimeUpgrade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        r = self.root
        for d in ('runtime', 'runtime/targets', 'runtime/decisions', 'units', 'render', 'backups'):
            (r / d).mkdir(mode=0o700)
        config: dict = {k: str(r / k) for k in ('runtime', 'units', 'render', 'backups', 'export', 'checkouts', 'pins')}
        config.update(old='a' * 40, candidate='b' * 40, lease=str(r / 'records-writer.lease'),
                      fence=str(r / 'INSTALL.lock'), port=1234, container_user='worker', container_python='/bin/python3')
        pins = {}
        self.old, self.new = {}, {}
        for i, name in enumerate(files.NAMES):
            mode = (0o700, 0o600, 0o600, 0o600, 0o600, 0o644)[i]
            a = (f'old fixture {i}\n'.encode(), mode, os.getgid())
            b = (f'new separately rendered body {i}\n'.encode(), mode, os.getgid())
            path = [r / 'runtime' / name, r / 'runtime/targets' / name, r / 'units' / name][min(i, 2)]
            files.put(path, a, None); files.put(r / 'render' / name, b, None)
            self.old[name], self.new[name] = a, b
            pins[name] = {'old': files.digest(a[0]), 'candidate': files.digest(b[0]), 'mode': oct(mode)}
        doc = dict(old=config['old'], candidate=config['candidate'], six_files=pins)
        (r / 'pins').write_text(json.dumps(doc))
        config['pins_sha256'] = files.digest((r / 'pins').read_bytes())
        (r / 'profile').write_text(json.dumps(config))
        self.op = upgrade.Upgrade(r / 'profile', files.digest((r / 'profile').read_bytes()))
        for lock in self.op.locks:
            lock.touch(mode=0o600)
        self.op.journal.touch(mode=0o600)
        self.ids = [files.identity(p) for p in self.op.locks]
        self.call_trace = []

        self.patch(upgrade.host, 'setting', lambda wrapper, name: str(self.op.runtime) if name == 'RUNTIME_DIR' else 'lease')
        self.patch(upgrade.host, 'check_source', lambda profile, head, *args: files.digest(head.encode()))
        self.patch(upgrade.host, 'admission', lambda *unused: self.excluded())
        def unit_props(_unit, *names, **_):
            values = {'InvocationID': 'fixture', 'ActiveState': 'inactive', 'SubState': 'waiting'}
            return {name: values[name] for name in names}

        self.patch(upgrade.host, 'props', unit_props)
        self.patch(self.op, 'observe', self.observe)
        self.patch(self.op, 'reload', self.reload)

    def patch(self, obj, name, value):
        mock = patch.object(obj, name, value); mock.start(); self.addCleanup(mock.stop)

    def excluded(self):
        self.assertTrue(self.op.fence.is_dir())
        for path in self.op.locks:
            with path.open('rb') as second:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(second, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def observe(self, head, side):
        self.op.pair.capture(self.op.pair.live, side)
        return head, {'lease': files.identity(self.op.lease), 'journal': files.identity(self.op.journal)}

    def reload(self, head, side, previous, state):
        self.excluded()
        self.assertEqual(self.observe(head, side)[1], state)
        self.call_trace.append(side)

    def install(self, retention_policy=None):
        with redirect_stdout(io.StringIO()):
            return self.op.install(self.root / 'unused', self.root / 'unused', retention_policy)

    def tearDown(self):
        for path, original in zip(self.op.locks, self.ids):
            if path.exists():
                self.assertEqual(files.identity(path), original)

    def test_rendered_six_files_install_and_undo_without_render_tree(self):
        started = datetime.now(timezone.utc)
        receipt = self.install()
        self.assertEqual(receipt['engine_sha256'], files.digest(self.op.new.encode()))
        installed = datetime.fromisoformat(receipt['installed_at'])
        self.assertLessEqual(started, installed)
        self.assertLessEqual(installed, datetime.now(timezone.utc))
        self.assertEqual(self.op.pair.capture(self.op.pair.live, 'candidate'), self.new)
        (self.root / 'render').rename(self.root / 'render-offline')
        self.op.undo(receipt['backup'], receipt['manifest_sha256'])
        self.assertEqual(self.op.pair.capture(self.op.pair.live, 'old'), self.old)
        self.assertEqual(self.call_trace, ['candidate', 'old'])
        self.assertFalse(self.op.fence.exists())

    def test_changed_candidate_digest_inside_fence_stops_before_backup(self):
        with patch.object(upgrade.host, 'check_source', side_effect=['a' * 64, 'b' * 64, 'a' * 64, 'c' * 64]):
            with self.assertRaisesRegex(ValueError, 'PREFLIGHT_MOVED'):
                self.install()
        self.assertEqual(list(self.op.backups.iterdir()), [])
        self.assertEqual(self.call_trace, [])

    def test_engine_preview_preserves_serving_undo_and_an_explicit_other_reader(self):
        root = self.root / 'engines'
        root.mkdir()
        paths = {letter: root / ('source-' + letter * 40) for letter in 'abcde'}
        for path in paths.values():
            path.mkdir()
        previous = self.op.backups / 'upgrade-20261201T000000000000Z'
        previous.mkdir(mode=0o700)
        (previous / 'manifest.json').write_text(json.dumps({'profile': 'f' * 64, 'state': {}}))
        (previous / 'run-records.sh').write_bytes(b'prior fixture')
        self.install()
        heads = {self.old[files.NAMES[0]][0]: 'a', self.new[files.NAMES[0]][0]: 'b', b'prior fixture': 'c'}

        def setting(wrapper, name):
            head = heads[wrapper]
            return str(paths[head]) if name == 'ENGINE_DIR' else head * 40

        with patch.object(upgrade.host, 'setting', setting):
            result = self.op.retention_preview([paths['d'].name])
            self.assertEqual(result, dict(state='PREVIEW_ONLY', serving=paths['b'].name,
                                         undo=[paths['a'].name, paths['c'].name],
                                         kept=[paths[x].name for x in 'abcd'], possible=[paths['e'].name]))
            self.assertTrue(paths['e'].is_dir())
            real_source = upgrade.engine_source

            def source_with_drift(wrapper):
                result = real_source(wrapper)
                if wrapper == b'prior fixture':
                    (previous / 'run-records.sh').write_bytes(b'changed preimage')
                return result

            with patch.object(upgrade, 'engine_source', source_with_drift):
                with self.assertRaisesRegex(ValueError, 'RETENTION_ENGINE_MOVED'):
                    self.op.retention_preview([paths['d'].name])
            self.assertTrue(paths['e'].is_dir())
            (previous / 'manifest.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'RETENTION_UNDO_INVALID'):
                self.op.retention_preview([paths['d'].name])

    def test_install_retention_preserves_undo_unit_and_process_copies(self):
        root = self.root / 'engines'
        root.mkdir()
        paths = {c: root / ('source-' + c * 40) for c in 'abcdefg'}
        for path in paths.values():
            path.mkdir()
        prior = self.op.backups / 'upgrade-20261201T000000000000Z'
        prior.mkdir(mode=0o700)
        (prior / 'manifest.json').write_text(json.dumps({'profile': 'f' * 64, 'state': {}}))
        (prior / 'run-records.sh').write_bytes(b'prior fixture')
        heads = {self.old[files.NAMES[0]][0]: 'a', self.new[files.NAMES[0]][0]: 'b', b'prior fixture': 'c'}
        policy = self.root / 'retention.json'
        empty_digest = upgrade.retention.fingerprint({})

        def setting(wrapper, name):
            if name == 'RUNTIME_DIR':
                return str(self.op.runtime)
            if name == 'WRITER_LEASE_CONTAINER':
                return 'lease'
            head = heads[wrapper]
            return str(paths[head]) if name == 'ENGINE_DIR' else head * 40

        def inventory(checkout, head, slots):
            self.excluded()
            self.assertEqual(self.call_trace, ['candidate'])
            self.assertEqual((head, slots), ('f' * 40, [paths['f']]))

        (paths['f'] / 'member').write_bytes(b'generated')
        with upgrade.retention.directory(None, paths['f']) as fd:
            digest = upgrade.retention.fingerprint(upgrade.retention.tree(fd, upgrade.retention.mount(fd)))
        copies = {p.name: empty_digest for c, p in paths.items() if c != 'g'}
        copies[paths['f'].name] = digest
        policy.write_text(json.dumps({'keep': [paths['d'].name], 'copies': copies}))
        policy.chmod(0o600)

        with patch.object(upgrade.host, 'setting', setting), patch.object(upgrade.host, 'git_inventory', inventory), \
                patch.object(upgrade.retention, 'process_readers', return_value={paths['e'].name}) as scans:
            result = self.install(policy)
        self.assertEqual(scans.call_count, 2)
        self.assertEqual(result['state'], 'INSTALLED')
        self.assertEqual(result['retention'], {'state': 'RETENTION_APPLIED', 'removed': [paths['f'].name]})
        self.assertEqual(set(root.iterdir()), set(paths.values()) - {paths['f']})

    def test_inventory_digest_binds_file_bytes_mode_and_path_in_both_slots(self):
        slots = [self.root / name for name in ('host', 'mounted')]
        head = self.op.new
        tree = b''
        expected = hashlib.sha256(b'deflock-engine-v1\0')
        entries = [('a b', b'100644', b''), ('z', b'100755', b'content')]
        for name, mode, data in entries:
            oid = hashlib.sha1(b'blob %d\0' % len(data) + data, usedforsecurity=False).hexdigest()
            tree += mode + b' blob ' + oid.encode() + b'\t' + name.encode() + b'\0'
            expected.update(mode + b' ' + name.encode() + b'\0' + hashlib.sha256(data).digest())
        for slot, order in zip(slots, (entries, reversed(entries))):
            slot.mkdir()
            for name, mode, data in order:
                (slot / name).write_bytes(data)
                (slot / name).chmod(int(mode, 8) & 0o777)
        listing = f'worktree {self.root}\nHEAD {head}\ndetached\nlocked\n'.encode()
        with patch.object(upgrade.host, 'call', side_effect=[head.encode(), b'', listing, tree] * 2):
            self.assertEqual(upgrade.host.git_inventory(self.root, head, slots), expected.hexdigest())
            (slots[1] / 'z').write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'ENGINE_BLOB'):
                upgrade.host.git_inventory(self.root, head, slots)

    def test_pending_arrival_wakes_once_after_install_undo_refusal_and_recovery(self):
        wakes = []
        real_open = os.open

        def observe_wake(path, *args, **kwargs):
            if Path(path).name.startswith('.wake-'):
                self.assertFalse(self.op.fence.exists())
                for lock in self.op.locks:
                    with lock.open('rb') as released:
                        fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)
                wakes.append(path)
            return real_open(path, *args, **kwargs)

        def queue():
            self.excluded()
            arrival.mark_pending(self.op.runtime)

        def late_arrival(*args):
            self.reload(*args)
            queue()  # after the final readback, before the lease is released

        def held_refusal(*_):
            queue()
            raise ValueError('ARRIVAL_PENDING')

        def failed_install_then_restore(*args):
            if args[1] == 'candidate':
                queue()
                raise OSError('synthetic restart failure')
            self.reload(*args)

        with patch.object(writer_lease.os, 'open', observe_wake):
            with patch.object(self.op, 'reload', late_arrival):
                receipt = self.install()
                self.assertEqual(len(wakes), 1)
                self.assertTrue(arrival.take_pending(self.op.runtime))
                self.op.undo(receipt['backup'], receipt['manifest_sha256'])
                self.assertEqual(len(wakes), 2)
                self.assertTrue(arrival.take_pending(self.op.runtime))
            with patch.object(upgrade.host, 'admission', held_refusal):
                with self.assertRaisesRegex(ValueError, 'ARRIVAL_PENDING'):
                    self.install()
            self.assertEqual(len(wakes), 3)
            self.assertTrue(arrival.take_pending(self.op.runtime))
            with patch.object(self.op, 'reload', failed_install_then_restore):
                with self.assertRaisesRegex(ValueError, 'INSTALL_FAILED_RESTORE_VERIFIED'):
                    self.install()
            self.assertEqual(len(wakes), 4)
            self.assertTrue(arrival.take_pending(self.op.runtime))
            self.install()
            self.assertEqual(len(wakes), 4)  # no pending work, no wake

    def test_arrival_wake_failure_never_hides_the_refusal_or_clears_pending_work(self):
        def held_refusal(*_):
            arrival.mark_pending(self.op.runtime)
            raise ValueError('ARRIVAL_PENDING')

        with (patch.object(upgrade.host, 'admission', held_refusal),
              patch.object(writer_lease, 'wake', side_effect=writer_lease.LeaseError(writer_lease.WAKE_FAILED)),
              redirect_stderr(io.StringIO()) as errors):
            with self.assertRaisesRegex(ValueError, 'ARRIVAL_PENDING'):
                self.install()
        self.assertIn(writer_lease.WAKE_FAILED, errors.getvalue())
        self.assertTrue(arrival.has_work(self.op.runtime))
        self.assertFalse(self.op.fence.exists())

    def test_arrival_that_lost_the_lease_can_write_pending_after_release(self):
        saw_busy = False
        handoff = []

        def lose_lease(*args):
            nonlocal saw_busy
            self.reload(*args)
            self.excluded()
            saw_busy = True

        def unit_props(unit, *names, **_):
            self.assertTrue(saw_busy)
            self.assertFalse(self.op.fence.exists())
            with self.op.lease.open('rb') as shared:
                fcntl.flock(shared, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if unit == 'records-arrival.service':
                handoff.append(unit)
                if len(handoff) == 1:
                    self.assertFalse(arrival.has_work(self.op.runtime))
                    return {'ActiveState': 'activating'}
                arrival.mark_pending(self.op.runtime)
                return {'ActiveState': 'inactive'}
            self.assertEqual((unit, names), ('records-arrival.path', ('SubState',)))
            return {'SubState': 'waiting'}

        with (patch.object(self.op, 'reload', lose_lease), patch.object(upgrade.host, 'props', unit_props),
              patch.object(writer_lease, 'wake', wraps=writer_lease.wake) as wake):
            self.assertEqual(self.install()['state'], 'INSTALLED')
            wake.assert_called_once_with(str(self.op.runtime))
        self.assertEqual(len(handoff), 2)
        self.assertTrue(arrival.take_pending(self.op.runtime))

    def test_unsettled_arrival_trigger_reports_a_warning_without_relabeling_install(self):
        arrival.mark_pending(self.op.runtime)
        with (patch.object(upgrade.host, 'props', return_value={'ActiveState': 'activating'}),
              patch.object(upgrade.host.time, 'monotonic', side_effect=(0, 20)),
              patch.object(writer_lease, 'wake') as wake, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(self.install()['state'], 'INSTALLED')
            wake.assert_not_called()
        self.assertIn('ARRIVAL_TRIGGER_NOT_READY', errors.getvalue())
        self.assertTrue(arrival.has_work(self.op.runtime))
        self.assertFalse(self.op.fence.exists())

    def test_existing_reader_busy_or_missing_lease_never_creates_backup_or_lease(self):
        with self.op.lease.open('rb') as held:
            fcntl.flock(held, fcntl.LOCK_SH)
            with self.assertRaises(BlockingIOError):
                self.install()
        self.op.lease.rename(self.root / 'held-aside')
        with self.assertRaises(FileNotFoundError):
            self.install()
        self.assertFalse(self.op.lease.exists())
        self.assertEqual(list(self.op.backups.iterdir()), [])

    def test_each_partial_replace_recovers_exact_bytes_and_modes_with_lease_held(self):
        real = files.put
        for cut in files.NAMES:
            def fail_after(path, row, before):
                real(path, row, before)
                if path == self.op.pair.live[cut] and row == self.new[cut]:
                    raise OSError('synthetic interruption')
            with self.subTest(cut=cut), patch.object(files, 'put', fail_after):
                with self.assertRaisesRegex(ValueError, 'INSTALL_FAILED_RESTORE_VERIFIED'):
                    self.install()
                self.assertEqual(self.op.pair.capture(self.op.pair.live, 'old'), self.old)
                self.assertFalse(self.op.fence.exists())

    def test_unverified_service_restore_keeps_install_fence(self):
        def failed_readback(*_):
            arrival.mark_pending(self.op.runtime)
            raise OSError('synthetic restart failure')

        with (patch.object(self.op, 'reload', failed_readback),
              patch.object(writer_lease, 'wake', wraps=writer_lease.wake) as wake):
            with self.assertRaises(OSError):
                self.install()
            wake.assert_not_called()
        self.assertTrue(arrival.has_work(self.op.runtime))
        self.assertTrue(self.op.fence.is_dir())
        self.assertEqual(self.op.pair.capture(self.op.pair.live, 'old'), self.old)

    def test_timer_stable_occurrence_identity_and_fail_closed(self):
        unit = 'records-health.timer'
        data = {'Unit': 'records-health.service', 'RandomizedDelayUSec': '2min',
                'FixedRandomDelay': 'no', 'AccuracyUSec': '1min', 'LastTriggerUSec': 'yesterday',
                'LastTriggerUSecMonotonic': '100s', 'InvocationID': 'a' * 32,
                'NextElapseUSecMonotonic': '0', 'OnClockChange': 'no', 'OnTimezoneChange': 'no',
                'Persistent': 'yes', 'WakeSystem': 'no', 'RemainAfterElapse': 'yes',
                'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'waiting',
                'NeedDaemonReload': 'no', 'DropInPaths': '',
                'TimersCalendar': '{ OnCalendar=hourly ; next_elapse=@650 }'}
        def show(_args):
            return ''.join(f'{k}={v}\n' for k, v in data.items()).encode()
        with patch.object(upgrade.host, 'call', show):
            before = upgrade.host.timer_identity(unit, 700_000_000)
            self.assertEqual(before, upgrade.host.timer_identity(unit, 710_000_000))
            with self.assertRaisesRegex(ValueError, 'TIMER_READBACK'):
                upgrade.host.timer_identity(unit, 771_000_000)
            for key, value in (('TimersCalendar', '{ OnCalendar=hourly ; next_elapse=@690 }'),
                               ('LastTriggerUSecMonotonic', '101s'), ('InvocationID', 'b' * 32),
                               ('AccuracyUSec', '2min'), ('Persistent', 'no')):
                old = data[key]; data[key] = value
                self.assertNotEqual(before, upgrade.host.timer_identity(unit, 710_000_000))
                data[key] = old
            data['RandomizedDelayUSec'] = '0'
            self.assertNotEqual(upgrade.host.timer_identity(unit, 700_000_000),
                                upgrade.host.timer_identity(unit, 710_000_000))
            for key, value in (('RandomizedDelayUSec', '3min'), ('NextElapseUSecMonotonic', '1s'),
                               ('TimersCalendar', ''), ('NeedDaemonReload', 'yes')):
                old = data[key]; data[key] = value
                with self.assertRaisesRegex(ValueError, 'TIMER_READBACK'):
                    upgrade.host.timer_identity(unit, 700_000_000)
                data[key] = old
            # Since a restart, not fired yet: the stamp's time is kept, this boot's clock reads 0.
            fired = upgrade.host.timer_identity(unit, 700_000_000)
            data['LastTriggerUSecMonotonic'] = '0'
            waiting = upgrade.host.timer_identity(unit, 700_000_000)
            self.assertNotEqual(fired, waiting)
            data['LastTriggerUSec'] = 'another day'
            self.assertNotEqual(waiting, upgrade.host.timer_identity(unit, 700_000_000))
            for key, value in (('Persistent', 'no'), ('LastTriggerUSec', ''), ('LastTriggerUSec', 'n/a'),
                               ('LastTriggerUSecMonotonic', ''), ('LastTriggerUSecMonotonic', 'n/a')):
                old = data[key]; data[key] = value
                with self.assertRaisesRegex(ValueError, 'TIMER_READBACK'):
                    upgrade.host.timer_identity(unit, 700_000_000)
                data[key] = old
            del data['LastTriggerUSec']
            with self.assertRaisesRegex(ValueError, 'TIMER_READBACK'):
                upgrade.host.timer_identity(unit, 700_000_000)

    def test_queued_arrivals_do_not_hide_other_readback_failures(self):
        arrival.mark_pending(self.op.runtime)
        timers = {f'records-{name}.timer': 700_000_000
                  for name in ('run', 'health', 'backup-check', 'console-check')}

        def props(_unit, *names):
            return {name: {'SubState': 'waiting' if len(names) == 1 else 'dead', 'ActiveState': 'inactive',
                           'NeedDaemonReload': 'no', 'DropInPaths': ''}[name] for name in names}

        def systemctl(args):
            if args[2] == 'list-jobs':
                return b''
            return json.dumps([{'unit': unit, 'next': deadline} for unit, deadline in timers.items()]).encode()

        with (patch.object(upgrade.host, 'props', props), patch.object(upgrade.host, 'call', systemctl),
              patch.object(upgrade.host, 'timer_identity', side_effect=lambda unit, deadline: deadline),
              patch.object(upgrade.host.time, 'time', return_value=0)):
            with self.assertRaisesRegex(ValueError, 'ARRIVAL_PENDING'):
                upgrade.host.quiet(self.op.runtime)
            self.assertEqual(upgrade.host.quiet(self.op.runtime, allow_pending_arrival=True), timers)
            timers['records-run.timer'] = 1_000_000
            with self.assertRaisesRegex(ValueError, 'NO_QUIET_WINDOW'):
                upgrade.host.quiet(self.op.runtime, allow_pending_arrival=True)

    def test_the_minute_timer_of_the_sender_is_no_reason_to_wait_and_a_running_sender_is(self):
        timers = {f'records-{name}.timer': 700_000_000 for name in ('run', 'health', 'backup-check', 'console-check')}
        jobs = b''

        def props(_unit, *names):
            return {name: {'SubState': 'waiting' if len(names) == 1 else 'dead', 'ActiveState': 'inactive',
                           'NeedDaemonReload': 'no', 'DropInPaths': ''}[name] for name in names}

        def systemctl(args):
            if args[2] == 'list-jobs':
                return jobs
            return json.dumps([{'unit': unit, 'next': deadline} for unit, deadline in
                               {**timers, 'records-letter-send.timer': 30_000_000}.items()]).encode()

        with (patch.object(upgrade.host, 'props', props), patch.object(upgrade.host, 'call', systemctl),
              patch.object(upgrade.host, 'timer_identity', side_effect=lambda unit, deadline: deadline),
              patch.object(upgrade.host.time, 'time', return_value=0)):
            self.assertEqual(upgrade.host.quiet(self.op.runtime), timers)
            jobs = b'119 records-letter-send.service start running\n'
            with self.assertRaisesRegex(ValueError, 'ACTIVE_RECORDS_JOB'):
                upgrade.host.quiet(self.op.runtime)

    def test_readback_accepts_a_lease_blocked_arrival_still_queuing(self):
        timers = {f'records-{name}.timer': 700_000_000
                  for name in ('run', 'health', 'backup-check', 'console-check')}
        jobs = b'117 records-arrival.service start running\n'
        arrival_state = {'ActiveState': 'activating', 'SubState': 'start',
                         'NeedDaemonReload': 'no', 'DropInPaths': ''}

        def props(unit, *names):
            if unit == 'records-arrival.path':
                return {'SubState': 'running'}
            if unit == 'records-arrival.service':
                return {name: arrival_state[name] for name in names}
            return {'ActiveState': 'inactive', 'SubState': 'dead',
                    'NeedDaemonReload': 'no', 'DropInPaths': ''}

        def systemctl(args):
            if args[2] == 'list-jobs':
                return jobs
            return json.dumps([{'unit': unit, 'next': deadline} for unit, deadline in timers.items()]).encode()

        with (patch.object(upgrade.host, 'props', props), patch.object(upgrade.host, 'call', systemctl),
              patch.object(upgrade.host, 'timer_identity', side_effect=lambda unit, deadline: deadline),
              patch.object(upgrade.host.time, 'time', return_value=0)):
            with self.assertRaisesRegex(ValueError, 'ACTIVE_RECORDS_JOB'):
                upgrade.host.quiet(self.op.runtime)
            self.assertEqual(upgrade.host.quiet(self.op.runtime, allow_pending_arrival=True), timers)
            for extra in (b'118 records-run.service start waiting\n', b'118 records-arrival.service stop running\n'):
                jobs += extra
                with self.assertRaisesRegex(ValueError, 'ACTIVE_RECORDS_JOB'):
                    upgrade.host.quiet(self.op.runtime, allow_pending_arrival=True)
                jobs = jobs[:-len(extra)]
            for override in ({'ActiveState': 'failed', 'SubState': 'failed'}, {'DropInPaths': '/synthetic/override'}):
                original = arrival_state.copy()
                arrival_state.update(override)
                with self.assertRaisesRegex(ValueError, 'SERVICE_NOT_CLEAN:arrival'):
                    upgrade.host.quiet(self.op.runtime, allow_pending_arrival=True)
                arrival_state = original

    def test_partial_undo_recovers_candidate_under_all_locks_without_render(self):
        # An error after an atomic replace must not release a mixed pair.
        receipt = self.install()
        (self.root / 'render').rename(self.root / 'render-offline')
        real = files.put
        for error in (OSError, InterruptedError):  # the CLI raises InterruptedError on TERM/HUP
            for cut in files.NAMES:
                def fail_after(path, row, before):
                    self.excluded()
                    real(path, row, before)
                    if path == self.op.pair.live[cut] and row == self.old[cut]:
                        raise error('synthetic interruption')

                with self.subTest(error=error.__name__, cut=cut), patch.object(files, 'put', fail_after):
                    with self.assertRaisesRegex(ValueError, 'UNDO_FAILED_CANDIDATE_VERIFIED'):
                        self.op.undo(receipt['backup'], receipt['manifest_sha256'])
                    self.assertEqual(self.op.pair.capture(self.op.pair.live, 'candidate'), self.new)
                    self.assertFalse(self.op.fence.exists())
        self.assertEqual(self.call_trace, ['candidate'] * (1 + 2 * len(files.NAMES)))

    def test_undo_restart_or_readback_failure_recovers_candidate_only_if_verified(self):
        # Exercise the real reload/readback loop; fake only systemctl and the
        # host observations, not the undo transaction or its file operations.
        receipt = self.install()
        real_reload = upgrade.Upgrade.reload.__get__(self.op)
        for failure in ('restart', 'readback', 'recovery-readback'):
            restarts = []

            def systemctl(args):
                self.excluded()
                if args[2] == 'restart':
                    restarts.append(args[-1])
                    if failure == 'restart' and len(restarts) == 1:
                        raise OSError('synthetic failed restart')

            def readback(_profile, _pair, head, side, _lease, *, allow_pending_arrival):
                self.excluded()
                self.assertTrue(allow_pending_arrival)
                _, state = self.observe(head, side)
                if side == 'old' or failure == 'recovery-readback':
                    raise ValueError('SYNTHETIC_READBACK_FAILURE')
                return 'new-fixture-invocation', state

            with (self.subTest(failure=failure),
                  patch.object(self.op, 'reload', real_reload),
                  patch.object(upgrade.host, 'call', systemctl),
                  patch.object(upgrade.host, 'observe', readback),
                  patch.object(upgrade.host.time, 'sleep')):
                verified = failure != 'recovery-readback'
                code = 'UNDO_FAILED_CANDIDATE_VERIFIED' if verified else 'SYNTHETIC_READBACK_FAILURE'
                with self.assertRaisesRegex(ValueError, code):
                    self.op.undo(receipt['backup'], receipt['manifest_sha256'])
                self.assertEqual(restarts, [files.NAMES[-1]] * 2)
                self.assertEqual(self.op.pair.capture(self.op.pair.live, 'candidate'), self.new)
                self.assertEqual(self.op.fence.is_dir(), not verified)

    def test_undo_recovery_does_not_overwrite_unknown_live_bytes(self):
        # Validate all six preimages before recovery writes even one file.
        receipt = self.install()
        first, last = (self.op.pair.live[name] for name in (files.NAMES[0], files.NAMES[-1]))
        real = files.put

        def drift(path, row, before):
            real(path, row, before)
            if path == first:
                last.write_bytes(b'unexpected fixture')
                raise OSError('synthetic interruption')

        with patch.object(files, 'put', drift):
            with self.assertRaisesRegex(ValueError, 'UNDO_RECOVERY_DRIFT'):
                self.op.undo(receipt['backup'], receipt['manifest_sha256'])
        self.assertEqual(files.read(first), self.old[files.NAMES[0]])
        self.assertEqual(last.read_bytes(), b'unexpected fixture')
        self.assertEqual(self.call_trace, ['candidate'])
        self.assertTrue(self.op.fence.is_dir())

    def test_late_undo_refuses_changed_history_and_corrupted_backup_before_first_write(self):
        receipt = self.install()
        backup, pin = receipt['backup'], receipt['manifest_sha256']
        with self.assertRaisesRegex(ValueError, 'METADATA_PIN'):
            self.op.undo(backup, '0' * 64)
        self.op.journal.write_bytes(b'synthetic subsequent decision')
        with self.assertRaisesRegex(ValueError, 'UNDO_BASELINE_DRIFT'):
            self.op.undo(backup, pin)
        (self.op.backups / backup / files.NAMES[-1]).write_bytes(b'corrupt fixture')
        with self.assertRaisesRegex(ValueError, 'SIX_FILE_DRIFT'):
            self.op.undo(backup, pin)
        self.assertEqual(self.op.pair.capture(self.op.pair.live, 'candidate'), self.new)
        self.assertFalse(self.op.fence.exists())

    def test_wrong_render_or_pin_only_wrapper_is_not_installable(self):
        (self.root / 'render' / files.NAMES[0]).write_bytes(self.old[files.NAMES[0]][0])
        with self.assertRaisesRegex(ValueError, 'SIX_FILE_DRIFT'):
            self.install()
        self.assertEqual(list(self.op.backups.iterdir()), [])
        self.assertEqual(self.op.pair.capture(self.op.pair.live, 'old'), self.old)
