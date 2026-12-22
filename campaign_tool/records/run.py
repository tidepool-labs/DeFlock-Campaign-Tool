"""The private records root, its writer lock, and the pipeline object that the extract step
(``native_extract``) and the catalog step (``catalog_new``) of the daily run drive.

Nothing here publishes, sends, or contacts a provider.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid

from campaign_tool import __version__
from campaign_tool.law import load_package
from . import extraction_routes
from . import stage_adapters
from .catalog_stage import catalog_run_factory
from .extraction_ledger import ExtractionLedgerAdapter
from .extraction_validation import ExtractionStageAdapter, install_extraction_validator
from .intake import eml_export, folder as intake_folder
from .ledger import stages, store
from .runner.canonical_mail import CanonicalMailBackend
from .runner.contracts import Folder

ENGINE = "records-run-v1"
OWNER = "records-run"
MAX_UNITS_PER_RECORD = 2000
DOC_TYPE_HINTS = (("policy", "policy"), ("agreement", "contract"), ("contract", "contract"),
                  ("invoice", "invoice"), ("audit", "audit"), ("retention", "retention-setting"),
                  ("denial", "denial-or-extension"), ("extension", "denial-or-extension"))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def now():
    return datetime.now(timezone.utc).isoformat()


# Formats named from the bytes of an original that has no usable file name (a portal download is kept under its digest).
UNNAMED_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"),
                       (b"II*\x00", "tif"), (b"MM\x00*", "tif"))


def sniff_unnamed(head):
    """'png', 'jpg', 'gif', 'tif', 'webp', 'txt' or None from the first 16 KiB of a file with no usable name.

    Text is UTF-8 without NUL bytes and is always 'txt' (extracted line by line), never 'csv': the strict CSV
    extraction maps every row to the header, which a guess from the first 16 KiB cannot vouch for. A 16 KiB head may
    end inside a character; that is ignored."""
    for magic, form in UNNAMED_IMAGE_MAGIC:
        if head.startswith(magic):
            return form
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if not head.strip() or b"\x00" in head:
        return None
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as error:
        if len(head) < 16384 or error.reason != "unexpected end of data":
            return None
    return "txt"


_LOCKED_ROOTS = ContextVar("records_locked_roots", default=())
# A ledger may hold this table; the backup profile (recovery/records_profile.py) reviews its statements.
REVISIONS_SQL = (
    "CREATE TABLE IF NOT EXISTS proposal_revisions("
    "revision_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL REFERENCES proposals(id),"
    "public_content_sha256 TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,"
    "privacy_receipt_sha256 TEXT, independent_receipt_sha256 TEXT,"
    "public_content BLOB NOT NULL, manifest_content BLOB NOT NULL,"
    "state TEXT NOT NULL CHECK(state IN ('pending','complete','superseded')))",
    "CREATE TRIGGER IF NOT EXISTS proposal_revision_immutable BEFORE UPDATE OF "
    "revision_id,proposal_id,public_content_sha256,manifest_sha256,privacy_receipt_sha256,"
    "independent_receipt_sha256,public_content,manifest_content ON proposal_revisions "
    "BEGIN SELECT RAISE(ABORT,'proposal revision is immutable'); END",
    "CREATE TRIGGER IF NOT EXISTS proposal_revision_no_delete BEFORE DELETE ON proposal_revisions "
    "BEGIN SELECT RAISE(ABORT,'proposal revision is immutable'); END",
    "CREATE TRIGGER IF NOT EXISTS proposal_revision_no_replace BEFORE INSERT ON proposal_revisions "
    "WHEN EXISTS(SELECT 1 FROM proposal_revisions WHERE revision_id=NEW.revision_id) "
    "BEGIN SELECT RAISE(ABORT,'proposal revision is immutable'); END",
)


def require_root_lock(root):
    if str(Path(root).resolve()) not in _LOCKED_ROOTS.get():
        raise RunError("context_root_lock_required")


class RunError(RuntimeError):
    pass


@contextmanager
def root_lock(root):
    """Exclusive, non-blocking writer lock on ``<root>/run.lock``: one intake owner per root.

    A second writer on the same root fails at once with ``root_locked``
    instead of racing the first one for stage leases.
    """
    path = Path(root) / "run.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunError("root_locked") from None
        token = _LOCKED_ROOTS.set((*_LOCKED_ROOTS.get(), str(Path(root).resolve())))
        try:
            yield
        finally:
            _LOCKED_ROOTS.reset(token)
    finally:
        os.close(fd)


class Root:
    """Private records root layout. Every directory is owner-only."""

    DIRS = ("mail", "intake", "intake/blobs", "artifacts", "artifacts/evidence", "extract", "ocr",
            "proposals", "proposals/public", "proposals/private", "outbox", "runs")

    def __init__(self, path):
        self.path = Path(os.path.abspath(path))
        if any(parent.is_symlink() for parent in (self.path, *self.path.parents)):
            raise RunError("symlink_root")

    def prepare(self):
        os.umask(0o077)
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path, 0o700)
        for name in self.DIRS:
            (self.path / name).mkdir(mode=0o700, exist_ok=True)
        # First-run initialisation happens under the root lock so two simultaneous
        # first runs cannot race the ledger's atomic link-into-place.
        with root_lock(self.path):
            if not self.ledger.exists():
                store.initialize(self.ledger)
            if not self.intake_db.exists():
                con = sqlite3.connect(self.intake_db)
                try:
                    con.executescript(intake_folder.SCHEMA)
                    con.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)",
                                ("baseline", intake_folder.now(), intake_folder.now(), "inventory", "complete", "{}"))
                    con.execute("INSERT INTO meta VALUES('inventory_run','baseline')")
                    con.commit()
                finally:
                    con.close()
            os.chmod(self.intake_db, 0o600)
        return self

    @property
    def ledger(self):
        return self.path / "ledger.sqlite"

    @property
    def intake(self):
        return self.path / "intake"

    @property
    def intake_db(self):
        return self.intake / "intake.sqlite"

    def sub(self, name):
        return self.path / name


class Pipeline:
    # Per-child OCR limits (None: the parse timeout, as before) and the per-document wall-clock
    # budget (None: no budget). The records run extract stage sets the budget per document
    # (native_extract.extract_one); see extraction_routes.extract. Class defaults keep
    # partially constructed pipelines (tests, subclasses) on the unbudgeted path.
    ocr_page_timeout = ocr_vision_timeout = document_budget = None

    def __init__(self, root, *, jurisdiction="us-ca", account="local", model=None, challenge=None,
                 redaction_allowlist=(), redaction_denylist=(), event_date=None,
                 ocr_tools=None, ocr_tool_signature=None, extraction_timeout=180, native_workbook_policy=None,
                 ocr_vision=None, ocr_page_timeout=None, ocr_vision_timeout=None, run_id=None):
        self.root = Root(root).prepare()
        self.jurisdiction, self.account = jurisdiction, account
        self.model, self.challenge = model, challenge
        self.allowlist, self.denylist = tuple(redaction_allowlist), tuple(redaction_denylist)
        self.event_date = event_date
        self.ocr_tools, self.ocr_tool_signature = ocr_tools, ocr_tool_signature
        if ocr_vision is not None and not ocr_tools:
            raise ValueError("ocr_vision_requires_ocr_tools")
        self.ocr_vision = ocr_vision
        self.extraction_timeout = extraction_timeout
        self.ocr_page_timeout, self.ocr_vision_timeout = ocr_page_timeout, ocr_vision_timeout
        self.native_workbook_policy = native_workbook_policy
        self.package = load_package(jurisdiction)
        self.config = {"engine": ENGINE, "version": __version__, "jurisdiction": jurisdiction,
                       "law_package_sha256": sha(encoded(self.package)),
                       "event_date_declaration": event_date.isoformat() if event_date else None,
                       "detector_code_sha256": store.file_hash(__import__("campaign_tool.digest.detectors", fromlist=[""]).__file__),
                       "prompt_code_sha256": store.file_hash(__import__("campaign_tool.digest.model", fromlist=[""]).__file__),
                       "model_id": model.model_id if model else None,
                       "challenge_model_id": challenge.model.model_id if challenge else None,
                       "ocr": bool(ocr_tools)}
        if ocr_vision is not None:
            self.config["ocr_vision"] = {key: ocr_vision[key] for key in ("engine", "model", "signature")}
        if native_workbook_policy is not None:
            from .workbook_policy import NativeWorkbookPolicy
            if type(native_workbook_policy) is not NativeWorkbookPolicy:
                raise ValueError("trusted_workbook_policy_required")
            self.config["native_workbook_policy"] = native_workbook_policy.binding
        self.config_sha256 = sha(encoded(self.config))
        # ``run_id`` binds the stage runner to an orchestrator report run (catalog_new only);
        # every other caller keeps a fresh private stage-runner id.
        if run_id is not None and (not isinstance(run_id, str)
                                   or re.fullmatch(r"run_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}", run_id) is None):
            raise RunError("invalid_run_id")
        self.run_id = run_id or "run-" + uuid.uuid4().hex
        self._stage = None

    # ----- intake -------------------------------------------------------------------------
    def _identity(self):
        return {"run_id": "mail-" + self.run_id, "config_sha256": self.config_sha256, "mode": "preparation",
                "runtime": {"version": ENGINE + "/" + __version__, "image_digest": "local:" + sys.platform,
                            "code_sha256": sha(Path(__file__).read_bytes()),
                            "image_verification": {"state": "local_process_unverified"}}}

    def ingest_inbox(self, inbox):
        """Export every ``*.eml`` under ``inbox`` and preserve it through the canonical mail backend."""
        inbox = Path(inbox)
        files = sorted(p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in {".eml", ".msg"}) if inbox.is_dir() else []
        backend = CanonicalMailBackend(self.root.sub("mail"), self.root.intake, self.root.ledger)
        identity = self._identity()
        backend.start_run(identity)
        preserved, replayed, failures = [], [], []
        try:
            for path in files:
                try:
                    # The read is inside the guard: a file that cannot be opened (a symbolic link, a file removed
                    # or made unreadable after the listing) is one recorded failure, not the end of the run.
                    with intake_folder.secure_open(path) as stream:
                        raw = stream.read(64*1024**2 + 1)
                    uid = eml_export.local_uid(sha(raw))
                    receipt = eml_export.export_message(raw, mail_root=self.root.sub("mail"), account=self.account,
                                                        mailbox="inbox", uidvalidity=1, uid=uid,
                                                        original_format=path.suffix.lower()[1:])
                    seen = self._query("SELECT count(*) AS n FROM mail_messages WHERE account=? AND folder='inbox' "
                                       "AND uidvalidity=1 AND uid=?", (self.account, uid))[0]["n"]
                    result = backend.preserve(receipt, self.account, Folder("inbox", 1), uid)
                    entry = {"file": path.name, "eml_sha256": result.eml_sha256, "documents": list(result.documents)}
                    (replayed if seen else preserved).append(entry)
                except Exception as error:  # one bad message never stops the run
                    failures.append({"file": path.name, "error": type(error).__name__, "detail": "fetch_or_preserve_failed"})
            status = "slice_completed" if not failures else "completed_with_gaps"
            backend.finish_run(identity, status, {"messages": len(files), "preserved": len(preserved),
                                                 "replayed": len(replayed), "failures": len(failures)})
        except BaseException:
            backend.finish_run(identity, "failed", {"messages": len(files), "preserved": len(preserved)})
            raise
        return {"messages": len(files), "preserved": preserved, "replayed": replayed, "failures": failures}

    # ----- stage runner ------------------------------------------------------------------
    def _open_stage_run(self):
        if self._stage is not None:
            return self._stage
        database = self.root.ledger
        with store.ledger(database) as con:
            con.execute("INSERT INTO runs(run_id,kind,started_at,engine_version,image_digest,config_sha256,status,summary) "
                        "VALUES(?,?,?,?,?,?,?,?)", (self.run_id, "stage-runner", now(), ENGINE, "local",
                                                   self.config_sha256, "running", "{}"))
            con.commit()
        artifacts = self.root.sub("artifacts")
        evidence, blobs = artifacts / "evidence", self.root.intake / "blobs"
        validators = {"extract": install_extraction_validator(database=database, evidence_root=evidence, original_root=blobs, native_workbook_policy=self.native_workbook_policy)}
        validators.update(stage_adapters.install_validators(database))
        profile = "records-run:" + sha(encoded({"db": str(database), "config": self.config_sha256}))[:32]
        catalog = catalog_run_factory(database, artifacts, run_id=self.run_id, owner=OWNER, profile_id=profile,
                                      engine_version=ENGINE, config_sha256=self.config_sha256,
                                      additional_adapters=validators)
        extraction = ExtractionStageAdapter(database=database, evidence_root=evidence, original_root=blobs,
                                            run_id=self.run_id, owner=OWNER, profile_id=profile, native_workbook_policy=self.native_workbook_policy)
        enrollment = ExtractionLedgerAdapter(database=database, evidence_root=evidence)
        self._stage = {"catalog": catalog, "runner": catalog.runner, "extraction": extraction,
                       "enrollment": enrollment, "profile": profile}
        return self._stage

    def _close_stage_run(self, summary):
        if self._stage is None:
            return
        with store.ledger(self.root.ledger) as con:
            con.execute("UPDATE runs SET status=?,ended_at=?,summary=? WHERE run_id=?",
                        ("completed", now(), json.dumps(summary, sort_keys=True), self.run_id))
            con.commit()

    def _query(self, sql, values=()):
        with store.ledger(self.root.ledger, readonly=True) as con:
            return [dict(row) for row in con.execute(sql, values)]

    def _states(self, subject):
        return stage_adapters.current_states(self.root.ledger, subject)

    def _alert(self, key, *, owner):
        """Keyed, deduplicated alert in the ledger: one row per key, counted on repeat."""
        stamp = now()
        with store.ledger(self.root.ledger) as con:
            con.execute("INSERT INTO alerts(id,key,first_seen,last_seen,count,owner,state) VALUES(?,?,?,?,1,?,'open') "
                        "ON CONFLICT(key) DO UPDATE SET last_seen=excluded.last_seen,count=alerts.count+1,state='open'",
                        (sha(key.encode())[:32], key, stamp, stamp, owner))
            con.commit()

    def _resolve_alert(self, key):
        """Mark one open keyed alert resolved (a later repeat reopens it via ``_alert``)."""
        with store.ledger(self.root.ledger) as con:
            con.execute("UPDATE alerts SET state='resolved',last_seen=? WHERE key=? AND state='open'", (now(), key))
            con.commit()

    # ----- helpers ---------------------------------------------------------------------
    def _original(self, subject):
        with store.ledger(self.root.ledger,readonly=True) as con:
            original = store.effective_original(con,subject)
        if original is None:
            raise RunError("original_missing")
        return original

    def _form(self, subject, original):
        from .ledger.occurrence_classification import validate_declarations
        with store.ledger(self.root.ledger, readonly=True) as con:
            validate_declarations(con, subject)
        if original.get("mime_detected") == "application/vnd.ms-outlook":
            return "msg"
        if original.get("mime_detected") == "message/rfc822":
            return "eml"
        for occurrence in self._query("SELECT * FROM occurrences WHERE original_sha256=?", (subject,)):
            evidence = json.loads(occurrence["evidence"])
            if occurrence["kind"] == "local":
                method = occurrence["acquisition_method"]
                if method.startswith("captured_legacy_"):
                    continue  # A captured declaration is not a document-drop receipt.
                if method == "verified_local_document_drop":
                    from .intake.document_drop import verify_local_occurrence
                    return verify_local_occurrence(occurrence, self.root.intake, subject)[1]
                if method == "verified_local_capture":
                    from .intake.local_capture import verify_occurrence
                    verify_occurrence(occurrence, self.root.intake, subject)
                    name = json.loads(occurrence["source_ref"])["path"]
                    with intake_folder.secure_open(original["storage_path"]) as source:
                        head = source.read(16384)
                    return intake_folder.fmt(name, head, original["storage_path"])
                raise RunError("local_acquisition_method_unsupported")
            receipt = evidence.get("export_receipt_path")
            if receipt and Path(receipt).exists():
                if (Path(receipt).parent.parent / "objects").is_dir():
                    forms = eml_export.attachment_forms(Path(receipt))
                else:
                    # Pre-T4 identities bind export_receipt_path to the intake verification
                    # copy of the receipt, so its objects are not beside it. Name the format
                    # from the receipt entry and the canonical original's (same) bytes.
                    with intake_folder.secure_open(original["storage_path"]) as source:
                        head = source.read(16384)
                    forms = eml_export.attachment_forms(Path(receipt), heads={subject: head})
                if subject in forms:
                    return forms[subject]
        with intake_folder.secure_open(original["storage_path"]) as source:
            head = source.read(16384)
        form = intake_folder.fmt(original["storage_path"], head)
        # No occurrence names this original (a portal download is stored under its digest): name images and text from
        # their bytes rather than 'unknown', which extraction can never decode.
        return (sniff_unnamed(head) or form) if form == "unknown" else form

    def _unit_view(self, subject):
        from .runner_coverage import unit_view
        return unit_view(self, subject, MAX_UNITS_PER_RECORD)

    def _headers(self, subject):
        rows = self._query("SELECT headers FROM mail_messages WHERE eml_sha256=?", (subject,))
        if not rows:
            parent = self._query("SELECT m.headers FROM occurrences o JOIN occurrences p ON o.parent_occurrence_id=p.id "
                                 "JOIN mail_messages m ON m.id=p.id WHERE o.original_sha256=?", (subject,))
            rows = parent
        if not rows:
            return {}
        fields = json.loads(rows[0]["headers"]).get("fields", [])
        return {name.lower(): value for name, value in fields}

    # ----- stages ----------------------------------------------------------------------
    def stage_extract(self, subject, stage):
        original = self._original(subject)
        form = self._form(subject, original)
        ocr_root = self.root.sub("ocr") if self.ocr_tools else None
        result = extraction_routes.extract(original["storage_path"], subject, self.root.sub("extract"), form=form,
                                           timeout=self.extraction_timeout, ocr_output_root=ocr_root,
                                           ocr_tools=self.ocr_tools, tool_signature=self.ocr_tool_signature,
                                           ocr_vision=self.ocr_vision, document_budget=self.document_budget,
                                           ocr_page_timeout=self.ocr_page_timeout,
                                           ocr_vision_timeout=self.ocr_vision_timeout)
        receipt = Path(result["run_path"]) / "extraction.json"
        codes = [i.get("code", "?") for i in result.get("issues", [])]
        # The per-document budget ran out during OCR (extraction_timeout with page progress):
        # carried to the caller; it is no failure attempt when pages progressed (see below).
        progress = next((i for i in result.get("issues", []) if i.get("code") == "extraction_timeout"
                         and type(i.get("ocr_pages_done")) is int), None)
        # A plain workbook is "partial" by construction (the reader hold below). It may go on to
        # enrollment only when trusted startup loaded the native workbook policy; the installed
        # extraction check then qualifies it under that policy or refuses it. Nothing is waived here.
        workbook = (form == "xlsx" and self.native_workbook_policy is not None and result["status"] == "partial"
                    and codes == ["workbook_cached_values_and_objects_not_reviewed"] and not result.get("ocr_receipts"))
        if result["status"] != "complete" and not workbook and not (result["status"] == "partial" and result.get("ocr_receipts")):
            # Not acceptable yet (no decoder, a parser failure on a damaged file, timeout, or
            # image-only pages with no OCR runtime). Record a keyed alert so the gap is visible
            # in ``status``; nothing is faked and nothing unacceptable is enrolled.
            reason = "extraction_" + result["status"] + ":" + ",".join(codes)
            blocked = {"status": "blocked", "reason": reason}
            if progress is not None:
                blocked.update(ocr_pages_done=progress["ocr_pages_done"],
                               ocr_pages_pending=list(progress.get("ocr_pages_pending") or []))
            if progress is None or progress["ocr_pages_done"] < 1:
                # Page progress under the budget is no failed attempt: no counted alert, so the
                # document is retried next run and reuses the page receipts already published.
                self._alert("extract:" + subject + ":" + ",".join(sorted(set(codes))), owner="runtime")
            return blocked
        enrolled = stage["enrollment"].enroll(original_path=Path(original["storage_path"]), receipt_path=receipt,
                                              receipt_sha256=result["receipt_sha256"])
        accepted = stage["extraction"].accept(enrolled["import_id"])
        return {"status": accepted.get("status"), "import_id": enrolled["import_id"], "form": form,
                "units": enrolled.get("units")}

    def stage_catalog(self, subject, stage):
        units = [u for u in self._unit_view(subject)[0] if u["text"].strip()]
        if not units:
            # A card needs evidence, so an empty record cannot be cataloged.
            return {"status": "blocked", "reason": "no_text_units"}
        headers = self._headers(subject)
        original = self._original(subject)
        is_mail = original.get("mime_detected") == "message/rfc822"
        first = next((u for u in units if u["unit_type"] == "email_body"), units[0])
        quote = first["text"].strip()[:400]
        type_match = None if is_mail else next(
            ((u, match.start(), kind) for key, kind in DOC_TYPE_HINTS for u in units[:50]
             if (match := re.search(re.escape(key), u["text"], flags=re.IGNORECASE | re.ASCII))), None)
        doc_type = "correspondence" if is_mail else type_match[2] if type_match else "other"
        title = headers.get("subject") if is_mail else None
        title_unit = next((u for u in units if title and title in u["text"]), None)
        if title_unit is None:
            title = quote.splitlines()[0][:120] if quote else None
            title_unit = first
        event = None  # Source-date adapter unavailable; never copy a mail date.
        metadata = {"title": title, "doc_type": doc_type, "summary": quote[:300] or None,
                    "date_from": event, "date_to": event}
        metadata = {k: v for k, v in metadata.items() if v not in (None, "")}
        field_units = {"title": title_unit, "summary": first,
                       "doc_type": type_match[0] if type_match else first}
        field_support = {k: [field_units[k]["unit_id"]] for k in metadata}
        supports = {}
        for field in ("summary", "title", "doc_type"):
            if field not in metadata:
                continue
            unit = field_units[field]
            if field == "doc_type" and not type_match and unit["unit_id"] in supports:
                continue
            text = unit["text"]
            # Keep an exact source substring near the evidence used for this
            # field, including type hints beyond the first display excerpt.
            start = type_match[1] if field == "doc_type" and type_match else (
                text.find(title) if field == "title" else 0)
            supports[unit["unit_id"]] = {
                "unit_id": unit["unit_id"], "source_sha256": subject,
                "locator": unit["locator_text"], "artifact_sha256": unit["artifact_sha256"],
                "quote": text[max(0, start):max(0, start) + 400]}
        metadata["evidence"] = [{"source_sha256": subject, "locator": p["locator"]}
                                for p in supports.values()]
        card = {"schema": "catalog-card-evidence-v1", "subject_sha256": subject, "metadata": metadata,
                "supports": list(supports.values()), "field_support": field_support}
        path = self.root.sub("artifacts") / (subject + "-card.json")
        raw = encoded(card)
        if not path.exists() or path.read_bytes() != raw:
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        result = stage["catalog"].process(path, sha(raw), author_id="records-cataloger")
        return {"status": result["status"], "doc_type": doc_type}

    def _content(self, subject, name):
        rows = self._query("SELECT a.payload FROM stage_content c JOIN stage_artifacts a ON a.sha256=c.content_sha256 "
                           "WHERE c.subject_sha256=? AND c.stage=? ORDER BY c.revision DESC LIMIT 1", (subject, name))
        if not rows:
            raise RunError("stage_content_missing:" + name)
        return json.loads(bytes(rows[0]["payload"]))

    # ----- recovery --------------------------------------------------------------------
    def recover(self):
        """Under the root lock: finalise runs a dead process left open and free their leases."""
        stamp = now()
        with store.ledger(self.root.ledger) as con:
            dead = [row["run_id"] for row in con.execute(
                "SELECT run_id FROM runs WHERE kind='stage-runner' AND status='running' AND ended_at IS NULL")]
            for run_id in dead:
                con.execute("UPDATE runs SET status='interrupted',ended_at=?,summary=? WHERE run_id=?",
                            (stamp, json.dumps({"interrupted_by": self.run_id}), run_id))
            con.commit()
        leases = stages.recover_abandoned_leases(self.root.ledger, owner=OWNER)
        for subject, stage in leases:
            self._alert("run:lease_recovered:" + subject + ":" + stage, owner="runtime")
        return {"interrupted_runs": dead, "recovered_leases": [list(pair) for pair in leases]}


def status(root):
    root = Root(root)
    if not root.ledger.exists():
        return {"root": str(root.path), "ledger": False}
    from .publish import drifted_proposals, pending
    summary = stages.counts(root.ledger)
    with store.ledger(root.ledger, readonly=True) as con:
        proposals = [dict(row) for row in con.execute("SELECT id,owner_approval,public_content_sha256 FROM proposals ORDER BY id")]
        blocked = [dict(row) for row in con.execute(
            "SELECT original_sha256,stage,reason FROM stage_state WHERE status='blocked' ORDER BY original_sha256,stage")]
        runs = [dict(row) for row in con.execute("SELECT run_id,kind,started_at,ended_at,status FROM runs ORDER BY started_at DESC LIMIT 10")]
        alerts = [dict(row) for row in con.execute("SELECT key,first_seen,last_seen,count,owner,state FROM alerts WHERE state='open' ORDER BY last_seen DESC")]
        retirement_pending = pending(con)
    return {"root": str(root.path), "ledger": True, "originals": summary["originals"], "stages": summary["stages"],
            "end_to_end_complete": summary["candidate_seven_stage_complete"], "proposals": proposals,
            "drifted_proposals": drifted_proposals(root.path),
            "review_retirement_pending": retirement_pending,
            "blocked": blocked, "alerts": alerts, "recent_runs": runs}


def local_ocr_tools():
    """Doctor-resolved local OCR tools and a version signature, or (None, None)."""
    from .extract import ocr as page_ocr
    status_ = page_ocr.dependency_status()
    if not status_.get("ready"):
        return None, None
    tools = status_["tools"]
    signature = re.sub(r"[^\w .+/-]", "", "/".join(
        str(tools[name].get("version") or name) for name in ("tesseract", "pdftoppm")))[:120]
    return tools, signature or "local-ocr"
