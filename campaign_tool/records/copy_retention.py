"""Fail-closed helpers for pruning explicitly approved, generated host copies."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from contextlib import contextmanager
from time import time


class RetentionError(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise RetentionError(code)


def identity(st):
    return st.st_dev, st.st_ino, st.st_ctime_ns


def policy(path, name_pattern):
    """A private, fresh inventory of protected names and proven copy fingerprints."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.geteuid()
                and stat.S_IMODE(before.st_mode) == 0o600 and before.st_size <= 256 * 1024,
                'RETENTION_POLICY_FILE')
        require(0 <= time() - before.st_mtime <= 86400, 'RETENTION_POLICY_STALE')
        data = json.loads(stream.read(256 * 1024 + 1))
        require(identity(before) == identity(os.fstat(stream.fileno())), 'RETENTION_POLICY_MOVED')
    require(isinstance(data, dict) and set(data) == {'keep', 'copies'} and isinstance(data['keep'], list)
            and isinstance(data['copies'], dict)
            and all(isinstance(n, str) and name_pattern.fullmatch(n) for n in [*data['keep'], *data['copies']])
            and all(isinstance(x, str) and re.fullmatch(r'[0-9a-f]{64}', x) for x in data['copies'].values()),
            'RETENTION_POLICY_INVALID')
    return set(data['keep']), data['copies']


def process_readers(root):
    """Use only link metadata. An unreadable same-user process is not proof of inactivity."""
    prefix = os.fspath(root) + '/'
    names = set()
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal() or proc.name == str(os.getpid()):
            continue
        try:
            if proc.stat().st_uid != os.geteuid():
                continue
            for link in (proc / 'cwd', proc / 'exe', proc / 'root', *(proc / 'fd').iterdir()):
                try:
                    target = os.readlink(link)
                except FileNotFoundError:
                    continue
                if target.startswith(prefix):
                    names.add(target[len(prefix):].split('/', 1)[0])
        except FileNotFoundError:
            continue
    return names


@contextmanager
def directory(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def mount(fd):
    for line in Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines():
        if line.startswith('mnt_id:'):
            return line.split()[1]
    raise RetentionError('RETENTION_MOUNT_UNKNOWN')


def tree(fd, mount_id, prefix='', expected=None):
    """Fingerprint regular files and directory names, never follow links or cross mounts."""
    st = os.fstat(fd)
    require(st.st_uid == os.geteuid() and not st.st_mode & 0o022 and mount(fd) == mount_id,
            'RETENTION_UNSAFE_DIRECTORY')
    rows = {}
    for name in sorted(os.listdir(fd)):
        rel = prefix + name
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            require(expected is None or any(n.startswith(rel + '/') for n in expected), 'RETENTION_UNLISTED_ENTRY')
            with directory(fd, name) as child:
                require(identity(info) == identity(os.fstat(child)), 'RETENTION_COPY_MOVED')
                rows[rel] = (info, None)
                rows.update(tree(child, mount_id, rel + '/', expected))
        else:
            require(expected is None or rel in expected, 'RETENTION_UNLISTED_ENTRY')
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and info.st_nlink == 1 and not info.st_mode & 0o022, 'RETENTION_UNSAFE_FILE')
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), 'rb') as stream:
                require(identity(info) == identity(os.fstat(stream.fileno())) and mount(stream.fileno()) == mount_id,
                        'RETENTION_COPY_MOVED')
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                require(identity(info) == identity(os.fstat(stream.fileno())), 'RETENTION_COPY_MOVED')
            rows[rel] = (info, digest)
    require(identity(st) == identity(os.fstat(fd)), 'RETENTION_COPY_MOVED')
    return rows


def fingerprint(rows):
    payload = sorted((name, stat.S_IMODE(info.st_mode), digest) for name, (info, digest) in rows.items())
    return hashlib.sha256(json.dumps(payload, separators=(',', ':')).encode()).hexdigest()


def remove(parent, name, fd, rows, mount_id, prefix=''):
    """Remove a verified tree by directory descriptor, keeping its reader lock pinned."""
    before = os.fstat(fd)
    require(identity(before) == identity(os.stat(name, dir_fd=parent, follow_symlinks=False))
            and mount(fd) == mount_id, 'RETENTION_COPY_MOVED')
    require(set(os.listdir(fd)) == {n[len(prefix):] for n in rows if n.startswith(prefix)
                                    and '/' not in n[len(prefix):]}, 'RETENTION_COPY_MOVED')
    os.fchmod(fd, stat.S_IMODE(before.st_mode) | stat.S_IWUSR)
    try:
        for child in os.listdir(fd):
            rel = prefix + child
            info, digest = rows[rel]
            require(identity(info) == identity(os.stat(child, dir_fd=fd, follow_symlinks=False)),
                    'RETENTION_COPY_MOVED')
            if digest is None:
                with directory(fd, child) as sub:
                    require(identity(info) == identity(os.fstat(sub)), 'RETENTION_COPY_MOVED')
                    remove(fd, child, sub, rows, mount_id, rel + '/')
            else:
                os.unlink(child, dir_fd=fd)
        require(os.path.samestat(before, os.stat(name, dir_fd=parent, follow_symlinks=False)),
                'RETENTION_COPY_MOVED')
        os.rmdir(name, dir_fd=parent)
    finally:
        os.fchmod(fd, stat.S_IMODE(before.st_mode))
