"""The rows that the ledger must hold for one saved message, the one check of them, and the one step that saves.

``mail_rows`` and ``mail_row`` turn a message, its receipt and its bytes, into those rows. ``check`` compares them with
the ledger and hashes every stored original of the message. The dry run of ``records adopt-mail``, the sorting before a
save and the check of all saved mail ask here. Up to there nothing writes or repairs, and no path is taken from stored
evidence.

``Store`` saves mail and dropped documents: files first, then the copy of the receipt, then all rows in one transaction,
then the preserve stage of each original. Each step is durable before the next one starts and can be repeated, so the
next run finishes what a stopped one left.
"""
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from email import policy
from email.parser import BytesHeaderParser, BytesParser
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePath
import sqlite3
import stat
import tempfile

from campaign_tool import __version__
from .intake import document_drop, folder, mail_delta
from .ledger import stages, store
from .ledger.occurrence_classification import validate_declarations
from .ledger.original_resolution import append_document
from .ledger.store import effective_original

MAX_HEADERS = 64 * 1024
MAX_SIGNATURE_PICTURE = 128 * 1024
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


def signature_pictures(raw):
    """{sha256: size} of the small inline pictures of a message, as a letter's signature holds them.

    An ``image/*`` part with disposition ``inline`` and a Content-ID, no larger than ``MAX_SIGNATURE_PICTURE``, whose
    bytes no other part of the message holds: a picture that is also attached as a file is that file.
    """
    pictures, other = {}, set()
    for part in BytesParser(policy=policy.compat32).parsebytes(raw).walk():
        payload = None if part.is_multipart() else part.get_payload(decode=True)
        if payload is None:
            continue
        sha = hashlib.sha256(payload).hexdigest()
        if (part.get_content_maintype() == "image" and part.get_content_disposition() == "inline"
                and part.get("Content-ID") and len(payload) <= MAX_SIGNATURE_PICTURE):
            pictures[sha] = len(payload)
        else:
            other.add(sha)
    return {sha: size for sha, size in pictures.items() if sha not in other}


def _declared_only(con, sha, size):
    """An old import named this file and kept no copy of it."""
    original = effective_original(con, sha)
    return bool(original and original["role"] == original["scope"] == "unresolved" and original["storage_path"] is None
                and original["bytes"] == size)


def declared_only_pictures(con, raw):
    """The signature pictures of a saved message that have no preserved copy and never will from mail."""
    return frozenset(sha for sha, size in signature_pictures(raw).items() if _declared_only(con, sha, size))


def declared_pictures(con, blobs, item, raw=None):
    """The signature pictures of a plain receipt that the ledger only declares from an old import, without a copy.

    Mail never settles such a declaration, so one logo would hold back every later message that carries it, with all its
    attachments. These alone do not block: the message is saved, the picture's original stays unresolved (the reported
    gap) and gets no stage. ``raw`` is the message of a receipt that is not saved yet; else the stored one is read, and
    only when an attachment is declared that way.
    """
    declared = {}
    for sha, size in () if "schema" in item["declaration"] else item["originals"][1:]:
        if _declared_only(con, sha, size):
            declared[sha] = size
    if not declared or item["originals"][0][0] in declared:
        return frozenset()
    if raw is None:
        try:
            with folder.secure_open(blobs / item["originals"][0][0]) as stream:
                raw = stream.read(mail_delta.MAX_EML + 1)
        except (OSError, ValueError):
            return frozenset()
        if hashlib.sha256(raw).hexdigest() != item["originals"][0][0]:
            return frozenset()
    return frozenset(sha for sha, size in signature_pictures(raw).items() if declared.get(sha) == size)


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


def _row_difference(con, blobs, item, found, evidence, rows, pictures):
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
        code = None if sha in pictures else binding_conflict(con, blobs, sha, wanted["bytes"])
        if code:
            return "identity_" + code
    return None


def named_occurrences(con, wanted):
    """{identity: its rows}: every mail/attachment occurrence whose source_ref names one of the ``wanted`` identities.

    Not filtered by acquisition method, so a drifted method is seen as a
    mismatch instead of silently dropped.
    """
    groups = {}
    for row in con.execute("SELECT * FROM occurrences WHERE kind IN ('mail','attachment')"):
        try:
            source = json.loads(row["source_ref"])
            if not isinstance(source, dict):
                continue
            if (not isinstance(source.get("account"), str)
                    or not isinstance(source.get("folder"), str)):
                continue
            key = (source["account"], source["folder"], str(source["uidvalidity"]), str(source["uid"]))
        except (ValueError, KeyError, TypeError):
            continue
        if key in wanted:
            groups.setdefault(key, []).append(row)
    return groups


def mail_messages(con, identity):
    """The rows of ``mail_messages`` that have the id of this message or its place in the mailbox."""
    account, mailbox, validity, uid = identity
    return con.execute("SELECT * FROM mail_messages WHERE id=? OR (account=? AND folder=? AND uidvalidity=? AND uid=?)",
                       (message_id(identity), account, mailbox, int(validity), int(uid))).fetchall()


def check(con, blobs, item, mails, found, attached=None):
    """None when ledger and store hold exactly this message, else the first difference as an ``identity_*`` code.

    ``mails`` are its rows of ``mail_messages``, ``found`` the occurrences whose source_ref names it. First the rows,
    then every stored original, then the message row against the headers. ``attached`` are the positions of a plain
    receipt's attachments, from the message; a save gives them. Without them they are taken from the ledger's own rows,
    whose ids are made of them, and only when something differs is the stored message parsed, so that the code names
    what really changed.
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
    plain = "schema" not in receipt and attached is None
    if plain:
        attached = [(str(json.loads(row["source_ref"]).get("mime_path")), row["original_sha256"]) for row in held]
    rows = mail_rows(item, blobs, attached)
    pictures = declared_pictures(con, blobs, item)
    code = _row_difference(con, blobs, item, found, evidence, rows, pictures)
    if code and plain:
        attached = _positions(item, blobs)
        if attached is not None:
            code = _row_difference(con, blobs, item, found, evidence, mail_rows(item, blobs, attached), pictures)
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


# --- the store step ---------------------------------------------------------------------

def load_item(path):
    """One receipt file as the rest of this module takes it: identity, hash of its bytes, and what it declares."""
    declaration, identity, items = mail_delta.load_receipt(path)
    with folder.secure_open(path) as stream:
        raw = stream.read(mail_delta.MAX_RECEIPT + 1)
    mail_delta.require(len(raw) <= mail_delta.MAX_RECEIPT
                       and json.dumps(json.loads(raw), sort_keys=True) == json.dumps(declaration, sort_keys=True), "receipt_changed")
    return {"path": path, "identity": identity, "receipt_sha256": hashlib.sha256(raw).hexdigest(), "declaration": declaration,
            "items": items, "originals": tuple((entry["sha"], entry["size"]) for entry in items)}


def code_fingerprint(image_digest):
    """The runtime that a run row names: version, and one hash over the source files that decide what is saved."""
    from .intake import mail_wire, native_msg, native_receipt, rfc822_adapter, rfc822_inventory, wire_rfc822
    files = [Path(__file__), *(Path(module.__file__) for module in (
        mail_delta, folder, rfc822_adapter, rfc822_inventory, wire_rfc822, mail_wire, native_msg, native_receipt))]
    return {"version": __version__, "code_sha256": hid([(path.name, hashlib.sha256(path.read_bytes()).hexdigest()) for path in files]),
            "image_digest": image_digest, "image_verification": "caller_declared_not_host_verified"}


def preservation_profile(database, output, identity, *, binding_context=None):
    """(validator id, profile id) of the preserve stage. Names only: nothing is registered and no authority given."""
    binding = hid([str(database), str(output)] + ([] if binding_context is None else [binding_context]))
    return ("wp2-mail-cas-preserver-v3:" + binding,
            "wp2-mail-preserve:" + hid([binding, identity["runtime"]["version"], identity["config_sha256"]]))


def installed_preservation_runner(database, identity, validator, *, binding_context=None):
    """The stage runner of this run, with ``validator`` (a bound method of a store) as the check of the preserve stage.

    Only this start-up code fills the registry of installed validators, never a record or a command line.
    """
    owner = validator.__self__
    adapter_id, profile = preservation_profile(database, owner.output, identity, binding_context=binding_context)
    first = stages._INSTALLED_VALIDATORS.setdefault(adapter_id, validator).__self__
    mail_delta.require((first.database, first.output) == (database, owner.output), "wp1_installed_registry_binding_conflict")
    stages.configure_installed_profile(profile, engine_version=identity["runtime"]["version"],
                                       config_sha256=identity["config_sha256"], validators={"preserve": adapter_id})
    return stages.installed_runner(database, run_id=identity["run_id"], owner="runner-preserver", profile_id=profile)


def _parents_first(rows):
    """The rows in the order in which the ledger can take them: no row before the one it lies in."""
    ordered, seen = [], {None}
    while rows:
        ready = [row for row in rows if row[4] in seen]
        mail_delta.require(ready, "canonical_occurrence_conflict")
        ordered += ready
        seen.update(row[0] for row in ready)
        rows = [row for row in rows if row[0] not in seen]
    return ordered


def _save_code(code):
    """The word that a save has for a difference which the check found."""
    if code.startswith(("identity_original_scope", "identity_original_storage")):
        return "canonical_original_binding_conflict"
    if code in ("identity_message_id_mismatch", "identity_eml_changed", "identity_mail_row_changed", "identity_mail_row_unverifiable"):
        return "canonical_mail_identity_conflict"
    return "canonical_occurrence_conflict"


class Store:
    """Saves one message or one dropped document at a time, inside a run that the ledger knows.

    The caller holds the lock of the records root (``run.root_lock``). A ``mail_delta.Rejected`` carries a word that a
    report may show; any other error has none. ``installed_preservation=False`` is for tests: a message whose rows are
    saved and whose preserve stage never starts.
    """

    def __init__(self, mail_root, intake_output, database, *, installed_preservation=True):
        self.mail_root, self.output, self.database = Path(os.path.abspath(mail_root)), Path(intake_output), database
        self.installed_preservation = installed_preservation
        self.run_identity = self.stage_runner = None

    # ----- the run ------------------------------------------------------------------------
    @contextmanager
    def _transaction(self):
        with store.ledger(self.database) as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
                con.commit()
            except BaseException:
                con.rollback()
                raise

    @staticmethod
    def _run_row(con, identity):
        """(the run's binding, its row or None); a row that another run wrote under this id is refused."""
        runtime, proof = identity["runtime"], identity.get("export_proof", {})
        binding = {"run_id": identity["run_id"], "engine_version": runtime["version"], "image_digest": runtime["image_digest"],
                   "config_sha256": identity["config_sha256"], "code_sha256": runtime["code_sha256"],
                   "mode": identity.get("mode", "preparation"),
                   "coverage_cutoff": proof.get("cutoff") if proof.get("coverage_verified") is True else None,
                   "export_proof_sha256": proof.get("proof_sha256")}
        row = con.execute("SELECT * FROM runs WHERE run_id=?", (identity["run_id"],)).fetchone()
        mail_delta.require(row is None or row["kind"] == "records-runner" and json.loads(row["summary"]).get("runner_binding") == binding
                           and all(row[name] == binding[name] for name in ("engine_version", "image_digest", "config_sha256", "coverage_cutoff")),
                           "canonical_run_binding_conflict")
        return binding, row

    def start_run(self, identity):
        with self._transaction() as con:
            binding, row = self._run_row(con, identity)
            mail_delta.require(row is None or (row["status"], row["ended_at"]) == ("running", None), "canonical_run_binding_conflict")
            if row is None:
                con.execute("INSERT INTO runs(run_id,kind,started_at,engine_version,image_digest,config_sha256,coverage_cutoff,status,summary) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (binding["run_id"], "records-runner", datetime.now(timezone.utc).isoformat(), binding["engine_version"],
                             binding["image_digest"], binding["config_sha256"], binding["coverage_cutoff"], "running",
                             js({"runner_binding": binding, "image_verification": identity["runtime"]["image_verification"],
                                 "candidate": True, "account_provenance_status": "configured_namespace_unattested"})))
        self.run_identity, self.stage_runner = identity, None

    def _finalize(self, identity, status, summary):
        with self._transaction() as con:
            _, row = self._run_row(con, identity)
            if row is None:
                return "absent"
            prior = json.loads(row["summary"])
            if row["status"] != "running" or row["ended_at"] is not None:
                mail_delta.require(status == "interrupted" or (row["status"], prior.get("runner_summary")) == (status, summary),
                                   "canonical_finalization_conflict")
                return "already_finalized"
            prior.update(runner_summary=summary, runner_outcome=status)
            con.execute("UPDATE runs SET status=?,ended_at=?,summary=? WHERE run_id=?",
                        (status, datetime.now(timezone.utc).isoformat(), js(prior), identity["run_id"]))
            return "finalized"

    def finish_run(self, identity, status, summary):
        """The caller's own result; it says nothing about the mailbox or the machine."""
        mapped = {"slice_completed": "completed", "completed_with_gaps": "completed_with_gaps", "failed": "failed"}
        mail_delta.require(status in mapped, "canonical_final_status_invalid")
        outcome = self._finalize(identity, mapped[status], summary)
        mail_delta.require(outcome != "absent", "canonical_started_run_missing")
        return outcome

    def recover_run(self, identity):
        """Mark the run of a dead process as interrupted; only under the lock that the process held."""
        return self._finalize(identity, "interrupted", {"reason": "control_writer_recovered", "pipeline_complete": False})

    # ----- files --------------------------------------------------------------------------
    @contextmanager
    def _writer_lock(self):
        """``intake/writer.lock``, which the quarantine, repair and folder commands take too; private folders only."""
        old_umask, fd = os.umask(0o077), None
        try:
            try:
                root = self.mail_root
                mail_delta.require(root.resolve() == root and root.is_dir(), "unsafe_mail_root")
                mail_delta.private_path(self.output, directory=True)
                mail_delta.private_path(self.output / "blobs", directory=True)
                mail_delta.private_path(self.output / "intake.sqlite")
                fd = os.open(self.output / "writer.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                info = os.fstat(fd)
                mail_delta.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                                   "unsafe_writer_lock")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise mail_delta.Rejected("mail_delta_io_or_ledger_error") from None
            yield
        finally:
            if fd is not None:
                os.close(fd)
            os.umask(old_umask)

    def _store_files(self, item, saved):
        """Put the message and its attachments into the store; returns the positions of a plain receipt's attachments.

        The quarantine list is asked before anything is written. Then every file is copied from the export, hashed and
        compared with the message, and only a whole message gets its files into the store. Of a message that is ``saved``
        already they must be there: a missing one is not put back here, it is a finding.
        """
        root, out, made = self.mail_root, self.output, {}
        items = [dict(entry, resolved=mail_delta.source_path(root, entry["path"], out)) for entry in item["items"]]
        try:
            with closing(sqlite3.connect(out / "intake.sqlite", timeout=0)) as con:
                mail_delta.refuse_quarantined(con, root, items)
            for entry in items:
                mail_delta.stage_source(entry, root, out)
            items[0].update(native_root=root, native_output=PurePath(out))
            mail_delta.bind_parts(items, item["declaration"])
            try:
                for entry in items:
                    if saved:
                        mail_delta.require(verify_original_bytes(out / "blobs", entry["sha"], entry["size"]) is None, "existing_blob_invalid")
                    else:
                        mail_delta.seal_tracked(entry, out, made)
            except BaseException:
                mail_delta.cleanup_created_blobs(out, made)
                raise
        except (OSError, sqlite3.Error):
            raise mail_delta.Rejected("mail_delta_io_or_ledger_error") from None
        finally:
            for entry in items:
                if entry.get("tmp") is not None:
                    entry["tmp"].unlink(missing_ok=True)
        return None if "schema" in item["declaration"] else [(entry["mime"], entry["sha"]) for entry in items[1:]]

    def _keep_receipt(self, item):
        """Store a copy of the receipt under its hash; the export may be pruned later."""
        with folder.secure_open(item["path"]) as stream:
            raw = stream.read(mail_delta.MAX_RECEIPT + 1)
        mail_delta.require(hashlib.sha256(raw).hexdigest() == item["receipt_sha256"], "receipt_changed")
        destination = _receipt_copy(self.output / "blobs", item)
        destination.parent.mkdir(mode=0o700, exist_ok=True)
        mail_delta.private_path(destination.parent, directory=True)
        if not destination.exists():
            fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=destination.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, 0o400)
                with suppress(FileExistsError):
                    os.link(temporary, destination, follow_symlinks=False)
                directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                Path(temporary).unlink(missing_ok=True)
        with folder.secure_open(destination) as stream:
            if stream.read(mail_delta.MAX_RECEIPT + 1) != raw:
                raise ValueError("verification_receipt_conflict")

    # ----- rows ---------------------------------------------------------------------------
    def _require_live_run(self, con):
        """Refuse to write rows for a run that is not open; the time that all rows of this transaction get."""
        mail_delta.require(self.run_identity is not None, "canonical_run_identity_missing")
        run = con.execute("SELECT status,ended_at FROM runs WHERE run_id=?", (self.run_identity["run_id"],)).fetchone()
        mail_delta.require(run is not None and tuple(run) == ("running", None), "canonical_enrollment_run_not_live")
        return datetime.now(timezone.utc).isoformat()

    def _add(self, con, row, size, mime, method, provenance, stamp, *, declared=False):
        """Insert one occurrence, and its original with all its stages if the ledger does not know it.

        ``declared``: the ledger knows the original only from an old import, without a copy; the caller settles that.
        """
        row_id, sha, kind, source, parent, evidence = row
        blobs = self.output / "blobs"
        mail_delta.require(declared or binding_conflict(con, blobs, sha, size) is None, "canonical_original_binding_conflict")
        if not effective_original(con, sha):
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (sha, size, mime, stamp, "original", "in_scope", str(blobs / sha), "captured", None, js(provenance)))
            for stage in store.STAGES:
                con.execute("INSERT INTO stage_state VALUES(?,?,'pending',NULL,?,?,?,?)",
                            (sha, stage, "runner", stamp, self.run_identity["run_id"], "domain validation pending"))
        if not con.execute("SELECT 1 FROM occurrences WHERE id=?", (row_id,)).fetchone():
            con.execute("INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)", (row_id, sha, kind, source, parent, stamp, method, js(evidence)))

    def save(self, item):
        """Save one message, an item of ``load_item``, with everything in it. True if its rows were there already.

        In the transaction a message that the ledger does not know gets its rows; then ``check`` must find exactly this
        message, whether its rows are a moment old or from a run that was stopped. Otherwise nothing is written.
        """
        identity, receipt, blobs = item["identity"], item["declaration"], self.output / "blobs"
        with self._writer_lock():
            with store.ledger(self.database, readonly=True) as con:
                saved = bool(mail_messages(con, identity))
            attached = self._store_files(item, saved)
            self._keep_receipt(item)
            message, rows, sizes = stored_mail_row(blobs, identity, receipt), mail_rows(item, blobs, attached), dict(item["originals"])
            mimes = {entry["part"]: "message/rfc822" for entry in item["items"][1:] if entry["kind"] == "eml"}
            mimes[None] = "application/vnd.ms-outlook" if receipt["original_eml"].get("format") == "msg" else "message/rfc822"
            with self._transaction() as con:
                stamp = self._require_live_run(con)
                mails = mail_messages(con, identity)
                pictures = declared_pictures(con, blobs, item)
                if not mails:
                    for *row, evidence in _parents_first(rows):
                        self._add(con, (*row, {**evidence, "export_receipt_path": str(Path(item["path"]).absolute())}), sizes[row[1]],
                                  mimes.get(json.loads(row[3])["mime_path"]), "verified_mail_export",
                                  {"method": "verified_export_receipt", "receipt_sha256": item["receipt_sha256"]}, stamp,
                                  declared=row[1] in pictures)
                    con.execute("INSERT INTO mail_messages VALUES(?,?,?,?,?,?,?,?,?,?)", message)
                    mails = mail_messages(con, identity)
                code = check(con, blobs, item, mails, named_occurrences(con, {identity}).get(identity, []), attached)
                if code:
                    raise mail_delta.Rejected(_save_code(code))
        for sha in sorted(set(sizes) - pictures):
            self._preserve(sha, item["receipt_sha256"], "CAS hash/length and canonical mail occurrence verified")
        return saved

    def save_document(self, path, manifest, entry):
        """Save one document of a drop folder. True if its row was there already.

        An original that an old import only declared, without a copy, is settled by the document's own receipt; the
        import row stays as it is. The quarantine list is asked before anything is written, for a saved document too: a file
        that was moved away must not come back. The quarantine command takes the lock of the records root, which the caller
        holds, so the list cannot grow before the rows are there.
        """
        drop = Path(path).absolute()
        with closing(sqlite3.connect(self.output / "intake.sqlite")) as con:
            mail_delta.refuse_quarantined(con, drop, [{"sha": entry["sha256"], "resolved": drop / entry["name"]}])
        receipt, receipt_sha, receipt_path = document_drop.capture(self.output, path, manifest, entry)
        row, mime = document_drop.occurrence_row(receipt, receipt_sha, receipt_path)
        row_id, sha, kind, source, parent, evidence = row
        with self._transaction() as con:
            stamp = self._require_live_run(con)
            original = effective_original(con, sha)
            declared = bool(original) and original["role"] == original["scope"] == "unresolved" \
                and original["storage_path"] is None and original["bytes"] == receipt["bytes"]
            prior = con.execute("SELECT original_sha256,kind,source_ref,parent_occurrence_id,acquisition_method,evidence "
                                "FROM occurrences WHERE id=?", (row_id,)).fetchone()
            mail_delta.require(prior is None or tuple(prior) == (sha, kind, source, parent, "verified_local_document_drop", js(evidence)),
                               "canonical_document_identity_conflict")
            self._add(con, row, receipt["bytes"], mime, "verified_local_document_drop",
                      {"method": "verified_local_document_drop", "receipt_sha256": receipt_sha}, stamp, declared=declared)
            if declared:
                append_document(con, subject=sha, capture_receipt_sha256=receipt_sha, capture_occurrence_id=row_id,
                                storage_path=str(self.output / "blobs" / sha))
        self._preserve(sha, receipt_sha, "Exact CAS bytes and local acquisition receipt verified")
        return prior is not None

    # ----- the preserve stage -------------------------------------------------------------
    def _registered_evidence(self, con, original):
        """What the preserve stage of this original was given, as its validator wants it, or None."""
        row = con.execute("SELECT a.payload FROM stage_content h JOIN stage_artifacts a ON a.sha256=h.content_sha256 "
                          "WHERE h.subject_sha256=? AND h.stage='preserve' ORDER BY h.revision DESC LIMIT 1", (original["sha256"],)).fetchone()
        if row is None:
            return None
        kind, evidence = stages._preservation_content(con, original, bytes(row[0]))
        return {"receipt": {"subject_sha256": original["sha256"], "stage": "preserve"}, "content": bytes(row[0]),
                "content_kind": kind, "preservation_evidence": evidence}

    def _preserve(self, sha, receipt_sha, rationale):
        """Bring the preserve stage of one original to ``done``, or check again what it was accepted on.

        Evidence that a stopped run registered is used as it stands: the stage takes no second one.
        """
        if self.stage_runner is None:
            mail_delta.require(self.installed_preservation, "wp1_installed_preservation_adapter_missing")
            self.stage_runner = installed_preservation_runner(self.database, self.run_identity, self._validator)
        size = folder.verify_blob(sha, self.output)["bytes"]
        with store.ledger(self.database, readonly=True) as con:
            original = effective_original(con, sha)
            state = con.execute("SELECT status FROM stage_state WHERE original_sha256=? AND stage='preserve'", (sha,)).fetchone()
            registered = self._registered_evidence(con, original)
            acquired = con.execute("SELECT id,acquired_at FROM occurrences WHERE original_sha256=? AND acquisition_method IN "
                                   "('verified_mail_export','verified_local_document_drop','verified_local_capture') "
                                   "ORDER BY id LIMIT 1025", (sha,)).fetchall()
        mail_delta.require(len(acquired) <= 1024, "integration_adapter_unavailable")  # the word reports have for it
        if state is not None and state["status"] == "done":
            if registered is None or not self._validator(registered):
                raise ValueError("preservation_replay_domain_failed")
            return
        evidence = registered and registered["preservation_evidence"]
        if not evidence:
            evidence = {"schema": "preservation-evidence-v1", "original_sha256": sha, "byte_length": size,
                        "storage_ref": str(self.output / "blobs" / sha), "verification_receipt_sha256": receipt_sha,
                        "occurrence_ids": [row["id"] for row in acquired]}
            if original.get("resolution_sha256"):
                evidence["resolution_sha256"] = original["resolution_sha256"]
        content = self.stage_runner.set_preservation_evidence(sha, evidence, author_id="runner-preserver", tier="A")
        claim = self.stage_runner.claim(sha, "preserve", ttl_seconds=300)
        packet = {"schema": "ledger-stage-receipt-v1", "subject_sha256": sha, "stage": "preserve", "content_sha256": content["content_sha256"],
                  "author_id": "runner-preserver", "tier": "A", "reviewer_id": "runner-preserver", "role": "preserver", "verdict": "pass",
                  "coverage": {"denominator": {"kind": "bytes", "total": size}, "covered": size, "scope": "selected"},
                  "locators": ["cas:" + sha], "rationale": rationale, "model_or_tool": "runner-cas-preserver-v3",
                  # An old declaration may lack its time; the first occurrence has one that is the same on every try.
                  "created_at_tz": original["first_seen_at"] or acquired[0]["acquired_at"], "input_hashes": {"original": sha}}
        self.stage_runner.promote(sha, "preserve", json.dumps(packet, sort_keys=True).encode(), claim_id=claim["claim_id"])

    @staticmethod
    def _accepted_before(con, subject, content):
        """True when the preserve stage was accepted on exactly this content by an installed validator.

        Then its ``storage_ref`` may name the place where the store was at that time. Nothing else is taken on trust.
        """
        row = con.execute("SELECT a.payload FROM stage_state s "
                          "JOIN stage_transitions t ON t.receipt_sha256=s.receipt_sha256 AND t.subject_sha256=s.original_sha256 AND t.stage=s.stage "
                          "JOIN stage_content h ON h.subject_sha256=t.subject_sha256 AND h.stage=t.stage AND h.revision=t.revision "
                          "JOIN stage_artifacts a ON a.sha256=h.content_sha256 "
                          "JOIN stage_validation_authority v ON v.receipt_sha256=t.receipt_sha256 "
                          "WHERE s.original_sha256=? AND s.stage='preserve' AND s.status='done' "
                          "AND t.status='done' AND v.test_only=0 AND h.content_sha256=?",
                          (subject, hashlib.sha256(content).hexdigest())).fetchone()
        return row is not None and bytes(row[0]) == content

    def _mail_receipts(self, con, rows):
        """The receipt hashes of these mail occurrences. ValueError unless each is as its message says and all files of that message are whole.

        Everything is read from the store: the copy of the receipt, the message and its attachments, never the export.
        The other rows of the message are not asked here: a fault in them must not stop other mail with the same file.
        """
        blobs, items = self.output / "blobs", {}
        for row in rows:
            source, evidence = json.loads(row["source_ref"]), json.loads(row["evidence"])
            path = self.output / "verification-receipts" / evidence["receipt_sha256"]
            identity = (source["account"], source["folder"], str(source["uidvalidity"]), str(source["uid"]))
            item, held = items.get(identity) or (load_item(path), [])
            mail_delta.require(evidence["verification_receipt_path"] == str(path) and item["identity"] == identity
                               and item["receipt_sha256"] == evidence["receipt_sha256"], "canonical_occurrence_conflict")
            items[identity] = item, [*held, row]
        for item, held in items.values():
            attached = None if "schema" in item["declaration"] else _positions(item, blobs)
            mail_delta.require("schema" in item["declaration"] or attached is not None, "canonical_occurrence_conflict")
            evidence = {row["id"]: _strict_evidence(row["evidence"]) for row in held}
            wanted = [row for row in mail_rows(item, blobs, attached) if row[0] in evidence]
            mail_delta.require(_row_difference(con, blobs, item, held, evidence, wanted, declared_pictures(con, blobs, item)) is None
                               and not any(verify_original_bytes(blobs, *entry) for entry in item["originals"]), "canonical_occurrence_conflict")
        return {item["receipt_sha256"] for item, _ in items.values()}

    def _validator(self, context):
        """Asked by ``ledger.stages.promote`` before it accepts the preserve stage: do bytes, rows and receipts hold?"""
        packet, envelope = context["receipt"], context.get("preservation_evidence")
        subject, expected = packet["subject_sha256"], str(self.output / "blobs" / packet["subject_sha256"])
        if packet["stage"] != "preserve":
            return False
        try:
            with store.ledger(self.database, readonly=True) as con:
                original = effective_original(con, subject)
                rows = con.execute("SELECT * FROM occurrences WHERE original_sha256=? LIMIT 1025", (subject,)).fetchall()
                validate_declarations(con, subject)
                if not original or original["storage_path"] != expected or not 1 <= len(rows) <= 1024:
                    return False
                if verify_original_bytes(self.output / "blobs", subject, original["bytes"]):
                    return False
                if context.get("content_kind") == "preservation_evidence":
                    if (not isinstance(envelope, dict) or envelope.get("original_sha256") != subject
                            or envelope.get("byte_length") != original["bytes"]
                            or envelope.get("resolution_sha256") != original.get("resolution_sha256")):
                        return False
                    if envelope.get("storage_ref") != expected and (
                            json.loads(context["content"]) != envelope or not self._accepted_before(con, subject, context["content"])):
                        return False
                    bound = envelope.get("occurrence_ids")
                    if (not isinstance(bound, list) or not bound or any(not isinstance(value, str) for value in bound)
                            or len(set(bound)) != len(bound) or not set(bound) <= {row["id"] for row in rows}):
                        return False
                    rows = [row for row in rows if row["id"] in bound]
                elif hashlib.sha256(context["content"]).hexdigest() != subject or len(context["content"]) != original["bytes"]:
                    return False
                receipts, mailed = set(), []
                for row in rows:
                    method = row["acquisition_method"]
                    if method.startswith("captured_legacy_"):  # a declaration, never evidence of the bytes
                        if envelope is not None:
                            return False
                    elif (row["kind"], method) == ("local", "verified_local_capture"):
                        from .intake.local_capture import verify_occurrence
                        receipts.add(verify_occurrence(row, self.output, subject))
                    elif (row["kind"], method) == ("local", "verified_local_document_drop"):
                        receipts.add(document_drop.verify_local_occurrence(row, self.output, subject)[0])
                    elif row["kind"] in ("mail", "attachment") and method == "verified_mail_export":
                        mailed.append(row)
                    else:
                        return False
                receipts |= self._mail_receipts(con, mailed)
            return bool(receipts) and (envelope is None or envelope["verification_receipt_sha256"] in receipts)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, sqlite3.Error):
            return False
