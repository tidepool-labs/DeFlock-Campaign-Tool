"""Readbacks for an attended runtime upgrade. Do not execute a records stage."""

from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

import tempfile
import time

from upgrade_files import NAMES, digest, identity, need, plain_dir, read


def call(args, *, cwd=None, data=None, timeout=45):
    result = subprocess.run(args, cwd=cwd, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=timeout)
    need(result.returncode == 0, 'COMMAND_REFUSED')
    return result.stdout


def props(unit, *names, timeout=45):
    raw = call(['systemctl', '--user', 'show', unit, *('-p' + n for n in names)], timeout=timeout)
    rows = dict(line.split('=', 1) for line in raw.decode().splitlines())
    need(set(rows) == set(names), 'UNIT_READBACK')
    return rows


def wait_for_arrival_trigger():
    """After lease release, let an in-flight refusal queue before testing for work."""
    deadline = time.monotonic() + 10
    try:
        while True:
            state = props('records-arrival.service', 'ActiveState', timeout=2)['ActiveState']
            if state in ('inactive', 'failed'):
                if props('records-arrival.path', 'SubState', timeout=2)['SubState'] == 'waiting':
                    return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    raise ValueError('ARRIVAL_TRIGGER_NOT_READY') from None


def setting(wrapper, name):
    matches = re.findall(rb'^' + name.encode() + rb'=([^\r\n]*)$', wrapper, re.M)
    values = [s for s in matches if s]
    need(len(values) == 1 and re.fullmatch(rb'[/A-Za-z0-9_.:-]+', values[0]), 'WRAPPER_SETTING:' + name)
    return os.fsdecode(values[0])


def git_inventory(checkout, head, slots):
    plain_dir(checkout)
    git = ['git', '--no-optional-locks', '-C', checkout]
    need(call(git + ['rev-parse', 'HEAD']).decode().strip() == head and
         not call(git + ['status', '--porcelain', '--untracked-files=all']), 'CHECKOUT_DRIFT')
    trees = call(git + ['worktree', 'list', '--porcelain']).decode().split('\n\n')
    need(any({'worktree ' + str(checkout), 'HEAD ' + head, 'detached'} <= set(row.splitlines()) and
             any(line.split(' ', 1)[0] == 'locked' for line in row.splitlines()) for row in trees), 'CHECKOUT_UNLOCKED')
    catalog = {}
    for row in call(git + ['ls-tree', '-rtz', head]).split(b'\0'):
        if row:
            meta, name = row.split(b'\t', 1)
            mode, _, oid = meta.split()
            need(mode in (b'040000', b'100644', b'100755'), 'SPECIAL_GIT_ENTRY')
            catalog[os.fsdecode(name)] = mode, oid
    fingerprints = set()
    for slot in slots:
        plain_dir(slot)
        seen = set()
        files = {}
        for path in slot.rglob('*'):
            name = path.relative_to(slot).as_posix()
            need(name in catalog, 'ENGINE_EXTRA_ENTRY')  # never open an unknown entry
            mode, oid = catalog[name]
            st = path.lstat()
            if mode == b'040000':
                need(stat.S_ISDIR(st.st_mode), 'ENGINE_DIRECTORY')
            else:
                need(stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o100) == (mode == b'100755'), 'ENGINE_MODE')
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
                    h = hashlib.sha1(b'blob ' + str(st.st_size).encode() + b'\0', usedforsecurity=False)
                    content = hashlib.sha256()
                    for block in iter(lambda: stream.read(1 << 18), b''):
                        h.update(block)
                        content.update(block)
                    need(os.path.samestat(st, os.fstat(stream.fileno())) and path.lstat().st_ctime_ns == st.st_ctime_ns
                         and h.hexdigest().encode() == oid, 'ENGINE_BLOB')
                    files[os.fsencode(name)] = (mode, content.digest())
            seen.add(name)
        need(seen == catalog.keys(), 'ENGINE_INCOMPLETE')
        # Bind paths and executable bits as well as bytes, independent of traversal order.
        engine = hashlib.sha256(b'deflock-engine-v1\0')
        for path_bytes, (mode, raw_digest) in sorted(files.items()):
            engine.update(mode + b' ' + path_bytes + b'\0' + raw_digest)
        fingerprints.add(engine.hexdigest())
    need(len(fingerprints) == 1, 'ENGINE_DIGEST_MISMATCH')
    return fingerprints.pop()


def check_source(profile, head, rows, lease, held):
    wrapper, plan = (rows[n][0] for n in NAMES[:2])
    host = Path(setting(wrapper, 'ENGINE_DIR'))
    need(setting(wrapper, 'RELEASE_COMMIT') == head and host.name == 'source-' + head
         and setting(wrapper, 'WRITER_LEASE') == str(lease), 'SOURCE_OR_LEASE_MISMATCH')
    c_lease = Path(setting(wrapper, 'WRITER_LEASE_CONTAINER'))
    need(c_lease.is_absolute() and c_lease.name == lease.name, 'CONTAINER_LEASE')
    checkout = Path(profile['checkouts']) / ('main-' + head[:7])
    engine_sha256 = git_inventory(checkout, head, [host, lease.parent / ('engine-' + head)])
    docker, container = setting(wrapper, 'DOCKER'), setting(wrapper, 'CONTAINER')
    mounts = json.loads(call([docker, 'inspect', '--format', '{{json .Mounts}}', container]))
    matches = [m for m in mounts if m['Destination'] == str(c_lease.parent)]
    need(len(matches) == 1 and matches[0]['Source'] == str(lease.parent) and matches[0]['RW'] is True
         and not any(Path(m['Destination']).is_relative_to(c_lease.parent) and
                     Path(m['Destination']) != c_lease.parent for m in mounts), 'CONTAINER_BIND')
    argv = [docker, 'exec', '-i', '-u', profile['container_user'], '-w', str(c_lease.parent / ('engine-' + head)),
            container, profile['container_python'], '-B', '-m']
    probe = subprocess.run(argv + ['campaign_tool.records', 'writer-lease', 'check', '--lease', c_lease],
                           input=b'', stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    need(probe.returncode == (75 if held else 0) and json.loads(probe.stdout) == {
        'schema': 'records-writer-lease-v1', 'action': 'check', 'code': 'WRITER_LEASE_HELD' if held else None},
         'CONTAINER_WRITER_ADMISSION')
    result = json.loads(call(argv + ['campaign_tool.records.preswitch', '--plan', '/dev/stdin', '--json'], data=plan, timeout=120))
    checks = result['checks']
    stages = list(dict.fromkeys(r['stage'] for r in checks['B']['rows'] if 'stage' in r))
    need(result['overall'] == 'PASS' and set(checks) == set('ABC') and all(r['status'] == 'PASS' for r in checks.values())
         and stages and stages == [s['name'] for s in json.loads(plan)['stages']], 'PRESWITCH_FAILED')
    return engine_sha256


def timer_identity(unit, deadline):
    # TimersCalendar exposes the unrandomized next occurrence(s), unlike the
    # sampled list-timers deadline. Preserve every calendar expression and its
    # occurrence, and the trigger and unit identities, across daemon-reload.

    fields = ('Unit', 'RandomizedDelayUSec', 'FixedRandomDelay', 'AccuracyUSec',
              'LastTriggerUSec', 'LastTriggerUSecMonotonic', 'InvocationID',
              'NextElapseUSecMonotonic', 'OnClockChange', 'OnTimezoneChange',
              'Persistent', 'WakeSystem', 'RemainAfterElapse', 'LoadState',
              'ActiveState', 'SubState', 'NeedDaemonReload', 'DropInPaths')
    raw = call(['systemctl', '--user', '--timestamp=unix', 'show', '--all', unit,
                *('-p' + k for k in (*fields, 'TimersCalendar', 'TimersMonotonic'))]).decode().splitlines()
    rows = [line.split('=', 1) for line in raw if '=' in line]
    calendars = sorted(value for key, value in rows if key == 'TimersCalendar')
    values = {}
    for key in fields:
        found = [value for name, value in rows if name == key]
        need(len(found) == 1, 'TIMER_READBACK')
        values[key] = found[0]
    need(calendars and all(re.fullmatch(r'\{ OnCalendar=.+ ; next_elapse=.+ \}', c)
                           and 'next_elapse=n/a' not in c for c in calendars)
         and not any(key == 'TimersMonotonic' for key, _ in rows)
         and values['NextElapseUSecMonotonic'] == '0'
         and values['OnClockChange'] == values['OnTimezoneChange'] == 'no'
         and values['LoadState'] == 'loaded' and values['ActiveState'] == 'active'
         and values['SubState'] == 'waiting' and values['NeedDaemonReload'] == 'no'
         and values['DropInPaths'] == '' and values['Unit'] == unit.removesuffix('.timer') + '.service'
         and re.fullmatch(r'[0-9a-f]{32}', values['InvocationID'])
         and values['LastTriggerUSec'] not in ('', 'n/a')
         # After a restart a persistent timer keeps its last trigger from its stamp file, and reads 0 on the clock
         # of this boot until it fires again. Both values stay in the identity compared before and after.
         and values['LastTriggerUSecMonotonic'] not in ('', 'n/a')
         and (values['LastTriggerUSecMonotonic'] != '0' or values['Persistent'] == 'yes')
         and values['RandomizedDelayUSec'] in ('0', '2min')
         and values['FixedRandomDelay'] in ('yes', 'no')
         and values['AccuracyUSec'] and values['Persistent'] in ('yes', 'no')
         and values['WakeSystem'] in ('yes', 'no') and values['RemainAfterElapse'] in ('yes', 'no'),
         'TIMER_READBACK')
    jitter = values['RandomizedDelayUSec'] == '2min' and values['FixedRandomDelay'] == 'no'
    if jitter:
        occurrences = [re.fullmatch(r'\{ OnCalendar=.+ ; next_elapse=@(\d+) \}', c) for c in calendars]
        need(all(occurrences), 'TIMER_READBACK')
        base = min(int(m[1]) for m in occurrences if m is not None) * 1_000_000
        need(base <= deadline <= base + 120_000_000, 'TIMER_READBACK')
    return {'calendar': calendars, 'properties': values, 'deadline': None if jitter else deadline}


def quiet(runtime, *, allow_pending_arrival=False):
    jobs = call(['systemctl', '--user', 'list-jobs', '--no-legend', '--no-pager']).decode().splitlines()
    for job in jobs:
        # Only the post-restart readback, while holding the exclusive lease,
        # may overlap a normal start of the arrival oneshot. It can queue
        # work but cannot enter the records stages until the lease is free.
        if allow_pending_arrival and job.split()[1:3] == ['records-arrival.service', 'start']:
            continue
        need(not re.search(r'\brecords-[\w-]+\.(service|path|timer)\b', job), 'ACTIVE_RECORDS_JOB')
    names = ('run', 'arrival', 'health', 'backup-check', 'console-check')
    for name in names:
        p = props('records-' + name + '.service', 'ActiveState', 'SubState', 'NeedDaemonReload', 'DropInPaths')
        states = {('inactive', 'dead')}
        if allow_pending_arrival and name == 'arrival':
            states.add(('activating', 'start'))
        need((p['ActiveState'], p['SubState']) in states and p['NeedDaemonReload'] == 'no'
             and p['DropInPaths'] == '', 'SERVICE_NOT_CLEAN:' + name)
    path_states = ('waiting', 'running') if allow_pending_arrival else ('waiting',)
    need(props('records-arrival.path', 'SubState')['SubState'] in path_states, 'ARRIVAL_STATE')
    timers = json.loads(call(['systemctl', '--user', 'list-timers', '--all', 'records-*', '--output=json']))
    timers = [r for r in timers if r['unit'] != 'records-letter-send.timer']  # due every minute; a running sender is a job above
    deadlines = {r['unit']: r['next'] for r in timers}
    need(len(timers) == len(deadlines) and set(deadlines) == {'records-' + n + '.timer' for n in names if n != 'arrival'} and
         all(type(d) is int and d > (time.time() + 600) * 1_000_000 for d in deadlines.values()), 'NO_QUIET_WINDOW')
    identities = {unit: timer_identity(unit, deadline) for unit, deadline in deadlines.items()}
    from campaign_tool.records import arrival
    if not allow_pending_arrival:
        need(not arrival.has_work(str(runtime)), 'ARRIVAL_PENDING')
    return identities


# Pipeline rows a release took out of the catalogue. The engine before it still prints them: check them against its
# summary line and leave them out, so that both sides of the switch are bound over the rows they share.
RETIRED_ROWS = ('8',)  # "Digest gates", AGE-8517


def golive_tables(page):
    """Bind the complete ordered tables, ignoring only the two renderers' attributes and retired rows."""
    from campaign_tool.records import golive_catalog, golive_parity

    need(len(page) <= 1000000, 'GOLIVE_SHAPE')
    text = page.decode('utf-8')
    retired = retired_live = 0
    for stage in RETIRED_ROWS:
        if stage in golive_catalog.STAGES:
            continue
        row = (r'<tr(?: role="row")?><td(?: role="cell")?>' + re.escape(stage) + r'</td>'
               r'((?:<td[^<>]*>[^<>]+</td>){6})</tr>')
        found = re.findall(row, text)
        need(len(found) <= 1, 'GOLIVE_SHAPE')
        if found:
            retired += 1
            retired_live += re.findall(r'>([^<>]+)</td>', found[0])[4] == 'LIVE'
            text = re.sub(row, '', text)
    parsed = golive_parity.parse_page(text)
    need(set(parsed['rows']) == set(golive_catalog.STAGES), 'GOLIVE_SHAPE')
    printed, total = golive_parity._summary_counts(parsed['summary'])
    need(printed - retired_live == golive_parity._live(parsed['rows'].items())
         and total - retired == golive_parity._pipeline_total(), 'GOLIVE_SHAPE')
    sections = re.findall(r'<table\b[^>]*>.*?</table>', text, re.S)
    need(len(sections) == 2 and text.count('<table') == 2 and text.count('</table>') == 2, 'GOLIVE_SHAPE')
    normalized = []
    headings = ('Stage', 'Name', 'Rehearsed', 'Gate', 'Live', 'State', 'Next')
    for section, caption in zip(sections, ('Pipeline stages', 'Console stages')):
        section = re.sub(r'<table (?:style="min-width:48rem"|class="golive-table" role="table" aria-labelledby="(?:pipeline|console)-stages")>', '<table>', section)
        section = re.sub(r'<caption id="(?:pipeline|console)-stages">', '<caption>', section)
        section = section.replace('<thead role="rowgroup">', '<thead>').replace('<tbody role="rowgroup">', '<tbody>')
        section = section.replace('<tr role="row">', '<tr>').replace('<th scope="col" role="columnheader">', '<th scope="col">')
        section = re.sub(r'<td role="cell"(?: data-label="(?:Rehearsed|Gate|Live|State|Next)")?>', '<td>', section)
        header = ''.join('<th scope="col">' + h + '</th>' for h in headings)
        cell = r'<td>[^<>]+</td>'
        pattern = (r'<table><caption>' + caption + r'</caption><thead><tr>' + header
                   + r'</tr></thead><tbody>(?:<tr>' + cell * 7 + r'</tr>)+</tbody></table>')
        need(re.fullmatch(pattern, section) is not None, 'GOLIVE_SHAPE')
        normalized.append(section)
    return digest(''.join(normalized).encode('utf-8'))


def observe(profile, pair, head, side, lease, *, allow_pending_arrival=False):
    runtime = Path(profile['runtime'])
    rows = pair.capture(pair.live, side)
    cwd = Path(profile['checkouts']) / ('main-' + head[:7])
    for name in NAMES[2:]:
        need(props(name, 'FragmentPath', 'DropInPaths', 'NeedDaemonReload') == {
            'FragmentPath': str(pair.live[name]), 'DropInPaths': '', 'NeedDaemonReload': 'no'}, 'UNIT_DRIFT')
    console = props('records-console.service', 'MainPID', 'WorkingDirectory', 'InvocationID', 'SubState')
    need(console['SubState'] == 'running' and re.fullmatch(r'[0-9a-f]{32}', console['InvocationID'])
         and console['WorkingDirectory'] == str(cwd) and (Path('/proc') / console['MainPID'] / 'cwd').resolve() == cwd,
         'CONSOLE_IDENTITY')
    def command(unit):
        return unit['ExecStart'].partition('argv[]=')[2].partition(' ;')[0].split()

    invoke = ['/bin/sh', str(pair.live[NAMES[0]])]
    need(command(props('records-run.service', 'ExecStart'))[:2] == invoke, 'WRONG_RUNTIME')
    arrival_unit = props('records-arrival.service', 'ExecStart', 'Type')
    need(arrival_unit['Type'] == 'oneshot' and command(arrival_unit) == invoke + ['--arrival'], 'WRONG_RUNTIME')
    from campaign_tool.records import golive_pair
    result = golive_pair.inspect(pair.live[NAMES[0]], pair.live[NAMES[1]])
    need(result['engines'] == ['engine-' + head] and result['consistent'], 'PAIR_MISMATCH')
    call([setting(rows[NAMES[0]][0], 'HOST_PYTHON'), '-B', '-m', 'campaign_tool.records.run_orchestrator',
          'check', '--target-config', pair.live[NAMES[1]]], cwd=cwd)
    tables = None
    for route in ('/golive', '/approve'):
        conn = http.client.HTTPConnection('127.0.0.1', profile['port'], timeout=5)
        try:
            conn.request('GET', route)
            response = conn.getresponse()
            need(response.status == 200, 'CONSOLE_HTTP')
            if route == '/golive':
                page = response.read(1000001)
                tables = golive_tables(page)
        finally:
            conn.close()  # do not consume approval bodies
    export = Path(profile['export'])
    pointer = os.readlink(export / 'current')
    need(re.fullmatch(r'exports/[0-9]{8}T[0-9]{6}Z-run_[A-Za-z0-9_]+', pointer), 'EXPORT_POINTER')
    return console['InvocationID'], dict(lease=identity(lease), journal=identity(runtime / 'decisions/decisions.jsonl'),
                                        seal=digest(read(export / pointer / 'EXPORT.json')[0]), tables=tables,
                                        timers=quiet(runtime, allow_pending_arrival=allow_pending_arrival))


def admission(pair, profile, head, invocation, attended, rehearsal):
    from campaign_tool.records import golive_gate, golive_gate_specs_s5, golive_pair, golive_record, golive_rollback_check
    now = datetime.now(timezone.utc)
    raw, mode, _ = read(attended, 4096)
    session = json.loads(raw)
    age = (now - datetime.fromisoformat(session['at'])).total_seconds()
    need(mode == 0o600 and 0 <= age < 600 and session == dict(schema='deflock-attended-session-v1',
         role='release-operator', at=session['at'], **{'from': profile['old'], 'to': head}, console_invocation=invocation),
         'ATTENDANCE_NOT_CURRENT')
    w, l = (pair.candidate[n] for n in NAMES[:2])
    result = golive_pair.inspect(w, l)
    need(result['engines'] == ['engine-' + head] and result['consistent'], 'CANDIDATE_PAIR')
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / 'pair.json'; p.write_text(json.dumps(result))
        copy = p.with_name('rehearsal.json'); copy.write_bytes(read(rehearsal)[0])
        source = json.loads(copy.read_bytes())
        drill = golive_rollback_check.check(source, now)
        need(source['module'] == 'rehearse_engine_switch' and source['engine'] == head and drill['qualified']
             and drill['drill'] == 'PASS', 'UNQUALIFIED_SWITCH_REHEARSAL')
        evidence = p.with_name('evidence'); evidence.mkdir(mode=0o700)
        row = golive_record.from_rehearsal(copy, '15', now)
        need(row['result'] == 'pass', 'REHEARSAL_REFUSED')
        golive_record.append(row, evidence)  # only the new disposable ledger
        disk = p.with_name('disk.txt'); disk.write_text('Avail\n%d\n' % shutil.disk_usage(profile['runtime']).free)
        spec = golive_gate_specs_s5.spec('s5-engine-switch', wrapper=pair.pins[w.name]['candidate'],
                                          live=pair.pins[l.name]['candidate'])
        receipt = golive_gate.evaluate(spec, dict(wrapper=w, live=l, pair=p, disk=disk, evidence=evidence, attended=attended), now)
    need(receipt['verdict'] == 'GO' and receipt['inputs']['attended'] == digest(raw), 'S5_NO_GO')
    return receipt


def reload_console(profile, pair, head, side, previous, expected, lease):
    call(['systemctl', '--user', 'daemon-reload'])
    call(['systemctl', '--user', 'restart', 'records-console.service'])
    for i in range(6):
        try:
            # Admission is strict, but queued arrivals must not invalidate
            # verification of either the new pair or its recovery.
            invocation, state = observe(profile, pair, head, side, lease, allow_pending_arrival=True)
            need(invocation != previous and state == expected, 'POST_RESTART_DRIFT')
            return
        except (ValueError, OSError):
            if i == 5:
                raise
            time.sleep(0.5)
