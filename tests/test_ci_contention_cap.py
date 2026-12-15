"""Bounded executor candidate; real synthetic I/O, not hosted performance evidence."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tools import ci_affected, ci_main_tip

PACKAGE = 'ci_contention_fixture'
PAYLOAD = bytes(range(256)) * 16384  # 4 MiB per test, identical across settings.
PAYLOAD_HASH = hashlib.sha256(PAYLOAD).hexdigest()
FIXTURE = '''import hashlib, json, os, signal, tempfile, unittest, warnings
from pathlib import Path

class Case(unittest.TestCase):
    def exercise(self):
        identity = self.id()
        root = Path(os.environ['CICAP_EVENTS'])
        event = {'id': identity, 'pid': os.getpid(), 'tmpdir': os.environ['TMPDIR']}
        (root / (identity + '.json')).write_text(json.dumps(event))
        payload = bytes(range(256)) * 16384
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'payload'
            path.write_bytes(payload)
            with path.open('rb') as handle:
                os.fsync(handle.fileno())
                actual = handle.read()
            self.assertEqual(len(actual), 4194304)
            self.assertEqual(hashlib.sha256(actual).hexdigest(), %r)
        if KIND == 'fail':
            self.fail('synthetic assertion')
        if KIND == 'skip':
            self.skipTest('synthetic skip')
        if KIND == 'warning':
            warnings.warn('synthetic resource warning', ResourceWarning)
        if KIND == 'kill':
            os.kill(os.getpid(), signal.SIGKILL)

    def test_a(self):
        self.exercise()

    def test_b(self):
        self.exercise()
''' % PAYLOAD_HASH
# A pipe launch barrier makes live-process observation deterministic; no sleeps or
# synthetic delay masquerading as I/O. Release all children once fan-out is complete.
BOOTSTRAP = '''import os, runpy, sys
fd, root, script = int(sys.argv[1]), sys.argv[2], sys.argv[3]
os.read(fd, 1)
os.close(fd)
sys.path.insert(0, root)
sys.argv = sys.argv[3:]
runpy.run_path(script, run_name='__main__')
'''


class Comparison(unittest.TestCase):
    def compare(self, jobs, cpu=4, count=4, kind='green', serial=False):
        with tempfile.TemporaryDirectory(prefix='ci-cap-') as directory:
            root = Path(directory)
            package = root / PACKAGE
            package.mkdir()
            (package / '__init__.py').write_text('')
            events = root / 'events'
            events.mkdir()
            bootstrap = root / 'launch.py'
            bootstrap.write_text(BOOTSTRAP)
            files = {}
            for i in range(count):
                body = 'KIND = %r\n' % (kind if i == 0 else 'green') + FIXTURE
                if kind == 'import' and i == 0:
                    body = 'import ci_cap_missing_module\n' + body
                path = package / f'test_{i}.py'
                path.write_text(body)
                files[f'{PACKAGE}.test_{i}'] = path
            names = sorted(files)
            hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()}
            children, results, peak = [], [], 0
            chunks = min(jobs or cpu, count - int(serial))
            read_fd, write_fd = os.pipe()
            real_popen = subprocess.Popen
            real_run = unittest.TextTestRunner.run

            def spawn(argv, **kwargs):
                nonlocal peak, write_fd
                # Keep interpreter flags and the actual, unchanged selector script.
                command = argv[:4] + [str(bootstrap), str(read_fd), str(root)] + argv[4:]
                child = real_popen(command, pass_fds=(read_fd,), **kwargs)
                children.append(child)
                peak = max(peak, sum(c.poll() is None for c in children))
                if len(children) == chunks:
                    os.close(write_fd)
                    write_fd = None
                return child

            def record_run(runner, suite):
                if serial:
                    self.assertTrue(all(c.poll() is not None for c in children), 'serial starts after children exit')
                result = real_run(runner, suite)
                results.append({'ran': result.testsRun, 'failures': len(result.failures),
                                'errors': len(result.errors), 'skipped': len(result.skipped)})
                return result

            out, err = io.StringIO(), io.StringIO()
            started = time.monotonic()
            try:
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.object(sys, 'path', [str(root)] + sys.path))
                    stack.enter_context(mock.patch.dict(os.environ, {'TMPDIR': str(root), 'CICAP_EVENTS': str(events)}))
                    stack.enter_context(mock.patch.object(ci_affected.os, 'cpu_count', return_value=cpu))
                    stack.enter_context(mock.patch.object(ci_affected.subprocess, 'Popen', side_effect=spawn))
                    stack.enter_context(mock.patch.object(unittest.TextTestRunner, 'run', record_run))
                    stack.enter_context(mock.patch.object(ci_affected, 'SERIAL', frozenset(names[-1:]) if serial else frozenset()))
                    stack.enter_context(contextlib.redirect_stdout(out))
                    stack.enter_context(contextlib.redirect_stderr(err))
                    code = ci_affected.run_shard(names, files, jobs, None, 0)
                elapsed = time.monotonic() - started
                text = out.getvalue() + err.getvalue()
                records = [json.loads(line[len(ci_affected.RESULT):]) for line in out.getvalue().splitlines()
                           if line.startswith(ci_affected.RESULT)]
                summary = json.loads(out.getvalue().splitlines()[-1])
                completed = records + results
                counts = {key: sum(r[key] for r in completed) for key in ('ran', 'failures', 'errors', 'skipped')}
                entries = [json.loads(p.read_text()) for p in sorted(events.glob('*.json'))]
                ids = sorted(entry['id'] for entry in entries)
                self.assertEqual(len(ids), len(set(ids)), 'no duplicate test execution')
                if children:
                    self.assertTrue(all(c.poll() is not None for c in children))
                    self.assertEqual(list(root.glob('ci-chunk-*')), [], 'child TMPDIR cleanup')
                    self.assertEqual(list(root.glob('ci-record-*')), [], 'record cleanup')
                    tmpdirs = {e['tmpdir'] for e in entries if e['pid'] != os.getpid()}
                    self.assertTrue(all(Path(p).parent == root for p in tmpdirs))
                    self.assertTrue(all(not Path(p).exists() for p in tmpdirs))
                    pids = {e['pid'] for e in entries if e['pid'] != os.getpid()}
                    self.assertEqual(len(tmpdirs), len(pids), 'one fresh TMPDIR per child')
                if serial:
                    self.assertEqual({e['pid'] for e in entries if '.test_3.' in e['id']}, {os.getpid()})
                return {'jobs': jobs, 'cpu': cpu, 'modules': names, 'fixture_hashes': hashes,
                        'payload_sha256': PAYLOAD_HASH, 'elapsed_seconds': round(elapsed, 6),
                        'peak_children': peak, 'exit': code, 'expected': summary.get('expected', 2 * count),
                        'ran': summary.get('ran', counts['ran']), 'counts': counts, 'test_ids': ids}, text
            finally:
                if write_fd is not None:
                    os.close(write_fd)
                os.close(read_fd)
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait()
                for name in list(sys.modules):
                    if name == PACKAGE or name.startswith(PACKAGE + '.'):
                        sys.modules.pop(name)

    def assert_same_coverage(self, baseline, candidate):
        for key in ('modules', 'fixture_hashes', 'payload_sha256', 'exit', 'expected', 'ran', 'counts', 'test_ids'):
            self.assertEqual(baseline[key], candidate[key], key)

    def test_repeated_io_comparison(self):
        runs = []
        for repeat in range(3):
            pair = {}
            for jobs in ((0, 2) if repeat % 2 == 0 else (2, 0)):
                row, _ = self.compare(jobs)
                pair[jobs] = row
                runs.append(row)
                self.assertEqual((row['exit'], row['expected'], row['ran']), (0, 8, 8))
                self.assertEqual(row['counts'], {'ran': 8, 'failures': 0, 'errors': 0, 'skipped': 0})
                self.assertEqual(row['peak_children'], 4 if jobs == 0 else 2)
            self.assert_same_coverage(pair[0], pair[2])
        receipt = {'interpreter': sys.version, 'platform': platform.platform(),
                   'selector_sha256': hashlib.sha256(Path(ci_affected.__file__).read_bytes()).hexdigest(),
                   'test_source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                   'payload_bytes_per_test': len(PAYLOAD), 'tests_per_run': 8, 'runs': runs,
                   'median_seconds': {str(j): statistics.median(r['elapsed_seconds'] for r in runs if r['jobs'] == j)
                                      for j in (0, 2)}}
        print('CI_CONTENTION_COMPARISON ' + json.dumps(receipt, sort_keys=True), flush=True)

    def test_cpu_and_small_selection_seams(self):
        for cpu in (1, 2, 4, 16):
            for count in (1, 2, 4):
                with self.subTest(cpu=cpu, count=count):
                    a, _ = self.compare(0, cpu, count)
                    b, _ = self.compare(2, cpu, count)
                    self.assert_same_coverage(a, b)
                    self.assertLessEqual(b['peak_children'], 2)
                    self.assertEqual((b['exit'], b['ran']), (0, count * 2))
        with self.assertRaisesRegex(RuntimeError, 'empty test suite'):
            ci_affected.run_shard([], {}, 2, None, 0)

    def test_failure_skip_warning_import_and_killed_child(self):
        for kind in ('fail', 'skip', 'warning', 'import', 'kill'):
            with self.subTest(kind=kind):
                a, text_a = self.compare(0, kind=kind)
                b, text_b = self.compare(2, kind=kind)
                self.assertLessEqual(b['peak_children'], 2)
                if kind != 'kill':
                    print('CI_CONTENTION_CONTROL ' + json.dumps({'kind': kind, 'baseline': a, 'candidate': b}, sort_keys=True))
                    self.assert_same_coverage(a, b)
                    self.assertEqual(b['exit'], 0 if kind == 'skip' else 1)
                    self.assertEqual(b['counts']['skipped'], 2 if kind == 'skip' else 0)
                    self.assertEqual(b['counts']['failures'], 2 if kind == 'fail' else 0)
                    self.assertEqual(b['counts']['errors'], {'warning': 2, 'import': 1}.get(kind, 0))
                else:
                    for row, text in ((a, text_a), (b, text_b)):
                        self.assertEqual(row['exit'], 1)
                        self.assertLess(row['ran'], row['expected'])
                        self.assertIn('killed by signal 9', text)
                        self.assertIn(f"ran {row['ran']} tests, expected {row['expected']}", text)
                    print('CI_CONTENTION_KILLED ' + json.dumps({'baseline': a, 'candidate': b}, sort_keys=True))

    def test_serial_parent_after_children(self):
        for jobs in (0, 2):
            with self.subTest(jobs=jobs):
                row, _ = self.compare(jobs, serial=True)
                self.assertEqual((row['exit'], row['ran']), (0, 8))


class WorkflowContract(unittest.TestCase):
    DRAFT_GUARD = "(github.event_name != 'pull_request' || github.event.pull_request.draft == false)"

    def test_pull_request_workflows_skip_drafts_and_keep_required_contexts(self):
        import yaml  # Installed by detect-secrets in requirements-records-test.txt.

        # A new unguarded job (even an always() roll-up) would run on every draft.
        types = ['opened', 'synchronize', 'reopened', 'ready_for_review', 'converted_to_draft']
        # Frozen branch-protection contexts; pin each producer, not just the union
        # (the separate offline.yml workflow is not the offline roll-up).
        required = {
            'records.yml': {'affected': tuple(f'affected ({n})' for n in range(5)),
                            'offline': ('offline (3.12)',), 'pin-guard': ('pin-guard',)},
            'runner.yml': {'runner': ('runner',), 'image': ('image',)},
            'campaign-install.yml': {'wheel': ('wheel',)},
            'workers.yml': {'workers': ('workers',)},
            'records-release.yml': {'package': ('package (3.12)',)},
            'records-recovery.yml': {'recovery-composition': ('recovery-composition (3.12)',)},
            'records-wp5.yml': {'wp5': ('wp5 (3.12)',)},
        }
        producers_seen = set()
        workflow_dir = ci_affected.ROOT / '.github/workflows'
        for path in sorted([*workflow_dir.glob('*.yml'), *workflow_dir.glob('*.yaml')]):
            with self.subTest(workflow=path.name):
                # BaseLoader preserves GitHub's literal 'on' key and version strings.
                workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
                events = workflow['on']
                if 'pull_request' not in ((events,) if isinstance(events, str) else events):
                    continue
                pr = events.get('pull_request') if isinstance(events, dict) else None
                if not isinstance(pr, dict):
                    self.fail('pull_request must declare its activity types')
                self.assertEqual(pr.get('types'), types)
                for job, spec in workflow['jobs'].items():
                    with self.subTest(job=job):
                        condition = spec.get('if', '').removeprefix('${{').removesuffix('}}').strip()
                        self.assertRegex(condition, '^' + re.escape(self.DRAFT_GUARD) + r'(?: && \([^\n]+\))?$')
                        contexts = required.get(path.name, {}).get(job)
                        if contexts is None:
                            continue
                        producers_seen.add((path.name, job))
                        matrix = spec.get('strategy', {}).get('matrix', {})
                        names = {spec.get('name', job)}
                        if (path.name, job) == ('records.yml', 'offline'):
                            # The exact dynamic PR/non-PR axis is pinned below.
                            self.assertEqual(set(matrix), {'python'})
                            matrix = {'python': ['3.12']}
                        if matrix and 'name' not in spec:
                            self.assertEqual(len(matrix), 1, 'required matrix must have one axis')
                            (values,) = matrix.values()
                            self.assertIsInstance(values, list)
                            names = {f'{job} ({value})' for value in values}
                        self.assertLessEqual(set(contexts), names)
        self.assertEqual(producers_seen, {(workflow, job) for workflow, jobs in required.items() for job in jobs})

    def test_fetch_depth_zero_never_runs_on_pull_requests(self):
        # Contract: PR jobs fetch one commit (two only where HEAD^1 is read); full history
        # and tags are for pushes/schedule alone. Bug caught: an unconditional
        # `fetch-depth: 0` (full clone on every PR job) creeping back into a workflow.
        pr_only_full_history = "fetch-depth: ${{ github.event_name == 'pull_request' && 1 || 0 }}"
        history_readers = {'records.yml', 'workers.yml', 'offline.yml'}  # git diff HEAD^1 (affected, pin-guard, workers, ruff-changed)
        workflow_dir = ci_affected.ROOT / '.github/workflows'
        for path in sorted(workflow_dir.glob('*.yml')):
            with self.subTest(workflow=path.name):
                depths = re.findall(r'^\s*fetch-depth:\s*(.+?)\s*$', path.read_text(), re.M)
                for depth in depths:
                    if depth == pr_only_full_history[len('fetch-depth: '):]:
                        continue
                    self.assertIn(depth, ('1', '2'))
                    if depth == '2':
                        self.assertIn(path.name, history_readers)

    def test_the_credential_scan_stays_in_the_check_branch_protection_enforces(self):
        # Contract: every pull request, merge group, main push and nightly run scans the commit's tracked
        # tree with detect-secrets, and `wp5 (3.12)` fails on any finding tools/check_secret_report.py does
        # not approve. That job is one of the frozen branch-protection contexts pinned above. The copy in
        # records-intake.yml is not: `intake (3.12)` is declared in .github/required-checks.json and not
        # enforced (tools/check_required_checks.py prints the difference), so it cannot stop a merge.
        # Bug caught: the scan is dropped from wp5 as a repeat of intake's, moves off the 3.12 leg, depends
        # on the event, may fail without failing the job, or scans less.
        import yaml  # Installed by detect-secrets in requirements-records-test.txt.

        text = (ci_affected.ROOT / '.github/workflows/records-wp5.yml').read_text()
        workflow = yaml.load(text, Loader=yaml.BaseLoader)
        self.assertLessEqual({'pull_request', 'merge_group', 'schedule'}, set(workflow['on']))
        self.assertEqual(workflow['on']['push'], {'branches': ['main']})
        job = workflow['jobs']['wp5']
        self.assertEqual(job['if'].removeprefix('${{').removesuffix('}}').strip(), self.DRAFT_GUARD)
        self.assertNotIn('continue-on-error', job)
        self.assertIn('3.12', job['strategy']['matrix']['python'])
        checkout = job['steps'][0]  # the event's own commit, in engine/
        self.assertTrue(checkout['uses'].startswith('actions/checkout@'))
        self.assertEqual((checkout['with']['path'], {'ref', 'repository'} & set(checkout['with'])), ('engine', set()))
        command = ('detect-secrets scan --no-verify > "$RUNNER_TEMP/wp5-secret-scan.json"\n'
                   'python tools/check_secret_report.py "$RUNNER_TEMP/wp5-secret-scan.json"\n')
        (scan,) = [step for step in job['steps'] if step.get('run') == command]
        self.assertEqual(set(scan), {'name', 'if', 'working-directory', 'run'})  # no continue-on-error, no shell
        self.assertEqual(scan['working-directory'], 'engine')
        # On the 3.12 leg whatever the earlier steps did; running it on every leg again is allowed too.
        self.assertIn(scan['if'], ("${{ !cancelled() && matrix.python == '3.12' }}", '${{ !cancelled() }}'))

    def test_bounded_matrices_coverage_and_gates(self):
        text = (ci_affected.ROOT / '.github/workflows/records.yml').read_text()
        blocks = dict(re.findall(r'^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)', text, re.M | re.S))
        fast_event = "github.event_name == 'pull_request' || github.event_name == 'merge_group'"
        for name, condition, tier, shards, timeout in (
            ('affected', f'{self.DRAFT_GUARD} && ({fast_event})', 'pr --skip-full-tier', 5, 20),
            ('full', self.DRAFT_GUARD, 'full', 5, 35),
        ):
            block = blocks[name]
            self.assertIn('    if: ' + condition, block.splitlines())
            self.assertIn(f'    timeout-minutes: {timeout}\n', block)
            self.assertIn(f'    strategy:\n      fail-fast: false\n      max-parallel: {shards if name == "affected" else 6}\n      matrix:', block)
            self.assertIn('        shard: ' + str(list(range(shards))), block)
            self.assertIn(f'tools/ci_affected.py --tier {tier} --shard ${{{{ matrix.shard }}}} --shards {shards} --jobs 2\n', block)
            # --skip-full-tier leaves the full job's modules to it. That holds only while `full` runs wherever
            # `affected` runs (its `if:` above is the draft guard alone), with these requirements, and with Python 3.12
            # in its matrix on every event (pinned below). Bug caught: narrowing `full` on PRs, or giving the two
            # jobs different installs, while the affected shards still skip its modules.
            self.assertIn('      - run: python -m pip install -r requirements-records-test.txt -r requirements-runner.txt\n', block)
        self.assertIn("          python-version: '3.12'\n", blocks['affected'])
        offline = blocks['offline']
        # PRs run all full shards on 3.12; dropping 3.11/3.13 from any other event is a regression.
        python_matrix = (
            "        python: ${{ fromJSON(github.event_name == 'pull_request' && "
            "'[\"3.12\"]' || '[\"3.11\",\"3.12\",\"3.13\"]') }}"
        )
        for name in ('full', 'offline'):
            with self.subTest(matrix=name):
                self.assertIn(python_matrix, blocks[name].splitlines())
        self.assertIn(f'    if: {self.DRAFT_GUARD} && (!cancelled())', offline.splitlines())
        self.assertNotIn('always()', offline)
        for required in ('needs: [affected, full]', '${{ needs.affected.result }}',
                         '${{ needs.full.result }}', 'tools/check_public_tree.py',
                         'tools/check_pin_guard.py --all', 'tools/ci_affected.py --self-test'):
            self.assertIn(required, offline)
        self.assertEqual(offline.count('run: test "$SHARDS" = success'), 2)
        # Gate before setup: a red shard must fail the roll-up before any checkout or install.
        # Bug caught: moving the needs.*.result checks below checkout/setup-python makes every
        # failed PR pay full job setup before the roll-up turns red.
        gate_end = offline.index('run: test "$SHARDS" = success', offline.index('needs.full.result'))
        for setup in ('actions/checkout@', 'actions/setup-python@', 'pip install'):
            self.assertLess(gate_end, offline.index(setup), setup)
        # Execute the exact unchanged gate: cancelled/expired/stale/skipped/failed cannot pass.
        gate = re.findall(r'run: (test "\$SHARDS" = success)', offline)[0]
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'gate.sh'
            script.write_text(gate + '\n')
            for verdict in ('success', 'failure', 'cancelled', 'skipped', 'expired', 'stale', ''):
                self.assertEqual(subprocess.run(['sh', str(script)], env={**os.environ, 'SHARDS': verdict}).returncode == 0,
                                 verdict == 'success')
        self.assertIn('scan-public --patterns-only', blocks['pin-guard'])
        self.assertIn('tools/check_pin_guard.py --base HEAD^1', blocks['pin-guard'])
        # A required context must carry the Python advisory delta, on pull requests only (AGE-3234 DF-DEP-06).
        self.assertIn("      - name: No new Python dependency advisory\n"
                      "        if: github.event_name == 'pull_request'\n"
                      "        run: python3 -B tools/python_dependency_audit.py --base HEAD^1\n", blocks['pin-guard'])
        self.assertIn('permissions:\n  contents: read\n', text)
        self.assertIn('group: ${{ github.workflow }}-${{ github.event_name }}-${{ github.event.pull_request.number || github.run_id }}', text)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", text)
        self.assertNotIn('--jobs 0', text)

    def test_a_main_push_leaves_311_and_313_to_a_newer_commit_and_nothing_else_is_skipped(self):
        # Contract (AGE-4166): only a 3.11 or 3.13 full leg of a first-attempt main push may end without its tests,
        # and only when main's newest commit was read and is another one. Bug caught: a condition or a look-up that
        # also skips 3.12, a pull request, the nightly run, a re-run, or the newest commit itself (nothing would
        # then test that commit on that Python and the leg would still be green).
        text = (ci_affected.ROOT / '.github/workflows/records.yml').read_text()
        full = dict(re.findall(r'^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)', text, re.M | re.S))['full']
        tip = ("        id: tip\n        if: github.event_name == 'push' && github.ref == 'refs/heads/main' && "
               "matrix.python != '3.12' && github.run_attempt == '1'\n        continue-on-error: true\n"
               "        env:\n          LEG_PYTHON: ${{ matrix.python }}\n        run: python3 -B tools/ci_main_tip.py\n")
        skipped = "        if: steps.tip.outputs.superseded != 'true'\n"
        self.assertIn(tip, full)
        self.assertEqual((text.count('steps.tip.'), full.count(skipped), len(re.findall(r'^        if: ', full, re.M))), (3, 3, 4))
        self.assertLess(full.index('actions/checkout@'), full.index(tip))  # the script comes with the checkout
        for later in ('actions/setup-python@', 'pip install', 'tools/ci_affected.py --tier full'):
            self.assertLess(full.index(tip), full.index(later), later)

        own, newer = 'a' * 40, 'b' * 40
        leg = {'GITHUB_EVENT_NAME': 'push', 'GITHUB_REF': 'refs/heads/main', 'GITHUB_RUN_ATTEMPT': '1',
               'LEG_PYTHON': '3.13', 'GITHUB_SHA': own}

        def decide(env, newest=newer, after=(newer, 6)):
            return ci_main_tip.decide(env, lambda: newest, lambda commit: after, lambda commit: None)
        self.assertEqual(decide(leg), (True, f'main moved on to {newer} 6 s after this commit'))
        self.assertEqual(decide({**leg, 'LEG_PYTHON': '3.11'})[0], True)
        self.assertEqual(decide(leg, after=(newer, ci_main_tip.WINDOW))[0], True)
        for fact, value in (('GITHUB_EVENT_NAME', 'schedule'), ('GITHUB_EVENT_NAME', 'workflow_dispatch'),
                            ('GITHUB_EVENT_NAME', 'pull_request'), ('GITHUB_EVENT_NAME', 'merge_group'),
                            ('GITHUB_REF', 'refs/heads/release'), ('GITHUB_RUN_ATTEMPT', '2'), ('GITHUB_RUN_ATTEMPT', ''),
                            ('LEG_PYTHON', '3.12'), ('LEG_PYTHON', ''), ('LEG_PYTHON', 'pypy'), ('GITHUB_SHA', own[:12])):
            with self.subTest(fact=fact, value=value):  # one fact changed: the tests run, main is not waited for or read
                def stop(*_):
                    self.fail('waited for main or read it')
                self.assertFalse(ci_main_tip.decide({**leg, fact: value}, stop, stop, stop)[0])
        self.assertEqual(decide(leg, newest=own), (False, 'this commit is the newest on main'))
        self.assertEqual(decide(leg, newest=None), (False, 'main could not be read'))
        # Bug caught (the first rule, main pushes dcf37c7a, f768828f and 0f671c7d: no 3.13 leg ran on any of them): a
        # burst's last commit lost its legs because they started after the next burst. When main moved on decides.
        self.assertEqual(decide(leg, after=(newer, ci_main_tip.WINDOW + 1)),
                         (False, 'main moved on 121 s after this commit, later than the 120 s of one burst'))
        self.assertEqual(decide(leg, after=None), (False, 'main moved on, but when could not be read'))
        self.assertFalse(decide(leg, after=(newer, -5))[0])
        order = []
        ci_main_tip.decide(leg, lambda: order.append('read') or newer, lambda commit: order.append('next') or (newer, 6),
                           lambda commit: order.append('wait'))
        self.assertEqual(order, ['wait', 'read', 'next'])  # the second merge of a pass lands seconds after the first

        def waited(stdout, now, code=0, error=None):
            slept = []

            def run(argv, **_):
                if error:
                    raise error
                self.assertEqual(argv, ['git', 'log', '-1', '--format=%ct', own])
                return subprocess.CompletedProcess(argv, code, stdout, '')
            ci_main_tip.wait_for_a_second_merge(own, run=run, now=lambda: now, sleep=slept.append)
            return slept
        self.assertEqual(waited('1000\n', 1003), [27])  # a 3.11 leg, started 3 s after its commit
        self.assertEqual(waited('1000\n', 1030), [])
        self.assertEqual(waited('1000\n', 2000), [])  # a 3.13 leg, minutes later
        self.assertEqual(waited('1000\n', 900), [30])  # a runner clock behind: never longer than SETTLE
        for unreadable in ('', 'yesterday\n'):
            self.assertEqual(waited(unreadable, 1003), [], unreadable)
        self.assertEqual(waited('1000\n', 1003, code=128), [])
        self.assertEqual(waited('1000\n', 1003, error=subprocess.TimeoutExpired('git', 30)), [])

        def following(log, fail=None, error=None):
            seen = []

            def run(argv, **_):
                seen.append(argv)
                if error and 'fetch' in argv:
                    raise error
                code = 1 if fail in argv else 0
                if argv[1] == 'remote':
                    return subprocess.CompletedProcess(argv, code, 'https://example.invalid/repo\n', '')
                return subprocess.CompletedProcess(argv, code, log if 'log' in argv else '', '')
            found = ci_main_tip.next_on_main(own, run=run)
            # Everything after the address is done in a directory of its own, gone afterwards: never in the checkout.
            elsewhere = {argv[2] if argv[1] == '-C' else argv[-1] for argv in seen[1:]}
            self.assertTrue(len(elsewhere) <= 1 and not any(os.path.exists(path) for path in elsewhere), seen)
            return found
        third, base = 'c' * 40, 'd' * 40
        self.assertEqual(following(f'{third} 1700 {newer}\n{newer} 1006 {own}\n{own} 1000 {base}\n'), (newer, 6))
        self.assertEqual(following(f'{newer} 1700 {own}\n{own} 1000 \n'), (newer, 700))  # own is the oldest commit read
        for unknown in (f'{third} 1700 {newer}\n{newer} 1006 {base}\n',  # own is older than what was read
                        f'{own} 1000 {base}\n',  # nothing follows it
                        f'{newer} 1006 {base} {own}\n{own} 1000 {base}\n',  # follows it as a merge's second parent only
                        f'{newer} soon {own}\n{own} 1000 {base}\n', f'{newer[:39]} 1006 {own}\n{own} 1000 {base}\n', ''):
            self.assertIsNone(following(unknown), unknown)
        good = f'{newer} 1006 {own}\n{own} 1000 {base}\n'
        for stage in ('remote', 'init', 'fetch', 'log'):
            self.assertIsNone(following(good, fail=stage), stage)
        self.assertIsNone(following(good, error=subprocess.TimeoutExpired('git', 60)))
        self.assertIsNone(following(good, error=FileNotFoundError('git')))

        def answer(stdout='', code=0, error=None):
            def run(argv, **_):
                if error:
                    raise error
                self.assertEqual(argv, ['git', 'ls-remote', 'origin', 'refs/heads/main'])
                return subprocess.CompletedProcess(argv, code, stdout, '')
            return ci_main_tip.newest_main(run=run)
        self.assertEqual(answer(f'{newer}\trefs/heads/main\n'), newer)
        for unreadable in ('', f'{newer}\trefs/heads/main\n{own}\trefs/heads/main\n', f'{newer}\trefs/heads/mainline\n',
                           f'{newer[:39]}\trefs/heads/main\n', f'{newer} refs/heads/main\n', 'fatal: unable to access\n'):
            self.assertIsNone(answer(unreadable), unreadable)
        self.assertIsNone(answer(f'{newer}\trefs/heads/main\n', code=128))
        self.assertIsNone(answer(error=subprocess.TimeoutExpired('git', 30)))
        self.assertIsNone(answer(error=FileNotFoundError('git')))

        # The step as the workflow runs it, against a real git remote: three main commits, the second 6 s after the
        # first (one burst) and the third 700 s after the second (the next burst). All are an hour old: no waiting.
        with tempfile.TemporaryDirectory() as directory:
            def git(*argv, cwd, at=None):
                when = {'GIT_COMMITTER_DATE': f'@{at} +0000', 'GIT_AUTHOR_DATE': f'@{at} +0000'} if at else {}
                done = subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *argv],
                                      cwd=cwd, env={**os.environ, **when}, capture_output=True, text=True, check=True)
                return done.stdout.strip()
            remote, checkout, output = (Path(directory) / name for name in ('remote', 'checkout', 'output'))
            remote.mkdir()
            git('init', '-q', '-b', 'main', cwd=remote)
            commits, start = [], int(time.time()) - 3600
            for message, seconds in (('first of a burst', 0), ('last of that burst', 6), ('next burst', 706)):
                git('commit', '-q', '--allow-empty', '-m', message, cwd=remote, at=start + seconds)
                commits.append(git('rev-parse', 'HEAD', cwd=remote))
            git('clone', '-q', str(remote), str(checkout), cwd=directory)

            def step(commit):
                output.write_text('')
                env = {**os.environ, **leg, 'GITHUB_SHA': commit, 'GITHUB_OUTPUT': str(output)}
                done = subprocess.run([sys.executable, '-B', str(ci_affected.ROOT / 'tools/ci_main_tip.py')], cwd=checkout,
                                      env=env, capture_output=True, text=True)
                self.assertEqual((done.returncode, done.stderr), (0, ''))
                return output.read_text(), done.stdout
            self.assertEqual(step(commits[0]), (
                'superseded=true\n', f'::notice title=Python 3.13 not run on this commit::main moved on to {commits[1]} 6 s '
                f'after this commit, so the tests of {commits[0]} on Python 3.13 are left to the last commit of that burst. '
                'This job is green without having run a test.\n'))
            # The last commit of the burst runs although main has moved on since: the leg only started late.
            self.assertEqual(step(commits[1]), ('', 'The tests run: main moved on 700 s after this commit, later than the '
                                                    '120 s of one burst.\n'))
            self.assertEqual(step(commits[2]), ('', 'The tests run: this commit is the newest on main.\n'))
            self.assertFalse((checkout / '.git' / 'FETCH_HEAD').exists())  # main was read elsewhere, not into the checkout
            git('remote', 'set-url', 'origin', str(remote) + '-gone', cwd=checkout)  # a remote that cannot be read
            self.assertEqual(step(commits[0]), ('', 'The tests run: main could not be read.\n'))


if __name__ == '__main__':
    unittest.main()
