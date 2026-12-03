"""Six-file runtime switch. File names are fixed; a release supplies only pins and roots."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile


NAMES = ('run-records.sh', 'LIVE.json', 'records-health.service', 'records-backup-check.service',
         'records-console-check.service', 'records-console.service')


def need(condition, code):
    if not condition:
        raise ValueError(code)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')


def plain_dir(p):
    need(p.is_absolute() and p.resolve(strict=True) == p and p.is_dir(), 'DIRECTORY_ALIAS')


def read(path, limit=1 << 20):
    plain_dir(path.parent)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        fd = stream.fileno()
        s = os.fstat(fd)
        need(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == os.getuid()
             and s.st_size <= limit and not os.listxattr(fd), 'FILE_METADATA')
        data = stream.read(limit + 1)
        after = path.lstat()
        need(os.path.samestat(s, after) and s.st_ctime_ns == after.st_ctime_ns
             and len(data) == s.st_size, 'FILE_MOVED')
        return data, stat.S_IMODE(s.st_mode), s.st_gid


def verified_json(path, pin):
    raw = read(path)[0]
    need(digest(raw) == pin, 'METADATA_PIN')
    return json.loads(raw)


def fsync_dir(p):
    fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def put(path, row, before):
    plain_dir(path.parent)
    data, mode, gid = row
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.records-upgrade-')
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            need(os.fstat(stream.fileno()).st_gid == gid and not os.listxattr(stream.fileno()), 'NEW_FILE_METADATA')
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if before is None:
            os.link(tmp, path, follow_symlinks=False)  # exclusive backup creation
            tmp.unlink()
        else:
            need(read(path) == before, 'DESTINATION_DRIFT')
            os.replace(tmp, path)
        fsync_dir(path.parent)
        need(read(path) == row, 'FILE_READBACK')
    finally:
        tmp.unlink(missing_ok=True)


def identity(p):
    st = p.lstat()
    need(p.resolve(strict=True) == p and stat.S_ISREG(st.st_mode) and st.st_nlink == 1
         and st.st_uid == os.getuid(), 'IDENTITY')
    return [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_ctime_ns, st.st_mtime_ns]


@contextmanager
def exclusion(directory, locks, on_release):
    """The first lock is the writer lease; wake only after a safe exit."""
    plain_dir(directory.parent)
    directory.mkdir(mode=0o700)  # only our own empty install fence can be released
    fence_stat = directory.lstat()
    held_lease = fence_cleared = False
    try:
        with ExitStack() as stack:
            healthy = [True]
            try:
                for i, path in enumerate(locks):
                    before = identity(path)
                    need(before[3] == 0 and stat.S_IMODE(before[2]) in (0o600, 0o640), 'LOCK_METADATA')
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    stack.callback(os.close, fd)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    need(os.path.samestat(os.fstat(fd), path.lstat()) and identity(path) == before, 'LOCK_MOVED')
                    if i == 0:
                        held_lease = True
                yield healthy
            finally:
                if healthy[0]:
                    need(os.path.samestat(fence_stat, directory.lstat()), 'INSTALL_FENCE_MOVED')
                    directory.rmdir()
                    fsync_dir(directory.parent)
                    fence_cleared = True
    finally:
        if held_lease and fence_cleared:
            on_release()


class Pair:
    def __init__(self, runtime, units, candidate, pins):
        need(set(pins) == set(NAMES), 'SIX_PINS_REQUIRED')
        self.pins = pins
        self.live = dict(zip(NAMES, (runtime / NAMES[0], runtime / 'targets' / NAMES[1],
                                     *(units / name for name in NAMES[2:]))))
        self.candidate = self.flat(candidate)

    @staticmethod
    def flat(root):
        return {name: root / name for name in NAMES}

    def capture(self, paths, side):
        rows = {name: read(paths[name]) for name in NAMES}
        for name, (data, mode, gid) in rows.items():
            pin = self.pins[name]
            need((digest(data), mode, gid) == (pin[side], int(pin['mode'], 8), os.getgid()), 'SIX_FILE_DRIFT:' + name)
        return rows

    def save(self, backup, base, anchor):
        plain_dir(backup.parent)
        backup.mkdir(mode=0o700)
        fsync_dir(backup.parent)
        for name in NAMES:
            put(backup / name, base[name], None)
        need(self.capture(self.flat(backup), 'old') == base, 'BACKUP_READBACK')
        raw = json.dumps(anchor, separators=(',', ':'), sort_keys=True).encode()
        put(backup / 'manifest.json', (raw, 0o600, os.getgid()), None)
        return digest(raw)

    def backup(self, directory, pin):
        plain_dir(directory)
        st = directory.lstat()
        need(st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700, 'BACKUP_DIRECTORY')
        return self.capture(self.flat(directory), 'old'), verified_json(directory / 'manifest.json', pin)

    def replace(self, old, new):
        for name in NAMES:
            put(self.live[name], new[name], old[name])
        need(self.capture(self.live, 'candidate') == new, 'INSTALL_READBACK')

    def recover_candidate(self, old, candidate):
        # Recognize only the two verified snapshots, including mode and group.
        # Refuse drift anywhere before touching any file.
        current = {name: read(self.live[name]) for name in NAMES}
        need(all(current[name] in (old[name], candidate[name]) for name in NAMES), 'UNDO_RECOVERY_DRIFT')
        for name in NAMES:
            if current[name] != candidate[name]:
                put(self.live[name], candidate[name], current[name])
        need(self.capture(self.live, 'candidate') == candidate, 'UNDO_RECOVERY_READBACK')

    def restore(self, directory, pin, partial):
        old, _ = self.backup(directory, pin)
        # No dependency on the render tree for undo. Even after an interrupted
        # switch, validate every live file before replacing the first one.
        current = {name: read(self.live[name]) for name in NAMES}
        for name, row in current.items():
            valid = digest(row[0]) == self.pins[name]['candidate'] and row[1:] == old[name][1:]
            need(valid or (partial and row == old[name]), 'UNDO_PREIMAGE_DRIFT')
        for name in NAMES:
            if current[name] != old[name]:
                put(self.live[name], old[name], current[name])
        need(self.capture(self.live, 'old') == old, 'UNDO_READBACK')
