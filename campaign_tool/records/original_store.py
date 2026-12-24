"""The rows that the ledger must hold for one saved message, and the one check of them.

``mail_rows`` and ``mail_row`` turn a message, its receipt and its bytes, into those rows. ``check`` compares them with
the ledger and hashes every stored original of the message. The dry run of ``records adopt-mail``, the sorting before a
save and the check of all saved mail ask here. Nothing here writes or repairs, and no path is taken from stored evidence.
"""
from datetime import datetime
from email import policy
from email.parser import BytesHeaderParser
import hashlib
import json
import os

from .intake import folder, mail_delta
from .ledger.store import effective_original

MAX_HEADERS = 64 * 1024
_HEX = frozenset("0123456789abcdef")


def js(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def hid(value):
    return hashlib.sha256(js(value).encode()).hexdigest()


def message_id(identity):
    """The ledger's id of a message."""
    account, mailbox, validity, uid = identity
    return hid(["mail", account, mailbox, int(validity), int(uid)])


def _reject_duplicate_members(pairs):
    value = {}
    for key, member in pairs:
        if key in value:
            raise ValueError("evidence_duplicate_member")
        value[key] = member
    return value


def _strict_evidence(text):
    """Decode stored occurrence evidence, refusing ambiguous serialized members.

    A plain decode keeps the last of duplicate object members, so evidence
    holding a wrong then a correct value would compare equal. Any duplicate
    member at any depth, or nesting too deep to decode, raises ValueError.
    """
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_members)
    except RecursionError:
        raise ValueError("evidence_nesting_bound") from None


def _stat_fields(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


# --- the rows of one message ------------------------------------------------------------

def mail_rows(item, blobs, attached=None):
    """The occurrence rows of a message, itself first: (id, original, kind, source_ref, parent id, evidence).

    A plain receipt does not say where in the message an attachment is, so ``attached`` gives (position, sha256) of
    each; an extended receipt names the positions and parents itself. The evidence is without ``export_receipt_path``,
    the one field that may differ: the same receipt may lie at another path.
    """
    account, mailbox, validity, uid = item["identity"]
    receipt, sizes, native = item["declaration"], dict(item["originals"]), {}
    if attached is not None:
        parts = [(position, sha, "0") for position, sha in attached]
    else:
        parts = [(entry["part"], entry["sha"], entry["source"]["parent_part"]) for entry in item["items"][1:]]
    if receipt.get("schema") == "mail-wire-receipt-v2":
        native = {entry["part"]: {key: value for key, value in entry.items() if key not in ("manifest_path", "streams")}
                  for entry in receipt["native_items"]}
        parts += [(part, entry["source_original_sha256"], entry["parent_part"]) for part, entry in native.items()]
    mid = message_id(item["identity"])

    def row_id(part):
        return mid if part == "0" else hid(["native-msg-item" if part in native else "attachment", mid, part])

    rows = []
    for part, sha, parent in [("0", item["items"][0]["sha"], None), *parts]:
        source = js({"account": account, "folder": mailbox, "uidvalidity": int(validity), "uid": int(uid),
                     "mime_path": None if part == "0" else part})
        evidence = {"receipt_sha256": item["receipt_sha256"], "cas_sha256": sha, "bytes": sizes.get(sha),
                    "verification_receipt_path": str(_receipt_copy(blobs, item))}
        if part in native:
            evidence["native_item"] = native[part]
        rows.append((row_id(part), sha, "mail" if part == "0" else "attachment", source,
                     None if parent is None else row_id(parent), evidence))
    return rows


def mail_row(identity, receipt, stream):
    """The ``mail_messages`` row of a message: its ids and its header block, or the properties of a .msg.

    ``stream`` holds the message; of an .eml it is read up to the first empty line.
    """
    account, mailbox, validity, uid = identity
    sha, mid, received = receipt["original_eml"]["sha256"], None, None
    if receipt["original_eml"].get("format") == "msg":
        from .intake.mail_wire import prepare
        raw = stream.read(mail_delta.MAX_EML + 1)
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError("mail_headers_changed")
        properties = next(unit["data"] for unit in prepare(raw, "msg").units
                          if unit["kind"] == "msg_headers" and unit["locator"]["source_part"] == "0")
        headers = {"schema": "verified-msg-properties-v1", "properties": properties}
    else:
        block, line = bytearray(), None
        while line not in (b"", b"\n", b"\r\n") and len(block) <= MAX_HEADERS:
            line = stream.readline(MAX_HEADERS + 1 - len(block))
            block.extend(line)
        mail_delta.require(len(block) <= MAX_HEADERS, "mail_header_bound")
        parsed = BytesHeaderParser(policy=policy.default).parsebytes(bytes(block))
        fields = [(str(name), str(content)) for name, content in parsed.items()]
        ids = [str(value).strip() for value in parsed.get_all("Message-ID", [])]
        mid = ids[0] if len(ids) == 1 and ids[0] else None
        mail_delta.require(mid is None or len(mid) <= 4096, "mail_header_identity_bound")
        declared = receipt.get("internaldate")
        if isinstance(declared, str) and len(declared) <= 256:
            try:
                if datetime.fromisoformat(declared.replace("Z", "+00:00")).tzinfo is not None:
                    received = declared
            except ValueError:
                pass  # the live exporter's own date form: the ledger keeps no received date for it
        headers = {"schema": "verified-eml-headers-v1", "fields": fields,
                   "message_id_status": "single_declared_header" if mid is not None else "missing_or_ambiguous_header",
                   "parser_defects": [type(defect).__name__ for defect in parsed.defects],
                   "received_at_source": "absent_or_unparsed" if received is None else "exporter_declared_internaldate"}
    return (message_id(identity), account, mailbox, int(validity), int(uid), mid, sha,
            js({**headers, "source_original_sha256": sha, "provider_attested": False}), received,
            "configured_namespace_unattested")


def stored_mail_row(blobs, identity, receipt):
    """``mail_row`` from the stored message, which must not change while it is read."""
    path = blobs / receipt["original_eml"]["sha256"]
    with folder.secure_open(path) as stream:
        before = os.fstat(stream.fileno())
        row = mail_row(identity, receipt, stream)
        after = os.fstat(stream.fileno())
    if not _stat_fields(before) == _stat_fields(after) == _stat_fields(path.lstat()):
        raise ValueError("mail_headers_changed")
    return row


# --- the check --------------------------------------------------------------------------

def binding_conflict(con, blobs, sha, size):
    """The code when the ledger declares this original in a way that a save would refuse, else None."""
    original = effective_original(con, sha)
    if not original:
        return None
    if original["bytes"] != size:
        return "original_bytes_conflict"
    if original["scope"] != "in_scope":
        return "original_scope_" + ("unresolved" if original["scope"] == "unresolved" else "not_in_scope")
    if original["storage_path"] != str(blobs / sha):
        return "original_storage_elsewhere"
    return None


def verify_original_bytes(blobs, sha, size):
    """Stream-hash one stored original, read-only: None, or an ``identity_original_blob_*`` code.

    The path comes from the store's folder and the digest, never from evidence; ``secure_open`` refuses a symlink on
    any path component. The file is never chmod-ed, repaired or rewritten.
    """
    if not isinstance(sha, str) or len(sha) != 64 or not set(sha) <= _HEX:
        return "identity_original_blob_invalid"
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return "identity_original_blob_invalid"
    path = blobs / sha
    digest, length = hashlib.sha256(), 0
    try:
        with folder.secure_open(path) as stream:
            before = os.fstat(stream.fileno())
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                length += len(block)
                if length > size:
                    return "identity_original_blob_changed"
                digest.update(block)
            after = os.fstat(stream.fileno())
        current = path.lstat()
    except FileNotFoundError:
        return "identity_original_blob_missing"
    except (OSError, ValueError):  # symlink (ELOOP), not a regular file, unreadable
        return "identity_original_blob_unsafe"
    if _stat_fields(before) != _stat_fields(after) or _stat_fields(after) != _stat_fields(current):
        return "identity_original_blob_unstable"
    if length != size or digest.hexdigest() != sha:
        return "identity_original_blob_changed"
    return None


def _receipt_copy(blobs, item):
    return blobs.parent / "verification-receipts" / item["receipt_sha256"]


def _receipt_copy_code(blobs, item):
    """The stored copy of the receipt, hashed again; a symlink on any component counts as missing."""
    try:
        with folder.secure_open(_receipt_copy(blobs, item)) as stream:
            raw = stream.read(mail_delta.MAX_RECEIPT + 1)
    except (OSError, ValueError):
        return "identity_verification_receipt_missing"
    if len(raw) > mail_delta.MAX_RECEIPT or hashlib.sha256(raw).hexdigest() != item["receipt_sha256"]:
        return "identity_verification_receipt_changed"
    return None


def _positions(item, blobs):
    """(position, sha256) of each attachment of a plain receipt, parsed from the stored message; None if that is damaged."""
    message, *attachments = [dict(entry) for entry in item["items"]]
    if verify_original_bytes(blobs, message["sha"], message["size"]):
        return None
    message["tmp"] = blobs / message["sha"]
    try:
        mail_delta.bind_parts([message, *attachments], item["declaration"])
    except Exception:  # what was parsed before the save no longer is: keep the first code
        return None
    return [(entry["mime"], entry["sha"]) for entry in attachments]


def _row_difference(con, blobs, item, found, evidence, rows):
    """The first difference between the occurrence and original rows of the ledger and ``rows``, as a code, else None."""
    ids = [row[0] for row in rows]
    # Rows holding an expected id even if their source_ref moved elsewhere.
    elsewhere = con.execute("SELECT id FROM occurrences WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)
    by_id = {row["id"]: row for row in found}
    if {*by_id, *(row["id"] for row in elsewhere)} != set(ids) or len(found) != len(ids):
        return "identity_occurrence_mismatch"
    code = _receipt_copy_code(blobs, item)
    if code:
        return code
    for row_id, sha, kind, source, parent, wanted in rows:
        row, stored = by_id[row_id], evidence[row_id]
        if (row["original_sha256"], row["kind"], row["acquisition_method"]) != (sha, kind, "verified_mail_export"):
            return "identity_occurrence_mismatch"
        if row["source_ref"] != source:
            return "identity_locator_changed"
        if row["parent_occurrence_id"] != parent:
            return "identity_parent_changed"
        original = effective_original(con, sha)
        if not original:
            return "identity_original_missing"
        if (set(stored) != {*wanted, "export_receipt_path"} or not isinstance(stored["export_receipt_path"], str)
                or any(stored[key] != wanted[key] for key in wanted if key != "verification_receipt_path")
                or original["bytes"] != wanted["bytes"]):
            return "identity_evidence_mismatch"
        if stored["verification_receipt_path"] != wanted["verification_receipt_path"]:
            return "identity_verification_path_changed"
        code = binding_conflict(con, blobs, sha, wanted["bytes"])
        if code:
            return "identity_" + code
    return None


def check(con, blobs, item, mails, found):
    """None when ledger and store hold exactly this message, else the first difference as an ``identity_*`` code.

    ``mails`` are its rows of ``mail_messages``, ``found`` the occurrences whose source_ref names it. First the rows,
    then every stored original, then the message row against the headers. The positions of a plain receipt's
    attachments are taken from the ledger's own rows, whose ids are made of them; only when something differs is the
    stored message parsed, so that the code names what really changed.
    """
    account, mailbox, validity, uid = item["identity"]
    if len(mails) != 1 or tuple(mails[0])[:5] != (message_id(item["identity"]), account, mailbox, int(validity), int(uid)):
        return "identity_message_id_mismatch"
    if mails[0]["eml_sha256"] != item["items"][0]["sha"]:
        return "identity_eml_changed"
    receipt = item["declaration"]
    declared = [entry["sha"] for entry in item["items"][1:]]
    if receipt.get("schema") == "mail-wire-receipt-v2":
        declared += [entry["source_original_sha256"] for entry in receipt["native_items"]]
    held = [row for row in found if row["kind"] == "attachment"]
    if sorted(row["original_sha256"] for row in held) != sorted(declared):
        return "identity_attachment_set_changed"
    evidence = {}
    for row in found:
        try:
            evidence[row["id"]] = _strict_evidence(row["evidence"])
        except (TypeError, ValueError):
            return "identity_evidence_unreadable"
        if not isinstance(evidence[row["id"]], dict) or evidence[row["id"]].get("receipt_sha256") != item["receipt_sha256"]:
            return "identity_receipt_changed"
    plain = "schema" not in receipt
    attached = [(str(json.loads(row["source_ref"]).get("mime_path")), row["original_sha256"]) for row in held] if plain else None
    rows = mail_rows(item, blobs, attached)
    code = _row_difference(con, blobs, item, found, evidence, rows)
    if code and plain:
        attached = _positions(item, blobs)
        if attached is not None:
            code = _row_difference(con, blobs, item, found, evidence, mail_rows(item, blobs, attached))
    if code:
        return code
    for sha, size in dict(item["originals"]).items():
        code = verify_original_bytes(blobs, sha, size)
        if code:
            return code
    try:
        values = stored_mail_row(blobs, item["identity"], receipt)
    except Exception:  # headers that cannot be read again: fail closed
        return "identity_mail_row_unverifiable"
    return None if tuple(mails[0]) == values else "identity_mail_row_changed"
