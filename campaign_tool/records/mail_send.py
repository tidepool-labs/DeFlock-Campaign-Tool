"""The record of letters sent from the console, ``approvals/mail-send.jsonl``. Read-only; nothing here sends."""
import json
import os

from . import approval_queue

SCHEMA = "records-mail-send-v1"
RESULTS = "mail-send.jsonl"
MAX_RESULTS = 16 * 1024 * 1024
TZ = "America/Los_Angeles"


class MailSendError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _need(condition, code):
    if not condition:
        raise MailSendError(code)


class _Dir:
    """Project root + approvals dir fds (no symlinks, owner-only)."""

    def __init__(self, project):
        self.project, self.fds, self.dir_fd = os.path.abspath(project), [], None

    def __enter__(self):
        try:
            root = approval_queue._open_chain(self.project)
            self.fds.append(root)
            self.dir_fd = approval_queue._open_approvals(root, False)
            _need(self.dir_fd is not None, "approvals_missing")
            self.fds.append(self.dir_fd)
            return self
        except approval_queue.ApprovalQueueError:
            self.__exit__()
            raise MailSendError("send_io") from None
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc):
        for fd in reversed(self.fds):
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []
        return False


def results(project, *, strict=False):
    """Latest log row per (queue_id, revision), oldest first. Read-only; a missing log is empty."""
    try:
        with _Dir(project) as d:
            fd = approval_queue._open_file(d.dir_fd, RESULTS, os.O_RDONLY)
            if fd is None:
                return []
            try:
                raw = os.read(fd, MAX_RESULTS + 1)
            finally:
                os.close(fd)
    except (MailSendError, approval_queue.ApprovalQueueError, OSError) as error:
        if strict:  # approvals_missing keeps its name: a project without approvals/ has never logged a send
            raise error if isinstance(error, MailSendError) else MailSendError("send_io") from None
        return []
    if strict and (len(raw) > MAX_RESULTS or (raw and not raw.endswith(b"\n"))):
        raise MailSendError("send_results_invalid")
    latest = {}
    for line in raw.split(b"\n"):
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            if strict:
                raise MailSendError("send_results_invalid") from None
            continue
        if strict and not (isinstance(row, dict) and row.get("schema") == SCHEMA and isinstance(row.get("queue_id"), str)):
            raise MailSendError("send_results_invalid")
        if isinstance(row, dict) and row.get("schema") == SCHEMA and isinstance(row.get("queue_id"), str):
            latest[(row["queue_id"], row.get("revision"))] = row
    return list(latest.values())
