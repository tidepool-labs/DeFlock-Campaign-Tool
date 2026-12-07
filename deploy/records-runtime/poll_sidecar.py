"""Optional host poll producer adapter. Call with the poll's final counts, not a log or mailbox."""
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path


def record(new_messages, failures):
    """Bind an atomic private sidecar to this systemd invocation. Never change the mail job's result."""
    try:
        run = os.environ.get("INVOCATION_ID", "")
        root = Path(os.environ.get("RUNTIME_DIRECTORY", ""))
        if not re.fullmatch(r"[0-9a-f]{32}", run) or not root.is_absolute() or root.resolve() != root:
            raise ValueError("context")
        info = root.stat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid()
                or any(type(n) is not int or not 0 <= n <= 2**31 - 1 for n in (new_messages, failures))):
            raise ValueError("input")
        with tempfile.NamedTemporaryFile(dir=root, mode="w", encoding="ascii") as tmp:
            json.dump(dict(run_id=run, new_messages=new_messages, failures=failures), tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            # Never replace another invocation's receipt; ExecStartPost selects exactly this name.
            os.link(tmp.name, root / (run + ".json"))
        return True
    except (OSError, ValueError, RuntimeError):
        print("MAIL_SIDECAR_UNAVAILABLE", file=sys.stderr)
        return False
