import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from tools import ci_affected


def synthetic(module, body):
    return type('Case', (unittest.TestCase,), {'__module__': module, 'test_it': body})('test_it')


def run(tests, fake=None):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.object(ci_affected, 'time', fake or ci_affected.time):
        code = ci_affected.run_timed(unittest.TestSuite(tests), 3, stream=io.StringIO())
    return code, out.getvalue().splitlines()


class TimingSummaryTest(unittest.TestCase):
    def test_ten_slowest_descending_with_name_tiebreak(self):
        clock = [0.0]
        advance = lambda seconds: lambda self: clock.__setitem__(0, clock[0] + seconds)  # noqa: E731
        tests = [synthetic(f'synthetic.m{i:02d}', advance(d)) for i, d in enumerate([5, 1, 12, 3, 7, 7, 2, 9, 11, 4, 6, 8])]
        code, lines = run(tests, types.SimpleNamespace(perf_counter=lambda: clock[0]))
        self.assertEqual((code, len(lines)), (0, 1))
        self.assertEqual(json.loads(lines[0]), {'shard': 3, 'total_seconds': 75.0, 'slowest': [
            [f'synthetic.m{i:02d}', float(s)] for i, s in
            ((2, 12), (8, 11), (7, 9), (11, 8), (4, 7), (5, 7), (10, 6), (0, 5), (9, 4), (3, 3))]})
        self.assertEqual(ci_affected.slowest({'b': 1.26, 'a': 1.26, 'c': 0.04}), [['a', 1.3], ['b', 1.3], ['c', 0.0]])

    def test_failure_and_import_failure_still_report_and_return_one(self):
        code, lines = run([synthetic('synthetic.bad', lambda self: self.fail('x'))])
        self.assertEqual((code, len(lines), json.loads(lines[0])['slowest'][0][0]), (1, 1, 'synthetic.bad'))
        name, out = 'tests.no_such_module_xyz', io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys, 'path', list(sys.path)), \
                mock.patch.object(ci_affected, 'inventory', return_value=({name: Path('x.py')}, {name})), \
                mock.patch.object(ci_affected, 'partition', return_value=[[name]]):
            code = ci_affected.main(['--tier', 'full'])
        lines = out.getvalue().splitlines()
        self.assertEqual((code, json.loads(lines[0])['selected_modules']), (1, [name]))
        self.assertEqual([m for m, _ in json.loads(lines[-1])['slowest']], ['unittest.loader'])

    def test_stalled_module_dumps_stack_and_exits_without_a_green_record(self):
        # Exercise the actual watchdog in a disposable interpreter with a
        # longer parent deadline; never arm an exit timer in this test runner.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'stalled_fixture.py').write_text(
                'import time, unittest\nclass Case(unittest.TestCase):\n'
                '    def test_stalled(self):\n        time.sleep(30)\n')
            driver = root / 'driver.py'
            driver.write_text(f'import sys\nsys.path.insert(0, {str(ci_affected.ROOT)!r})\n'
                              'from tools import ci_affected\nci_affected.MODULE_TIMEOUT = 1\n'
                              'raise SystemExit(ci_affected.run_modules(["stalled_fixture"], "receipt"))\n')
            child = subprocess.run([sys.executable, str(driver)], cwd=root, timeout=10,
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertFalse((root / 'receipt').exists(), child.stdout)
        self.assertEqual(child.returncode, 1, child.stdout)
        self.assertRegex(child.stdout, r'CI_MODULE_START stalled_fixture phase=run started=\S+ timeout_seconds=1')
        self.assertRegex(child.stdout, r'Timeout .*\nThread ')
        self.assertIn('stalled_fixture.py", line 4 in test_stalled', child.stdout)

    def test_skip_is_timed_and_passes(self):
        code, lines = run([synthetic('synthetic.skip', lambda self: self.skipTest('n/a'))])
        [[module, seconds]] = json.loads(lines[0])['slowest']
        self.assertEqual((code, module, seconds < 1.0), (0, 'synthetic.skip', True))

    def test_list_prints_only_the_selection_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ci_affected.main(['--list', '--tier', 'full']), 0)
        self.assertEqual([sorted(json.loads(line)) for line in out.getvalue().splitlines()],
                         [['selected_modules', 'shard', 'tier']])

    def test_partition_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            files = {name: Path(directory) / name for name in 'abcde'}
            for path, size in zip(files.values(), (50, 40, 30, 20, 10)):
                path.write_text('x' * size)
            self.assertEqual(ci_affected.partition(set(files), files, 2), [['a', 'd', 'e'], ['b', 'c']])


class ModuleFixtureTest(unittest.TestCase):
    hooks = ('setUpModule', 'setUpClass', 'tearDownClass', 'tearDownModule')

    def setUp(self):
        self.events = []

    def _module(self, label, *, fail_test=False, fail_setup=False):
        name = f'tests.synthetic_ci_affected_fixture_{label}'
        module = types.ModuleType(name)
        events = self.events

        def setUpModule():
            events.append((label, 'setUpModule'))
            if fail_setup:
                raise RuntimeError('synthetic module setup error')

        def tearDownModule():
            events.append((label, 'tearDownModule'))
            print(f'fixture teardown {name}')

        class Case(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                events.append((label, 'setUpClass'))

            @classmethod
            def tearDownClass(cls):
                events.append((label, 'tearDownClass'))

            def test_body(self):
                if fail_test:
                    self.fail('synthetic test failure')

        Case.__module__ = name
        module.__dict__.update(Case=Case, setUpModule=setUpModule, tearDownModule=tearDownModule)
        self.assertNotIn(name, sys.modules)
        sys.modules[name] = module
        self.addCleanup(sys.modules.pop, name)
        self.enterContext(mock.patch.object(sys.modules['tests'], name.split('.')[-1], module, create=True))
        return name

    def _run_modules(self, *, failfast=False, fail_test=False, fail_setup=False):
        names = [self._module('A', fail_test=fail_test, fail_setup=fail_setup), self._module('B')]
        result = unittest.TestResult()
        result.failfast = failfast
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ci_affected.ModuleSuite(names, ci_affected.load_modules(names)).run(result)
        return result, names, out.getvalue().splitlines()

    def _lifecycle(self, label):
        return [(label, hook) for hook in self.hooks]

    def test_module_fixtures_run_once_in_order_inside_watchdog_window(self):
        # A child acting as a top-level suite tears A down again on entry to B.
        # Deferring teardown until after the window also loses watchdog attribution.
        result, (name, _), lines = self._run_modules()
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(result.testsRun, 2)
        self.assertEqual(self.events.count(('A', 'tearDownModule')), 1, 'A tearDownModule count')
        self.assertEqual(self.events, self._lifecycle('A') + self._lifecycle('B'))
        start = next(i for i, line in enumerate(lines) if line.startswith(f'CI_MODULE_START {name} phase=run '))
        end = next(i for i, line in enumerate(lines) if line.startswith(f'CI_MODULE_END {name} phase=run '))
        self.assertIn(f'fixture teardown {name}', lines[start + 1:end])

    def test_failfast_tears_down_failing_module_without_starting_next(self):
        # Stopping after a test failure must not skip the active module's teardown.
        result, _, _ = self._run_modules(failfast=True, fail_test=True)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual((result.testsRun, len(result.failures), len(result.errors)), (1, 1, 0))
        self.assertEqual(self.events, self._lifecycle('A'))

    def test_failed_module_setup_does_not_tear_down_or_block_next_module(self):
        # Flush only initialized fixtures and don't carry A's setup failure into B.
        result, _, _ = self._run_modules(fail_setup=True)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual((result.testsRun, len(result.failures), len(result.errors)), (1, 0, 1))
        self.assertIn('RuntimeError: synthetic module setup error', result.errors[0][1])
        self.assertEqual(self.events, [('A', 'setUpModule')] + self._lifecycle('B'))


class SkipFullTierTest(unittest.TestCase):
    """--skip-full-tier on synthetic modules: the PR tier leaves the full tier's modules to it and drops nothing else."""
    SMOKE = 'tests.test_comprehension_contract'
    DETECTORS, RUNTIME = 'tests.records.test_detectors', 'tests.records.test_runtime'  # other workflows own these off PRs
    NAMES = ('tests.test_a', 'tests.test_b', 'tests.test_c', DETECTORS, RUNTIME, 'tests.records.test_ledger_catalog', SMOKE)

    def plan(self, tier, shards, chosen, *flags):
        with tempfile.TemporaryDirectory() as directory:
            files = {name: Path(directory) / (name + '.py') for name in self.NAMES}
            for path in files.values():
                path.write_text('VALUE = 1\n')
            planned = []
            with mock.patch.object(ci_affected, 'inventory', return_value=(files, set(self.NAMES))), \
                    mock.patch.object(ci_affected, 'select', lambda paths, graph, modules: set(chosen) & modules), \
                    mock.patch.object(ci_affected.subprocess, 'check_output', return_value=b''):
                for shard in range(shards):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(ci_affected.main(['--tier', tier, '--shards', str(shards), '--shard', str(shard),
                                                           '--list', *flags]), 0)
                    planned.append(json.loads(out.getvalue().splitlines()[-1])['selected_modules'])
        return planned

    def test_broad_selection_runs_every_module_in_one_tier_or_the_other(self):
        full = {name for shard in self.plan('full', 3, ()) for name in shard}
        before = {name for shard in self.plan('pr', 5, self.NAMES) for name in shard}
        shards = self.plan('pr', 5, self.NAMES, '--skip-full-tier')
        after = {name for shard in shards for name in shard}
        self.assertEqual(full, {'tests.test_a', 'tests.test_b', 'tests.test_c', self.SMOKE})
        # Bug caught: subtracting the PR-tier inventory instead would drop the two modules only this tier runs.
        self.assertEqual(after, {self.DETECTORS, self.RUNTIME, self.SMOKE})
        self.assertEqual(after | full, before | full)
        self.assertNotIn('tests.records.test_ledger_catalog', before | after | full)  # its own launcher on both tiers
        self.assertEqual(sorted(shards), [[self.DETECTORS], [self.RUNTIME], [self.SMOKE], [self.SMOKE], [self.SMOKE]])

    def test_narrow_selection_inside_the_full_tier_is_not_widened_and_no_shard_is_empty(self):
        # Without the flag a selection smaller than the shard count widens to the whole PR tier (unchanged).
        self.assertEqual({name for shard in self.plan('pr', 5, ['tests.test_a']) for name in shard},
                         set(self.NAMES) - {'tests.records.test_ledger_catalog'})
        self.assertEqual(self.plan('pr', 5, ['tests.test_a'], '--skip-full-tier'), [[self.SMOKE]] * 5)
        self.assertEqual(sorted(self.plan('pr', 5, ['tests.test_a', self.DETECTORS], '--skip-full-tier')),
                         [[self.DETECTORS]] + [[self.SMOKE]] * 4)

    def test_the_flag_is_refused_on_the_full_tier(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ci_affected.main(['--tier', 'full', '--skip-full-tier', '--list'])
