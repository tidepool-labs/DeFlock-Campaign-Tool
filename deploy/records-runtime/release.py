"""Switch the records engine to a commit on main, or back again. Attended, as the service user. Guide: release.md.

    python3 -I -B ~/agent-work/records-engine/current/deploy/records-runtime/release.py plan COMMIT
    python3 -I -B .../release.py go COMMIT [--approved DIGEST]
    python3 -I -B .../release.py undo

`go` builds two copies of the commit (one for the host, one in the folder the container sees), stops if anything but the
commit changes, waits for a quiet moment, saves the old state and moves two links. Output has codes, names and hashes only.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace

TOOL = Path(__file__).resolve()
E = TOOL.parents[3]                                         # <engines>/source-<commit>/deploy/records-runtime/release.py
WAIT, POLL, PATIENCE, SETTLE = 20 * 60, 15, 15, 10          # seconds: quiet moment, between looks, console start, arrival
ENDS = {2: 'REFUSED', 3: 'NEEDS_REVIEW', 4: 'SETTLED', 5: 'NOT_VERIFIED', 75: 'BUSY'}
CUT_OFF = 'RUN_UNDO_FIRST', 'the last switch was cut off, or another one is still running'
RANK = {'ok': 0, 'warn': 1, 'unknown': 2, 'stop': 3}        # EXIT in campaign_tool/records/pipeline_health.py
CONSOLE, HEALTH, ANALYSIS = 'records-console.service', 'records-health.service', 'records-analysis.service'
SENDER = 'records-letter-send.service'                      # it looks every minute; its half in the container takes the lease
OFTEN = 'records-analysis.timer', 'records-letter-send.timer'
MAIL = 'deflockslo-daily-mail.service'                      # the mail sync; it ends with our mail-arrival-stamp.sh
VALUES = ('ENGINE_DIR', 'RUNTIME_DIR', 'RUN_RECORDS_SH', 'DECISIONS_DIR', 'CONSOLE_EXPORT_DIR', 'WRITER_LEASE',
          'CONTAINER_WRITER_LEASE', 'HOST_PYTHON', 'DOCKER', 'CONTAINER', 'CONTAINER_USER', 'CONTAINER_PYTHON', 'console_check_port')


class Stop(Exception):
    """A coded end. 2: nothing changed; 3: review; 4: failed, but in one whole state; 5: not verified; 75: busy."""

    def __init__(self, code, why='', exit=2):
        super().__init__(code)
        self.code, self.why, self.exit = code, why, exit


class Interrupted(BaseException):
    pass


def need(ok, code, why='', exit=2):
    if not ok:
        raise Stop(code, why, exit)


def told(exc):
    """(code, reason). An unexpected error's own text may hold a path: name its kind and our line only."""
    if isinstance(exc, Stop):
        return exc.code, exc.why
    ours = [frame.lineno for frame in traceback.extract_tb(exc.__traceback__) if frame.filename == __file__]
    return type(exc).__name__, 'release.py line %d' % ours[-1]


def say(**words):
    print(json.dumps(words), file=sys.stderr, flush=True)


def sha(raw):
    return hashlib.sha256(raw.encode() if isinstance(raw, str) else raw).hexdigest()


# ---- files and commands ----

def read(path):
    """[kind, content, mode] of a file or link, None when it is missing: also its form in switch.json."""
    if os.path.islink(path):
        return ['link', os.readlink(path), 0]
    if not os.path.lexists(path):
        return None
    st = os.lstat(path)
    need(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1, 'FILE_KIND:' + Path(path).name,
         'expected a plain file of this user with one name')
    return ['file', Path(path).read_text(encoding='utf-8'), stat.S_IMODE(st.st_mode)]


def write(path, row):
    """One durable step: afterwards the entry is the old one or the new one, never half of it."""
    path = Path(path)
    tmp = path.with_name('.release-' + path.name)
    tmp.unlink(missing_ok=True)                             # left by a killed run
    if row is None:
        path.unlink()
    elif row[0] == 'link':
        os.symlink(row[1], tmp)
        os.replace(tmp, path)
    else:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as stream:
            stream.write(row[1])
            stream.flush()
            os.fchmod(stream.fileno(), row[2])
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    os.fsync(folder)
    os.close(folder)


def save(path, doc):
    write(path, ['file', json.dumps(doc), 0o600])


def call(args, code, *, data=b'', ok=(0,), cwd=None, env=None, timeout=180):
    """Run a command (ok=(): any exit code). Its own words may hold private values: they go to host/last-error.txt only."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith(('GIT_', 'PYTHON', 'RECORDS_'))}
    try:
        done = subprocess.run([str(a) for a in args], input=data, capture_output=True, cwd=cwd, env={**clean, **(env or {})},
                              timeout=timeout)
        words = done.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        done, words = None, repr(exc).encode()
    if done is None or ok and done.returncode not in ok:
        (E / 'host/last-error.txt').write_bytes(words)
        raise Stop(code, 'what the command said is in host/last-error.txt, beside the engines')
    return done


def git(h, *args, code='GIT_FAILED', env=None):
    fixed = ('core.hooksPath=/dev/null', 'core.fileMode=true', 'core.autocrlf=false', 'core.fsmonitor=false')
    return call(['git', '--no-optional-locks', '-C', h.clone, *(x for f in fixed for x in ('-c', f)), *args], code,
                env={'GIT_TERMINAL_PROMPT': '0', **(env or {})}).stdout


def systemctl(*args, ok=(0,)):
    return call(['systemctl', '--user', *args], 'SYSTEMCTL_FAILED:' + args[0], ok=ok).stdout.decode()


def engine(h, commit, *args, code, ok=(0,)):
    """A module of this engine's host copy, on the host."""
    copy = copies(h, commit)[0]
    return call([h.values['HOST_PYTHON'], '-B', '-m', 'campaign_tool.' + args[0], *args[1:]], code, ok=ok, cwd=copy,
                env={'PYTHONPATH': str(copy)})


def container(h, commit, *args, code, ok, data=b''):
    """What a module of this engine's shared copy answers in the container, as the container's user."""
    v, folder = h.values, Path(h.values['CONTAINER_WRITER_LEASE']).parent / ('engine-' + commit)
    return json.loads(call([v['DOCKER'], 'exec', '-i', '-u', v['CONTAINER_USER'], '-w', folder, v['CONTAINER'], v['CONTAINER_PYTHON'],
                            '-B', '-m', 'campaign_tool.' + args[0], *args[1:]], code, ok=ok, data=data).stdout)


# ---- this host ----

def load():
    """host/host.json: `values` is what render.py takes; the other keys are this tool's own."""
    folder = E / 'host'
    for path, mode in ((folder, 0o700), (folder / 'host.json', 0o600), (folder / 'LIVE.json.in', 0o600)):
        need(path.exists() and stat.S_IMODE(path.lstat().st_mode) == mode, 'HOST_FILE:' + path.name, 'must exist with mode %o' % mode)
    host = json.loads(read(folder / 'host.json')[1])
    keys = {'values', 'analysis_root', 'analysis_findings_only', 'units', 'clone', 'operator', 'operators', 'mail_stamp'}
    need(set(host) == keys, 'HOST_FILE:host.json', 'must have exactly the keys ' + ', '.join(sorted(keys)))
    h, v = SimpleNamespace(**host), host['values']
    lacks = [name for name in VALUES if name not in v]
    need(not lacks, 'HOST_FILE:host.json', 'values lacks ' + ', '.join(lacks))
    run = Path(v['RUN_RECORDS_SH'])
    need(run.name == 'run-records.sh' and Path(h.mail_stamp or '').name == 'mail-arrival-stamp.sh'
         and type(h.operators) is list, 'HOST_FILE:host.json', 'installed scripts keep their rendered names, and operators is a list')
    h.units, h.runtime, h.lease, h.decisions = map(Path, (h.units, v['RUNTIME_DIR'], v['WRITER_LEASE'], v['DECISIONS_DIR']))
    h.places = {'run-records.sh': run, 'run-analysis.sh': run.with_name('run-analysis.sh'),
                'targets/LIVE.json': h.runtime / 'targets/LIVE.json', 'mail-arrival-stamp.sh': h.mail_stamp}
    # The order in which the writers take them; the lease is released last.
    h.locks = {'writer lease': h.lease, 'run lock': h.runtime / 'run-records.lock', 'decisions lock': h.decisions / 'decisions.lock'}
    if h.analysis_root:
        h.locks['analysis lock'] = Path(h.analysis_root) / '.analysis/analysis.lock'
    return h


def operator(h):
    """The host's own check prints the name of the live lane that runs this."""
    name = call(h.operator, 'NOT_THE_OPERATOR', timeout=30).stdout.decode().strip()
    need(name in h.operators, 'NOT_THE_OPERATOR', 'the operator check named nobody on the allowed list')
    return name


def serving():
    """The commit that the host link names: the engine that really runs. None before the links exist."""
    link = read(E / 'current')
    commit = re.fullmatch(r'source-([0-9a-f]{40})', link[1]) if link else None
    need(commit or not link, 'HOST_LINK', 'current must be a link to source-<commit>')
    return commit and commit[1]


def links(h, commit):
    return {str(h.lease.parent / 'engine-current'): ['link', f'engine-{commit}', 0], str(E / 'current'): ['link', f'source-{commit}', 0]}


def history(h):
    """The identity of four files: it changes with every decision, export and engine start, also of a run that crashed."""
    seen = []
    for path in (h.decisions / 'decisions.jsonl', h.lease, Path(h.values['CONSOLE_EXPORT_DIR']) / 'current/EXPORT.json',
                 h.runtime / 'last-start'):
        st = os.stat(path) if path.exists() else None       # a missing file is a value like any other
        seen.append(st and [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_ctime_ns, st.st_mtime_ns])
    return seen


# ---- units ----

def show(names, *fields):
    rows = {}
    for block in systemctl('show', '-p' + ','.join(('Id', *fields)), '--', *names).split('\n\n'):
        row = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        if row.get('Id', '').endswith(('.service', '.timer', '.path')):
            rows[row['Id']] = row
    return rows


def units(h):
    """Every records-* unit that systemd has loaded or the unit folder holds."""
    here = [p.name for p in sorted(h.units.glob('records-*')) if p.suffix in ('.service', '.timer', '.path')]
    return show(['records-*', *here], 'ActiveState', 'SubState', 'FragmentPath', 'DropInPaths', 'NeedDaemonReload')


def units_as_installed(h):
    for name, u in units(h).items():
        need(u['FragmentPath'] == str(h.units / name), 'UNIT_DRIFT:' + name, 'is not loaded from its installed file')
        need(not u['DropInPaths'], 'UNIT_DRIFT:' + name, 'has a drop-in')
        need(u['NeedDaemonReload'] == 'no', 'UNIT_DRIFT:' + name, 'changed on disk after systemd read it')


def timers(h):
    """{timer: [state, last, next]} in microseconds. A timer that is due every few minutes only has to stay active."""
    rows = json.loads(systemctl('list-timers', '--all', '--output=json', 'records-*'))
    times = {r['unit']: [r.get('last') or 0, r.get('next') or 0] for r in rows if r['unit'] not in OFTEN}
    return {name: [u['ActiveState'], *times.get(name, [0, 0])] for name, u in units(h).items() if name.endswith('.timer')}


def failed(h):
    """Without health: its exit code is its verdict."""
    return {name for name, u in units(h).items() if u['ActiveState'] == 'failed'} - {HEALTH}


def quiet(h, minutes, skip=(CONSOLE,)):
    """Nothing of records runs, is queued or is due, and no mail sync runs or is queued. A sync that starts later needs no
    fence: see try_stamp. Its record stays until a run that has the lease takes it."""
    for name, u in {**units(h), **show([MAIL], 'ActiveState')}.items():
        need(not name.endswith('.service') or name in skip or u['ActiveState'] in ('inactive', 'failed'), 'BUSY:' + name, 'is running', 75)
    for job in re.findall(rf'\b(?:records-[\w-]+\.(?:service|timer|path)|{re.escape(MAIL)})\b', systemctl('list-jobs', '--no-legend', '--no-pager')):
        need(job in skip, 'BUSY:' + job, 'is queued', 75)
    soon = (time.time() + minutes * 60) * 1e6
    for name, (state, _, due) in timers(h).items():
        need(state != 'active' or due > soon or name in OFTEN, 'BUSY:' + name, 'is due', 75)


def lock(name, path):
    need(path.exists(), 'LOCK_MISSING:' + name, 'this tool never creates a lock file')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        raise Stop('BUSY:' + name, 'is held', 75) from None


@contextmanager
def quiet_locks(h):
    """All writers' locks, at a quiet moment. Afterwards an arrival that was kept out is woken, unless the state is unknown."""
    end, said, resolved = time.monotonic() + WAIT, None, True
    while True:
        held = []
        try:
            quiet(h, 12)                                    # so that the last look still finds 10 minutes
            for name, path in h.locks.items():
                held.append(lock(name, path))
            break
        except Stop as exc:
            for fd in reversed(held):
                os.close(fd)
            if held:                                        # the lease was ours for a moment
                wake(h)
            if exc.exit != 75 or time.monotonic() >= end:
                raise
            if exc.code != said:
                say(waiting=exc.code, why=exc.why)
            said = exc.code
            time.sleep(POLL)
    try:
        yield
    except Stop as exc:
        resolved = exc.exit != 5
        raise
    finally:
        for fd in reversed(held):
            os.close(fd)
        if resolved:
            wake(h)


def wake(h):
    """An arrival that lost the lease may still be writing its mark: let it settle, then wake the path once if work waits."""
    end = time.monotonic() + SETTLE
    try:
        while True:
            now = units(h)
            path, service = (now.get('records-arrival' + kind, {}) for kind in ('.path', '.service'))
            if path.get('ActiveState') != 'active':
                return                                      # stopped by its owner
            if service.get('ActiveState') in ('inactive', 'failed') and path['SubState'] == 'waiting':
                break
            need(time.monotonic() < end, 'ARRIVAL_NOT_SETTLED')
            time.sleep(0.1)
        engine(h, serving(), 'records', 'writer-lease', 'wake', '--runtime', h.runtime, code='ARRIVAL_WAKE_FAILED')
    except Exception as exc:                                # the switch is resolved, and waiting work stays marked
        say(warning=told(exc)[0])


# ---- engine copies ----

def copies(h, commit):
    return E / ('source-' + commit), h.lease.parent / ('engine-' + commit)


def build_missing(h, commit):
    host, shared = copies(h, commit)
    made = [copy for copy in (host, shared) if not copy.exists()]
    if host in made:
        git(h, 'worktree', 'add', '--quiet', '--lock', '--detach', host, commit, code='BUILD_FAILED')
    if shared in made:
        files = git(h, 'archive', '--format=tar', commit, code='BUILD_FAILED')
        before = os.umask(0o007)                            # the container's user reads it through the group or an ACL
        shared.mkdir()
        call(['tar', '--no-same-owner', '--no-same-permissions', '-xf', '-', '-C', shared], 'BUILD_FAILED', data=files)
        os.umask(before)
    for folder in [f for copy in made for f, _, _ in os.walk(copy)]:
        os.chmod(folder, stat.S_IMODE(os.stat(folder).st_mode) & ~0o222)        # no process may leave a cache or a file there


def same_as_git(h, commit, *only):
    """git compares content, mode, missing, extra and ignored files, through a fresh index that knows no file times."""
    for copy in only or copies(h, commit):
        with tempfile.TemporaryDirectory() as tmp:
            index = {'GIT_INDEX_FILE': tmp + '/index'}
            git(h, 'read-tree', commit, env=index)
            said = git(h, f'--work-tree={copy}', 'status', '--porcelain', '--ignored', '--untracked-files=all', env=index)
        # The first column compares with the clone's own HEAD, which is of no interest here.
        need(not copy.is_symlink() and all(line[1:2] == b' ' for line in said.splitlines()), 'ENGINE_DIFFERS:' + copy.name,
             'changed after it was built, or the build was cut off: see release.md')


# ---- what changes ----

def render(h, commit):
    """({path: row} of the files that differ from the installed ones, the whole target), by the commit's own render.py."""
    with tempfile.TemporaryDirectory() as tmp:
        out, values = Path(tmp) / 'out', Path(tmp) / 'values.json'
        values.write_text(json.dumps(h.values))
        call([h.values['HOST_PYTHON'], '-B', copies(h, commit)[0] / 'deploy/records-runtime/render.py', '--values', values, '--out', out,
              '--target', f'LIVE={E}/host/LIVE.json.in', *(['--analysis-root', h.analysis_root] if h.analysis_root else []),
              *(['--analysis-findings-only'] if h.analysis_findings_only else [])], 'RENDER_REFUSED')
        made = {p.relative_to(out).as_posix(): read(p) for p in sorted(out.rglob('*')) if p.is_file()}
    rows = {}
    for name, row in made.items():
        unit = name.startswith('records-')
        need(unit or name in h.places, 'UNKNOWN_FILE:' + name, 'this tool has no installed place for it')
        path = h.units / name if unit else h.places[name]
        if name == CONSOLE or read(path) == row:
            continue                                        # the console unit belongs to the config repository
        need(not name.endswith(('.timer', '.path', '-stamp.sh')), 'BY_HAND:' + name, 'a changed timer, path or mail stamp is a step by hand')
        rows[str(path)] = row
    return rows, made['targets/LIVE.json'][1]


def hashes(rows):
    """What the digest binds: {name: [installed mode, installed hash, new mode, new hash]}."""
    def look(row):
        return ['%o' % row[2], sha(row[1])] if row else [None, None]
    return {Path(p).name: look(read(p)) + look(row) for p, row in rows.items()}


def words_after(name, unit):
    """In a unit's ExecStart line, which holds no quotes."""
    words = next((x.split() for x in unit.replace('\\\n', ' ').splitlines() if x.startswith('ExecStart=')), [])
    return words[words.index(name) + 1:] if name in words else []


def ledger(h, commit):
    """This engine's go-live ledger, on the reports and evidence that the console shows."""
    report = words_after('--run-report', read(h.units / CONSOLE)[1])
    need(report, 'CONSOLE_UNIT', 'its ExecStart names no --run-report')
    target = Path(report[0]).parent
    return engine(h, commit, 'records.golive_ledger', '--reports', target / 'reports', '--evidence', target / 'golive-evidence',
                  '--json', code='GOLIVE_LEDGER').stdout


def stage_states_differ(h, old, new):
    def states(commit):
        return {row['stage']: row['state'] for row in json.loads(ledger(h, commit))['rows']}
    b = states(new)
    try:
        a = states(old)
    except Stop:                                            # the serving engine cannot read it: every state is a new one
        a = {}
    return {stage: [a.get(stage), b.get(stage)] for stage in sorted({*a, *b}) if a.get(stage) != b.get(stage)}


def health(h, commit, unit):
    """({check: state}, exit code) of this engine's own reader, with the unit's arguments; (None, 3) without a report."""
    args = [a for a in words_after('pipeline-health', unit) if a != '--record-alerts']
    try:
        report = json.loads(engine(h, commit, 'records', 'pipeline-health', *args, '--json', code='HEALTH', ok=()).stdout)
        checks = {c['check']: c['state'] for c in report['checks']}
        need(set(checks.values()) <= set(RANK), 'HEALTH')
        return checks, int(report['exit_code'])
    except (Stop, ValueError, KeyError, TypeError):
        return None, 3


def checks_that_got_worse(h, old, new, rows):
    """No report counts as stop everywhere. A check only the new engine has may say ok or warn; one that is gone is a line."""
    path, rank, lines = h.units / HEALTH, {**RANK, 'new': 1, 'gone': 4}, {}
    unit = read(path)
    a, b = health(h, old, unit[1])[0], health(h, new, rows.get(str(path), unit)[1])[0]
    for check in sorted({*(a or ()), *(b or ())}):
        pair = ['stop' if a is None else a.get(check, 'new'), 'stop' if b is None else b.get(check, 'gone')]
        if rank[pair[1]] > rank[pair[0]]:
            lines[check] = pair
    return lines


def plan_of(h, commit, rows):
    """Reads only. Every line but old and new is normally empty."""
    units_as_installed(h)
    old = serving() or commit                               # before the first links there is only `plan <serving commit>`
    back = git(h, 'log', '--first-parent', '--format=%h %s', f'{commit}..{old}').decode().splitlines()
    return dict(old=old, new=commit, back=back, files=hashes(rows), golive=stage_states_differ(h, old, commit),
                health=checks_that_got_worse(h, old, commit, rows))


def go(h, who, commit, approved=None, only_plan=False):
    if not only_plan:
        need(all(read(p) == row for p, row in links(h, serving()).items()), 'LINKS', 'both must exist and name one commit: see release.md')
        folder = show([CONSOLE], 'WorkingDirectory').get(CONSOLE, {}).get('WorkingDirectory')
        need(folder == str(E / 'current'), 'CONSOLE_UNIT', 'its working folder must be the link current')
    try:
        git(h, 'fetch', '--quiet', 'origin', '+refs/heads/main:refs/remotes/origin/main', code='FETCH_FAILED')
    except Stop as exc:                                     # an older commit is known without the network
        say(warning=exc.code)
    need(commit in git(h, 'rev-list', '--first-parent', 'refs/remotes/origin/main').decode().split(), 'NOT_ON_MAIN',
         'not itself a merge on main; all 40 characters are needed')
    build_missing(h, commit)
    same_as_git(h, commit)
    rows, target = render(h, commit)
    plan = plan_of(h, commit, rows)
    digest = sha(json.dumps(plan, sort_keys=True))
    print(json.dumps(dict(digest=digest, **plan), indent=1), file=sys.stdout if only_plan else sys.stderr, flush=True)
    more = [key for key in ('back', 'files', 'golive', 'health') if plan[key]]
    reviewed, bytes_to_install = E / 'plan' / digest, {Path(p).name: row[1] for p, row in rows.items()}
    if only_plan or (more or approved) and approved != digest:
        reviewed.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, text in bytes_to_install.items():
            write(reviewed / name, ['file', text, 0o600])
        need(only_plan, 'NEEDS_REVIEW', f'lines filled: {", ".join(more) or "none"}; the digest to approve is {digest}', 3)
        return
    need(not approved or {p.name: read(p)[1] for p in reviewed.glob('*')} == bytes_to_install, 'NOT_WHAT_WAS_REVIEWED',
         'the folder plan/<digest> does not hold the bytes to install')
    need(plan['old'] != commit or rows, 'NOTHING_TO_DO', 'this commit is serving and no file differs')
    preswitch(h, commit, target)
    with tempfile.NamedTemporaryFile('w', suffix='.json') as file:
        file.write(target)
        file.flush()
        engine(h, commit, 'records.run_orchestrator', 'check', '--target-config', file.name, code='TARGET_REFUSED')

    def still():
        now = plan_of(h, commit, render(h, commit)[0])
        moved = [key for key in plan if now[key] != plan[key]]
        need(not moved and hashes(rows) == plan['files'], 'MOVED:' + ','.join(moved), 'changed since the plan was shown')
    switch(h, {**rows, **links(h, commit)}, commit, who, still, strict=True)
    shutil.rmtree(reviewed, ignore_errors=True)


def preswitch(h, commit, target):
    """The new engine starts in the container, as its user, and knows every option of the plan."""
    checks = container(h, commit, 'records.preswitch', '--plan', '/dev/stdin', '--json', code='PRESWITCH_FAILED', ok=(0, 1),
                       data=target.encode())['checks']
    bad = [' '.join(str(row[k]) for k in ('stage', 'flag', 'form', 'module', 'status') if k in row)
           for c in checks.values() if c['status'] != 'PASS' for row in c['rows'] if row['status'] not in ('PASS', 'CONTAINED')]
    seen = list(dict.fromkeys(row['stage'] for row in checks['B']['rows'] if 'stage' in row))
    need([checks[c]['status'] for c in 'ABC'] == ['PASS'] * 3 and seen == [stage['name'] for stage in json.loads(target)['stages']],
         'PRESWITCH_FAILED', '; '.join(bad[:5]) or 'not every stage was checked')


# ---- the switch ----

def try_stamp(h, old, new):
    """A mail sync takes none of our locks. At any step it may run the installed stamp in one engine, and a run of the other may
    have to take what it recorded. The stamp ends with 0 even when it fails, so both are done here first, with made-up mail in a
    folder of its own. The engine we go to always has to record. A serving engine that does not loses mail already: it must
    not hold up the way out of it."""
    def trial(maker, taker):
        with tempfile.TemporaryDirectory() as tmp:
            script, mail = (read(h.mail_stamp) or ['', ''])[1], Path(tmp) / 'mail.json'
            for live, here in ((h.values['ENGINE_DIR'], copies(h, maker)[0]), (h.values['RUNTIME_DIR'], tmp)):
                need(f"'{live}'" in script, 'MAIL_STAMP', 'the installed script does not have the paths of host.json')
                script = script.replace(f"'{live}'", f"'{here}'")
            mail.write_text(json.dumps(dict(run_id='release', new_messages=1, failures=0)))
            call(['/bin/sh', '-c', script, 'stamp', mail], 'MAIL_STAMP')
            engine(h, taker, 'records.arrival', 'claim', '--runtime-dir', tmp, '--run-id', 'run_20000101T000000Z_00000000',
                   '--out', mail, code='MAIL_STAMP')
            need(len(json.loads(mail.read_text())) == 1, 'MAIL_STAMP', f'the installed script records nothing with {maker}')
    trial(new, new)
    try:
        trial(old, old)
    except Stop as exc:
        return say(warning=exc.code, why='the serving engine records no mail, so only the one we go to was tried')
    trial(old, new)
    trial(new, old)


def switch(h, want, new, who, still, strict):
    """want: files first, then the container link, the host link last."""
    with quiet_locks(h):
        begun, old = time.monotonic(), serving()
        need(newest()[2], *CUT_OFF)
        lease = container(h, new, 'records', 'writer-lease', 'check', '--lease', h.values['CONTAINER_WRITER_LEASE'],
                          code='CONTAINER_LEASE', ok=(0, 2, 75))
        need(lease['code'] == 'WRITER_LEASE_HELD', 'CONTAINER_LEASE', 'the container does not see the writer lease as held')
        same_as_git(h, new)
        still()
        try_stamp(h, old, new)
        before, facts = {p: read(p) for p in want}, dict(history=history(h), timers=timers(h), failed=failed(h))
        quiet(h, 10, skip=(CONSOLE, ANALYSIS, SENDER))      # we hold their locks: a cycle or a look that starts now only skips
        body = dict(old=old, new=new, by=who, history=facts['history'], before=before, after=want)
        entry = E / 'backups' / datetime.now(timezone.utc).strftime('upgrade-%Y%m%dT%H%M%S%fZ')
        named = dict(backup=entry.name, manifest_sha256=sha(json.dumps(body)))
        entry.mkdir(mode=0o700, parents=True)
        try:
            save(entry / 'switch.json', dict(sha256=named['manifest_sha256'], switch=body))
            print(json.dumps(named), flush=True)
            readback(h, new, want, facts, strict, put(h, want, [before]))
            final = dict(state='INSTALLED' if strict else 'RESTORED', head=new, **named, engine_sha256=sha(git(h, 'ls-tree', '-rz', new)),
                         installed_at=datetime.now(timezone.utc).isoformat())
            catch_signals(signal.SIG_IGN)                   # it is done: a late signal must not call it refused
            save(entry / 'receipt.json', dict(final, old=old, by=who, seconds_under_locks=round(time.monotonic() - begun, 1)))
        except BaseException as exc:
            catch_signals(signal.SIG_IGN)                   # nothing may cut the way back
            if not (entry / 'switch.json').exists():
                raise                                       # nothing was changed
            code, why = told(exc)
            try:
                forward = onward(h, body)
                settle(h, who, entry, body, forward, code, facts)
            except Exception as second:
                raise Stop(code, f'{why}; then on the way to a whole state %s (%s): clear it, then run undo' % told(second), 5) from None
            raise Stop(code, f'{why}; ' + (f'the new state may have been used, so it stays, verified: {new}. To go back, use: go {old}'
                                           if forward else f'the state before is back and verified: {old}'), 4) from None
        print(json.dumps(final), flush=True)


def onward(h, body):
    """May we still go back (False), or only forward? Asked before the first restoring write, always here. What is written last
    decides: the host link, or the last file when only files change. Once it is in, new history may belong to the new state,
    and nobody rewinds under it."""
    last = [p for p, row in body['after'].items() if row != body['before'][p]][-1]
    return read(last) == body['after'][last] and history(h) != body['history']


def settle(h, who, entry, body, forward, after, facts=None):
    """End an open switch in one whole state. Like receipt.json, the file that closes it comes only after the readback."""
    want, commit, closes = (body['after'], body['new'], 'completed') if forward else (body['before'], body['old'], 'restored')
    readback(h, commit, want, None if forward else facts, False, put(h, want, [body['before'], body['after']]))
    save(entry / closes, dict(by=who, after=after))


def put(h, want, known):
    """Write what differs, in order, once every live entry was recognised. Returns the console's start id from before."""
    live = {p: read(p) for p in want}
    for p in want:
        need(live[p] in [side[p] for side in known], 'LIVE_DRIFT:' + Path(p).name, 'holds something this switch does not know')
    was = show([CONSOLE], 'InvocationID').get(CONSOLE, {}).get('InvocationID')
    for p, row in want.items():
        if live[p] != row:
            write(p, row)
    if has_units(h, want):
        systemctl('daemon-reload')                          # even if nothing was left to write: a crash may lie between
    systemctl('restart', CONSOLE)
    return was


def has_units(h, want):
    return any(Path(p).parent == h.units for p in want)


def readback(h, commit, want, facts, strict, was):
    for p, row in want.items():
        need(read(p) == row, 'READBACK:' + Path(p).name, 'is not what was written')
    units_as_installed(h)
    page = console(h, commit, was)
    for check in (lambda: served_states(h, commit, page), lambda: health_run(h, commit)):
        try:
            check()
        except Stop as exc:                                 # stage states and health never block a way back
            need(not strict, exc.code, exc.why)
            say(warning=exc.code, why=exc.why)
    if facts:
        need(history(h) == facts['history'], 'HISTORY_MOVED', 'journal, lease, export or start mark changed under the locks')
        now = timers(h)
        for name, (state, last, due) in facts['timers'].items():
            delay = re.search(r'^RandomizedDelaySec=(\d+)$', read(h.units / name)[1], re.M) if has_units(h, want) else None
            there = now.get(name, ['gone', 0, 0])           # a reload draws the timer's own random delay again
            need(there[:2] == [state, last] and abs(there[2] - due) <= (int(delay[1]) * 1e6 if delay else 0), 'TIMER_MOVED:' + name)
        bad = sorted(failed(h) - facts['failed'])
        need(not bad, 'UNIT_FAILED:' + ','.join(bad), 'failed during the switch')


def console(h, commit, was):
    """The page /golive, once the console runs anew in this engine's folder and answers."""
    end = time.monotonic() + PATIENCE
    while True:
        try:
            now = show([CONSOLE], 'InvocationID', 'MainPID', 'SubState')[CONSOLE]
            need(now['SubState'] == 'running' and now['InvocationID'] not in ('', was)
                 and os.readlink(f'/proc/{now["MainPID"]}/cwd') == str(copies(h, commit)[0]), 'CONSOLE_DOWN')
            for route in ('/approve', '/golive'):
                web = http.client.HTTPConnection('127.0.0.1', int(h.values['console_check_port']), timeout=5)
                web.request('GET', route)
                answer = web.getresponse()
                need(answer.status == 200, 'CONSOLE_DOWN')
                page = answer.read(2 << 20)
                web.close()
            return page
        except (Stop, OSError, http.client.HTTPException):
            need(time.monotonic() < end, 'CONSOLE_DOWN', 'it does not run anew in this engine, or does not answer 200')
            time.sleep(0.5)


def served_states(h, commit, page):
    with tempfile.TemporaryDirectory() as tmp:
        files = Path(tmp) / 'page', Path(tmp) / 'cli'
        files[0].write_bytes(page)
        files[1].write_bytes(ledger(h, commit))
        done = engine(h, commit, 'records.golive_parity', '--page', files[0], '--cli', files[1], code='GOLIVE_SERVED', ok=())
    need(done.returncode == 0, 'GOLIVE_SERVED', 'the console does not show the stage states of its engine')


def health_run(h, commit):
    fields = 'ExecMainStartTimestampMonotonic', 'ExecMainStatus', 'Result'
    limit, before = health(h, commit, read(h.units / HEALTH)[1])[1], show([HEALTH], *fields)[HEALTH]
    systemctl('start', HEALTH, ok=())                       # its exit code is its verdict
    now = show([HEALTH], *fields)[HEALTH]
    need(now[fields[0]] != before[fields[0]] and now['Result'] in ('success', 'exit-code') and int(now['ExecMainStatus']) <= limit,
         'HEALTH_WORSE', 'the health service says worse than its own reader, or did not run')


def newest():
    """(entry, what it saved or None when damaged, closed?) of the newest switch that was not put back."""
    for entry in sorted((E / 'backups').glob('upgrade-*Z'), reverse=True):
        if (entry / 'switch.json').exists() and not (entry / 'restored').exists():
            try:
                saved = json.loads(read(entry / 'switch.json')[1])
                last = saved['switch'] if saved['sha256'] == sha(json.dumps(saved['switch'])) else None
            except (ValueError, KeyError, TypeError):
                last = None
            return entry, last, (entry / 'receipt.json').exists() or (entry / 'completed').exists()
    return None, None, True


def undo(h, who):
    entry, last, closed = newest()
    need(entry, 'NOTHING_TO_UNDO')
    need(last, 'BACKUP_DAMAGED:' + entry.name, 'its content does not match its hash')
    old, older = last['old'], 'a run or a decision followed the switch. To go back, use: go ' + last['old']

    def still():
        units_as_installed(h)
        for p, row in last['after'].items():
            need(read(p) == row, 'LIVE_DRIFT:' + Path(p).name, 'is not what the last switch installed')
        need(not onward(h, last), 'HISTORY_CHANGED', older)
    if closed:
        still()
        build_missing(h, old)
        return switch(h, last['before'], old, who, still, strict=False)
    with quiet_locks(h):                                    # a cut-off switch: end in one whole state
        need(newest() == (entry, last, closed), 'MOVED', 'that switch was still running and has ended')
        catch_signals(signal.SIG_IGN)
        forward = onward(h, last)
        try:
            settle(h, who, entry, last, forward, 'undo')
        except Exception as exc:
            code, why = told(exc)
            raise Stop(code, f'{why}; clear it, then run undo' + ('. After that: ' + older if forward else ''), 5) from None
        need(not forward, 'HISTORY_CHANGED', 'the switch was finished forward: ' + older, 4)
        print(json.dumps(dict(state='RESTORED', head=old)), flush=True)


def catch_signals(action):
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, action)


def on_signal(_number, _frame):
    catch_signals(signal.SIG_IGN)
    raise Interrupted


def run(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('plan', 'go', 'undo'))
    parser.add_argument('commit', nargs='?')
    parser.add_argument('--approved', metavar='DIGEST')
    args = parser.parse_args(argv)
    if (args.commit is None) != (args.command == 'undo') or args.approved and args.command != 'go':
        parser.error('plan COMMIT, go COMMIT [--approved DIGEST], or undo')
    os.umask(0o077)
    catch_signals(on_signal)
    try:
        need(os.getuid() != 0, 'NEVER_ROOT')
        h = load()
        who = operator(h)
        _, last, closed = newest()
        copy, mine = TOOL.parents[2], [serving(), args.commit, *([last['old'], last['new']] if last else [])]
        need(copy.name in [f'source-{commit}' for commit in mine], 'WRONG_COPY',
             'run the tool of the serving commit, or of the other commit of this release')
        same_as_git(h, copy.name.removeprefix('source-'), copy)
        if args.command == 'undo':
            undo(h, who)
        else:
            need(closed, *CUT_OFF)
            go(h, who, args.commit, args.approved, only_plan=args.command == 'plan')
        return 0
    except (Exception, Interrupted) as exc:
        (code, why), end = told(exc), getattr(exc, 'exit', 2)
        print(json.dumps(dict(state=ENDS[end], code=code, why=why)), flush=True)
        return end


if __name__ == '__main__':
    if not (sys.flags.isolated and sys.dont_write_bytecode):
        raise SystemExit('start with python3 -I -B')
    raise SystemExit(run(sys.argv[1:]))
