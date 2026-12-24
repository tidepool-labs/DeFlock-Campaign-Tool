"""The release command on synthetic folders: real git, files, links and locks; stand-ins for systemctl, docker and the engines."""

from collections import Counter
import fcntl
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from campaign_tool.records import arrival, writer_lease
from tests import test_approval_trust_mount as shapes

DR = Path(__file__).resolve().parents[1] / 'deploy/records-runtime'
spec = importlib.util.spec_from_file_location('release_command', DR / 'release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
real_run, real_replace = subprocess.run, os.replace

CONSOLE, HEALTH, TARGET = release.CONSOLE, release.HEALTH, 'targets/LIVE.json'
MAIL, STAMP = 'deflockslo-daily-mail.service', 'mail-arrival-stamp.sh'
STAGES = {'1': 'LIVE', '2': 'READY'}
FILES = {'run-records.sh': 'run in @ENGINE_DIR@\n', 'run-analysis.sh': 'analyse\n', STAMP: (DR / 'mail-arrival-stamp.sh.in').read_text(),
         TARGET: '{"stages": [{"name": "sync"}, {"name": "extract"}]}\n',
         **{f'records-{n}.service': f'ExecStart=/bin/{n} @PLANTED@\n' for n in ('run', 'arrival', 'analysis', 'backup-check', 'console-check')},
         HEALTH: 'ExecStart=python -m campaign_tool.records pipeline-health --root @PLANTED@ --record-alerts\n',
         **{f'records-{n}.timer': f'OnCalendar={n}\n' for n in ('run', 'analysis', 'backup-check')},
         **{f'records-{n}.timer': 'OnCalendar=hourly\nRandomizedDelaySec=120\n' for n in ('health', 'console-check')},
         'records-arrival.path': 'PathChanged=/drop\n'}
READER = dict(schema=1, checks={}, states=STAGES, preswitch=True, target=True)
# Every commit of the synthetic main line: what its engine does, and which files its templates change.
COMMITS = {'old': ({}, {}), 'plain': ({}, {}), 'unit': ({}, {HEALTH: FILES[HEALTH] + '# seven days\n'}),
           'files': ({}, {n: t + '# new\n' for n, t in FILES.items() if n not in (TARGET, STAMP, 'records-arrival.path') and not n.endswith('.timer')}),
           'timer': ({}, {'records-health.timer': 'OnCalendar=daily\n'}), 'service': ({}, {'records-backup.service': 'ExecStart=/bin/new\n'}),
           'worse': (dict(checks={'schedule': 'unknown'}), {}), 'silent': (dict(schema=None), {}), 'extra': (dict(checks={'new': 'warn'}), {}),
           'extra-stop': (dict(checks={'new': 'stop'}), {}), 'states': (dict(states={'1': 'LIVE', '2': 'LIVE'}), {}),
           'blind': (dict(served={'1': 'BLOCKED'}), {}), 'no-helper': (dict(preswitch=False), {}), 'no-target': (dict(target=False), {}),
           'script': ({}, {STAMP: FILES[STAMP].replace('--runtime-dir', '--into')}),     # a call that this engine does not know
           'stamp': ({}, {STAMP: FILES[STAMP].replace('--runtime-dir', '--into')}),      # a call that no other engine knows
           'call': ({}, {}), 'writes': ({}, {}), 'reads': ({}, {})}
# These have code of their own, and each works alone: a new name in the call of the stamp, with and without a new script; a record
# that ours cannot read, from an engine that can read ours; and the reverse.
CALL = 'mail_arrival', ('add_argument("--runtime-dir"', 'add_argument("--into", dest="runtime_dir"')
CODE = {'stamp': CALL, 'call': CALL, 'writes': ('arrival', ('dumps({', 'dumps({"new": 1, '), ('set(data) != {', 'set(data) - {"new"} != {')),
        'reads': ('arrival', ('%f") + "Z"', '%f")[:-3] + "Z"'), ('{1,6}', '{3}'))}
BASE, ID, SERVER = Path(), {}, 0


def git(*args, cwd=None):
    return real_run(['git', *args], cwd=cwd or BASE / 'clone', check=True, capture_output=True, text=True).stdout.strip()


def own_code(package, module, *words):
    """Our engine but for a word or two."""
    shutil.rmtree(package) if package.is_dir() and not package.is_symlink() else package.unlink()
    shutil.copytree(DR.parents[1] / 'campaign_tool', package, ignore=shutil.ignore_patterns('__pycache__'))
    file = package / 'records' / (module + '.py')
    text = file.read_text()
    for ours, theirs in words:
        assert text.count(ours) == 1, ours
        text = text.replace(ours, theirs)
    file.write_text(text)


def setUpModule():
    """One origin and one clone for all worlds, and one page server that asks the active world what to say."""
    global BASE, SERVER
    folder = tempfile.TemporaryDirectory(prefix='release-')
    unittest.addModuleCleanup(folder.cleanup)
    BASE = Path(folder.name).resolve()
    work = BASE / 'work'
    git('init', '-q', '-b', 'main', str(work), cwd=BASE)
    git('config', 'user.name', 'T', cwd=work)
    git('config', 'user.email', 't@example.org', cwd=work)
    (work / 'deploy/records-runtime').mkdir(parents=True)
    (work / 'deploy/records-runtime/release.py').write_bytes((DR / 'release.py').read_bytes())
    (work / 'tool.sh').write_text('true\n')
    (work / 'tool.sh').chmod(0o755)
    os.symlink(DR.parents[1] / 'campaign_tool', work / 'campaign_tool')     # what the mail stamp runs
    for name, (reader, changed) in COMMITS.items():
        if name in CODE:                                        # the last commits, so no other world gets their code
            own_code(work / 'campaign_tool', *CODE[name])
        (work / 'engine.json').write_text(json.dumps({**READER, 'name': name, 'files': {**FILES, **changed}, **reader}))
        git('add', '-A', cwd=work)
        git('commit', '-q', '-m', 'Release ' + name, cwd=work)
        ID[name] = git('rev-parse', 'HEAD', cwd=work)
    git('checkout', '-q', '-b', 'side', cwd=work)
    git('commit', '-q', '--allow-empty', '-m', 'Side', cwd=work)
    ID['side'] = git('rev-parse', 'HEAD', cwd=work)
    git('checkout', '-q', 'main', cwd=work)
    git('merge', '-q', '--no-ff', '-m', 'Merge side', 'side', cwd=work)
    git('clone', '-q', str(work), str(BASE / 'clone'), cwd=BASE)

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            world = World.at((BASE / 'active').read_text())
            body = json.dumps(world.engine(world.state()['console']['commit']).get('served') or world.states(world.serving())).encode()
            self.send_response(503 if world.state().get('down') == world.serving() else 200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass
    server = http.server.HTTPServer(('127.0.0.1', 0), Page)
    World.port = server.server_address[1]
    SERVER = os.fork()
    if SERVER == 0:
        try:
            server.serve_forever()
        finally:
            os._exit(0)
    server.server_close()
    unittest.addModuleCleanup(lambda: (os.kill(SERVER, signal.SIGKILL), os.waitpid(SERVER, 0)))


class World:
    """One made-up host. `state.json` is what systemd would remember."""
    port, real = 0, False

    @classmethod
    def at(cls, root):
        world = object.__new__(cls)
        world.root = Path(root)
        world.e, world.units, world.runtime, world.shared = (world.root / n for n in ('engines', 'units', 'runtime', 'shared'))
        return world

    def state(self, **change):
        file = self.root / 'state.json'
        now = json.loads(file.read_text()) if file.exists() else {}
        if change:
            now.update(change)
            file.with_suffix('.new').write_text(json.dumps(now))
            real_replace(file.with_suffix('.new'), file)
        return now

    def path(self, name):
        return self.units / name if name.startswith('records-') else {TARGET: self.runtime / TARGET}.get(name, self.runtime / name)

    def serving(self):
        return os.readlink(self.e / 'current')[7:]

    def engine(self, commit):
        return json.loads((self.e / ('source-' + commit) / 'engine.json').read_text())

    def rendered(self, commit):
        values = json.loads((self.e / 'host/host.json').read_text())['values']
        return {n: re.sub('@([A-Z_]+)@', lambda m: values[m[1]], t) for n, t in self.engine(commit)['files'].items()}

    def states(self, commit):
        return dict(self.engine(commit)['states'], **self.state().get('live_states', {}))

    def report(self, commit):
        live, engine = self.state()['live'], self.engine(commit)
        if engine['schema'] is None:
            return None, 2
        checks = dict({'last_run': 'stop' if live['schema'] > engine['schema'] else 'ok', 'schedule': 'warn',
                       'run_failures': 'stop' if live['failed'] >= 3 else 'ok', 'mail': 'stop' if live['mail'] >= 60 else 'ok'}, **engine['checks'])
        code = next(release.RANK[s] for s in ('stop', 'warn', 'unknown', 'ok') if s in checks.values())
        return dict(checks=[dict(check=c, state=s) for c, s in checks.items()], exit_code=code), code

    # ---- the stand-ins ----

    def run(self, args, **kw):
        name = Path(args[0]).name
        if name not in ('systemctl', 'docker', 'python-of-host', 'sh'):
            return real_run(args, **kw)
        code, out = getattr(self, name.replace('-', '_'))(args[1:], kw)
        return subprocess.CompletedProcess(args, code, out.encode(), b'private words ' + str(self.root).encode())

    def sh(self, args, _kw):
        """The mail stamp on trial. Its processes would double the time of this file: only a `real` world starts them."""
        if self.real:
            return real_run(['sh', '-c', args[1].replace('/planted/python-of-host', sys.executable), *args[2:]]).returncode, ''
        Path(re.search("--runtime-dir '(.+)'", args[1])[1], 'recorded').touch()
        return 0, ''

    def systemctl(self, args, _kw):
        verb, args, state = args[1], args[2:], self.state()
        loaded = state['loaded']
        if verb == 'show':
            fields, blocks = ['Id', *args[0][2:].split(',')], []
            for unit in dict.fromkeys([*loaded, *args[2:]] if args[2] == 'records-*' else args[2:]):
                if unit == 'records-*':
                    continue
                if unit == MAIL:                            # systemd answers for it even where it is not installed
                    blocks.append(f"Id={unit}\nActiveState={state.get('mail_sync', 'inactive')}\n")
                    continue
                row = loaded.setdefault(unit, dict(text=self.path(unit).read_text())) if self.path(unit).exists() else loaded[unit]
                stale = not self.path(unit).exists() or self.path(unit).read_text() != row['text']
                known = dict(Id=unit, FragmentPath=str(self.path(unit)), DropInPaths='', NeedDaemonReload='yes' if stale else 'no',
                             ActiveState='inactive' if unit.endswith('.service') else 'active', SubState='dead' if unit.endswith('.service') else 'waiting')
                if unit == CONSOLE:
                    known.update(ActiveState='active', SubState='running', InvocationID=state['console']['id'], MainPID=str(state['console']['pid']),
                                 WorkingDirectory=str(self.e / 'current'))
                if unit == HEALTH:
                    known.update(state['health'])
                known.update(row.get('props', {}))
                blocks.append(''.join(f'{f}={known[f]}\n' for f in dict.fromkeys(fields)))
            self.state(loaded=loaded)
            return 0, '\n'.join(blocks)
        if verb == 'list-timers':
            return 0, json.dumps([dict(unit=u, last=last, next=due) for u, (last, due) in state['timers'].items()])
        if verb == 'list-jobs':
            return 0, ''.join(f'7 {j}\n' for j in state.get('jobs', []))
        if verb == 'daemon-reload':
            for unit, row in list(loaded.items()):
                if self.path(unit).exists():
                    row['text'] = self.path(unit).read_text()
                else:
                    del loaded[unit]
            drift = state.get('drift', 0)
            timers = {u: [last, due + (drift if 'health' in u else 0)] for u, (last, due) in state['timers'].items()}
            self.state(loaded=loaded, reloads=state['reloads'] + 1, timers=timers)
        elif verb == 'restart':
            assert args == [CONSOLE]
            self.start_console()
        elif verb == 'start':
            code = self.report(self.serving())[1]
            self.state(health=dict(ExecMainStartTimestampMonotonic=str(time.monotonic_ns()), Result='exit-code',
                                   ExecMainStatus=str(state.get('health_says', code)), ActiveState='failed', SubState='failed'))
            return 1, ''
        return 0, ''

    def start_console(self):
        old = self.state().get('console')
        if old:
            os.kill(old['pid'], signal.SIGKILL)
        pid = real_run(['/bin/sh', '-c', 'sleep 600 >/dev/null 2>&1 & echo $!'], cwd=self.e / 'current', capture_output=True).stdout
        self.state(console=dict(pid=int(pid), id=os.urandom(16).hex(), commit=self.serving()))

    def docker(self, args, kw):
        assert args[:3] == ['exec', '-i', '-u'] and args[4] == '-w' and Path(args[5]).parent == Path('/box/shared')
        commit, words = Path(args[5]).name[7:], args[10:]
        assert (self.shared / ('engine-' + commit) / 'engine.json').exists()
        if words[1] == 'writer-lease':
            try:
                writer_lease.hold_shared(str(self.shared / 'records-writer.lease'))
            except writer_lease.LeaseError as exc:
                return 75, json.dumps(dict(code=None if self.state().get('unseen') else exc.code))
            return 0, json.dumps(dict(code=None))
        good = self.engine(commit)['preswitch']
        rows = [dict(stage=s['name'], status='PASS') for s in json.loads(kw['input'])['stages']]
        bad = [] if good else [dict(stage='extract', flag='--workbook-policy', status='WORKBOOK_HELPER_REFUSED')]
        checks = {k: dict(status='PASS', rows=[]) for k in 'AC'} | {'B': dict(status='PASS' if good else 'FAIL', rows=rows + bad)}
        return int(not good), json.dumps(dict(overall='PASS' if good else 'FAIL', checks=checks))

    def python_of_host(self, args, kw):
        flag = dict(zip(args, args[1:]))
        if args[1].endswith('render.py'):
            out = Path(flag['--out'])
            (out / 'targets').mkdir(parents=True)
            for name, text in self.rendered(Path(args[1]).parents[2].name[7:]).items():
                (out / name).write_text(text + self.state().get('render_more', '') * (name == HEALTH))
                (out / name).chmod(0o700 if name.endswith('.sh') else 0o600)
            return 0, ''
        commit = Path(kw['cwd']).name[7:]
        module, words = args[2], args[3:]
        assert kw['env']['PYTHONPATH'] == str(kw['cwd'])
        if module.endswith('records.arrival'):
            if self.real:
                return real_run([sys.executable, *args], **kw).returncode, ''
            Path(flag['--out']).write_text(json.dumps([1] * Path(flag['--runtime-dir'], 'recorded').exists()))
            return 0, ''
        if module.endswith('golive_ledger'):
            assert flag['--reports'] == str(self.runtime / 'LIVE/reports') and flag['--evidence'].endswith('LIVE/golive-evidence')
            return 0, json.dumps(dict(rows=[dict(stage=s, state=t) for s, t in self.states(commit).items()]))
        if module.endswith('golive_parity'):
            cli = {r['stage']: r['state'] for r in json.loads(Path(flag['--cli']).read_text())['rows']}
            return int(cli != json.loads(Path(flag['--page']).read_text())), ''
        if module.endswith('run_orchestrator'):
            return int(not self.engine(commit)['target']) * 2, Path(flag['--target-config']).read_text()
        if words[0] == 'writer-lease':
            if self.state().get('wake_fails'):
                return 1, ''
            woke = writer_lease.wake(flag['--runtime'])
            self.state(wakes=self.state()['wakes'] + woke)
            return 0, ''
        assert words[0] == 'pipeline-health' and '--record-alerts' not in words and words[-1] == '--json'
        report, code = self.report(commit)
        return code, json.dumps(report) if report else ''


class Case(unittest.TestCase):
    FLUSH = True

    def setUp(self):
        self.said = []
        self.world()

    def world(self, serving='old'):
        """A host on which `serving` was installed with links."""
        root = Path(tempfile.mkdtemp(dir=BASE, prefix='w-'))
        w = self.w = World.at(root)
        for folder in ('engines/host', 'units', 'shared', 'runtime/targets', 'runtime/decisions', 'export/exports/one', 'analysis/.analysis'):
            (root / folder).mkdir(parents=True, mode=0o700)
        (w.e / 'host').chmod(0o700)
        values = dict(ENGINE_DIR=str(w.e / 'current'), PLANTED='/planted-value', RUNTIME_DIR=str(w.runtime), RUN_RECORDS_SH=str(w.runtime / 'run-records.sh'),
                      DECISIONS_DIR=str(w.runtime / 'decisions'), CONSOLE_EXPORT_DIR=str(root / 'export'), WRITER_LEASE=str(w.shared / 'records-writer.lease'),
                      CONTAINER_WRITER_LEASE='/box/shared/records-writer.lease', HOST_PYTHON='/planted/python-of-host', DOCKER='/planted/docker',
                      CONTAINER='planted-box', CONTAINER_USER='planted-user', CONTAINER_PYTHON='/planted/box/python', console_check_port=str(World.port))
        self.host = dict(values=values, analysis_root=str(root / 'analysis'), analysis_findings_only=True, units=str(w.units), clone=str(BASE / 'clone'),
                         mail_stamp=str(w.runtime / 'mail-arrival-stamp.sh'), operator=['/bin/echo', 'planted-lane'], operators=['planted-lane'])
        self.write_host()
        for name in ('shared/records-writer.lease', 'runtime/run-records.lock', 'runtime/decisions/decisions.lock', 'runtime/decisions/decisions.jsonl',
                     'export/exports/one/EXPORT.json', 'analysis/.analysis/analysis.lock', 'runtime/last-start'):
            (root / name).touch(mode=0o600)
        os.symlink('exports/one', root / 'export/current')
        commit = ID[serving]
        git('worktree', 'add', '-q', '--detach', str(w.e / ('source-' + commit)), commit)
        git('worktree', 'add', '-q', '--detach', str(root / 'plain'), commit)
        (root / 'plain/.git').unlink()
        (root / 'plain').rename(w.shared / ('engine-' + commit))
        os.symlink('source-' + commit, w.e / 'current')
        os.symlink('engine-' + commit, w.shared / 'engine-current')
        for name, text in {**w.rendered(commit), CONSOLE: f'ExecStart=panel --run-report {w.runtime}/LIVE/run-report.json\n'}.items():
            w.path(name).write_text(text)
            w.path(name).chmod(0o700 if name.endswith('.sh') else 0o600)
        hour = int(time.time() + 3600) * 10**6
        w.state(loaded={p.name: dict(text=p.read_text()) for p in w.units.iterdir()}, reloads=0, wakes=0, live=dict(schema=1, failed=0, mail=0),
                health=dict(ExecMainStartTimestampMonotonic='0', ExecMainStatus='0', Result='success'),
                timers={p.name: [5, hour] for p in w.units.glob('*.timer')} | {'records-analysis.timer': [5, 0]})
        w.start_console()
        self.addCleanup(lambda: os.kill(w.state()['console']['pid'], signal.SIGKILL))
        (BASE / 'active').write_text(str(root))
        return w

    def write_host(self):
        for name, text in (('host.json', json.dumps(self.host)), ('LIVE.json.in', '{}')):
            (self.w.e / 'host' / name).write_text(text)
            (self.w.e / 'host' / name).chmod(0o600)

    def run_tool(self, *args, crash=0, before=None, after=None, tool=None, **knobs):
        """The command in a child process. `crash=n` is kill -9 right before the n-th durable step; hooks see each step's name."""
        w = self.w
        with tempfile.TemporaryFile('w+') as out, tempfile.TemporaryFile('w+') as err:
            child = os.fork()
            if child == 0:
                code = 99
                try:
                    os.dup2(out.fileno(), 1)
                    os.dup2(err.fileno(), 2)
                    sys.stdout, sys.stderr = (open(n, 'w', closefd=False) for n in (1, 2))
                    count = [0]

                    def step(name, action):
                        count[0] += 1
                        if count[0] == crash:
                            os.kill(os.getpid(), signal.SIGKILL)
                        if before:
                            before(name)
                        done = action()
                        if after:
                            after(name)
                        return done

                    def run(argv, **kw):
                        if argv[:2] == ['systemctl', '--user'] and argv[2] in ('daemon-reload', 'restart', 'start'):
                            return step(argv[2], lambda: w.run(argv, **kw))
                        return w.run(argv, **kw)
                    release.subprocess.run = run
                    release.os.replace = lambda a, b: step(Path(b).name, lambda: real_replace(a, b))
                    if not self.FLUSH:
                        release.os.fsync = lambda fd: None
                    release.E = w.e
                    release.TOOL = w.e / ('source-' + (tool or w.serving())) / 'deploy/records-runtime/release.py'
                    release.time.sleep = lambda seconds, sleep=time.sleep: sleep(min(seconds, 0.02))
                    for name, value in dict(dict(WAIT=0, PATIENCE=0.1, SETTLE=0.3), **knobs).items():
                        setattr(release, name, value)
                    code = release.run([str(a) for a in args])
                    sys.stdout.flush()
                    sys.stderr.flush()
                finally:
                    os._exit(code)
            status = os.waitpid(child, 0)[1]
            out.seek(0)
            err.seek(0)
            self.out, self.err = out.read(), err.read()
        self.said.append(self.out + self.err)
        self.assertNotIn('Traceback', self.err)
        return os.waitstatus_to_exitcode(status)

    def tearDown(self):
        """8.7: no host value in anything any test made the command say."""
        host = self.host
        planted = {str(BASE), *(v for v in host['values'].values()), host['analysis_root'], host['units'], host['clone'], host['operators'][0]}
        for text in self.said:
            for value in planted - set(ID.values()) - {'LIVE', 'Records'}:
                self.assertNotRegex(text, r'(?<![\w])' + re.escape(value) + r'(?![\w])')

    def says(self, *words):
        last = json.loads(self.out.splitlines()[-1])
        for word in words:
            self.assertIn(word, last['code'] + ' ' + last['why'])
        return last

    def plan(self, name):
        self.assertEqual(self.run_tool('plan', ID[name]), 0, self.out + self.err)
        return json.loads(self.out)

    def approved(self, name, **kw):
        return self.run_tool('go', ID[name], '--approved', self.plan(name)['digest'], **kw)

    def whole(self):
        """The one release that all parts agree on, else None."""
        w = self.w
        commit = w.serving()
        same = os.readlink(w.shared / 'engine-current') == 'engine-' + commit and w.state()['console']['commit'] == commit
        for name, text in w.rendered(commit).items():
            same = same and w.path(name).read_text() == text and w.path(name).stat().st_mode & 0o777 == (0o700 if name.endswith('.sh') else 0o600)
            same = same and (w.path(name).parent != w.units or w.state()['loaded'].get(name, {}).get('text') == text)
        return {v: k for k, v in ID.items()}[commit] if same else None

    def entries(self):
        return sorted((self.w.e / 'backups').glob('*'))

    def event(self, what):
        w = self.w
        if what == 'export':
            (w.root / 'export/exports/two').mkdir()
            (w.root / 'export/exports/two/EXPORT.json').write_text('{}')
            (w.root / 'export/current').unlink()
            os.symlink('exports/two', w.root / 'export/current')
        elif what:
            with open({'journal': w.runtime / 'decisions/decisions.jsonl', 'start mark': w.runtime / 'last-start'}[what], 'a') as stream:
                stream.write('later\n')

    def locked(self):
        for name, path in {'lease': self.w.shared / 'records-writer.lease', 'run': self.w.runtime / 'run-records.lock',
                           'decisions': self.w.runtime / 'decisions/decisions.lock', 'analysis': self.w.root / 'analysis/.analysis/analysis.lock'}.items():
            with path.open('rb') as second:
                try:
                    fcntl.flock(second, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                return name + ' is free'
        return 'all held'


class Kept(Case):
    """The cases of the old tool's test, under their own names (old-tests.txt)."""

    def test_rendered_six_files_install_and_undo_without_render_tree(self):
        self.assertEqual(self.approved('files'), 0, self.out + self.err)
        first, last = map(json.loads, self.out.splitlines())
        tree = real_run(['git', 'ls-tree', '-rz', ID['files']], cwd=BASE / 'clone', capture_output=True).stdout
        self.assertEqual(last['engine_sha256'], hashlib.sha256(tree).hexdigest())
        self.assertEqual(self.whole(), 'files')
        self.assertEqual(self.run_tool('undo'), 0, self.out + self.err)
        self.assertEqual((self.whole(), self.w.state()['reloads'], json.loads(self.out.splitlines()[-1])['state']), ('old', 2, 'RESTORED'))

    def test_changed_candidate_digest_inside_fence_stops_before_backup(self):
        digest = self.plan('unit')['digest']
        run = self.w.run

        def later(args, **kw):
            if 'writer-lease' in args and 'check' in args:      # the first look under the locks; then it renders again
                self.w.state(render_more='# other\n')
            return run(args, **kw)
        self.w.run = later
        self.assertEqual(self.run_tool('go', ID['unit'], '--approved', digest), 2)
        self.says('MOVED:files')
        self.assertEqual((self.entries(), self.whole()), ([], 'old'))

    def test_inventory_digest_binds_file_bytes_mode_and_path_in_both_slots(self):
        self.plan('plain')
        for copy in (self.w.e / ('source-' + ID['plain']), self.w.shared / ('engine-' + ID['plain'])):
            copy.chmod(0o700)
            file = copy / 'engine.json'
            raw = file.read_bytes()
            for change, back in ((lambda: file.write_bytes(raw.replace(b'LIVE', b'LIFE')), lambda: file.write_bytes(raw)),
                                 (lambda: file.chmod(0o755), lambda: file.chmod(0o644)),
                                 (lambda: (copy / 'tool.sh').chmod(0o644), lambda: (copy / 'tool.sh').chmod(0o755)),
                                 (lambda: file.rename(copy / 'moved'), lambda: (copy / 'moved').rename(file)),
                                 (lambda: (copy / 'x.pyc').write_bytes(b'x'), lambda: (copy / 'x.pyc').unlink()),
                                 (lambda: (copy.rename(self.w.root / 'x'), copy.symlink_to(self.w.root / 'x')),
                                  lambda: (copy.unlink(), (self.w.root / 'x').rename(copy)))):
                change()
                self.assertEqual(self.run_tool('go', ID['plain']), 2)
                self.says('ENGINE_DIFFERS:' + copy.name)
                back()
        self.assertEqual(self.run_tool('go', ID['plain']), 0, self.out + self.err)

    def test_pending_arrival_wakes_once_after_install_undo_refusal_and_recovery(self):
        def queue(name):
            if name in ('receipt.json', 'switch.json'):
                assert self.locked() == 'all held'
                arrival.mark_pending(self.w.runtime)

        def fail(name):
            queue(name)
            if name == 'restart' and self.w.serving() == ID['plain']:
                raise OSError('planted')
        for wakes, (args, hook, code) in enumerate(((('go', ID['plain']), queue, 0), (('undo',), queue, 0), (('go', ID['plain']), fail, 4)), 1):
            self.assertEqual(self.run_tool(*args, before=hook), code, self.out + self.err)
            self.assertEqual(self.w.state()['wakes'], wakes)
            self.assertTrue(arrival.take_pending(self.w.runtime))
        arrival.mark_pending(self.w.runtime)
        self.w.state(unseen=True)                               # a refusal under the locks
        self.assertEqual(self.run_tool('go', ID['plain']), 2)
        self.assertEqual(self.w.state()['wakes'], 4)
        self.assertTrue(arrival.take_pending(self.w.runtime))
        self.w.state(unseen=False)
        self.assertEqual(self.run_tool('go', ID['plain']), 0)
        self.assertEqual(self.w.state()['wakes'], 4)            # no pending work, no wake

    def test_arrival_wake_failure_never_hides_the_refusal_or_clears_pending_work(self):
        arrival.mark_pending(self.w.runtime)
        self.w.state(wake_fails=True, unseen=True)
        self.assertEqual(self.run_tool('go', ID['plain']), 2)
        self.says('CONTAINER_LEASE')
        self.assertIn('ARRIVAL_WAKE_FAILED', self.err)
        self.assertTrue(arrival.has_work(self.w.runtime))

    def arrival_is(self, state, sub, path_sub):
        loaded = self.w.state()['loaded']
        loaded['records-arrival.service']['props'] = dict(ActiveState=state, SubState=sub)
        loaded['records-arrival.path']['props'] = dict(SubState=path_sub)
        self.w.state(loaded=loaded)

    def test_arrival_that_lost_the_lease_can_write_pending_after_release(self):
        run, looks = self.w.run, []

        def settle(args, **kw):
            if 'show' in args and self.locked() != 'all held' and looks != ['done']:
                looks.append(args)
                if len(looks) == 2 and self.w.serving() == ID['plain']:
                    arrival.mark_pending(self.w.runtime)
                    self.arrival_is('inactive', 'dead', 'waiting')
                    looks[:] = ['done']
            return run(args, **kw)

        def start(name):
            if name == 'receipt.json':
                self.arrival_is('activating', 'start', 'running')
                looks.clear()
                self.w.run = settle
        # `run` in the child looks up self.w.run at each call.
        self.assertEqual(self.run_tool('go', ID['plain'], before=start), 0, self.out + self.err)
        self.assertEqual((self.w.state()['wakes'], self.err.count('ARRIVAL')), (1, 0))

    def test_unsettled_arrival_trigger_reports_a_warning_without_relabeling_install(self):
        arrival.mark_pending(self.w.runtime)
        self.assertEqual(self.run_tool('go', ID['plain'], before=lambda n: n == 'receipt.json' and self.arrival_is('activating', 'start', 'running')), 0)
        self.assertEqual(json.loads(self.out.splitlines()[-1])['state'], 'INSTALLED')
        self.assertIn('ARRIVAL_NOT_SETTLED', self.err)
        self.assertEqual((self.w.state()['wakes'], arrival.has_work(self.w.runtime)), (0, True))

    def test_existing_reader_busy_or_missing_lease_never_creates_backup_or_lease(self):
        lease = self.w.shared / 'records-writer.lease'
        with lease.open('rb') as held:
            fcntl.flock(held, fcntl.LOCK_SH)
            self.assertEqual(self.run_tool('go', ID['plain']), 75)
            self.says('BUSY:writer lease')
        lease.rename(self.w.root / 'aside')
        self.assertEqual(self.run_tool('go', ID['plain']), 2)
        self.says('LOCK_MISSING:writer lease')
        self.assertEqual((lease.exists(), self.entries(), self.whole()), (False, [], 'old'))

    def test_a_later_busy_lock_still_wakes_the_arrival_that_lost_the_lease(self):
        arrival.mark_pending(self.w.runtime)
        with (self.w.runtime / 'decisions/decisions.lock').open('rb') as held:
            fcntl.flock(held, fcntl.LOCK_SH)
            self.assertEqual(self.run_tool('go', ID['plain']), 75)
        self.says('BUSY:decisions lock')
        self.assertEqual((self.w.state()['wakes'], self.whole()), (1, 'old'))

    def test_each_partial_replace_recovers_exact_bytes_and_modes_with_lease_held(self):
        digest = self.plan('files')['digest']
        steps = [Path(n).name for n in COMMITS['files'][1]] + ['engine-current', 'current']
        for cut in steps:
            fired = []

            def fail(name):
                if name == cut and not fired:
                    fired.append(self.locked())
                    assert fired == ['all held'], fired
                    raise OSError('planted')
            with self.subTest(cut=cut):
                self.assertEqual(self.run_tool('go', ID['files'], '--approved', digest, after=fail), 4, self.out + self.err)
                self.says('OSError', 'verified')
                self.assertEqual(self.whole(), 'old')

    def test_unverified_service_restore_keeps_install_fence(self):
        self.w.state(down=ID['old'])
        arrival.mark_pending(self.w.runtime)
        self.assertEqual(self.approved('blind'), 5)
        self.says('GOLIVE_SERVED', 'CONSOLE_DOWN', 'run undo')
        self.assertEqual((self.w.state()['wakes'], self.w.serving()), (0, ID['old']))
        self.assertEqual(self.run_tool('go', ID['plain']), 2)
        self.says('RUN_UNDO_FIRST')
        self.w.state(down=None)
        self.assertEqual((self.run_tool('undo'), self.whole(), self.w.state()['wakes']), (0, 'old', 1))

    def test_timer_stable_occurrence_identity_and_fail_closed(self):
        def moves(timer, field, seconds):
            def hook(name):
                timers = self.w.state()['timers']
                if name == 'restart' and self.w.serving() != ID['old']:
                    timers[timer][field] += seconds * 10**6
                    self.w.state(timers=timers)
            return hook
        for name, hook, code in (('unit', moves('records-health.timer', 1, 100), 0), ('unit', moves('records-health.timer', 1, 121), 4),
                                 ('unit', moves('records-run.timer', 1, 1), 4), ('unit', moves('records-health.timer', 0, 1), 4),
                                 ('plain', moves('records-health.timer', 1, 1), 4), ('plain', moves('records-analysis.timer', 0, 9), 0)):
            with self.subTest(name=name, code=code):
                self.world()
                got = self.approved(name, after=hook) if name == 'unit' else self.run_tool('go', ID[name], after=hook)
                self.assertIn(got, (code, 5) if code else (0,), self.out + self.err)
                if code:
                    self.says('TIMER_MOVED:')

    def test_queued_arrivals_do_not_hide_other_readback_failures(self):
        def queue_and_fail(name):
            if name == 'restart' and self.w.serving() == ID['plain']:
                arrival.mark_pending(self.w.runtime)
                self.arrival_is('activating', 'start', 'running')
                loaded = self.w.state()['loaded']
                loaded['records-run.service']['props'] = dict(ActiveState='failed', SubState='failed')
                self.w.state(loaded=loaded)
            elif name == 'restart':
                self.arrival_is('inactive', 'dead', 'waiting')
                loaded = self.w.state()['loaded']
                loaded['records-run.service'].pop('props')
                self.w.state(loaded=loaded)
        self.assertEqual(self.run_tool('go', ID['plain'], after=queue_and_fail), 4, self.out + self.err)
        self.says('UNIT_FAILED:records-run.service')
        self.assertEqual((self.whole(), self.w.state()['wakes']), ('old', 1))

    def test_readback_accepts_a_lease_blocked_arrival_still_queuing(self):
        self.arrival_is('activating', 'start', 'running')
        self.assertEqual(self.run_tool('go', ID['plain']), 75)  # before the switch it is a running job
        self.says('BUSY:records-arrival.service')
        for state, code in (('activating', 0), ('failed', 4)):
            self.world()
            hook = lambda n: n == 'restart' and self.arrival_is(state if self.w.serving() == ID['plain'] else 'inactive', 'x', 'waiting')
            self.assertEqual(self.run_tool('go', ID['plain'], after=hook), code, self.out + self.err)

    def test_partial_undo_recovers_candidate_under_all_locks_without_render(self):
        self.assertEqual(self.approved('files'), 0)
        for cut in [Path(n).name for n in COMMITS['files'][1]] + ['engine-current', 'current']:
            fired = []

            def fail(name):
                if name == cut and not fired:
                    fired.append(self.locked())
                    assert fired == ['all held'], fired
                    os.kill(os.getpid(), signal.SIGTERM) if cut.endswith('.service') else 1 / 0
            with self.subTest(cut=cut):
                self.assertEqual(self.run_tool('undo', after=fail), 4, self.out + self.err)
                self.assertEqual(self.whole(), 'files')

    def test_undo_restart_or_readback_failure_recovers_candidate_only_if_verified(self):
        self.assertEqual(self.run_tool('go', ID['plain']), 0)

        def no_restart(name):
            if name == 'restart' and self.w.serving() == ID['old']:
                raise OSError('planted')
        self.assertEqual((self.run_tool('undo', before=no_restart), self.whole()), (4, 'plain'))
        self.w.state(down=ID['old'])
        self.assertEqual((self.run_tool('undo'), self.whole()), (4, 'plain'))
        self.says('CONSOLE_DOWN')
        hook = lambda n: n == 'restart' and self.w.state(down=self.w.serving())
        self.assertEqual((self.run_tool('undo', after=hook), self.w.serving()), (5, ID['plain']))
        self.w.state(down=None)
        self.assertEqual((self.run_tool('undo'), self.whole()), (0, 'plain'))
        self.assertEqual((self.run_tool('undo'), self.whole()), (0, 'old'))

    def test_undo_recovery_does_not_overwrite_unknown_live_bytes(self):
        self.assertEqual(self.approved('files'), 0)
        target = self.w.path('run-analysis.sh')

        def drift(name):
            if name == 'run-records.sh' or name == 'records-health.service':
                target.write_text('unexpected')
                raise OSError('planted')
        self.assertEqual(self.run_tool('undo', after=drift), 5)
        self.says('LIVE_DRIFT:run-analysis.sh')
        self.assertEqual(target.read_text(), 'unexpected')
        self.assertEqual(self.run_tool('undo'), 5)              # still not touched, still open
        self.assertEqual(target.read_text(), 'unexpected')
        target.write_text(self.w.rendered(ID['files'])['run-analysis.sh'])
        self.assertEqual((self.run_tool('undo'), self.whole()), (0, 'files'), self.out)

    def test_late_undo_refuses_changed_history_and_corrupted_backup_before_first_write(self):
        self.assertEqual(self.approved('unit'), 0)
        for what in ('journal', 'export', 'start mark'):        # the last: a run that crashed or was stopped, without an export
            if what != 'journal':
                self.world()
                self.assertEqual(self.approved('unit'), 0)
            self.event(what)
            self.assertEqual(self.run_tool('undo', crash=1), 2)  # refused before any durable step
            self.says('HISTORY_CHANGED', 'go ' + ID['old'])
            self.assertEqual(self.whole(), 'unit')
        self.assertEqual(self.run_tool('go', ID['old']), 3)     # back with one review
        self.assertEqual((self.approved('old'), self.whole()), (0, 'old'), self.out)
        saved = self.entries()[-1] / 'switch.json'
        saved.write_text(saved.read_text().replace('"by"', '"bY"'))
        self.assertEqual(self.run_tool('undo'), 2)
        self.says('BACKUP_DAMAGED')


class Kills(Case):
    """kill -9 before every durable step; then nothing new or a start mark; then `undo`. The other new history: test_late_undo_*."""
    EVENTS = (None, 'start mark')
    FLUSH = False                                           # what a killed process wrote stays without it: a third of the time

    def series(self, prepare, args, **state):
        good, bad = 0, []
        for what in self.EVENTS:
            for n in range(1, 60):
                prepare()
                self.w.state(**state)
                command = args()
                started = self.w.serving()
                if self.run_tool(*command, crash=n) != -signal.SIGKILL:
                    break
                wrote = self.w.serving()                        # the engine that serves while the new history is written
                self.event(what)
                opened = self.run_tool('plan', ID['plain']) == 2
                code = self.run_tool('undo') if opened else None
                keep = what and wrote != started
                right = self.whole() == {v: k for k, v in ID.items()}[wrote if keep else started] if not state or not keep else self.w.serving() == wrote
                right = right and code in ((4,) if keep and not state else (5,) if keep else (0, None))
                right = right and (not keep or 'go ' + started in self.out)
                if keep and state:                              # not verified, so still open: a closed one would say 2
                    self.w.state(**dict.fromkeys(state))
                    right = right and (self.run_tool('undo'), self.w.serving(), self.whole() is None) == (4, wrote, False)
                right = right and self.run_tool('plan', ID['plain']) == 0       # the entry is closed
                good += right
                if not right:
                    bad.append((what, n, code, self.out))
        self.assertEqual(bad, [])
        return good

    def count(self, name, got, steps):
        COUNTS[name] = got
        self.assertEqual(got, steps * len(self.EVENTS), name)

    def go_unit(self):
        return 'go', ID['unit'], '--approved', self.plan('unit')['digest']

    def test_go(self):
        self.count('go', self.series(self.world, self.go_unit), 8)

    def test_undo(self):
        def installed():
            self.world()
            self.assertEqual(self.approved('unit'), 0)
        self.count('undo', self.series(installed, lambda: ('undo',)), 8)

    def test_go_that_fails_and_restores(self):
        self.count('go that restores', self.series(self.world, self.go_unit, down=ID['unit']), 13)

    def test_the_recovery_itself(self):
        total = 0
        for what in self.EVENTS:
            for n in range(1, 60):
                self.world()
                self.run_tool(*self.go_unit(), crash=5)         # both links moved, nothing reloaded
                self.event(what)
                if self.run_tool('undo', crash=n) != -signal.SIGKILL:
                    break
                total += 1
                # The closing file is its last write: killed before it, the entry is open, and a second undo ends the same way.
                self.assertEqual((self.run_tool('undo'), self.whole(), self.run_tool('plan', ID['plain'])), (4, 'unit', 0) if what else (0, 'old', 0), (what, n))
        COUNTS['recovery'] = total
        self.assertEqual(total, 11)                             # 7, and 4 with new history

    def test_a_go_that_ends_forward(self):
        """New history once the host link moved: the new engine stays, also when the kill comes on the way there."""
        for n in range(5, 60):                                  # before the fifth step it is test_go
            self.world()
            code = self.run_tool(*self.go_unit(), crash=n, after=lambda name: name == 'current' and self.event('journal'))
            if code != -signal.SIGKILL:
                break
            self.assertEqual((self.run_tool('undo'), self.whole(), self.run_tool('plan', ID['plain'])), (4, 'unit', 0), n)
        self.says('HISTORY_MOVED', 'verified', 'go ' + ID['old'])
        self.assertEqual((code, self.whole(), self.run_tool('plan', ID['plain'])), (4, 'unit', 0))
        COUNTS['go that ends forward'] = n - 5
        self.assertEqual(n - 5, 7)

    def test_signals_restore_by_themselves(self):
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            for cut in ('switch.json', 'current', 'restart'):
                self.world()
                sent = []

                def kill(name):
                    if name == cut and not sent:
                        sent.append(os.kill(os.getpid(), number))
                self.assertEqual(self.run_tool('go', ID['plain'], after=kill), 4, self.out)
                self.assertEqual((self.whole(), self.run_tool('plan', ID['plain'])), ('old', 0))
        self.assertEqual(self.run_tool('go', ID['plain'], before=lambda n: n == 'switch.json' and os.kill(os.getpid(), signal.SIGTERM)), 2)
        self.assertEqual((self.whole(), self.run_tool('plan', ID['plain'])), ('old', 0))


class Release(Case):
    def test_files_go_first_then_the_container_link_and_the_host_link_last(self):
        links = ['engine-current', 'current']
        for args, steps in ((('go', ID['unit'], '--approved', self.plan('unit')['digest']), [HEALTH, *links, 'daemon-reload']), (('undo',), [HEALTH, *links, 'daemon-reload'])):
            order = self.w.root / 'order'
            order.write_text('')

            def note(name):
                with order.open('a') as stream:
                    stream.write(name + '\n')
            self.assertEqual(self.run_tool(*args, before=note), 0, self.out)
            self.assertEqual(order.read_text().split(), ['switch.json', *steps, 'restart', 'start', 'receipt.json'])

    def test_commit_only_moves_two_links_without_a_reload_and_says_todays_two_lines(self):
        self.assertEqual(self.run_tool('go', ID['plain']), 0, self.out + self.err)
        armed, final = map(json.loads, self.out.splitlines())
        self.assertEqual(set(armed), {'backup', 'manifest_sha256'})
        self.assertEqual(set(final), {'backup', 'manifest_sha256', 'head', 'state', 'engine_sha256', 'installed_at'})
        self.assertRegex(armed['backup'], r'\Aupgrade-[0-9]{8}T[0-9]{12}Z\Z')
        self.assertRegex(final['installed_at'], r'\+00:00\Z')
        self.assertEqual((final['state'], final['head'], self.whole(), self.w.state()['reloads']), ('INSTALLED', ID['plain'], 'plain', 0))
        receipt = json.loads((self.entries()[0] / 'receipt.json').read_text())
        self.assertEqual({k: receipt[k] for k in final}, final)
        self.assertEqual((receipt['by'], receipt['old']), ('planted-lane', ID['old']))
        self.assertEqual(self.run_tool('go', ID['plain']), 2)
        self.says('NOTHING_TO_DO')
        for want in ('old', 'plain', 'old'):                    # undo is itself a switch: twice returns
            self.assertEqual((self.run_tool('undo'), self.whole()), (0, want), self.out)

    def test_changed_service_reloads_once_and_once_more_on_restore(self):
        self.assertEqual((self.approved('unit'), self.whole(), self.w.state()['reloads']), (0, 'unit', 1))
        self.world()
        self.w.state(down=ID['unit'])
        self.assertEqual((self.approved('unit'), self.whole(), self.w.state()['reloads']), (4, 'old', 2))
        self.world()                                            # a service that was not there is taken away again
        self.w.state(down=ID['service'])
        self.assertEqual((self.approved('service'), self.whole()), (4, 'old'), self.out)
        self.assertFalse(self.w.path('records-backup.service').exists())
        self.w.state(down=None)
        self.assertEqual((self.approved('service'), self.whole()), (0, 'service'), self.out)

    def test_a_unit_that_is_not_its_installed_file(self):
        def drift(**props):
            loaded = self.w.state()['loaded']
            loaded[HEALTH]['props'] = props
            self.w.state(loaded=loaded)
        for props in (dict(DropInPaths='/x/planted-value.conf'), dict(FragmentPath='/x/' + HEALTH), dict(NeedDaemonReload='yes')):
            with self.subTest(props=props):
                self.world()
                drift(**props)
                for command in ('plan', 'go'):
                    self.assertEqual(self.run_tool(command, ID['plain']), 2)
                    self.says('UNIT_DRIFT:' + HEALTH)
                self.assertEqual(self.entries(), [])
                drift()
                self.assertEqual(self.run_tool('go', ID['plain'], after=lambda n: n == 'current' and drift(**props)), 5)
                drift()
                self.assertEqual((self.run_tool('undo'), self.whole(), self.run_tool('go', ID['plain'])), (0, 'old', 0))

    def test_health_at_stop_blocks_no_way_back_and_no_equal_release(self):
        for live in (dict(schema=1, failed=3, mail=0), dict(schema=9, failed=0, mail=0), dict(schema=1, failed=0, mail=61)):
            self.world()
            self.assertEqual(self.run_tool('go', ID['plain']), 0)
            self.w.state(live=live)
            self.assertEqual((self.run_tool('undo'), self.whole()), (0, 'old'))
            self.assertEqual((self.run_tool('go', ID['extra']), self.whole()), (0, 'extra'), self.out + self.err)

    def test_one_check_worse_or_no_report_needs_a_review(self):
        for name, line in (('worse', {'schedule': ['warn', 'unknown']}), ('extra-stop', {'new': ['new', 'stop']}),
                           ('silent', dict.fromkeys(('last_run', 'mail', 'run_failures'), ['ok', 'stop']) | {'schedule': ['warn', 'stop']})):
            with self.subTest(name=name):
                self.assertEqual(self.plan(name)['health'], line)
                self.assertEqual(self.run_tool('go', ID[name]), 3)
                self.says('NEEDS_REVIEW', 'health')
        self.assertEqual(self.whole(), 'old')

    def test_health_run_worse_than_its_reader_restores_a_go_and_only_warns_an_undo(self):
        self.w.state(health_says=3)
        self.assertEqual((self.run_tool('go', ID['plain']), self.whole()), (4, 'old'))
        self.says('HEALTH_WORSE')
        self.w.state(health_says=1)
        self.assertEqual(self.run_tool('go', ID['plain']), 0)
        self.w.state(health_says=3)
        self.assertEqual((self.run_tool('undo'), self.whole()), (0, 'old'))
        self.assertIn('HEALTH_WORSE', self.err)

    def test_stage_states_are_reviewed_and_must_be_served(self):
        self.assertEqual(self.plan('states')['golive'], {'2': ['READY', 'LIVE']})
        self.assertEqual(self.run_tool('go', ID['states']), 3)
        self.assertEqual((self.approved('states'), self.whole()), (0, 'states'))
        self.assertEqual((self.run_tool('go', ID['blind'], '--approved', self.plan('blind')['digest']), self.whole()), (4, 'states'))
        self.says('GOLIVE_SERVED')

    def test_an_approval_is_for_exactly_the_shown_bytes(self):
        digest, other = self.plan('unit')['digest'], self.plan('files')['digest']
        for args in ((), ('--approved', other)):
            self.assertEqual(self.run_tool('go', ID['unit'], *args), 3)
        kept = self.w.e / 'plan' / digest / HEALTH
        self.assertEqual((kept.read_text(), kept.parent.stat().st_mode & 0o777), (self.w.rendered(ID['unit'])[HEALTH], 0o700))
        kept.write_text('something else')
        self.assertEqual(self.run_tool('go', ID['unit'], '--approved', digest), 2)
        self.says('NOT_WHAT_WAS_REVIEWED')
        self.host['values']['PLANTED'] = 'planted-later'         # a host value changed after the review
        self.write_host()
        self.assertEqual(self.run_tool('go', ID['unit'], '--approved', digest), 3)
        self.assertEqual((self.entries(), self.whole() or 'old'), ([], 'old'))
        self.host['values']['PLANTED'] = '/planted-value'
        self.write_host()
        self.assertEqual((self.approved('unit'), kept.parent.exists()), (0, False))
        self.assertEqual(len(self.out.splitlines()), 2)

    def test_refusals_before_the_first_write(self):
        for name, code in (('timer', 'BY_HAND:records-health.timer'), ('stamp', 'BY_HAND:' + STAMP), ('side', 'NOT_ON_MAIN'), ('no-target', 'TARGET_REFUSED'), ('no-helper', 'WORKBOOK_HELPER_REFUSED')):
            self.assertEqual(self.run_tool('go', ID[name]), 2)
            self.says(code)
        self.assertEqual(self.run_tool('go', ID['plain'][:12]), 2)
        pair = self.w.shared / 'engine-current'
        pair.unlink()
        os.symlink('engine-' + ID['plain'], pair)               # somebody moved one link by hand
        self.assertEqual(self.run_tool('go', ID['plain']), 2)
        self.says('LINKS')
        (self.w.e / 'host/host.json').chmod(0o644)
        self.assertEqual(self.run_tool('plan', ID['plain']), 2)
        self.says('HOST_FILE:host.json')
        self.world()
        self.host['mail_stamp'] = None                          # no way around the trial of the stamp
        self.write_host()
        self.assertEqual(self.run_tool('go', ID['plain']), 2)
        self.says('HOST_FILE:host.json')
        for operator in (['/bin/echo', 'somebody'], ['/bin/echo', ''], ['/bin/false']):
            self.world()
            self.host['operator'] = operator
            self.write_host()
            for args in (('plan', ID['plain']), ('go', ID['plain']), ('undo',)):
                self.assertEqual(self.run_tool(*args), 2)
                self.says('NOT_THE_OPERATOR')
        self.world()
        self.assertEqual(self.run_tool('undo'), 2)
        self.says('NOTHING_TO_UNDO')
        self.plan('plain')
        self.plan('unit')
        self.assertEqual(self.run_tool('go', ID['plain'], tool=ID['unit']), 2)
        self.says('WRONG_COPY')
        self.assertEqual((self.entries(), self.whole()), ([], 'old'))
        self.assertEqual(self.run_tool('go', ID['plain'], tool=ID['plain']), 0)         # the other commit's copy may

    def test_a_job_that_runs_is_queued_or_is_due_gives_75_and_a_wait_can_end_well(self):
        def running():
            loaded = self.w.state()['loaded']
            loaded['records-run.service']['props'] = dict(ActiveState='activating')
            self.w.state(loaded=loaded)

        def due(timer):
            self.w.state(timers=dict(self.w.state()['timers'], **{timer: [5, int(time.time() + 500) * 10**6]}))
        for plant, code in ((running, 75), (lambda: self.w.state(jobs=['records-run.service start waiting']), 75), (lambda: due('records-run.timer'), 75),
                            (lambda: due('records-analysis.timer'), 0), (lambda: self.w.state(jobs=['other.service start waiting']), 0),
                            (lambda: self.w.state(mail_sync='activating'), 75), (lambda: self.w.state(jobs=[MAIL + ' start waiting']), 75),
                            (lambda: self.w.state(mail_sync='failed'), 0)):
            self.world()
            plant()
            self.assertEqual((self.run_tool('go', ID['plain']), self.whole()), (code, 'plain' if code == 0 else 'old'))
            self.assertEqual(len(self.entries()), int(code == 0))
        self.world()
        run, looks = self.w.run, []
        self.w.state(jobs=['records-run.service start waiting'])

        def later(args, **kw):
            looks.extend(['x'] if 'list-jobs' in args else [])
            if len(looks) == 3:
                self.w.state(jobs=[])
            return run(args, **kw)
        self.w.run = later
        self.assertEqual((self.run_tool('go', ID['plain'], WAIT=30), self.whole()), (0, 'plain'), self.out)
        self.assertEqual(self.err.count('waiting'), 1)

    def test_the_minute_timer_of_the_sender_blocks_no_release_and_a_running_sender_does(self):
        def plant(sender):
            self.world()
            loaded, now = self.w.state()['loaded'], int(time.time())
            for name, props in (('records-letter-send.timer', {}), ('records-letter-send.service', dict(ActiveState=sender))):
                self.w.path(name).write_text('[Unit]\n')
                loaded[name] = dict(text='[Unit]\n', props=props)
            self.w.state(loaded=loaded, timers=dict(self.w.state()['timers'], **{'records-letter-send.timer': [(now - 30) * 10**6, (now + 30) * 10**6]}))
        plant('activating')
        self.assertEqual((self.run_tool('go', ID['plain']), self.whole()), (75, 'old'))
        self.says('BUSY:records-letter-send.service')
        plant('inactive')
        run = self.w.run

        def a_minute_later(args, **kw):                         # it starts between the two looks, and its timer moves on
            done, state = run(args, **kw), self.w.state()
            if 'list-jobs' in args:
                state['loaded']['records-letter-send.service']['props'] = dict(ActiveState='activating')
                state['timers']['records-letter-send.timer'] = [t + 60 * 10**6 for t in state['timers']['records-letter-send.timer']]
                self.w.state(loaded=state['loaded'], timers=state['timers'], jobs=['records-letter-send.service start running'])
            return done
        self.w.run = a_minute_later
        self.assertEqual((self.run_tool('go', ID['plain']), self.whole()), (0, 'plain'), self.out)

    def test_a_second_operator_gets_no_mixed_state(self):
        """An `undo` or a `go` that waited for the locks looks again at how the switch before it ended."""
        self.assertEqual(self.run_tool('go', ID['plain'], crash=4), -signal.SIGKILL)
        entry, run = self.entries()[0], self.w.run

        def ends(args, **kw):
            (entry / 'receipt.json').write_text('{}') if 'list-jobs' in args else None
            return run(args, **kw)
        self.w.run = ends
        self.assertEqual(self.run_tool('undo'), 2)
        self.says('MOVED')
        self.world()
        entry, run = self.w.e / 'backups/upgrade-20261221T000000000000Z', self.w.run

        def cut_off(args, **kw):
            if 'list-jobs' in args and not entry.exists():
                entry.mkdir(parents=True)
                (entry / 'switch.json').write_text('{}')
            return run(args, **kw)
        self.w.run = cut_off
        self.assertEqual((self.run_tool('go', ID['plain']), self.whole(), len(self.entries())), (2, 'old', 1))
        self.says('RUN_UNDO_FIRST')

    def test_no_way_back_over_history_that_the_new_state_may_have_written(self):
        """In a go and in an undo, whatever fails after it; and when only files changed, as `undo` refuses it later."""
        def used(name):
            if name == 'restart' and not (self.w.root / 'used').exists():
                (self.w.root / 'used').touch()
                self.event('export')
                raise OSError('planted')
        digest = self.plan('unit')['digest']
        for args, old, new in ((('go', ID['unit'], '--approved', digest), 'old', 'unit'), (('undo',), 'unit', 'old')):
            self.assertEqual((self.run_tool(*args, after=used), self.whole()), (4, new), self.out)
            self.says('SYSTEMCTL_FAILED:restart', 'verified', 'go ' + ID[old])
            self.world()
            self.assertEqual(self.approved('unit'), 0)          # for the undo, then for the files alone
        self.host['values']['PLANTED'] = 'planted-later'
        self.write_host()
        for step, code in ((2, 0), (9, 4)):                     # before the first file is written, and after the last
            self.assertEqual(self.approved('unit', crash=step), -signal.SIGKILL)
            self.event('journal')
            self.assertEqual(self.run_tool('undo'), code, self.out)
            self.assertEqual('planted-later' in self.w.path('records-run.service').read_text(), code == 4)
        self.assertEqual(self.whole(), 'unit')

    def test_a_switch_that_ended_forward_is_open_until_it_is_verified(self):
        self.w.state(down=ID['plain'])
        self.assertEqual(self.run_tool('go', ID['plain'], after=lambda n: n == 'current' and self.event('journal')), 5)
        for args, code, words in ((('undo',), 5, ('CONSOLE_DOWN', 'run undo', 'go ' + ID['old'])), (('go', ID['old']), 2, ('RUN_UNDO_FIRST',)),
                                  (('undo',), 5, ('CONSOLE_DOWN',))):
            self.assertEqual((self.run_tool(*args), self.w.serving()), (code, ID['plain']), self.out)
            self.says(*words)
        (self.entries()[-1] / 'completed').touch()              # the guide's step by hand, for an engine that can never answer
        self.assertEqual((self.approved('old'), self.whole()), (0, 'old'), self.out)

    def test_a_mail_sync_at_any_write_keeps_its_arrival(self):
        """It takes none of our locks. Its real stamp, opened before a write and run after it, always records the mail. The
        arrival run that it starts may meet files of two versions and leave no mark at all: the record alone brings the wake."""
        def begins(name):
            self.script = self.w.path(STAMP).read_text().replace('/planted/python-of-host', sys.executable)

        def ends(name):
            (self.w.root / 'mail.json').write_text(json.dumps(dict(run_id=name.replace('.', '_'), new_messages=1, failures=0)))
            done = real_run(['/bin/sh', '-c', self.script, STAMP, str(self.w.root / 'mail.json')], capture_output=True)
            assert (done.returncode, done.stderr, self.locked()) == (0, b'', 'all held'), (name, done, self.locked())

        def sync(*args, syncs, crash=0, **more):
            woke = self.w.state()['wakes']
            code = self.run_tool(*args, before=begins, after=ends, crash=crash, **more)
            self.assertEqual(len(arrival.pending(self.w.runtime)), syncs, (args, self.out + self.err))
            self.assertEqual(self.w.state()['wakes'] - woke, int(not crash))
            arrival.claim(self.w.runtime, 'run_20261221T000000Z_' + os.urandom(4).hex())
            return code, self.whole()
        go = 'go', ID['files'], '--approved', self.plan('files')['digest']
        self.assertEqual(sync(*go, syncs=15), (0, 'files'))
        self.assertEqual(sync('undo', syncs=15), (0, 'old'))
        self.plan('files')
        self.assertEqual(sync(*go, syncs=2, crash=3), (-signal.SIGKILL, None))
        self.assertEqual(sync('undo', syncs=5), (0, 'old'))
        self.plan('files')
        self.assertEqual(sync(*go, syncs=11, crash=12), (-signal.SIGKILL, None))
        self.event('start mark')
        self.assertEqual(sync('undo', syncs=4), (4, 'files'))

    def test_no_switch_between_engines_of_which_one_would_lose_mail(self):
        """The real script and real engine code. A refusal writes nothing, so there is never a switch between two such engines to
        recover."""
        self.w.real, stamp = True, self.w.path(STAMP)
        installed = stamp.read_text()
        early = installed.replace('--runtime-dir', '--into')    # by hand, too early: the serving engine does not know this call

        def refused(*args, **kw):
            before = self.w.serving(), self.entries()
            self.assertEqual((self.run_tool(*args, **kw), (self.w.serving(), self.entries())), (2, before), self.out + self.err)
            self.says('MAIL_STAMP')
            self.assertFalse(arrival.has_work(self.w.runtime))

        def done(*args, warns, **kw):
            self.assertEqual((self.run_tool(*args, **kw), 'MAIL_STAMP' in self.err), (0, warns), self.out + self.err)
        for name in ('call', 'writes', 'reads'):
            refused('go', ID[name])
        stamp.write_text(early)
        refused('go', ID['script'])                             # the serving engine loses mail, and this one would too
        done('go', ID['stamp'], warns=True)                     # this one records: the way out
        refused('undo')
        stamp.write_text(installed)
        done('undo', warns=True)
        done('go', ID['plain'], warns=False)
        serving = self.w.e / ('source-' + ID['plain'])
        serving.chmod(0o700)
        (serving / 'campaign_tool').unlink()                    # a damaged serving copy loses mail as well
        # By hand: a call that the other engine does not know, a script that names one engine for good, none at all.
        fixed = installed.replace(str(self.w.e / 'current'), str(self.w.e / ('source-' + ID['old'])))
        for change in (lambda: stamp.write_text(early), lambda: stamp.write_text(fixed), stamp.unlink):
            change()
            refused('undo', tool=ID['old'])
        stamp.write_text(installed)
        stamp.chmod(0o700)
        done('undo', tool=ID['old'], warns=True)
        self.assertEqual(self.whole(), 'old')

    def test_a_missing_start_mark_before_and_after_is_no_change(self):
        (self.w.runtime / 'last-start').unlink()
        self.assertEqual((self.run_tool('go', ID['plain']), self.run_tool('undo'), self.whole()), (0, 0, 'old'))

    def test_a_missing_old_copy_is_rebuilt_and_new_folders_are_read_only(self):
        self.assertEqual(self.run_tool('go', ID['plain']), 0)
        for copy in (self.w.e / ('source-' + ID['plain']), self.w.shared / ('engine-' + ID['plain'])):
            self.assertEqual({f.stat().st_mode & 0o222 for f in (copy, copy / 'deploy', copy / 'deploy/records-runtime')}, {0})
        (self.w.shared / ('engine-' + ID['old'])).rename(self.w.root / 'gone')
        self.assertEqual((self.run_tool('undo'), self.whole()), (0, 'old'), self.out)

    def test_step_a_the_real_renderer_gives_the_installed_files_before_any_link_exists(self):
        """Section 7, step A: `plan <serving commit>` with the literal paths names no file."""
        w, commit, values, out = self.w, ID['old'], {}, self.w.root / 'out'
        with mock.patch.object(shapes.render, 'render', lambda given, *_: values.update(given)), self.assertRaises(OSError):
            shapes.rendered_wrapper(out, release=commit, engine='/workspace/x/engine-' + commit)
        values.update({k: v for k, v in self.host['values'].items() if k not in ('PLANTED', 'DOCKER')}, ENGINE_DIR=str(w.e / ('source-' + commit)),
                      HOST_PYTHON=sys.executable, SCHEDULED_TARGET='LIVE', DEFAULT_TARGET='LIVE', console_check_port='8781',
                      console_export_root='/export', BACKUP_DIR='/box/backup', BACKUP_HOST_DIR='/srv/backup', RECORDS_ROOT='/srv/project/processing-v1')
        self.host.update(values=values)
        self.write_host()
        (w.e / 'host/LIVE.json.in').write_text((DR / 'targets/stub.json.in').read_text())
        real_run([sys.executable, '-B', str(DR / 'render.py'), '--values', str(self.values_file(values)), '--out', str(out), '--target',
                  f'LIVE={w.e}/host/LIVE.json.in', '--analysis-root', self.host['analysis_root'], '--analysis-findings-only'], check=True, capture_output=True)
        for file in w.units.glob('records-*'):
            file.unlink() if file.name != CONSOLE else None
        for file in (f for f in out.rglob('*') if f.is_file()):
            file.replace(w.path(file.relative_to(out).as_posix()))
        w.state(loaded={p.name: dict(text=p.read_text()) for p in w.units.iterdir()})
        (w.e / 'current').unlink()
        (w.shared / 'engine-current').unlink()
        run = w.run

        def real_render(args, **kw):
            if len(args) > 2 and args[2].endswith('render.py'):
                return real_run([args[0], '-B', str(DR / 'render.py'), *args[3:]], **kw)
            return run(['python-of-host', *args[1:]] if args[0] == sys.executable else args, **kw)
        w.run = real_render
        self.assertEqual(self.run_tool('plan', commit, tool=commit), 0, self.out + self.err)
        self.assertEqual([json.loads(self.out)[k] for k in ('back', 'files', 'golive', 'health')], [[], {}, {}, {}])
        self.assertEqual(self.run_tool('go', commit, tool=commit), 2)
        self.says('LINKS')

    def values_file(self, values):
        file = self.w.root / 'values.json'
        file.write_text(json.dumps(values))
        return file

    def test_the_tool_runs_with_the_plain_host_python(self):
        tool = self.w.e / 'current/deploy/records-runtime/release.py'
        flags = real_run(['python3', '-B', str(tool), 'undo'], capture_output=True, text=True)
        self.assertEqual((flags.returncode, 'python3 -I -B' in flags.stderr), (1, True))
        done = real_run(['python3', '-I', '-B', str(tool), 'undo'], capture_output=True, text=True)
        self.assertEqual((done.returncode, json.loads(done.stdout)['code'], done.stderr), (2, 'NOTHING_TO_UNDO', ''))
        self.said.append(done.stdout)


COUNTS = Counter()


def tearDownModule():
    if COUNTS:
        print('kill -9:', dict(COUNTS), file=sys.stderr)


if __name__ == '__main__':
    unittest.main()
