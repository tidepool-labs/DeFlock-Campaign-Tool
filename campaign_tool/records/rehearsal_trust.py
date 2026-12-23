"""Which folder a rehearsal may use as its sandbox: a private one, never the folder of the live trust anchor."""
import os
import stat
from pathlib import Path

from .. import approval


def _has_symlink(path):
    # Inspect from the root down; do not traverse any symlink target.
    return any(part.is_symlink() for part in (*reversed(path.parents), path))


def sandbox_path(sandbox):
    """Return an absolute sandbox path, refusing aliases and the live anchor directory."""
    path = Path(sandbox).absolute()
    live = Path(approval.EXPECTED_MOUNT)
    if path.anchor != '/' or '..' in path.parts or path == live or live in path.parents or _has_symlink(path):
        raise ValueError('unsafe sandbox path')
    return path


def require_private(sandbox):
    info = sandbox.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.geteuid()):
        raise ValueError('sandbox must be an owner-only 0700 directory')
