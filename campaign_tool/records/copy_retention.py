"""Validate and retire explicitly approved generated host copies on Linux."""

import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from contextlib import contextmanager
from time import time
from uuid import uuid4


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


def reader_links(*, retirement_fd=None):
    """Inspect available process links; regular-file leases cover opaque file readers."""
    for proc in Path('/proc').iterdir():
        local = proc.name == str(os.getpid())
        if proc.name.isdecimal() and (not local or retirement_fd is not None):
            for name in ('cwd', 'exe', 'root'):
                yield proc / name
            try:
                for link in (proc / 'fd').iterdir():
                    if not local or link.name != str(retirement_fd):
                        yield link
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                pass


def process_readers(root):
    """Early positive observations only; never treat their absence as exclusion."""
    prefix = os.fspath(root) + '/'
    names = set()
    for link in reader_links():
        try:
            target = os.readlink(link)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if target.startswith(prefix):
            names.add(target[len(prefix):].split('/', 1)[0])
    return names


def directory_held(inodes, *, retirement_fd):
    # This exact descriptor pins the candidate and its flock. Separate handles,
    # even to the same inode in this process, still count as readers.
    for link in reader_links(retirement_fd=retirement_fd):
        try:
            info = link.stat()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) in inodes:
            return True
    return False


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


_STASH = re.compile(r'\.retention-[0-9a-f]{32}')


def _pin(info):
    return [info.st_dev, info.st_ino, info.st_mode]


def _entry(base, path, pin, mount_id, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=base)
    try:
        info = os.fstat(fd)
        want_dir = stat.S_ISDIR(pin[2])
        require([info.st_dev, info.st_ino] == pin[:2] and info.st_uid == os.geteuid()
                and mount(fd) == mount_id and (stat.S_ISDIR(info.st_mode) if want_dir else
                stat.S_ISREG(info.st_mode) and info.st_nlink == 1), 'RETENTION_COPY_MOVED')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _journal(stash, pattern):
    with os.fdopen(os.open('journal', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                           dir_fd=stash), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 16 * 1024 * 1024,
                'RETENTION_JOURNAL_INVALID')
        name, pins = json.load(stream)
    require(isinstance(name, str) and pattern.fullmatch(name) and isinstance(pins, dict) and '' in pins,
            'RETENTION_JOURNAL_INVALID')
    for path, pin in pins.items():
        require((path == '' or all(p not in ('', '.', '..') for p in path.split('/')))
                and isinstance(pin, list) and len(pin) == 3 and all(type(n) is int and n >= 0 for n in pin)
                and (stat.S_ISDIR(pin[2]) or (path != '' and stat.S_ISREG(pin[2])))
                and not pin[2] & 0o7022 and (not path or path.rpartition('/')[0] in pins),
                'RETENTION_JOURNAL_INVALID')
    return name, pins


def _restore(parent, parked, name, pins, mount_id):
    require(name not in os.listdir(parent), 'RETENTION_RESTORE_COLLISION')
    # Check each component in depth order before following it; never republish a partial deletion.
    for path in sorted(pins, key=lambda p: (p.count('/'), p)):
        pin = pins[path]
        if path:
            require(stat.S_ISDIR(pins[path.rpartition('/')[0]][2]), 'RETENTION_JOURNAL_INVALID')
        fd = _entry(parent, parked + ('/' + path if path else ''), pin, mount_id, os.O_PATH)
        try:
            os.chmod(f'/proc/self/fd/{fd}', stat.S_IMODE(pin[2]))
        finally:
            os.close(fd)
    os.rename(parked, name, src_dir_fd=parent, dst_dir_fd=parent)
    os.fsync(parent)


def recover(parent, pattern):
    """Under the root lock, restore uncommitted retirements; never publish a partial copy."""
    mount_id = mount(parent)
    names = set(os.listdir(parent))
    require(all(n.removesuffix('.copy') in names for n in names if n.endswith('.copy')
                and _STASH.fullmatch(n.removesuffix('.copy'))), 'RETENTION_JOURNAL_MISSING')
    for hidden in sorted(filter(_STASH.fullmatch, names)):
        with directory(parent, hidden) as stash:
            info = os.fstat(stash)
            require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700
                    and mount(stash) == mount_id, 'RETENTION_JOURNAL_INVALID')
            entries = set(os.listdir(stash))
            require(entries <= {'journal', 'deleting'}, 'RETENTION_JOURNAL_INVALID')
            parked = hidden + '.copy'
            if parked in names:
                require('deleting' not in entries, 'RETENTION_PARTIAL_DELETE')
                name, pins = _journal(stash, pattern)
                _restore(parent, parked, name, pins, mount_id)
            for name in entries:
                os.unlink(name, dir_fd=stash)
        os.rmdir(hidden, dir_fd=parent)
        os.fsync(parent)


def retire(parent, name, fd, rows, mount_id):
    """Rename, revoke reads, lease-check every file, then sample directory holders."""
    before = os.fstat(fd)
    require(identity(before) == identity(os.stat(name, dir_fd=parent, follow_symlinks=False)),
            'RETENTION_COPY_MOVED')
    pins = {'': _pin(before), **{path: _pin(info) for path, (info, _) in rows.items()}}
    require(all(not pin[2] & 0o7022 for pin in pins.values()), 'RETENTION_UNSAFE_MODE')
    hidden = '.retention-' + uuid4().hex
    parked = hidden + '.copy'
    os.mkdir(hidden, 0o700, dir_fd=parent)
    with directory(parent, hidden) as stash:
        with os.fdopen(os.open('journal', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                               0o600, dir_fd=stash), 'w') as stream:
            json.dump([name, pins], stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(stash)
        os.fsync(parent)
        require(parked not in os.listdir(parent), 'RETENTION_STASH_COLLISION')
        os.rename(name, parked, src_dir_fd=parent, dst_dir_fd=parent)
        committed = False
        removed = False
        try:
            os.fsync(parent)
            os.fsync(stash)
            dirs = {path for path, pin in pins.items() if stat.S_ISDIR(pin[2])}
            for path in sorted(dirs, reverse=True):
                entry = _entry(parent, parked + ('/' + path if path else ''), pins[path], mount_id, os.O_RDONLY)
                try:
                    os.fchmod(entry, 0o300)
                    os.fsync(entry)
                finally:
                    os.close(entry)
            busy = False
            for path in sorted(pins.keys() - dirs):
                entry = _entry(fd, path, pins[path], mount_id, os.O_RDONLY)
                try:
                    require(identity(os.fstat(entry)) == identity(rows[path][0]), 'RETENTION_COPY_MOVED')
                    os.fchmod(entry, 0)
                    try:
                        fcntl.fcntl(entry, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                    except OSError as exc:
                        if exc.errno != errno.EAGAIN:
                            raise
                        busy = True
                        break
                    fcntl.fcntl(entry, fcntl.F_SETLEASE, fcntl.F_UNLCK)
                finally:
                    os.close(entry)
            if not busy and not directory_held({tuple(pins[p][:2]) for p in dirs}, retirement_fd=fd):
                # A directory-only handle acquired after this snapshot cannot read the files.
                marker = os.open('deleting', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=stash)
                os.close(marker)
                committed = True
                os.fsync(stash)
                for path in sorted(pins, reverse=True):
                    rel = parked + ('/' + path if path else '')
                    entry = _entry(parent, rel, pins[path], mount_id, os.O_PATH)
                    try:
                        require(stat.S_IMODE(os.fstat(entry).st_mode) == (0o300 if path in dirs else 0),
                                'RETENTION_COPY_MOVED')
                        (os.rmdir if path in dirs else os.unlink)(rel, dir_fd=parent)
                    finally:
                        os.close(entry)
                removed = True
                os.fsync(parent)
        finally:
            if not committed:
                _restore(parent, parked, name, pins, mount_id)
        os.unlink('journal', dir_fd=stash)
        if removed:
            os.unlink('deleting', dir_fd=stash)
    os.rmdir(hidden, dir_fd=parent)
    os.fsync(parent)
    return removed
