"""ci_affected --jobs: real child processes on synthetic test modules only, never the repository suite."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import uuid
import warnings

from tools import ci_affected

HEAD = 'import gc, os, signal, sys, unittest\n\n\nclass Case(unittest.TestCase):\n'
GREEN = HEAD + '    def test_a(self):\n        pass\n\n    def test_b(self):\n        pass\n'
QUIET = ('import contextlib, io, sqlite3\n' + HEAD
         + '    def test_a_leaves(self):\n        gc.disable()\n        box = [%s]\n        box.append(box)\n\n'
         '    def test_b_captures(self):\n        own = [%s]\n        own.append(own)\n        del own\n'
         '        seen = io.StringIO()\n'
         '        with contextlib.redirect_stderr(seen):\n            gc.collect()\n'
         '        self.assertEqual(seen.getvalue(), "")\n\n'
         '    def test_c_other(self):\n        class Loud:\n            def __del__(self):\n'
         '                raise ValueError("not a leak")\n        seen = io.StringIO()\n'
         '        with contextlib.redirect_stderr(seen):\n            Loud()\n'
         '        self.assertIn("ValueError: not a leak", seen.getvalue())\n')
BODIES = {
    'fail': HEAD + '    def test_bad(self):\n        self.fail("synthetic failure")\n',
    'skip': HEAD + '    def test_skip(self):\n        self.skipTest("n/a")\n',
    'kill': HEAD + '    def test_kill(self):\n        os.kill(os.getpid(), signal.SIGKILL)\n',
    # A leaked file's warning, emitted in the test (not in a finalizer): an error only if -W error::ResourceWarning
    # reached the child; under default filters it is ignored and the test passes.
    'leak': HEAD + '    def test_leak(self):\n        handle = open(__file__)\n        self.addCleanup(handle.close)\n'
            '        import warnings\n        warnings.warn(f"unclosed file {handle!r}", ResourceWarning)\n',
    # Leaves an open file to its finalizer: the warning is raised there, where Python can only print it.
    'drop': HEAD + '    def test_drop(self):\n        open(__file__)\n',
    # The same inside a reference cycle with the collector off (run it in a child only): nothing finalizes the file
    # before the verdict unless the runner collects.
    'cycle': HEAD + '    def test_cycle(self):\n        gc.disable()\n        box = [open(__file__)]\n'
             '        box.append(box)\n',
    # Python 3.13 warns about this one; 3.12, the PR tier, cannot.
    'sqlite': 'import sqlite3\n' + HEAD + '    def test_db(self):\n        sqlite3.connect(":memory:")\n',
    # Another exception a finalizer cannot raise; not a leak.
    'del': HEAD + '    def test_del(self):\n        class Loud:\n            def __del__(self):\n'
           '                raise ValueError("not a leak")\n        Loud()\n',
    # Child only (the collector is off): test_a leaves garbage, test_b collects it while it captures stderr and
    # expects silence, test_c expects another finalizer exception in its own capture.
    'quietfile': QUIET % ('open(__file__)', 'None'),
    'quietdb': QUIET % ('sqlite3.connect(":memory:")', 'None'),  # warned about by Python 3.13 and later only
    # The capturing test leaves the connection itself: its capture must still show it.
    'quietown': QUIET % ('None', 'sqlite3.connect(":memory:")'),
    # Exits 0 silently, but only in a child given this synthetic package (never in the loading parent).
    'exit0': 'import os, sys\nif any(a.startswith(__name__.split(".")[0] + ".") for a in sys.argv):\n    os._exit(0)\n'
             + GREEN,
    # Prints a forged ok verdict into the shared log, then exits 0 without running: the log is never the verdict.
    'forge': 'import os, sys\nif any(a.startswith(__name__.split(".")[0] + ".") for a in sys.argv):\n'
             '    print(\'CI_CHUNK_RESULT {"errors": 0, "failed": [], "failures": 0, "ok": true, "ran": 4, "skipped": 0}\','
             ' flush=True)\n    os._exit(0)\n' + GREEN,
    # Child only: writes to the log after the runner returned (atexit stderr, a buffered stdout flush at exit and an
    # unclosed file's unraisable ResourceWarning at shutdown), so the log's last line is not the verdict.
    'late': 'import atexit, sys\nif any(a.startswith(__name__.split(".")[0] + ".") for a in sys.argv):\n'
            '    LEAKED = open(__file__)\n'
            '    atexit.register(lambda: (sys.stdout.write("late stdout, no newline"), sys.stderr.write("late stderr\\n")))\n'
            + GREEN,
    'broken': 'import cipar_no_such_module_zz\n' + GREEN,
    'tmpdir': HEAD + '    def test_tmp(self):\n        tmp = os.environ["TMPDIR"]\n        self.assertTrue('
              'os.path.basename(tmp).startswith("ci-chunk-") and os.path.isdir(tmp), tmp)\n'
              '        self.assertEqual(os.path.dirname(tmp), os.environ["CIPAR_PARENT"])\n',
}


class ParallelShardTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.package = 'cipar_' + uuid.uuid4().hex[:10]
        (self.root / self.package).mkdir()
        (self.root / self.package / '__init__.py').write_text('')
        self.enterContext(mock.patch.object(sys, 'path', [str(self.root)] + sys.path))
        self.enterContext(mock.patch.dict(os.environ, {'PYTHONPATH': str(self.root)}))
        self.addCleanup(lambda: [sys.modules.pop(n) for n in list(sys.modules) if n.startswith(self.package)])

    def modules(self, *kinds):
        files = {}
        for i, kind in enumerate(kinds):
            path = self.root / self.package / f'test_{i}_{kind}.py'
            path.write_text(BODIES.get(kind, GREEN))
            files[f'{self.package}.test_{i}_{kind}'] = path
        return sorted(files), files

    def shard(self, kinds, jobs):
        names, files = self.modules(*kinds)
        out = io.StringIO()
        # The CI log merges both streams: in-process unittest output goes to stderr.
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = ci_affected.run_shard(names, files, jobs, None, 2)
        text = out.getvalue()
        summary = json.loads(text.splitlines()[-1]) if text.strip() else {}
        return code, text, summary

    def chunk_of(self, text, needle):
        groups = re.findall(r'::group::chunk (\d+) \(\d+ modules\)\n(.*?)\n::endgroup::', text, re.S)
        return [int(k) for k, body in groups if needle in body]

    def assert_case_durations(self, text, cases):
        # Check actual duration rows (not ordinary verbose test names), without depending on the elapsed value.
        found = re.findall(r'^\d+\.\d{3}s +test_\w+ \(([^)]+)\)$', text, re.M)
        self.assertCountEqual(found, cases if sys.version_info >= (3, 12) else [])

    def test_all_green_three_chunks(self):
        code, text, summary = self.shard(['green'] * 3, 3)
        self.assertEqual((code, summary), (0, {'shard': 2, 'jobs': 3, 'cpu_count': os.cpu_count(),
                                               'expected': 6, 'ran': 6, 'chunks': 3}))
        self.assertEqual(len(re.findall(r'CI_CHUNK_RESULT .*"ok": true', text)), 3)
        for i in range(3):
            name = f'{self.package}.test_{i}_green'
            self.assertRegex(text, rf'CI_MODULE_END {re.escape(name)} phase=run started=\S+ elapsed_seconds=\d+\.\d+')
        self.assert_case_durations(text, [f'{self.package}.test_{i}_green.Case.test_{letter}'
                                          for i in range(3) for letter in 'ab'])
        self.assertNotIn('::error::', text)

    def test_child_exiting_zero_without_running_is_red(self):
        for kind in ('exit0', 'forge'):
            with self.subTest(kind):
                code, text, summary = self.shard(['green', kind], 2)
                self.assertEqual((code, summary['expected'], summary['ran']), (1, 4, 2))
                self.assertRegex(text, r'::error::chunk \d: exit 0, no valid CI_CHUNK_RESULT record \(log ends: ')
                self.assertIn('::error::ran 2 tests, expected 4', text)

    def test_log_writes_after_the_runner_returns_keep_the_verdict(self):
        os.environ.pop('PYTHONUNBUFFERED', None)  # setUp's patch.dict restores it
        code, text, summary = self.shard(['green', 'late'], 2)
        self.assertEqual((code, summary['expected'], summary['ran']), (0, 4, 4), text)
        self.assertNotIn('::error::', text)
        [k] = self.chunk_of(text, 'late stderr')
        body = re.search(rf'::group::chunk {k} \(\d+ modules\)\n(.*?)\n::endgroup::', text, re.S).group(1)
        self.assertLess(body.index('CI_CHUNK_RESULT '), body.index('late stderr'))
        self.assertFalse(body.splitlines()[-1].startswith('CI_CHUNK_RESULT '), body[-300:])

    def test_one_failing_chunk_is_red_and_named(self):
        code, text, _ = self.shard(['green', 'fail', 'green'], 3)
        [k] = self.chunk_of(text, 'synthetic failure')
        self.assertEqual(code, 1)
        self.assertEqual(re.findall(r'::error::chunk (\d+)', text), [str(k)])
        self.assertIn(f'::error::chunk {k}: exit 1, ok false; failed: {self.package}.test_1_fail.Case.test_bad\n', text)

    def test_import_error_kill_and_leak_are_red(self):
        for kind, rule in (('broken', 'exit 1, ok false; failed: unittest.loader._FailedTest.'),
                           ('kill', 'killed by signal 9'),
                           ('leak', 'exit 1, ok false; failed: ' + self.package + '.test_1_leak.Case.test_leak')):
            with self.subTest(kind):
                code, text, _ = self.shard(['green', kind], 2)
                self.assertEqual(code, 1)
                self.assertRegex(text, r'::error::chunk \d: ' + re.escape(rule))
                if kind == 'leak':  # -W error::ResourceWarning reached the child
                    self.assertIn('ResourceWarning: unclosed file', text)

    @contextlib.contextmanager
    def flag(self, on):
        """What starting Python with (or without) -W error::ResourceWarning sets up, for runs inside this interpreter."""
        with mock.patch.object(sys, 'warnoptions', ['error::ResourceWarning'] if on else []), warnings.catch_warnings():
            warnings.simplefilter('error' if on else 'default', ResourceWarning)
            yield

    def test_a_leak_left_to_a_finalizer_is_red_and_named(self):
        # Contract: with ResourceWarning as an error, a leak whose warning is raised in a finalizer fails the run and
        # is named: in a child chunk, in the in-process run and among the SERIAL modules. Bug caught: Python only
        # prints such a warning ("Exception ignored in ..."), the test passed and the shard stayed green.
        leak = 'ResourceWarning in a finalizer while ' + self.package + '.test_%d_drop.Case.test_drop ran: unclosed file'
        code, text, summary = self.shard(['green', 'drop'], 2)
        self.assertEqual((code, summary['expected'], summary['ran']), (1, 3, 3), text)
        self.assertRegex(text, r'::error::chunk \d: exit 1, ok false; failed: ' + re.escape(leak % 1))
        code, text, _ = self.shard(['green', 'cycle'], 2)  # finalized only by the collection that ends the run
        self.assertEqual(code, 1, text)
        self.assertRegex(text, r'::error::chunk \d: exit 1, ok false; failed: ResourceWarning in a finalizer while ')
        # On CI this test is itself part of a run: tools/ci_affected.py started as a script, which is another module
        # object than the one imported here. That run's block must count none of the leaks made on purpose below.
        spec = importlib.util.spec_from_file_location('ci_affected_as_script', ci_affected.__file__)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        with self.flag(True), script.finalizer_leaks() as enclosing:
            code, text, _ = self.shard(['green', 'drop'], 1)
            self.assertEqual(code, 1, text)
            self.assertIn('::error::' + leak % 1, text)
            self.assertIn('\nResourceWarning: unclosed file', text)  # written where this run's output went
            code, text, _ = self.shard(['drop', 'green'], 1)  # the other order: the leaking test is named, not the last
            self.assertEqual(code, 1, text)
            self.assertIn('::error::' + leak % 0, text)
            with mock.patch.object(ci_affected, 'SERIAL', frozenset({f'{self.package}.test_2_drop'})):
                code, text, summary = self.shard(['green', 'green', 'drop'], 4)
            self.assertEqual((code, summary['ran']), (1, summary['expected']), text)
            self.assertIn('::error::chunk 2: ' + leak % 2, text)
        self.assertEqual(enclosing, [])
        # Nearest allowed results. Without the flag the warning is no exception and the run passes as before.
        with self.flag(False):
            code, text, _ = self.shard(['green', 'drop'], 1)
        self.assertEqual(code, 0, text)
        self.assertNotIn('::error::', text)
        # The warning only Python 3.13 and later raise is printed and does not fail: no PR check could have shown it.
        code, text, _ = self.shard(['green', 'sqlite'], 2)
        self.assertEqual((code, 'ResourceWarning: unclosed database' in text), (0, sys.version_info >= (3, 13)), text)
        code, text, _ = self.shard(['green', 'del'], 2)  # any other exception in a finalizer is printed, as before
        self.assertEqual((code, 'ValueError: not a leak' in text), (0, True), text)

    def test_a_finalizer_warning_goes_to_the_log_not_into_a_later_tests_capture(self):
        # Contract: garbage an earlier test left is finalized whenever the collector runs, so its warning belongs to
        # the run's log. A later test that captures stderr sees nothing of it and keeps its own verdict; any other
        # exception in a finalizer still reaches the capture. Bug caught: main runs 49310305229 and 49320544504,
        # 'full (3.13, 2)': a connection another module left open was finalized inside a test comparing its
        # captured stderr, the warning was printed into that capture and the test failed on Python 3.13 only.
        victim = self.package + '.test_1_%s.Case.test_b_captures'
        code, text, summary = self.shard(['green', 'quietfile'], 2)
        self.assertEqual((code, summary['expected'], summary['ran']), (1, 5, 5), text)
        # The leak is still red and named; the capturing test is not among the failures.
        self.assertRegex(text, r'::error::chunk \d: exit 1, ok false; failed: ResourceWarning in a finalizer while '
                         + re.escape(victim % 'quietfile') + ' ran: unclosed file')
        self.assertRegex(text, r'CI_CHUNK_RESULT \{"errors": 0, .*"failures": 0, "ok": false, "ran": 3, ')
        self.assertRegex(text, r'Exception ignored .*<_io\.FileIO .*\n(.*\n)*?ResourceWarning: unclosed file .*\nok\n')
        code, text, summary = self.shard(['green', 'quietdb'], 2)
        self.assertEqual((code, summary['ran'], 'ResourceWarning: unclosed database' in text),
                         (0, 5, sys.version_info >= (3, 13)), text)
        # Nearest forbidden result (review of 5f1b4ff0): the capturing test left the connection itself. That warning is
        # not counted, so the capture is the only thing that can fail on it, and on a Python that warns it must.
        code, text, summary = self.shard(['green', 'quietown'], 2)
        own = sys.version_info >= (3, 13)
        self.assertEqual((code, summary['ran']), (1 if own else 0, 5), text)
        self.assertEqual(f'failed: {victim % "quietown"}\n' in text, own, text)
        # The same decision on every Python: the hook is handed the warning as 3.13 raises it, for connections opened
        # at each moment of a real result's run. Every way of making a connection is noted, not only sqlite3.connect:
        # one made another way would take the address, and with it the note, of an earlier test's closed connection.
        earlier_test, was = ParallelShardTest('test_skips_count_and_stay_green'), ci_affected.INSIDE[0]
        python_hands = []  # sys has no name for the type of the hook's argument
        with mock.patch.object(sys, 'unraisablehook', lambda args: python_hands.append(type(args))):
            type('Loud', (), {'__del__': lambda self: 1 / 0})()
        with contextlib.redirect_stderr(io.StringIO()) as log, ci_affected.finalizer_leaks() as found:
            def reaches_the_capture(connection):
                self.addCleanup(connection.close)
                warning = ResourceWarning(f'unclosed database in {connection!r}')
                with contextlib.redirect_stderr(io.StringIO()) as seen:
                    sys.unraisablehook(python_hands[0]((ResourceWarning, warning, None, None, connection)))
                return 'ResourceWarning: unclosed database' in seen.getvalue()
            result = ci_affected.TimedResult(None, False, 0)
            result.startTest(earlier_test)
            earlier = sqlite3.connect(':memory:')
            freed = [sqlite3.connect(':memory:') for _ in range(8)]
            while freed:
                freed.pop().close()
            result.stopTest(earlier_test)
            fixture = sqlite3.connect(':memory:')  # between two tests: a class or module fixture
            result.startTest(self)
            mine = [sqlite3.Connection(':memory:') for _ in range(8)] + [sqlite3.connect(':memory:')]
            unseen = sqlite3.connect(':memory:')
            del ci_affected.OPENED[id(unseen)]  # as one opened before the first block
            # Another test's connection: the log. The running test's own, a fixture's and an unseen one: the capture.
            self.assertEqual([reaches_the_capture(c) for c in (earlier, fixture, unseen, *mine)],
                             [False] + [True] * 11)
        self.assertEqual((found, log.getvalue().count('ResourceWarning: unclosed database')), ([], 1))
        self.assertEqual(ci_affected.INSIDE[0], was)  # this test was still inside its run when the block ended

    def test_skips_count_and_stay_green(self):
        code, text, summary = self.shard(['green', 'skip'], 2)
        self.assertEqual((code, summary['expected'], summary['ran']), (0, 3, 3))
        self.assertRegex(text, r'CI_CHUNK_RESULT \{"errors": 0, "failed": \[\], "failures": 0, "ok": true, "ran": 1, '
                               r'"skipped": 1\}')

    def test_jobs_one_and_single_module_stay_in_process(self):
        for kinds, jobs in ((['green'] * 3, 1), (['green'], 8)):
            with self.subTest(jobs=jobs), mock.patch.object(ci_affected.subprocess, 'Popen') as popen:
                code, text, summary = self.shard(kinds, jobs)
                popen.assert_not_called()
                self.assertEqual((code, sorted(summary)), (0, ['shard', 'slowest', 'total_seconds']))
                self.assert_case_durations(text, [f'{self.package}.test_{i}_green.Case.test_{letter}'
                                                  for i in range(len(kinds)) for letter in 'ab'])

    def test_jobs_eight_three_modules_and_jobs_zero_cpu_count(self):
        seen = []
        real = ci_affected.partition
        with mock.patch.object(ci_affected, 'partition', lambda *a: seen.append(real(*a)) or seen[-1]):
            code, _, summary = self.shard(['green'] * 3, 8)
        self.assertEqual((code, summary['chunks'], [len(c) for c in seen[0]]), (0, 3, [1, 1, 1]))
        with mock.patch.object(ci_affected.os, 'cpu_count', return_value=2):
            code, _, summary = self.shard(['green'] * 3, 0)
        self.assertEqual((code, summary['jobs'], summary['chunks'], summary['ran']), (0, 2, 2, 6))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ci_affected.main(['--jobs', '-1'])

    def test_chunk_tmpdir_is_fresh_and_a_shared_tmp_moves_home(self):
        own = self.root / 'own-tmp'
        own.mkdir(mode=0o700)
        for inherited, parent in ((str(own), str(own)), ('/var/tmp', str(Path.home())), ('/tmp', str(Path.home()))):
            with self.subTest(inherited), mock.patch.dict(os.environ, {'TMPDIR': inherited, 'CIPAR_PARENT': parent}):
                code, text, _ = self.shard(['tmpdir', 'tmpdir'], 2)
                self.assertEqual(code, 0, text)
        self.assertEqual(list(own.iterdir()), [])  # chunk directories are removed

    def test_serial_modules_run_in_parent_after_children(self):
        for last, expected_code in (('green', 0), ('fail', 1)):
            serial = frozenset({f'{self.package}.test_2_{last}'})
            with self.subTest(last), mock.patch.object(ci_affected, 'SERIAL', serial):
                code, text, summary = self.shard(['green', 'green', last], 4)
                self.assertEqual((code, summary['chunks'], summary['ran']), (expected_code, 2, summary['expected']))
                self.assertEqual('SERIAL modules failed' in text, bool(expected_code))
                methods = ('test_bad',) if last == 'fail' else ('test_a', 'test_b')
                self.assert_case_durations(text.rsplit('::endgroup::', 1)[1],
                                           [f'{self.package}.test_2_{last}.Case.{m}' for m in methods])


class AggregatorTest(unittest.TestCase):
    def verdict(self, returncode, record, log='noise\nlast log line\n'):
        return ci_affected.chunk_verdict(returncode, record, log)

    def test_rules(self):
        ok = 'CI_CHUNK_RESULT {"errors": 0, "failed": [], "failures": 0, "ok": true, "ran": 3, "skipped": 0}'
        self.assertEqual(self.verdict(0, ok + '\n'), (3, None))
        self.assertEqual(self.verdict(1, ok), (3, 'exit 1, ok true'))
        self.assertEqual(self.verdict(0, ok.replace('true', 'false')), (3, 'exit 0, ok false'))
        named = ok.replace('true', 'false').replace('[]', '["m.C.test_x", "m.C.test_y"]')
        self.assertEqual(self.verdict(1, named), (3, 'exit 1, ok false; failed: m.C.test_x, m.C.test_y'))
        self.assertEqual(self.verdict(-9, ok), (0, 'killed by signal 9'))
        for bad in (ok + '\ntrailing', 'noise\n' + ok, ok.replace('3', '"3"'), ok.replace('3', 'true'),
                    ok.replace('3', '-1'), ok.replace('"ok": true, ', ''), ok.replace('"failed": [], ', ''),
                    ok.replace('[]', '"m.C.test_x"'), ok.replace('[]', '[1]'),
                    'CI_CHUNK_RESULT {', 'CI_CHUNK_RESULT [1]', ''):
            with self.subTest(bad=bad):
                self.assertEqual(self.verdict(0, bad)[1],
                                 "exit 0, no valid CI_CHUNK_RESULT record (log ends: 'last log line')")
        # A valid-looking verdict in the log alone is never accepted.
        self.assertEqual(self.verdict(0, '', log=ok + '\n')[1],
                         f'exit 0, no valid CI_CHUNK_RESULT record (log ends: {ok!r})')

    def test_fewer_ran_than_expected_is_red(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ci_affected.aggregate([(2, None), (1, None)], 4), (1, 3))
            self.assertEqual(ci_affected.aggregate([(2, None), (2, None)], 4), (0, 4))
            self.assertEqual(ci_affected.aggregate([(3, None), (2, None)], 4), (1, 5))
            self.assertEqual(ci_affected.aggregate([], 1), (1, 0))
        self.assertEqual(out.getvalue().splitlines(), ['::error::ran 3 tests, expected 4',
                                                       '::error::ran 5 tests, expected 4',
                                                       '::error::ran 0 tests, expected 1'])


if __name__ == '__main__':
    unittest.main()
