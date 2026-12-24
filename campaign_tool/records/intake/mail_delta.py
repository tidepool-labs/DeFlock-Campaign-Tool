"""One mail receipt and the message it describes: read both, compare them, and put the files into the store.

Receipt values are data. This module never scans the mailbox, connects to a
provider, extracts text, or writes a row; ``original_store.Store`` saves with it.
"""
import email.policy
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path, PurePath
import re
import sqlite3
import stat
import uuid

from campaign_tool.records.intake import folder

MAX_RECEIPT = 1024 * 1024
MAX_EML = 64 * 1024 * 1024
MAX_ATTACHMENT = 128 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_ATTACHMENTS = 100
MAX_MIME_PARTS = 1000


class Rejected(ValueError):
    """Safe, non-narrative failure code."""


def require(test, code):
    if not test:
        raise Rejected(code)


def private_path(path, directory=False):
    """Reject linked, shared, or wrong-owner canonical output paths."""
    path = Path(path)
    require(path.is_absolute() and path.resolve() == path, "unsafe_output_path")
    try:
        mode = path.lstat()
    except FileNotFoundError:
        raise Rejected("missing_output") from None
    require(mode.st_uid == os.getuid() and not (stat.S_IMODE(mode.st_mode) & 0o077),
            "output_not_owner_only")
    require(stat.S_ISDIR(mode.st_mode) if directory else stat.S_ISREG(mode.st_mode),
            "unsafe_output_type")


def source_path(root, literal, out):
    require(isinstance(literal, str) and 0 < len(literal) <= 4096 and "\x00" not in literal,
            "invalid_source_path")
    require(".." not in literal.split("/") and "\\" not in literal,
            "source_path_escape")
    path = Path(literal) if literal.startswith("/") else root / literal
    path = Path(os.path.abspath(path))
    require(os.path.commonpath((root, path)) == str(root) and path != root,
            "source_path_escape")
    require(os.path.commonpath((out, path)) != str(out), "source_is_output")
    return path


def number(value, code, ceiling):
    require(type(value) is int and 0 <= value <= ceiling, code)
    return value


def identity_number(value, code):
    require((type(value) is int and value > 0) or
            (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value)), code)
    return str(value)


def digest(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value),
            "invalid_sha256")
    return value


def short_text(value, code):
    require(isinstance(value, str) and 0 < len(value) <= 256 and "\x00" not in value,
            code)
    return value


def load_receipt(path):
    try:
        with folder.secure_open(path) as stream:
            require(os.fstat(stream.fileno()).st_size <= MAX_RECEIPT,
                    "receipt_size_limit")
            raw = stream.read(MAX_RECEIPT + 1)
        require(len(raw) <= MAX_RECEIPT, "receipt_size_limit")
        receipt = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise Rejected("invalid_receipt_file") from None
    if isinstance(receipt, dict) and receipt.get("schema") == "mail-wire-receipt-v2":
        from .native_receipt import parse
        return parse(receipt)
    require(isinstance(receipt, dict) and receipt.get("complete") is True,
            "incomplete_receipt")
    account = short_text(receipt.get("account_id"), "invalid_account")
    mailbox = short_text(receipt.get("folder"), "invalid_folder")
    uidvalidity = identity_number(receipt.get("uidvalidity"), "invalid_uidvalidity")
    uid = identity_number(receipt.get("uid"), "invalid_uid")
    original = receipt.get("original_eml")
    attachments = receipt.get("attachments")
    require(isinstance(original, dict) and isinstance(attachments, list),
            "invalid_receipt_shape")
    require(len(attachments) <= MAX_ATTACHMENTS, "attachment_count_limit")
    number(receipt.get("bytes"), "invalid_receipt_bytes", MAX_TOTAL)
    original_size = number(original.get("bytes"), "invalid_eml_bytes", MAX_EML)
    require(receipt["bytes"] == original_size, "receipt_bytes_mismatch")
    original_sha = digest(original.get("sha256"))
    require(isinstance(original.get("path"), str), "invalid_source_path")
    items = [dict(part="0", sha=original_sha, size=original_size,
                  path=original["path"], kind="eml", source=original)]
    parts = set()
    total = original_size
    for attachment in attachments:
        require(isinstance(attachment, dict), "invalid_attachment")
        part = attachment.get("part")
        require((isinstance(part, str) and 0 < len(part) <= 256) or
                (type(part) is int and part > 0), "invalid_part")
        raw_part = part
        part = str(part)
        require(part != "0" and part not in parts and "\x00" not in part,
                "duplicate_or_invalid_part")
        parts.add(part)
        size = number(attachment.get("bytes"), "invalid_attachment_bytes",
                      MAX_ATTACHMENT)
        total += size
        require(total <= MAX_TOTAL, "receipt_total_size_limit")
        digest(attachment.get("sha256"))
        require(isinstance(attachment.get("path"), str), "invalid_source_path")
        for field in ("filename", "original_filename", "content_type"):
            value = attachment.get(field)
            require(value is None or (isinstance(value, str) and len(value) <= 4096 and
                                      "\x00" not in value), "invalid_attachment_metadata")
        items.append(dict(part=part, part_value=raw_part,
                          part_is_walk_index=type(raw_part) is int,
                          sha=attachment["sha256"], size=size,
                          path=attachment["path"], kind="attachment", source=attachment))
    if "schema" in receipt:
        from .rfc822_adapter import SCHEMA
        require(receipt["schema"] == SCHEMA, "invalid_receipt_shape")
        for item in items[1:]:
            require(item["source"].get("kind") in {"eml", "mime"}, "invalid_attachment_metadata")
            item["kind"] = "eml" if item["source"]["kind"] == "eml" else "attachment"
    return receipt, (account, mailbox, uidvalidity, uid), items


def stage_source(item, root, out):
    path = source_path(root, item["path"], out)
    folder.check_space(out, item["size"])
    tmp = out / "blobs" / (".pending-" + uuid.uuid4().hex)
    hasher = hashlib.sha256()
    count = 0
    head = b""
    try:
        with folder.secure_open(path) as source, tmp.open("xb") as staged:
            before = os.fstat(source.fileno())
            require(before.st_size == item["size"], "source_size_mismatch")
            while True:
                block = source.read(min(1024 * 1024, item["size"] - count + 1))
                if not block:
                    break
                count += len(block)
                require(count <= item["size"], "source_size_mismatch")
                if not head:
                    head = block[:16384]
                hasher.update(block)
                staged.write(block)
            after = os.fstat(source.fileno())
            staged.flush()
            os.fsync(staged.fileno())
        require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
                 before.st_ctime_ns) ==
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
                 after.st_ctime_ns), "source_changed")
        require(count == item["size"], "source_size_mismatch")
        require(hasher.hexdigest() == item["sha"], "source_hash_mismatch")
        item["tmp"] = tmp
        item["head"] = head
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def mime_content_type(part):
    """Validate classification headers; an absent header keeps the MIME default."""
    headers = part.get_all("Content-Type", [])
    require(len(headers) <= 1 and not any(header.defects for header in headers),
            "invalid_mime_content_type")
    return part.get_content_type()


def related_root(part, children):
    """Resolve only immediate children; never guess around an invalid start."""
    require(bool(children) and not part.defects, "invalid_related_container")
    headers = part.get_all("Content-Type", [])
    require(len(headers) == 1 and not headers[0].defects,
            "invalid_related_container")
    ids = {}
    for index, child in enumerate(children, 1):
        values = child.get_all("Content-ID", [])
        require(len(values) <= 1, "ambiguous_related_content_id")
        if not values:
            continue
        cid = str(values[0]).strip()
        require(re.fullmatch(r"<[^<>\s]+>", cid) is not None,
                "invalid_related_content_id")
        require(cid not in ids, "ambiguous_related_content_id")
        ids[cid] = index
    start = part.get_param("start")
    root = 1
    if start is not None:
        require(isinstance(start, str) and
                re.fullmatch(r"<[^<>\s]+>", start) is not None,
                "invalid_related_start")
        require(start in ids, "missing_related_root")
        root = ids[start]
    root_type = mime_content_type(children[root - 1])
    declared_type = part.get_param("type")
    # Some exporters omit type. Preserve that compatibility, but never ignore
    # an explicit declaration that contradicts the selected root.
    require(declared_type is None or
            (isinstance(declared_type, str) and
             declared_type.lower() == root_type),
            "related_root_type_mismatch")
    return root


def mime_candidates(eml_path, *, raw=None, allow_rfc822=False, legacy_scalar=False):
    try:
        if raw is not None:
            parser = BytesParser(policy=email.policy.default)
            if legacy_scalar:
                # Match historical scalar export/import hashes, paths and ledger edges.
                from io import BytesIO
                message = parser.parse(BytesIO(raw))
            else:
                message = parser.parsebytes(raw)
        else:
            with folder.secure_open(eml_path) as source:
                message = BytesParser(policy=email.policy.default).parse(source)
    except (OSError, ValueError, RecursionError):
        raise Rejected("invalid_eml") from None
    candidates = []
    stack = [(message, "1", True)]
    visited = 0
    while stack:
        part, locator, body_allowed = stack.pop()
        visited += 1
        require(visited <= MAX_MIME_PARTS, "mime_part_limit")
        walk_index = visited - 1  # Exporter enumerates every msg.walk() node from zero.
        content_type = mime_content_type(part)
        if content_type == "message/rfc822":
            if allow_rfc822:
                continue  # The exact-wire inventory owns this message boundary.
            raise Rejected("unsupported_rfc822_part")
        if content_type.startswith("multipart/"):
            dispositions = part.get_all("Content-Disposition", [])
            require(len(dispositions) <= 1 and
                    not any(header.defects for header in dispositions),
                    "invalid_multipart_disposition")
            # Container bytes are not separately bound by this adapter. Do not
            # descend past an explicitly attached/named original and lose it.
            require(not part.get_filename() and
                    part.get_content_disposition() != "attachment",
                    "unsupported_attached_multipart_part")
            require(part.is_multipart() and not part.defects,
                    "invalid_mime_container")
        if part.is_multipart():
            children = list(part.iter_parts())
            require(visited + len(stack) + len(children) <= MAX_MIME_PARTS,
                    "mime_part_limit")
            root = related_root(part, children) if content_type == "multipart/related" else 1
            # Body permission follows the whole ancestry. A related/alternative
            # wrapper in a non-body slot must not launder an inline text record.
            stack.extend((child, locator + "." + str(n),
                          body_allowed and
                          (content_type == "multipart/alternative" or
                           (content_type in {"multipart/mixed", "multipart/related"} and
                            n == root)))
                         for n, child in reversed(list(enumerate(children, 1))))
            continue
        dispositions = part.get_all("Content-Disposition", [])
        require(len(dispositions) <= 1 and
                not any(header.defects for header in dispositions),
                "invalid_leaf_disposition")
        data = part.get_payload(decode=True) or b""
        require(len(data) <= MAX_ATTACHMENT, "mime_payload_size_limit")
        name = part.get_filename()
        disposition = part.get_content_disposition()
        if not name and disposition != "attachment" and content_type.startswith("text/"):
            if content_type not in {"text/plain", "text/html"}:
                raise Rejected("ambiguous_inline_text_part")
            if not body_allowed:
                raise Rejected("ambiguous_inline_body_part")
        attachable = bool(name or disposition == "attachment" or
                          not content_type.startswith("text/"))
        candidates.append(dict(locator=locator, walk_index=walk_index,
                               sha=hashlib.sha256(data).hexdigest(), size=len(data),
                               name=name, content_type=content_type,
                               attachable=attachable))
    return candidates


def wire_intake_plan(raw):
    """Keep legacy body/related policy, independently for each preserved message."""
    from . import rfc822_adapter as adapter
    plan = adapter.prepare_rfc822_intake(raw)
    choices = {}
    by_source = {}
    for source in plan.inventory.sources:
        by_source[source.part] = {candidate["locator"]: candidate
            for candidate in mime_candidates(None, raw=source.raw_bytes, allow_rfc822=True)}
    for part in plan.inventory.scalar_parts:
        candidate = by_source[part.message_part].get(part.mime)
        require(candidate is not None, "missing_or_mismatched_mime_part")
        choices[part.part] = "attachment" if candidate["attachable"] else "body"
    return adapter.classify_scalar_parts(plan, choices)


def safe_filename(original_filename):
    base = re.split(r"[/\\]", original_filename or "")[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip(".")[:100]
    return cleaned or "attachment.bin"


def _native_artifact(root, out, literal, expected, destination):
    from .native_receipt import artifact
    # A pure path only names a place: ``read_message`` passes one, so there the export is compared and nothing written.
    return artifact(root, out, literal, expected, destination if isinstance(destination, Path) else None)


def bind_parts(items, receipt=None):
    if receipt is not None and receipt.get("schema") == "mail-wire-receipt-v2":
        from .native_receipt import bind
        return bind(items, receipt, items[0]["native_root"], items[0]["native_output"])
    if receipt is not None and "schema" in receipt:
        from . import rfc822_adapter as adapter
        with folder.secure_open(items[0]["tmp"]) as source:
            raw = source.read(MAX_EML + 1)
        plan = wire_intake_plan(raw)
        require(receipt.get("scalar_roles") == plan.as_manifest()["scalar_roles"] and
                receipt.get("budget") == plan.as_manifest()["budget"], "invalid_receipt_shape")
        captures = adapter.bind_rfc822_receipts(plan, [item["source"] for item in items[1:]])
        by_part = {capture.part: capture for capture in captures}
        for item in items[1:]:
            # Binding checks membership; map by part rather than trusting list order.
            capture = by_part[item["part"]]
            require(item["sha"] == capture.sha256 and item["size"] == len(capture.payload),
                    "missing_or_mismatched_mime_part")
            item.update(mime=capture.mime, mime_name=capture.original_filename,
                        parent_sha=capture.parent_sha256, mime_chain=list(capture.mime_chain),
                        wire_schema=adapter.SCHEMA)
        return
    candidates = mime_candidates(items[0]["tmp"])
    required = {c["locator"] for c in candidates if c["attachable"]}
    used = set()
    for item in items[1:]:
        part = item["part"]
        aliases = {part}
        if re.fullmatch(r"[1-9][0-9]*", part):
            aliases.add("1." + part)
        matches = [c for c in candidates if c["attachable"] and
                   (c["walk_index"] == int(part) if item["part_is_walk_index"]
                    else c["locator"] in aliases) and
                   c["sha"] == item["sha"] and c["size"] == item["size"] and
                   c["locator"] not in used]
        require(len(matches) == 1, "missing_or_mismatched_mime_part")
        matched = matches[0]
        original_filename = item["source"].get("original_filename")
        require(original_filename == matched["name"], "mime_filename_mismatch")
        require(item["source"].get("filename") == safe_filename(original_filename),
                "export_filename_mismatch")
        declared_type = item["source"].get("content_type")
        require(declared_type is None or declared_type == matched["content_type"],
                "mime_content_type_mismatch")
        item["mime"] = matched["locator"]
        item["mime_name"] = matched["name"]
        used.add(item["mime"])
    require(used == required, "unlisted_mime_attachment")


def read_source(item, root, out):
    """The bytes of one export file, which must have the size and hash that the receipt gives."""
    with folder.secure_open(source_path(root, item["path"], out)) as stream:
        raw = stream.read(item["size"] + 1)
    require(len(raw) == item["size"], "source_size_mismatch")
    require(hashlib.sha256(raw).hexdigest() == item["sha"], "source_hash_mismatch")
    return raw


def read_message(receipt, items, root, out):
    """(the message, its items bound to their parts), from the export alone; nothing is written.

    Asks what ``original_store.Store.save`` asks of the export before it keeps a file, of the same functions: a message
    that a save would refuse is refused here with the same code. Only errors that are no ``Rejected`` (of the two wire
    parsers, or of a receipt without a field) get their own code here.
    """
    from .mail_wire import FAILURE_CODES, MailWireError
    from .rfc822_adapter import RFC822AdapterError
    from .rfc822_inventory import RFC822InventoryError
    items = [dict(item, resolved=source_path(root, item["path"], out)) for item in items]
    raw = read_source(items[0], root, out)
    for item in items[1:]:
        read_source(item, root, out)
    items[0].update(tmp=items[0]["resolved"], native_root=root, native_output=PurePath(out))
    try:
        bind_parts(items, receipt)
    except (RFC822AdapterError, RFC822InventoryError, MailWireError) as error:
        raise Rejected(error.args[0] if error.args[0] in FAILURE_CODES else "mail_wire_rejected") from None
    except (KeyError, TypeError):  # a native item without the names of its files
        raise Rejected("mail_wire_receipt_mismatch") from None
    return raw, items


def refuse_quarantined(db, root, items):
    """Refuse a message when the scope-quarantine list names one of its files, by hash or by path."""
    blocked = {row[0] for row in db.execute("SELECT sha FROM scope_exclusions WHERE sha!=''")}
    blocked_paths = {
        os.path.normpath(path if os.path.isabs(path) else str(root / path))
        for (path,) in db.execute("SELECT path FROM scope_exclusions") if path
    }
    require(not any(item["sha"] in blocked for item in items), "quarantined_hash")
    require(not any(str(item["resolved"]) in blocked_paths for item in items),
            "quarantined_path")


def seal_tracked(item, out, created):
    tmp = item["tmp"]
    staged = tmp.stat()
    dest = out / "blobs" / item["sha"]
    try:
        folder.seal_blob(tmp, item["sha"], out)
    except ValueError:
        raise Rejected("existing_blob_invalid") from None
    finally:
        try:
            current = dest.lstat()
        except FileNotFoundError:
            current = None
        if (current is not None and stat.S_ISREG(current.st_mode) and
                (current.st_dev, current.st_ino) == (staged.st_dev, staged.st_ino)):
            created[item["sha"]] = (staged.st_dev, staged.st_ino)


def cleanup_created_blobs(out, created):
    if not created:
        return
    try:
        db = sqlite3.connect(out / "intake.sqlite")
        try:
            removed = False
            for sha, inode in created.items():
                if db.execute("SELECT 1 FROM preservations WHERE sha=?", (sha,)).fetchone():
                    continue
                dest = out / "blobs" / sha
                try:
                    current = dest.lstat()
                except FileNotFoundError:
                    continue
                if (stat.S_ISREG(current.st_mode) and current.st_nlink == 1 and
                        (current.st_dev, current.st_ino) == inode):
                    dest.unlink()
                    removed = True
            if removed:
                fd = os.open(out / "blobs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        raise Rejected("new_blob_cleanup_failed") from None
