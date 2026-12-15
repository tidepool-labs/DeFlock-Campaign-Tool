"""Conservative changed-area selection. Unknown input always selects the full set."""


import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
from datetime import datetime, timezone
import faulthandler
import gc
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import unittest

ROOT = Path(__file__).resolve().parents[1]
# Source-test owners. Installed-wheel tests are a separate artifact contract.
# These modules are not also run by broad source discovery.
OWNERS = {
    'records-wp5': 'catalog_stage catalog_stage_drift ledger_catalog pipeline_composition',
    'records-recovery': 'recovery publication_review_bridge',
    'records-runner': 'mail_delta runner export_proof runner_wp1_overlay runner_reliability',
    'records-extraction': 'extraction_routes extraction_ledger extraction_validation ocr_closed_cas workbook_policy extraction_inherited_budget reconciliation_crash_composition',
    'records-detectors': 'detectors detector_persistence',
    'records-queue': 'queue_runtime queue queue_scope queue_integration',
    'records-imap': 'imap_intake imap_config_sources imap_failure_codes',
    'records-native-msg': 'mail_wire_intake native_completion rfc822_consumer',
    'records-controller-kernel-faults': 'controller_kernel_faults',
    'records-run': 'runtime run_slice publish run_pdf_ocr review_retirement publish_authority proposal_provenance context_revision context_runtime unattended_context unattended_resume run_safety native_extract t12_harness_strictness t13_receipt_tooling runtime_disk_preflight',
    'records-portal': 'portal_intake portal_legacy_approval',
}
PERMANENT = {'records-wp5', 'records-recovery', 'runner', 'campaign-install', 'workers'}
SOURCE_OWNERS = {
    'tests.records.test_' + suffix: owner
    for owner, suffixes in OWNERS.items() for suffix in suffixes.split()
}
SOURCE_OWNERS.update({
    'tests.test_records_portal' + suffix: 'records-portal'
    for suffix in ('', '_https', '_repairs', '_runner_contract', '_wp1', '_fetch_plan', '_clock_contract')
})
SOURCE_OWNERS.update({
    'tests.test_' + suffix: 'campaign-install'
    for suffix in ('campaign_install_resources', 'campaign_wheel_harness', 'cli', 'discovery', 'kit', 'law')
})
SOURCE_OWNERS.update({
    'tests.test_' + suffix: 'runner' for suffix in ('outbox', 'outbox_gateway', 'redact')
})
SOURCE_OWNERS['tests.test_review_fixture'] = 'workers'


def owner(name, tier):
    assigned = 'runner' if name.startswith('tests.runner.') else SOURCE_OWNERS.get(name, 'offline')
    return assigned if tier == 'full' or assigned in PERMANENT else 'offline'


def select(paths, graph, modules):
    selected = set()
    for path in paths:
        if not path.endswith('.py') or path.endswith('/__init__.py'):
            return set(modules)
        name = path[:-3].replace('/', '.')
        if name not in graph:
            return set(modules)
        affected = {name}
        while True:
            expanded = affected | {key for key, imports in graph.items() if imports & affected}
            if expanded == affected:
                break
            affected = expanded
        matches = affected & modules
        if not matches:
            return set(modules)
        selected.update(matches)
    return selected or set(modules)


def inventory():
    """Tracked files only, so generated build copies never enter discovery.

    A test module is a tracked test_*.py under a directory named tests: tests/** and a package's own tests directory
    (campaign_tool/records/gates/tests). A script named test_* outside any tests directory (tools/) is not one."""
    raw = subprocess.check_output(['git', 'ls-files', '-z', '*.py'], cwd=ROOT)
    files = {p[:-3].replace('/', '.'): ROOT / p
             for p in raw.decode().split('\0') if p and not p.endswith('/__init__.py')}
    modules = {name for name, path in files.items()
               if 'tests' in name.split('.')[:-1] and path.name.startswith('test_')}
    if not modules:
        raise RuntimeError('no test modules discovered')
    return files, modules


def graph_for(files):
    graph = {}
    dynamic = set()
    for name, path in files.items():
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                prefix = name.split('.')[:-node.level] if node.level else []
                base = '.'.join(prefix + ([node.module] if node.module else []))
                imports.add(base)
                imports.update(base + '.' + alias.name for alias in node.names)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # CLI/dynamic imports are not represented by the import graph.
                if 'campaign_tool' in node.value or 'runner' in node.value:
                    dynamic.add(name)
        graph[name] = imports
    return graph, dynamic


WEIGHTS = ROOT / 'tools' / 'ci_shard_weights.json'
BYTES_PER_SECOND = 4300  # Fit on run 41216922578 attempt 4: 5,857,704 bytes / 1,375 s over its 361 modules.


def load_weights(path=WEIGHTS):
    """Measured seconds per module, or None (size packing) on any defect; never raises."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('version') != 1:
            raise ValueError('not version 1')
        seconds = data.get('seconds')
        if not isinstance(seconds, dict) or not all(type(v) is int and v >= 1 for v in seconds.values()):
            raise ValueError('seconds must map modules to ints >= 1')
        return seconds
    except (OSError, ValueError) as error:
        print(f'::warning::shard weights unavailable ({error}); packing by size', flush=True)
        return None


def partition(names, files, count, weights=None):
    """Measured-time-first packing (unmeasured: size estimate); deterministic, disjoint, nonempty shards."""
    def cost(name):
        if weights is not None and name in weights:
            return weights[name]
        size = files[name].stat().st_size
        return size if weights is None else max(1, size // BYTES_PER_SECOND)
    bins = [[] for _ in range(count)]
    loads = [0] * count
    for name in sorted(names, key=lambda n: (-cost(n), n)):
        index = min(range(count), key=lambda i: (loads[i], i))
        bins[index].append(name)
        loads[index] += cost(name)
    return [sorted(bucket) for bucket in bins]


class TimedResult(unittest.TextTestResult):
    """Per-module wall time; a loader _FailedTest counts under its own module."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seconds, self._start = {}, time.perf_counter()

    def startTest(self, test):
        self._start = time.perf_counter()
        RUNNING[0] = INSIDE[0] = test.id()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        INSIDE[0] = None
        module = type(test).__module__
        self.seconds[module] = self.seconds.get(module, 0.0) + time.perf_counter() - self._start


RUNNING = ['(no test yet)']  # id of the last test TimedResult started, for finalizer_leaks
# Python 3.13 added this warning. PR runs use 3.12 and cannot show it, so failing on it would turn main red for a leak
# no PR check can see. It stays printed.
MAIN_ONLY_LEAK = 'unclosed database in <sqlite3.Connection'
INSIDE = [None]  # the same id as RUNNING, but only between that test's startTest and stopTest
OPENED = {}  # id() of a sqlite connection -> INSIDE[0] when it was opened; an id is unique while its object lives
HOOKED = []


def note_connection(event, args, opened=OPENED, inside=INSIDE, key=id):
    """Audit hook: every sqlite connection made in this process, however it is made (sqlite3.connect, a patched or
    saved connect, the class itself). Its names are bound here because it still runs while the interpreter shuts down.
    """
    if event == 'sqlite3.connect/handle':
        opened[key(args[0])] = inside[0]


@contextlib.contextmanager
def finalizer_leaks():
    """-> list of 'ResourceWarning in a finalizer while <test> ran: ...' lines, complete when the block has ended.

    -W error::ResourceWarning turns a leak's warning into an exception, but a finalizer cannot raise: Python prints
    "Exception ignored in ..." and the test that leaked passes. This hook counts those. A warning under any other
    filter is not an exception and is not counted, so a run without the flag behaves as before.
    Garbage in a reference cycle is finalized whenever the collector runs, so a line names the test running at that
    moment: the leak is in that test or an earlier one of the same process. One collection when the block ends makes
    the count independent of when the collector ran. What is still referenced then (a module global) is finalized at
    interpreter shutdown, after the verdict, and is not counted.
    For the same reason such a warning is written to the stream that was sys.stderr when the block began (the run's
    log), not to the one in place when the collector ran: a test that captures stderr would get the text of an earlier
    test's leak in its capture and fail in its place. Any other exception in a finalizer is printed as before.
    One warning goes to the log only for another test's connection: MAIN_ONLY_LEAK is not counted, so a test's stderr
    capture is the only thing that can fail on it. note_connection records the test inside whose run a connection
    was opened. A connection opened inside another test's run goes to the log. One the running test opened, one
    opened outside any test (import, a class or module fixture) and one opened before the first block are printed
    where Python prints them, so a test that captures stderr around its own leak still fails.
    """
    found, previous, was, log = [], sys.unraisablehook, (RUNNING[0], INSIDE[0]), sys.stderr
    # A selector test can run a shard inside this interpreter: its block counts its own leaks and the outer one does
    # not. The outer block is the CI run itself, this file started as a script, so another module object than the one
    # the test imported: the printer travels on the hook, where both copies find it.
    show = getattr(previous, 'finalizer_leaks_printer', previous)
    if not HOOKED:  # an audit hook cannot be removed; outside a block it only keeps its notes
        sys.addaudithook(note_connection)
        HOOKED.append(True)

    def hook(unraisable):
        if not isinstance(unraisable.exc_value, ResourceWarning):
            return show(unraisable)
        if not str(unraisable.exc_value).startswith(MAIN_ONLY_LEAK):
            text = ' '.join(str(unraisable.exc_value).split())  # one line: it goes into a record and an ::error:: line
            found.append(f'ResourceWarning in a finalizer while {RUNNING[0]} ran: {text}'[:240])
        elif OPENED.pop(id(unraisable.object), None) in (None, INSIDE[0]):
            return show(unraisable)
        # Python's own wording, without putting sys.stderr aside for it: another thread may be writing there.
        where = '' if unraisable.object is None else f' {unraisable.object!r}'
        lines = traceback.format_exception(unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback)
        log.write(f'{unraisable.err_msg or "Exception ignored in"}:{where}\n{"".join(lines)}')
        log.flush()

    hook.finalizer_leaks_printer = show
    sys.unraisablehook = hook
    try:
        yield found
        gc.collect()
    finally:
        sys.unraisablehook, (RUNNING[0], INSIDE[0]) = previous, was


def slowest(seconds, limit=10):
    ranked = sorted(seconds.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return [[module, round(value, 1)] for module, value in ranked]


def case_runner(stream=None, resultclass=None):
    # Main also runs on Python 3.11, before native case durations were available.
    if sys.version_info >= (3, 12):
        return unittest.TextTestRunner(stream=stream, verbosity=2, resultclass=resultclass, durations=20)
    return unittest.TextTestRunner(stream=stream, verbosity=2, resultclass=resultclass)


def run_timed(suite, shard, stream=None):
    start = time.perf_counter()
    with finalizer_leaks() as leaks:
        result = case_runner(stream, TimedResult).run(suite)
    for leak in leaks:
        print(f'::error::{leak}', flush=True)
    print(json.dumps({'shard': shard, 'total_seconds': round(time.perf_counter() - start, 1),
                      'slowest': slowest(result.seconds)}, sort_keys=True), flush=True)
    return 0 if result.wasSuccessful() and not leaks else 1


# Full jobs have 35 minutes; leave room above the heaviest known module
# without letting a single wedged module consume the whole job.
MODULE_TIMEOUT = 600


@contextlib.contextmanager
def module_window(name, phase):
    started = datetime.now(timezone.utc).isoformat(timespec='seconds')
    clock = time.perf_counter()
    label = f'{name} phase={phase} started={started}'
    print(f'CI_MODULE_START {label} timeout_seconds={MODULE_TIMEOUT}', flush=True)
    # A selector test can invoke us again in the same interpreter. The
    # process-wide faulthandler timer still belongs to that outer module.
    owns_watchdog = not getattr(faulthandler, '_ci_affected_watchdog_active', False)
    if owns_watchdog:
        faulthandler.dump_traceback_later(MODULE_TIMEOUT, file=2, exit=True)
        setattr(faulthandler, '_ci_affected_watchdog_active', True)
    try:
        yield
    finally:
        if owns_watchdog:
            faulthandler.cancel_dump_traceback_later()
            delattr(faulthandler, '_ci_affected_watchdog_active')
        print(f'CI_MODULE_END {label} elapsed_seconds={time.perf_counter() - clock:.3f}', flush=True)


def load_modules(names):
    loaded = {}
    for name in names:
        with module_window(name, 'load'):
            loaded[name] = unittest.defaultTestLoader.loadTestsFromName(name)
    return loaded


class ModuleSuite(unittest.TestSuite):
    def __init__(self, names, loaded):
        super().__init__()
        self.names = names
        self.loaded = loaded

    def run(self, result, debug=False):
        # PR #1823 review t_d8bf528c: run children as nested suites so they
        # don't tear down fixtures on their own. Finish each module's fixtures
        # inside its watchdog window and clear the class before the next module.
        top_level = not getattr(result, '_testRunEntered', False)
        if top_level:
            result._testRunEntered = True
        try:
            for name in self.names:
                if result.shouldStop:
                    break
                with module_window(name, 'run'):
                    self.loaded[name].run(result, debug)
                    self._tearDownPreviousClass(None, result)
                    self._handleModuleTearDown(result)
                    result._previousTestClass = None
        finally:
            if top_level:
                result._testRunEntered = False
        return result


# In-process after the children (<= 5 modules); add one only with its parallel-only failing CI run as evidence.
# test_fa21_report_finite: its whole-repo listing saw a sibling chunk's __pycache__ write (run 41252980614, shard 2;
# run 41255540962: campaign_tool/__pycache__/law.*.pyc).
# test_fa24_notice_href: its whole-repo byte snapshot saw a sibling chunk's build/outcome-comparison/ writes
# (run 41399248333, shard 0: tearDownModule A6).
# tests.records.test_host_check: NoMutation.test_real_host_class_runs_only_fixed_readonly_commands snapshots the whole
# repo and saw a sibling chunk's build/outcome-comparison/ writes (PR #1035, 'affected (4)', head 25b3b925).
# tests.records.test_fa97: its whole-repo copy lost a sibling chunk's scratch directory in the middle of the copy
# (run 49179822137, 'full (3.12, 3)'; run 48690400519, 'full (3.12, 0)' and 'full (3.11, 0)': shutil.Error,
# No such file or directory: <checkout>/tmp????????).
SERIAL = frozenset({'tests.test_fa21_report_finite', 'tests.test_fa24_notice_href', 'tests.records.test_host_check',
                    'tests.records.test_fa97'})
RESULT = 'CI_CHUNK_RESULT '


NAMED = 5  # failing test ids carried in a record and named in its ::error:: line


def run_modules(names, record_path):
    """--jobs child: run names; the verdict goes to record_path (O_EXCL), never only to the shared log.

    Interpreter shutdown can still write to the log after this returns (unraisable warnings, atexit hooks, a
    block-buffered flush); the record file is written once here and nothing else opens it.
    """
    sys.path.insert(0, str(ROOT))
    with finalizer_leaks() as leaks:
        result = case_runner(resultclass=TimedResult).run(ModuleSuite(names, load_modules(names)))
    ok = result.wasSuccessful() and result.testsRun > 0 and not leaks
    bad = [test.id() for test, _ in result.failures + result.errors] + [t.id() for t in result.unexpectedSuccesses]
    bad += leaks
    line = RESULT + json.dumps({'ran': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors),
                                'skipped': len(result.skipped), 'ok': ok, 'failed': bad[:NAMED]}, sort_keys=True)
    print(json.dumps({'chunk_slowest': slowest(result.seconds)}), flush=True)
    print(line, flush=True)  # for the reader; the parent decides from the record file only
    fd = os.open(record_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as record:
        record.write(line + '\n')
    return 0 if ok else 1


def chunk_verdict(returncode, record, log=''):
    """(ran, problem); problem is None only for exit 0 and a record that is one ok CI_CHUNK_RESULT line."""
    if returncode < 0:
        return 0, f'killed by signal {-returncode}'
    lines = record.splitlines()
    try:
        if len(lines) != 1 or not lines[0].startswith(RESULT):
            raise ValueError
        result = json.loads(lines[0][len(RESULT):])
        ran, ok, failed = result['ran'], result['ok'], result['failed']
        if (type(ran) is not int or ran < 0 or type(ok) is not bool or type(failed) is not list
                or not all(type(name) is str for name in failed)):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        tail = (log.strip().splitlines() or [''])[-1][-200:]
        return 0, f'exit {returncode}, no valid {RESULT.strip()} record (log ends: {tail!r})'
    if returncode or not ok:
        named = f'; failed: {", ".join(failed)}' if failed else ''
        return ran, f'exit {returncode}, ok {str(ok).lower()}{named}'
    return ran, None


def aggregate(verdicts, expected):
    """0 only if every chunk passed and sum(ran) == expected; prints each failed rule."""
    problems = [f'chunk {k}: {problem}' for k, (_, problem) in enumerate(verdicts) if problem]
    ran = sum(r for r, _ in verdicts)
    if ran != expected:
        problems.append(f'ran {ran} tests, expected {expected}')
    for problem in problems:
        print(f'::error::{problem}', flush=True)
    return (1 if problems else 0), ran


def run_parallel(names, files, jobs, weights, expected, shard, loaded):
    serial = sorted(SERIAL & set(names))
    rest = [name for name in names if name not in SERIAL]
    chunks = partition(rest, files, min(jobs, len(rest)), weights) if rest else []
    # Host fixtures refuse a world-writable ancestor and move a shared /tmp or /var/tmp TMPDIR to home; so do chunks.
    inherited = os.environ.get('TMPDIR') or '/tmp'
    parent = str(Path.home()) if inherited in ('/tmp', '/var/tmp') else inherited
    with contextlib.ExitStack() as stack:
        children = []
        for k, chunk in enumerate(chunks):
            out = stack.enter_context(tempfile.TemporaryFile())
            tmp = tempfile.mkdtemp(prefix=f'ci-chunk-{k}-', dir=parent)
            stack.callback(shutil.rmtree, tmp, True)
            # The verdict channel: a fresh file outside the chunk's TMPDIR that the merged log never reaches.
            record = Path(tempfile.mkdtemp(prefix=f'ci-record-{k}-', dir=parent)) / 'record'
            stack.callback(shutil.rmtree, record.parent, True)
            children.append((out, record, subprocess.Popen(
                [sys.executable, '-B', '-W', 'error::ResourceWarning', str(Path(__file__).resolve()),
                 '--record', str(record), '--run-modules', *chunk], cwd=ROOT, env={**os.environ, 'TMPDIR': tmp},
                stdout=out, stderr=subprocess.STDOUT)))
        verdicts_by_chunk = {}
        # A failure in chunk 1 must be visible even while chunk 0 is still running.
        with ThreadPoolExecutor(max_workers=max(1, len(children))) as pool:
            pending = {pool.submit(child.wait): k for k, (_, _, child) in enumerate(children)}
            for done in as_completed(pending):
                k = pending[done]
                out, record, _ = children[k]
                out.seek(0)
                text = out.read().decode('utf-8', 'replace')
                print(f'::group::chunk {k} ({len(chunks[k])} modules)\n{text.rstrip()}\n::endgroup::', flush=True)
                try:
                    written = record.read_text(encoding='utf-8')
                except (OSError, UnicodeDecodeError):
                    written = ''
                verdicts_by_chunk[k] = chunk_verdict(done.result(), written, text)
        verdicts = [verdicts_by_chunk[k] for k in range(len(chunks))]
    if serial:
        with finalizer_leaks() as leaks:
            result = case_runner(resultclass=TimedResult).run(ModuleSuite(serial, loaded))
        problems = ([] if result.wasSuccessful() else ['SERIAL modules failed']) + leaks[:NAMED]
        verdicts.append((result.testsRun, '; '.join(problems) or None))
    code, ran = aggregate(verdicts, expected)
    print(json.dumps({'shard': shard, 'jobs': jobs, 'cpu_count': os.cpu_count(), 'expected': expected,
                      'ran': ran, 'chunks': len(chunks)}), flush=True)
    return code


def run_shard(names, files, jobs, weights, shard):
    sys.path.insert(0, str(ROOT))
    loaded = load_modules(names)
    expected = sum(suite.countTestCases() for suite in loaded.values())
    if not expected:
        raise RuntimeError('empty test suite; refusing silent success')
    jobs = jobs or os.cpu_count() or 1
    if jobs == 1 or len(names) < 2:
        return run_timed(ModuleSuite(names, loaded), shard)
    return run_parallel(names, files, jobs, weights, expected, shard, loaded)


def self_test():
    """Exercise selector logic with synthetic modules, not repository tests."""
    import tempfile
    graph = {'app.alpha': set(), 'app.beta': {'app.alpha'},
             'tests.test_alpha': {'app.beta'}, 'tests.test_other': set()}
    modules = {'tests.test_alpha', 'tests.test_other'}
    assert select(['app/alpha.py'], graph, modules) == {'tests.test_alpha'}
    for path in ('unknown/file', 'app/missing.py', 'app/__init__.py', 'fixture.json'):
        assert select([path], graph, modules) == modules
    assert select([], graph, modules) == modules
    assert select(['app/alpha.py', 'unknown'], graph, modules) == modules
    assert owner('tests.records.test_queue', 'full') == 'records-queue'
    assert owner('tests.records.test_queue', 'pr') == 'offline'
    assert owner('tests.records.test_recovery', 'pr') == 'records-recovery'
    with tempfile.TemporaryDirectory() as directory:
        paths = {}
        for name, body in {'app.alpha': 'VALUE = 1', 'app.beta': 'from .alpha import VALUE',
                           'tests.test_alpha': 'from app.beta import VALUE',
                           'tests.test_other': 'VALUE = 2'}.items():
            path = Path(directory) / (name + '.py')
            path.write_text(body)
            paths[name] = path
        parsed, _ = graph_for(paths)
        assert select(['app/alpha.py'], parsed, modules) == {'tests.test_alpha'}
        bins = partition(set(paths), paths, 3)
        assert all(bins) and sum(map(len, bins)) == len(paths)
        assert set().union(*map(set, bins)) == set(paths)
        assert bins == partition(set(paths), paths, 3)
    print('affected selector: synthetic selection, fallback, ownership and sharding OK')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tier', choices=('pr', 'full'), default='pr')
    parser.add_argument('--base', default='HEAD^1')
    parser.add_argument('--shard', type=int, default=0)
    parser.add_argument('--shards', type=int, default=1)
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--inventory', action='store_true')
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--jobs', type=int, default=1, help='child processes per shard; 0 = os.cpu_count()')
    parser.add_argument('--run-modules', nargs='+', help=argparse.SUPPRESS)
    parser.add_argument('--record', help=argparse.SUPPRESS)
    parser.add_argument('--skip-full-tier', action='store_true',
                        help='PR tier inside a workflow run whose full tier also runs: leave that tier\'s modules to it')
    args = parser.parse_args(argv)
    if args.skip_full_tier and args.tier != 'pr':
        parser.error('--skip-full-tier belongs to --tier pr')
    if args.self_test:
        return self_test()
    if args.run_modules:
        if not args.record:
            parser.error('--run-modules needs --record')
        return run_modules(args.run_modules, args.record)
    if args.jobs < 0:
        parser.error('jobs must be >= 0')
    if not 0 <= args.shard < args.shards:
        parser.error('shard must be in [0, shards)')
    files, modules = inventory()
    if args.inventory:
        print(json.dumps({name: owner(name, args.tier) for name in sorted(modules)}, indent=2))
        return 0
    available = {name for name in modules if owner(name, args.tier) == 'offline'}
    selected = available
    if args.tier == 'pr':
        try:
            paths = subprocess.check_output(
                ['git', 'diff', '--name-only', '-z', args.base, 'HEAD'], cwd=ROOT).decode().split('\0')
            paths = [p for p in paths if p]
            graph, dynamic = graph_for(files)
            selected = select(paths, graph, available)
            # Shared/core changes are intentionally broad, even with static imports.
            if any(p.startswith('campaign_tool/records/ledger/') or p in (
                    'campaign_tool/records/runtime.py', 'campaign_tool/records/run_stages.py') for p in paths):
                selected = available
            elif any(not p.startswith('tests/') for p in paths):
                selected |= dynamic & available
        except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as error:
            print(f'::warning::Affected mapping unavailable ({error}); full source selection', flush=True)
            selected = available
    # Every shard set covers this smoke contract once, even for very narrow changes.
    smoke = 'tests.test_comprehension_contract'
    selected.add(smoke)
    if args.skip_full_tier:
        # The full tier of the same workflow run executes these modules on the same commit; a second run here adds
        # no coverage. What stays is what only this tier runs, and a shard left with nothing runs the smoke contract.
        selected = selected - ({name for name in modules if owner(name, 'full') == 'offline'} - {smoke})
    elif len(selected) < args.shards:
        selected = available | {smoke}
    weights = load_weights()
    buckets = partition(selected, files, args.shards, weights)
    names = buckets[args.shard] or ([smoke] if args.skip_full_tier else [])
    if not names:
        raise RuntimeError('empty shard; refusing silent success')
    print(json.dumps({'tier': args.tier, 'shard': args.shard, 'selected_modules': names}), flush=True)
    if args.list:
        return 0
    return run_shard(names, files, args.jobs, weights, args.shard)


if __name__ == '__main__':
    raise SystemExit(main())
