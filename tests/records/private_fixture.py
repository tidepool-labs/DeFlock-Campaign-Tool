"""Choose scratch space for fixtures that use PrivateDir."""
import os
from pathlib import Path
import tempfile

from campaign_tool.records.intake.document_drop import PrivateDir, Rejected


def private_fixture_parent() -> Path:
    for key in ("TMPDIR", "XDG_RUNTIME_DIR"):
        parent = os.environ.get(key)
        if not parent:
            continue
        try:
            # The parent need not be 0700: a private folder in it is what the tests make, and
            # PrivateDir checks ownership, permissions and symlinks along the whole path.
            with tempfile.TemporaryDirectory(dir=parent) as leaf, PrivateDir(leaf):
                return Path(parent)
        except (Rejected, OSError):
            continue
    return Path.home()