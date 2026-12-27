"""Attended, user-level switch for an already leased records runtime; never a first install."""

import argparse
from datetime import datetime, timezone
import fcntl

import json
import os
from pathlib import Path
import re
import signal
import stat
import sys

# Support python -I -B; load only this checkout's provisioned code.
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]
from upgrade_files import NAMES, Pair, exclusion, identity, need, plain_dir, put, read, stamp, verified_json
import upgrade_host as host
from campaign_tool.records import copy_retention as retention, writer_lease


ENGINE_NAME = re.compile(r'source-[0-9a-f]{40}')
UNDO_NAME = re.compile(r'upgrade-\d{8}T\d{12}Z')


def engine_source(wrapper):
    source = Path(host.setting(wrapper, 'ENGINE_DIR'))
    head = host.setting(wrapper, 'RELEASE_COMMIT')
    need(re.fullmatch(r'[0-9a-f]{40}', head) and source.name == 'source-' + head,
         'RETENTION_ENGINE_PIN')
    plain_dir(source)
    return source


class Upgrade:
    def __init__(self, filename, pin):
        self.profile_pin = pin
        p = self.profile = verified_json(filename, pin)
        keys = {'runtime', 'units', 'lease', 'fence', 'render', 'backups', 'export', 'checkouts',
                'container_user', 'container_python', 'port', 'old', 'candidate', 'pins', 'pins_sha256'}
        need(set(p) == keys and all(re.fullmatch(r'[0-9a-f]{40}', p[k]) for k in ('old', 'candidate'))
             and p['old'] != p['candidate'] and type(p['port']) is int and 0 < p['port'] < 65536,
             'PROFILE_SHAPE')
        need(re.fullmatch(r'[a-z_][a-z0-9_-]*', p['container_user']) and p['container_user'] != 'root'
             and Path(p['container_python']).is_absolute(), 'SERVICE_USER')
        self.old, self.new = p['old'], p['candidate']
        manifest = verified_json(Path(p['pins']), p['pins_sha256'])
        need((manifest['old'], manifest['candidate']) == (self.old, self.new), 'PINNED_RELEASE_MISMATCH')
        self.runtime, self.lease, self.fence, self.backups = map(Path, (p['runtime'], p['lease'], p['fence'], p['backups']))
        plain_dir(self.backups)
        need(self.fence.name == 'INSTALL.lock' and self.lease.name == 'records-writer.lease', 'EXCLUSION_PATH')
        # Match the normal writer's acquisition order and release the lease last.
        self.locks = (self.lease, self.runtime / 'run-records.lock', self.runtime / 'decisions/decisions.lock')
        self.journal = self.runtime / 'decisions/decisions.jsonl'
        self.pair = Pair(self.runtime, Path(p['units']), Path(p['render']), manifest['six_files'])

    def sources(self, base, candidate, held):
        digests = {}
        for head, rows in ((self.old, base), (self.new, candidate)):
            wrapper = rows[NAMES[0]][0]
            need(host.setting(wrapper, 'RUNTIME_DIR') == str(self.runtime), 'RUNTIME_PATH')
            digests[head] = host.check_source(self.profile, head, rows, self.lease, held)
        need(host.setting(base[NAMES[0]][0], 'WRITER_LEASE_CONTAINER') ==
             host.setting(candidate[NAMES[0]][0], 'WRITER_LEASE_CONTAINER'), 'LEASE_MAPPING_CHANGED')
        return digests[self.new]

    def observe(self, head, side):
        return host.observe(self.profile, self.pair, head, side, self.lease)

    def reload(self, head, side, before, anchor):
        host.reload_console(self.profile, self.pair, head, side, before, anchor, self.lease)

    def wake_arrival(self):
        try:
            host.wait_for_arrival_trigger()
        except ValueError as exc:
            # The switch is already resolved; leave queued work for normal recovery.
            print(json.dumps({'arrival_wake_error': str(exc)}), file=sys.stderr)
            return
        try:
            writer_lease.wake(str(self.runtime))
        except writer_lease.LeaseError as exc:
            # Don't hide a refusal or recast a verified switch as a failure.
            print(json.dumps({'arrival_wake_error': exc.code}), file=sys.stderr)

    def check(self, held=False):
        base = self.pair.capture(self.pair.live, 'old')
        new = self.pair.capture(self.pair.candidate, 'candidate')
        engine_sha256 = self.sources(base, new, held)
        return self.observe(self.old, 'old'), engine_sha256

    def retention_preview(self, retained):
        """Read the serving wrapper and two newest undo preimages; never remove a copy."""
        retained = set(retained)
        need(all(ENGINE_NAME.fullmatch(name) for name in retained), 'RETENTION_KEEP_LIST_INVALID')
        live = self.pair.capture(self.pair.live, 'candidate')
        serving = engine_source(live[NAMES[0]][0])
        need(serving.name == 'source-' + self.new, 'RETENTION_ENGINE_PIN')

        def recent():
            return sorted((p for p in self.backups.iterdir() if UNDO_NAME.fullmatch(p.name)), reverse=True)[:2]

        backups = recent()
        need(len(backups) == 2, 'RETENTION_UNDO_MISSING')
        undo = []
        preimages = {}
        for folder in backups:
            plain_dir(folder)
            receipt = folder / 'manifest.json'
            runner = folder / NAMES[0]
            preimages.update((path, identity(path)) for path in (receipt, runner))
            manifest = json.loads(read(receipt)[0])
            need(isinstance(manifest, dict) and set(manifest) == {'profile', 'state'}
                 and isinstance(manifest['state'], dict) and isinstance(manifest['profile'], str)
                 and re.fullmatch(r'[0-9a-f]{64}', manifest['profile']), 'RETENTION_UNDO_INVALID')
            if not undo:
                need(manifest['profile'] == self.profile_pin, 'RETENTION_UNDO_PROFILE')
                wrapper = self.pair.capture(self.pair.flat(folder), 'old')[NAMES[0]][0]
            else:
                wrapper = read(runner)[0]
            source = engine_source(wrapper)
            need(source.parent == serving.parent, 'RETENTION_ENGINE_ROOT')
            undo.append(source.name)
        need(undo[0] == 'source-' + self.old, 'RETENTION_UNDO_PIN')
        keep = retained | {serving.name, *undo}
        entries = set()
        for path in serving.parent.iterdir():
            if ENGINE_NAME.fullmatch(path.name):
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid():
                    entries.add(path.name)
        need(recent() == backups and all(identity(path) == before for path, before in preimages.items())
             and self.pair.capture(self.pair.live, 'candidate') == live,
             'RETENTION_ENGINE_MOVED')
        return {'state': 'PREVIEW_ONLY', 'serving': serving.name, 'undo': undo,
                'kept': sorted(keep & entries), 'possible': sorted(entries - keep)}

    def _retain_engines(self, policy_path):
        kept, copies = retention.policy(policy_path, ENGINE_NAME)
        serving = engine_source(self.pair.capture(self.pair.live, 'candidate')[NAMES[0]][0])
        root = serving.parent
        removed = []
        with retention.directory(None, root) as parent:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
            need(os.path.samestat(os.fstat(parent), root.lstat()), 'RETENTION_ENGINE_MOVED')
            retention.recover(parent, ENGINE_NAME)
            rows = self.retention_preview(kept | retention.process_readers(root))
            mount_id = retention.mount(parent)
            for name in rows['possible']:
                if name not in copies:
                    continue
                head = name.removeprefix('source-')
                with retention.directory(parent, name) as fd:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    before = retention.identity(os.fstat(fd))
                    need(retention.mount(fd) == mount_id, 'RETENTION_MOUNT_CHANGED')
                    checkout = Path(self.profile['checkouts']) / ('main-' + head[:7])
                    # Refuse unknown files and confirm the copy can be rebuilt before pruning it.
                    host.git_inventory(checkout, head, [root / name])
                    tree = retention.tree(fd, mount_id)
                    need(retention.fingerprint(tree) == copies[name] and before == retention.identity(os.fstat(fd)),
                         'RETENTION_COPY_UNPROVEN')
                    fresh = self.retention_preview(kept | retention.process_readers(root))
                    need((fresh['serving'], fresh['undo']) == (rows['serving'], rows['undo'])
                         and os.path.samestat(os.fstat(parent), root.lstat()), 'RETENTION_ENGINE_MOVED')
                    if name in fresh['possible'] and retention.retire(parent, name, fd, tree, mount_id):
                        removed.append(name)
        return {'state': 'RETENTION_APPLIED' if removed else 'RETENTION_NO_ELIGIBLE_COPIES', 'removed': removed}

    def install(self, attended, rehearsal, retention_policy=None):
        # Expensive image qualification before and again inside the quiet window;
        # do not consume time in a live window if a known prerequisite is absent.
        previous = self.check()
        with exclusion(self.fence, self.locks, self.wake_arrival) as safe:
            (before, anchor), engine_sha256 = self.check(held=True)
            need(previous == ((before, anchor), engine_sha256), 'PREFLIGHT_MOVED')
            base = self.pair.capture(self.pair.live, 'old')
            new = self.pair.capture(self.pair.candidate, 'candidate')
            gate = host.admission(self.pair, self.profile, self.new, before, attended, rehearsal)
            folder = self.backups / ('upgrade-' + stamp())
            stored = dict(profile=self.profile_pin, state=anchor)
            pin = self.pair.save(folder, base, stored)
            put(folder / 's5-engine-switch.json', (json.dumps(gate, sort_keys=True).encode(), 0o600, os.getgid()), None)
            need(self.pair.backup(folder, pin) == (base, stored), 'BACKUP_NOT_ARMED')
            need(self.observe(self.old, 'old') == (before, anchor), 'STATE_CHANGED_BEFORE_WRITE')
            print(json.dumps({'backup': folder.name, 'manifest_sha256': pin}), flush=True)
            safe[0] = False
            try:
                self.pair.replace(base, new)
                self.reload(self.new, 'candidate', before, anchor)
            except BaseException:
                need(identity(self.lease) == anchor['lease'] and identity(self.journal) == anchor['journal'],
                     'UNVERIFIED_RESTORE_HISTORY')
                current = host.props(NAMES[-1], 'InvocationID')['InvocationID']
                self.pair.restore(folder, pin, partial=True)
                self.reload(self.old, 'old', current, anchor)
                safe[0] = True
                raise ValueError('INSTALL_FAILED_RESTORE_VERIFIED') from None
            safe[0] = True
            result = {'state': 'INSTALLED', 'head': self.new, 'backup': folder.name, 'manifest_sha256': pin,
                      'engine_sha256': engine_sha256, 'installed_at': datetime.now(timezone.utc).isoformat()}
            if retention_policy is not None:
                try:
                    result['retention'] = self._retain_engines(retention_policy)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    # Deployment already passed its readback. Report cleanup separately, not as a switch failure.
                    code = str(exc) if isinstance(exc, ValueError) and re.fullmatch(r'[A-Z_0-9]+', str(exc)) else type(exc).__name__
                    result['retention'] = {'state': 'RETENTION_STOPPED', 'code': code}
            return result

    def undo(self, name, digest):
        need(re.fullmatch(r'upgrade-\d{8}T\d{12}Z', name) and re.fullmatch(r'[0-9a-f]{64}', digest), 'UNDO_ARGUMENTS')
        folder = self.backups / name
        with exclusion(self.fence, self.locks, self.wake_arrival) as safe:
            base, stored = self.pair.backup(folder, digest)
            new = self.pair.capture(self.pair.live, 'candidate')
            self.sources(base, new, True)
            before, state = self.observe(self.new, 'candidate')
            need(stored == dict(profile=self.profile_pin, state=state), 'UNDO_BASELINE_DRIFT')
            try:
                safe[0] = False
                self.pair.restore(folder, digest, partial=False)
                self.reload(self.old, 'old', before, state)
            except BaseException:
                need(identity(self.lease) == state['lease'] and identity(self.journal) == state['journal'],
                     'UNVERIFIED_RESTORE_HISTORY')
                # Use the captured candidate, never re-read the render tree.
                self.pair.recover_candidate(base, new)
                current = host.props(NAMES[-1], 'InvocationID')['InvocationID']
                self.reload(self.new, 'candidate', current, state)
                safe[0] = True
                raise ValueError('UNDO_FAILED_CANDIDATE_VERIFIED') from None
            safe[0] = True
            return {'state': 'RESTORED', 'head': self.old}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('--profile', type=Path, required=True)
    p.add_argument('--profile-sha256', required=True)
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('check')
    i = sub.add_parser('install'); i.add_argument('--attended', type=Path, required=True)
    i.add_argument('--rehearsal', type=Path, required=True)
    i.add_argument('--retention-policy', type=Path)
    u = sub.add_parser('undo'); u.add_argument('backup_name'); u.add_argument('manifest_sha256')
    r = sub.add_parser('retention-preview'); r.add_argument('keep_list', type=Path)
    args = p.parse_args(argv)
    os.umask(0o077)
    def stop(_sig, _frame):
        raise InterruptedError('INTERRUPTED')
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        need(sys.flags.isolated and sys.dont_write_bytecode and os.getuid() != 0, 'REQUIRE_USER_ISOLATED_NO_BYTECODE')
        op = Upgrade(args.profile, args.profile_sha256)
        if args.command == 'check':
            op.check(); result = {'state': 'PRECHECK_ONLY', 'head': op.new}
        elif args.command == 'install':
            result = op.install(args.attended, args.rehearsal, args.retention_policy)
        elif args.command == 'retention-preview':
            result = op.retention_preview(args.keep_list.read_text(encoding='utf-8').splitlines())
        else:
            result = op.undo(args.backup_name, args.manifest_sha256)
    except Exception as exc:
        # No command stderr, private filenames, rendered settings or JSON bodies.
        code = str(exc) if isinstance(exc, ValueError) and re.fullmatch(r'[A-Z][A-Z_0-9]+(:[\w.-]+)?', str(exc)) else type(exc).__name__
        print(json.dumps({'state': 'REFUSED_OR_INTERRUPTED', 'code': code})); return 2
    print(json.dumps(result)); return 0


if __name__ == '__main__':
    raise SystemExit(main())
