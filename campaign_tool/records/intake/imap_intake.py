"""Owner-only mailbox settings, the IMAP connection and the fixed failure codes of mail intake."""
import imaplib
import json
import os
from pathlib import Path
import ssl
import stat

from . import mail_delta
from .rfc822_adapter import RFC822AdapterError, RFC822_FAILURE_CODES
from .rfc822_inventory import RFC822InventoryError

DEFAULT_MAX_MESSAGES_PER_RUN = 200
MAX_CREDENTIAL_BYTES = 64 * 1024
CHECKPOINTS_SQL = """
CREATE TABLE IF NOT EXISTS mail_checkpoints(
 account TEXT NOT NULL, folder TEXT NOT NULL, uidvalidity INTEGER NOT NULL,
 highest_uid INTEGER NOT NULL, last_success_at TEXT, updated_at TEXT NOT NULL,
 PRIMARY KEY(account, folder));
"""


class IntakeError(RuntimeError):
    pass


# Only reviewed literal codes are reportable, and only from exact project types.
# Do not call str(error), trust a matching message from an arbitrary exception,
# or allow subclasses to authorize user-controlled exception formatting.
_INTAKE_FAILURE_CODES = frozenset({
    "imap_fetch_failed", "imap_fetch_empty", "message_size_limit",
})
_MAIL_DELTA_FAILURE_CODES = frozenset({
    "ambiguous_inline_body_part", "ambiguous_inline_text_part", "unsupported_rfc822_part",
    "invalid_mime_content_type",
    "invalid_related_container",
    "ambiguous_related_content_id",
    "invalid_related_content_id",
    "invalid_related_start",
    "missing_related_root",
    "related_root_type_mismatch",
    "invalid_multipart_disposition",
    "unsupported_attached_multipart_part",
    "invalid_mime_container",
    "invalid_leaf_disposition",
    "empty_message", "message_size_limit", "invalid_identity_numbers",
    "export_identity_conflict", "part_payload_mismatch", "export_scope_mismatch",
    "attachment_occurrence_missing", "receipt_changed",
    "mime_part_limit", "mime_payload_size_limit", "invalid_eml",
    "receipt_size_limit", "receipt_total_size_limit", "attachment_count_limit",
    "invalid_receipt_file", "incomplete_receipt", "invalid_receipt_bytes", "invalid_eml_bytes",
    "existing_blob_invalid", "new_blob_cleanup_failed", "mail_delta_io_or_ledger_error",
    "missing_output", "unsafe_output_path", "output_not_owner_only", "unsafe_output_type",
    "invalid_source_path", "source_path_escape", "source_is_output",
    "invalid_sha256", "invalid_account", "invalid_folder", "invalid_uidvalidity", "invalid_uid",
})


def _failure_code(error):
    if type(error) is IntakeError:
        allowed = _INTAKE_FAILURE_CODES
    elif type(error) is mail_delta.Rejected:
        allowed = _MAIL_DELTA_FAILURE_CODES
    elif type(error) in {RFC822AdapterError, RFC822InventoryError}:
        allowed = RFC822_FAILURE_CODES
    else:
        return "fetch_or_preserve_failed"
    if len(error.args) == 1:
        code = error.args[0]
        if type(code) is str and len(code) <= 64 and code in allowed:
            return code
    return "fetch_or_preserve_failed"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("nonfinite_json_value")


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_owner_json(path, prefix):
    """Bounded descriptor read; never include paths, JSON or OS errors in failures."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise IntakeError(prefix + "_secure_open_unavailable")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError, TypeError):
        raise IntakeError(prefix + "_unavailable") from None
    try:
        with os.fdopen(fd, "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise IntakeError(prefix + "_must_be_regular_file")
            if before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) & 0o077:
                raise IntakeError(prefix + "_must_be_owner_only_0600")
            if before.st_size > MAX_CREDENTIAL_BYTES:
                raise IntakeError(prefix + "_size_limit")
            raw = source.read(MAX_CREDENTIAL_BYTES + 1)
            after = os.fstat(source.fileno())
            if _file_identity(before) != _file_identity(after):
                raise IntakeError(prefix + "_changed_during_read")
            if len(raw) > MAX_CREDENTIAL_BYTES:
                raise IntakeError(prefix + "_size_limit")
            if len(raw) != after.st_size:
                raise IntakeError(prefix + "_changed_during_read")
    except IntakeError:
        raise
    except (OSError, ValueError):
        raise IntakeError(prefix + "_unavailable") from None
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise IntakeError(prefix + "_invalid_json") from None
    if not isinstance(value, dict):
        raise IntakeError(prefix + "_must_be_object")
    return value


def _message_limit(config):
    limit = config.get("max_messages_per_run", DEFAULT_MAX_MESSAGES_PER_RUN)
    if type(limit) is not int or not 1 <= limit <= DEFAULT_MAX_MESSAGES_PER_RUN:
        raise IntakeError("mail_config_max_messages_per_run_invalid")
    return limit


def _json_password(source, config_path):
    if (not isinstance(source, dict) or set(source) != {"type", "path", "key"}
            or source["type"] != "json"
            or not all(isinstance(source[k], str) and source[k].strip() and "\0" not in source[k]
                       for k in ("path", "key"))):
        raise IntakeError("mail_password_source_invalid")
    path = Path(source["path"])
    if not path.is_absolute():
        path = config_path.parent / path
    data = _read_owner_json(path, "mail_password_source")
    password = data.get(source["key"])
    if not isinstance(password, str) or not password.strip() or "\0" in password:
        raise IntakeError("mail_password_source_key_invalid")
    # Do not strip valid passwords: spaces can be meaningful credential bytes.
    return password


def load_config(path):
    """Owner-only JSON config. Secrets are read here and never returned in reports."""
    path = Path(path)
    config = _read_owner_json(path, "mail_config")
    for key in ("host", "username", "account_id"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise IntakeError("mail_config_field_required:" + key)
    limit = _message_limit(config)
    if not config.get("ssl", True):
        # Refused before any password source is opened: a plaintext login would send the password in the clear.
        raise IntakeError("mail_config_plaintext_refused")
    if "password_source" in config:
        if any(key in config for key in ("password", "password_file", "password_env")):
            raise IntakeError("mail_password_source_ambiguous")
        password = _json_password(config["password_source"], path)
    else:
        # Preserve legacy password > password_file > password_env precedence.
        password = config.get("password")
        if not password and config.get("password_file"):
            try:
                secret = Path(config["password_file"])
                if not secret.is_absolute():
                    secret = path.parent / secret
                smode = secret.stat()
                if smode.st_uid != os.getuid() or stat.S_IMODE(smode.st_mode) & 0o077:
                    raise IntakeError("password_file_must_be_owner_only_0600")
                password = secret.read_text().strip()
            except (OSError, ValueError, TypeError):
                raise IntakeError("mail_password_file_unavailable") from None
        if not password and config.get("password_env"):
            try:
                password = os.environ.get(config["password_env"], "")
            except (TypeError, ValueError):
                raise IntakeError("mail_password_env_invalid") from None
        if not password:
            raise IntakeError("mail_password_unavailable")
    folders = config.get("folders")
    if folders is not None and (not isinstance(folders, list) or not all(isinstance(f, str) and f for f in folders)):
        raise IntakeError("mail_config_folders_invalid")
    try:
        port, timeout = int(config.get("port", 993)), int(config.get("timeout", 60))
    except (ValueError, TypeError, OverflowError):
        raise IntakeError("mail_config_connection_invalid") from None
    return {"host": config["host"], "port": port, "ssl": bool(config.get("ssl", True)),
            "username": config["username"], "password": password, "account_id": config["account_id"],
            "folders": folders, "timeout": timeout, "max_messages_per_run": limit}


def default_client_factory(config):
    """Implicit TLS with the certificate and host name checked; there is no plaintext or STARTTLS path.

    imaplib.IMAP4_SSL without ``ssl_context`` uses an unverified context, so the context is always passed.
    """
    if not config["ssl"]:
        raise IntakeError("mail_config_plaintext_refused")
    client = imaplib.IMAP4_SSL(config["host"], config["port"], ssl_context=ssl.create_default_context(),
                               timeout=config["timeout"])
    client.login(config["username"], config["password"])
    return client


def _quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
