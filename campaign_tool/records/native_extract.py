"""Phase 1 native-text extraction over one records root (T11k).

The ``extract`` stage of the records run (``run_stages``) calls ``run`` here.
It advances every original whose ledger ``extract`` stage is ``pending``
through the engine's existing extraction path, the same one ``Pipeline``
uses (``run.Pipeline.stage_extract``):

1. ``extraction_routes.extract`` parses the pinned original in a bounded
   child process of the *current* interpreter. The Phase 1 stage plan runs
   this under the campaign-tool parser venv (``CONTAINER_PYTHON``), which is
   where pypdf/openpyxl are installed.
2. ``ExtractionLedgerAdapter.enroll`` binds the receipt and units to the
   canonical original.
3. ``ExtractionStageAdapter.accept`` is the installed functional extraction
   check that marks ``extract`` done. It is no visual, legal, privacy or
   review acceptance. Extracted units stay ``candidate_extracted`` and are
   review-required downstream.

This module adds no parser, no OCR and no ledger SQL writes of its own. Its
only writes are the private per-document list under ``<root>/runs`` and the
``awaiting-ocr-v1`` queue ``<root>/awaiting-ocr.jsonl`` (both 0600).

Phase 1 (G 2026-10-19) has no OCR. Scanned or no-text PDF pages and image
originals are counted as ``AWAITING_OCR`` and never dropped. They stay
``pending`` for Phase 2. The PDF ones are listed in the queue file in the OCR
stage's input shape (one line per document: ``document_id``, ``sha256`` and
the absolute ``path`` of the pinned original), rewritten in full on every run.
``Pipeline.stage_extract`` records one keyed open
alert per held document. A later run reads that alert and counts the
document again without parsing it again. A corrupt document is coded per
document and never stops the stage. The per-run ``max_documents`` cap counts
parse attempts only. Images, unsupported forms and missing-parser documents are
classified and counted on every run without using it, so they cannot starve the
parseable documents behind them.

Each document gets exactly one outcome code per run (``OUTCOMES``). The
stage result carries ``outcomes`` as ``[{code, count}]``, and the counts sum
to ``counts.input``. The per-document list (original hash, form and code) is
written to ``<root>/runs/extract-<run_id>.json`` (0600). It stays in private
storage and never goes into the report.
"""
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import time

from .stage_timeout import StageTimeout

EXTRACTED = "EXTRACTED"
AWAITING_OCR = "AWAITING_OCR"
CORRUPT = "CORRUPT_DOCUMENT"
WORKBOOK_HELD = "WORKBOOK_POLICY_REQUIRED"
PARSER_MISSING = "PARSER_MISSING"
DECODER_NEEDED = "DECODER_NEEDED"
TIMEOUT = "EXTRACT_TIMEOUT"
INCOMPLETE = "EXTRACT_INCOMPLETE"
NOT_ACCEPTED = "EXTRACT_NOT_ACCEPTED"
ERROR = "EXTRACT_ERROR"
PRESERVE_PENDING = "PRESERVE_PENDING"
DEFERRED = "DEFERRED_RUN_BUDGET"
OUTCOMES = (EXTRACTED, AWAITING_OCR, CORRUPT, INCOMPLETE, WORKBOOK_HELD, PARSER_MISSING, DECODER_NEEDED,
            TIMEOUT, NOT_ACCEPTED, ERROR, PRESERVE_PENDING, DEFERRED)
FAILED = {CORRUPT, INCOMPLETE, TIMEOUT, NOT_ACCEPTED, ERROR}
# Retried on later runs until an alert has counted MAX_ATTEMPTS of them; then held.
RETRYABLE = {TIMEOUT, ERROR}
MAX_ATTEMPTS = 3
# Native parser each form needs beyond the stdlib (folder.worker / extraction_routes).
FORM_PARSER = {"pdf": "pypdf", "xlsx": "openpyxl", "msg": "extract_msg"}
# With OCR on, image originals are opened (classify_form) and wrapped (extraction_routes) with Pillow.
IMAGE_PARSER = "PIL.Image"
# Fixed issue codes in a held document's alert key ("extract:<sha256>:<code>,<code>").
# Pipeline.stage_extract writes the parser ones; this module writes the last two.
OCR_CODES = {"ocr_runtime_unconfigured"}
WORKBOOK_CODES = {"workbook_cached_values_and_objects_not_reviewed", "workbook_policy_refused",
                  "workbook_package_bound", "workbook_row_bound", "workbook_output_bound"}
WORKBOOK_REFUSED_CODE = "workbook_policy_refused"
TIMEOUT_CODES = {"extraction_timeout"}
DECODER_CODES = {"decoder_needed", "unsupported_format"}
CORRUPT_CODES = {"decoder_unavailable_or_failed", "invalid_or_bounded_parser_output", "extraction_error"}
REFUSED_CODE = "extraction_check_refused"
ERROR_CODE = "extraction_stage_error"
ALERT_PREFIX = "extract:"
DEFAULT_MAX_DOCUMENTS = 200
DEFAULT_DOCUMENT_TIMEOUT = 120
# The per-document budget (run_stages --document-timeout) and the per-child limits under it.
MAX_DOCUMENT_TIMEOUT = 1400
PARSE_TIMEOUT_MAX = 600  # extraction_routes.extract bounds the native parse child to 1..600 s
DEFAULT_OCR_PAGE_TIMEOUT = 180  # each pdftoppm / tesseract child (extract.ocr's default)
DEFAULT_OCR_VISION_TIMEOUT = 300  # each vision adapter child (ocr_stage's vision default)
MIN_DOCUMENT_SECONDS = 10
DEADLINE_MARGIN = 15
# Queue file for the OCR stage (awaiting-ocr-v1 JSON Lines), rewritten every run.
AWAITING_OCR_QUEUE = "awaiting-ocr.jsonl"
REFUSAL_CODE_PATTERN = re.compile(r"[a-z_]{1,64}")
UNLISTED_CODE = "unlisted"
ACCEPT_STATUS_PREFIX = "accept_status_"
REFUSAL_SOURCES = ("binding_error", "value_error", "exception", "accept_status", "form_resolution", "held_alert")


def refusal_code(error):
    """Keep only a fixed code from the first argument, never exception message text."""
    first = error.args[0] if error.args else None
    # Surrounding horizontal whitespace is harmless; line breaks are never a code.
    token = first.split(";", 1)[0] if isinstance(first, str) else ""
    code = token.strip() if "\n" not in token and "\r" not in token else ""
    return code if REFUSAL_CODE_PATTERN.fullmatch(code) else UNLISTED_CODE


def accept_status_code(status):
    status = "missing" if status is None else status
    if not isinstance(status, str) or not REFUSAL_CODE_PATTERN.fullmatch(status):
        return UNLISTED_CODE, UNLISTED_CODE
    code = ACCEPT_STATUS_PREFIX + status
    return (status, code) if REFUSAL_CODE_PATTERN.fullmatch(code) else (UNLISTED_CODE, UNLISTED_CODE)


def refusal_detail(code, source, accept_status=None):
    return {"refusal_code": code, "accept_status": accept_status, "refusal_source": source}


def internal_detail(error):
    """``{"internal": {type, where}}`` for an unexpected per-document error (BACKLOG-EXTRACT-1).

    The stage result's own sanitizer (``run_stages.internal_error``): the exception class and the
    innermost ``campaign_tool`` function only, never a message, argument, path or line. An
    argument-less error (``document_drop.Rejected()``) has no ``refusal_code``; this still names it.
    """
    from .run_stages import internal_error

    try:
        return {"internal": internal_error(error)}
    except Exception:  # noqa: BLE001 - a diagnostic never stops the stage; the outcome is still coded
        return {}


def refusal_code_histogram(documents):
    """Pure counts of fixed codes, without identities, paths or report changes."""
    counts = {}
    for document in documents:
        if "refusal_code" not in document:
            continue
        code = document["refusal_code"]
        if not isinstance(code, str) or not REFUSAL_CODE_PATTERN.fullmatch(code):
            code = UNLISTED_CODE
        counts[code] = counts.get(code, 0) + 1
    return counts


class RootNotInitialized(Exception):
    """The records root has no ledger or intake database. Nothing is created."""


def missing_parsers():
    missing = []
    for module in ("pypdf", "openpyxl"):
        try:
            __import__(module)
        except ImportError:
            missing.append(module)
    return missing


def _importable(module):
    try:
        __import__(module)
    except ImportError:
        return False
    return True


def classify_codes(codes):
    """Outcome for a held/blocked document from its fixed extraction issue codes."""
    codes = set(codes)
    if codes & OCR_CODES:
        return AWAITING_OCR
    if codes & WORKBOOK_CODES:
        # Text was parsed but a workbook is only accepted under the pinned native workbook
        # policy, which this Phase 1 path does not load: held for an owner decision.
        return WORKBOOK_HELD
    if codes & TIMEOUT_CODES:
        return TIMEOUT
    if codes & DECODER_CODES:
        return DECODER_NEEDED
    if codes & CORRUPT_CODES:
        return CORRUPT
    if REFUSED_CODE in codes:
        return NOT_ACCEPTED
    if ERROR_CODE in codes:
        return ERROR
    return INCOMPLETE  # parsed, but with coded gaps the extraction check cannot accept


def _reason_codes(reason):
    # "extraction_<status>:<code>,<code>" from Pipeline.stage_extract.
    _, _, tail = str(reason or "").partition(":")
    return {code for code in tail.split(",") if code}


def _issue_detail(codes):
    """Bounded fixed parser issue codes of a blocked result (``extraction_failures`` allowlists them)."""
    kept = sorted(code for code in codes if REFUSAL_CODE_PATTERN.fullmatch(code))[:16]
    return {"issue_codes": kept} if kept else {}


def pending_subjects(pipeline):
    """``(subject, preserve_done)`` for in-scope originals whose extract is pending."""
    rows = pipeline._query(
        "SELECT o.sha256 AS sha256, p.status AS preserve FROM originals o "
        "JOIN stage_state e ON e.original_sha256=o.sha256 AND e.stage='extract' "
        "LEFT JOIN stage_state p ON p.original_sha256=o.sha256 AND p.stage='preserve' "
        "WHERE o.scope!='out_of_scope' AND e.status='pending' ORDER BY o.first_seen_at,o.sha256")
    return [(row["sha256"], row["preserve"] == "done") for row in rows]


def ocr_released(codes):
    """True when an alert held the document only because no OCR runtime was configured.

    Its codes classify as ``AWAITING_OCR`` and, without the OCR runtime code, name no
    other hold (workbook, timeout, decoder, corrupt, refused, error). Such an alert
    stops holding once a valid OCR runtime is enabled; every other alert still holds.
    """
    codes = set(codes)
    return classify_codes(codes) == AWAITING_OCR and classify_codes(codes - OCR_CODES) == INCOMPLETE


def open_alerts(pipeline, subject):
    return pipeline._query("SELECT key,count FROM alerts WHERE state='open' AND substr(key,1,?)=?",
                           (len(ALERT_PREFIX) + len(subject) + 1, ALERT_PREFIX + subject + ":"))


def alert_codes(key):
    head, _, _ = key.rpartition(":")
    if head.startswith(ALERT_PREFIX) and head.count(":") == 2 and head.endswith(":" + REFUSED_CODE):
        return [REFUSED_CODE]
    return key.rsplit(":", 1)[-1].split(",")


def held_refusal_detail(key):
    head, _, tail = key.rpartition(":")
    suffixed = head.startswith(ALERT_PREFIX) and head.count(":") == 2 and head.endswith(":" + REFUSED_CODE)
    code = tail if suffixed and REFUSAL_CODE_PATTERN.fullmatch(tail) else UNLISTED_CODE
    status = code[len(ACCEPT_STATUS_PREFIX):] if code.startswith(ACCEPT_STATUS_PREFIX) else ""
    return refusal_detail(code, "held_alert", status if REFUSAL_CODE_PATTERN.fullmatch(status) else None)


def held_outcome(pipeline, subject, *, ocr_enabled=False):
    """Outcome of an earlier run's open extract alert that holds the document, else None.

    Retryable outcomes (timeouts, unexpected errors) hold only once their alert has
    counted ``MAX_ATTEMPTS`` runs. Resolving the alert (state != 'open') re-queues it.
    With ``ocr_enabled`` (Phase 2, T6), an alert that held the document only for the
    missing OCR runtime (``ocr_released``) no longer holds it, so a PDF queued
    ``AWAITING_OCR`` in Phase 1 is extracted with OCR on the first OCR-enabled run.
    """
    return _holding_alert(pipeline, subject, ocr_enabled=ocr_enabled)[0]


def _holding_alert(pipeline, subject, *, ocr_enabled=False):
    """Single hold decision loop, returning its key without another query or write."""
    for row in open_alerts(pipeline, subject):
        codes = alert_codes(row["key"])
        if ocr_enabled and ocr_released(codes):
            continue
        outcome = classify_codes(codes)
        if outcome not in RETRYABLE or row["count"] >= MAX_ATTEMPTS:
            return outcome, row["key"]
    return None, None


def resolve_ocr_released(pipeline, subject):
    """Mark the subject's OCR-runtime-only alerts resolved after it is extracted with OCR."""
    keys = [row["key"] for row in open_alerts(pipeline, subject)
            if ocr_released(alert_codes(row["key"]))]
    if keys and hasattr(pipeline, "_resolve_alert"):
        for key in keys:
            try:
                pipeline._resolve_alert(key)
            except Exception:  # noqa: BLE001 - the document is extracted; a stale alert only shows in status
                pass


def _hold(pipeline, subject, code):
    try:
        pipeline._alert(ALERT_PREFIX + subject + ":" + code, owner="runtime")
    except Exception:  # noqa: BLE001 - the outcome is still counted in this run's report
        pass


def _pages(pipeline, import_id):
    return pipeline._query("SELECT COUNT(*) AS n FROM extraction_adapter_pages WHERE import_id=?",
                           (import_id,))[0]["n"]


def classify_form(pipeline, subject, *, missing, diagnostics=None):
    """``(form, outcome)`` before any parse; ``outcome`` is None when the original needs parsing.

    This only resolves the declared form (a ledger read and a bounded head read). It
    never parses, so ``run`` does not charge it to the per-run parse budget: images,
    unsupported forms and missing parsers are counted on every run without using the
    slots that parseable documents need. ``PARSER_MISSING`` is not held, so the
    document is eligible again on the first run after the parser is installed.
    """
    from . import extraction_routes

    try:
        form = pipeline._form(subject, pipeline._original(subject))
    except StageTimeout:
        raise
    except Exception as error:  # noqa: BLE001 - unresolved declarations or unreadable original
        _hold(pipeline, subject, ERROR_CODE)  # retryable: held after MAX_ATTEMPTS runs
        if diagnostics is not None:
            diagnostics.update(refusal_detail(refusal_code(error), "form_resolution"), **internal_detail(error))
        return None, ERROR
    if form in extraction_routes.IMAGES:
        if getattr(pipeline, 'ocr_tools', None):
            if not _importable(IMAGE_PARSER):
                return form, PARSER_MISSING  # the image OCR route needs Pillow; not held, retried once installed
            from PIL import Image
            try:
                with Image.open(pipeline._original(subject)['storage_path'],
                                formats=extraction_routes.IMAGE_FORMATS) as image:
                    if getattr(image, 'n_frames', 1) == 1:
                        return form, None
            except (ValueError, OSError, Image.DecompressionBombError):
                return form, None  # bounded parser reports corrupt/resource-limited images
        return form, AWAITING_OCR  # Phase 1: image originals wait for OCR/vision
    if form not in extraction_routes.SUPPORTED and form != "msg":
        return form, DECODER_NEEDED
    needed = FORM_PARSER.get(form)
    if needed and (needed in missing or (form == "msg" and not _importable(needed))):
        return form, PARSER_MISSING
    return form, None


def _workbook_refusal(form, error):
    # The installed check raises ExtractionBindingError("workbook_...") from the native
    # workbook policy (formula cells, gaps, package holds). Hold it as a workbook outcome.
    return form == "xlsx" and str(error).startswith("workbook_")


def extract_one(pipeline, stage, subject, *, form, timeout):
    """Return ``(outcome, form, units, pages, detail)`` for one classified, parseable original.

    ``timeout`` is the document's wall-clock budget (seconds, already clamped to the stage
    time left). The native parse child gets ``min(timeout, PARSE_TIMEOUT_MAX)``; OCR pages are
    admitted against the budget by ``extraction_routes.extract``. When the budget runs out
    during OCR, ``detail`` carries ``ocr_pages_done``/``ocr_pages_pending`` and the outcome is
    ``DEFERRED_RUN_BUDGET`` if at least one page got a new receipt (progress; no failed
    attempt, retried next run), else ``EXTRACT_TIMEOUT`` (retryable, held after
    ``MAX_ATTEMPTS``). ``detail`` is ``{}`` otherwise.
    """
    from .extraction_ledger import ExtractionBindingError

    pipeline.extraction_timeout = min(timeout, PARSE_TIMEOUT_MAX)
    pipeline.document_budget = timeout
    try:
        result = pipeline.stage_extract(subject, stage)
    except StageTimeout:
        raise  # the run accounts for deferral, not an error or hold
    except (ExtractionBindingError, ValueError) as error:
        # Parsed and possibly enrolled, but the installed extraction check refused it.
        # Held, so later runs do not parse and enroll the same document again.
        code = refusal_code(error)
        source = "binding_error" if isinstance(error, ExtractionBindingError) else "value_error"
        detail = refusal_detail(code, source)
        if _workbook_refusal(form, error):
            _hold(pipeline, subject, WORKBOOK_REFUSED_CODE)
            return WORKBOOK_HELD, form, 0, 0, detail
        _hold(pipeline, subject, REFUSED_CODE + ":" + code)
        return NOT_ACCEPTED, form, 0, 0, detail
    except Exception as error:  # noqa: BLE001 - one document never stops the stage
        _hold(pipeline, subject, ERROR_CODE)
        return ERROR, form, 0, 0, {**refusal_detail(refusal_code(error), "exception"), **internal_detail(error)}
    status = result.get("status")
    if status == "done":
        units = int(result.get("units") or 0)
        return EXTRACTED, form, units, _pages(pipeline, result["import_id"]) if result.get("import_id") else 0, {}
    if status == "blocked" and str(result.get("reason", "")).startswith("extraction_"):
        outcome = classify_codes(_reason_codes(result["reason"]))
        done = result.get("ocr_pages_done")
        if outcome == TIMEOUT and type(done) is int:
            detail = {"ocr_pages_done": done, "ocr_pages_pending": list(result.get("ocr_pages_pending") or [])}
            return (DEFERRED if done >= 1 else TIMEOUT), form, 0, 0, {**_issue_detail(_reason_codes(result["reason"])), **detail}
        return outcome, form, 0, 0, _issue_detail(_reason_codes(result["reason"]))
    accept_status, code = accept_status_code(status)
    _hold(pipeline, subject, REFUSED_CODE + ":" + code)
    return NOT_ACCEPTED, form, 0, 0, refusal_detail(code, "accept_status", accept_status)


def _after_stage_alarm(pipeline, subject):
    """Keep a committed result; otherwise abandon only this run's interrupted claim."""
    from .ledger import stages
    from .run import OWNER

    row, = pipeline._query("SELECT status FROM stage_state WHERE original_sha256=? AND stage='extract'", (subject,))
    if row["status"] == "done":
        # The signal can arrive just after commit, while reading the result for the report.
        current, = pipeline._query(
            "SELECT i.id, json_array_length(i.manifest_json, '$.unit_ids') AS units "
            "FROM extraction_adapter_current c JOIN extraction_adapter_imports i ON i.id=c.import_id "
            "WHERE c.original_sha256=?", (subject,))
        return EXTRACTED, current["units"], _pages(pipeline, current["id"])
    if row["status"] == "in_progress":
        stages.recover_abandoned_leases(pipeline.root.ledger, owner=OWNER, run_id=pipeline.run_id,
                                        item_key=f"stage:{subject}:extract", reason="extract_run_budget")
    return DEFERRED, 0, 0


class ManifestWriteError(Exception):
    """The private exact-run failure manifest could not be written (fixed, metadata-free)."""


def safe_run_name(run_id):
    """The one run-ID sanitizer: the file-name part shared by the outcome list and the manifest."""
    name = "".join(ch for ch in run_id if ch.isalnum() or ch in "-_.") or "run"
    # ``extract-failures-*`` files are manifests, never outcome inputs.
    return "run-" + name if name.startswith("failures-") else name


def write_private_list(root, run_id, documents):
    """Write the per-document list and return its body (the manifest is projected from the same body)."""
    directory = Path(root) / "runs"
    name = safe_run_name(run_id)
    body = {"schema": "records-extract-outcomes-v1", "run_id": run_id,
            "written_at": datetime.now(timezone.utc).isoformat(), "documents": documents}
    _write_private(directory / f"extract-{name}.json", json.dumps(body, sort_keys=True) + "\n")
    return body


def write_failure_manifest(root, run_id, body):
    """Atomically write ``runs/extract-failures-<run>.json`` (0600) from the in-memory outcome body."""
    from . import extraction_failures

    try:
        manifest = extraction_failures.build_manifest(body)
        _write_private(Path(root) / "runs" / f"extract-failures-{safe_run_name(run_id)}.json",
                       json.dumps(manifest, sort_keys=True) + "\n")
    except (OSError, ValueError) as error:
        raise ManifestWriteError("extract_failure_manifest_unwritable") from error
    return manifest


def _write_private(target, text):
    temporary = target.with_name("." + target.name + ".tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)  # no partial JSON is left behind
        except OSError:
            pass
        raise


def awaiting_ocr_queue(pipeline, documents):
    """``awaiting-ocr-v1`` lines for this run's ``AWAITING_OCR`` PDF originals.

    The shape is the OCR stage's queue input (``ocr_stage``, docs/RECORDS-OCR-STAGE.md):
    ``{"document_id", "sha256", "path"}`` with ``path`` the absolute pinned original
    under the records root. That stage takes PDFs only, so image originals stay
    counted as ``AWAITING_OCR`` but are not queued (``awaiting_ocr_images``).
    """
    lines, images = [], 0
    for document in documents:
        if document["outcome"] != AWAITING_OCR:
            continue
        subject = document["original_sha256"]
        try:
            original = pipeline._original(subject)
            form = document["form"] or pipeline._form(subject, original)
        except Exception:  # noqa: BLE001 - still counted; the queue only lists resolvable PDFs
            continue
        if form != "pdf":
            images += 1
            continue
        path = Path(original["storage_path"])
        if not path.is_absolute():
            path = Path(pipeline.root.path) / path
        lines.append({"document_id": "sha256:" + subject, "sha256": subject, "path": os.path.abspath(path)})
    lines.sort(key=lambda line: line["sha256"])
    return lines, images


def write_awaiting_ocr(root, lines):
    """Rewrite ``<root>/awaiting-ocr.jsonl`` (0600) with the current queue, even when empty."""
    _write_private(Path(root) / AWAITING_OCR_QUEUE,
                   "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines))


def run(root, *, run_id, deadline, max_documents=DEFAULT_MAX_DOCUMENTS,
        document_timeout=DEFAULT_DOCUMENT_TIMEOUT, clock=time.monotonic, pipeline_factory=None,
        native_workbook_policy=None, ocr=None):
    """Advance pending extraction under the root lock; return the outcome summary.

    ``deadline`` is a ``clock()`` value. No document starts unless it can get at
    least ``MIN_DOCUMENT_SECONDS`` before it. ``document_timeout`` is each document's
    wall-clock budget, clamped to the stage time left (``remaining - 5``); see
    ``extract_one`` for the parse child limit and how an exhausted budget is coded
    (page progress -> ``DEFERRED_RUN_BUDGET``, none -> ``EXTRACT_TIMEOUT``).
    ``max_documents`` caps parse attempts
    only: documents classified without a parse (images, unsupported forms, missing
    parsers) and held documents are counted but never use the budget, so they cannot
    starve parseable documents behind them. Parseable documents left unstarted when
    the budget or ``max_documents`` runs out are coded ``DEFERRED_RUN_BUDGET``, as is
    the unaccepted document interrupted by the stage's own alarm.
    ``native_workbook_policy`` is a ``workbook_policy.NativeWorkbookPolicy`` from
    trusted startup (``load_native_workbook_policy``), else XLSX stays held.
    ``ocr`` (Phase 2, T6) is ``{"tools", "tool_signature", "vision", "page_timeout",
    "vision_timeout"}`` from the operator stage plan: image-only PDF pages then go through
    per-page Tesseract and, when ``vision`` names a local adapter (``extract.vision``), empty or
    low-confidence pages through it. ``page_timeout`` bounds each pdftoppm/tesseract child and
    ``vision_timeout`` each vision child; neither is ever shortened by the document budget
    (``extraction_routes._ocr_pages``). Without ``ocr``
    those documents stay ``AWAITING_OCR`` exactly as in Phase 1.
    Raises ``RootNotInitialized`` (nothing created) and ``run.RunError``
    (``root_locked``).
    """
    from . import run as records_run

    root = Path(os.path.abspath(root))
    if not (root / "ledger.sqlite").is_file() or not (root / "intake" / "intake.sqlite").is_file():
        raise RootNotInitialized()
    if pipeline_factory is None:
        ocr = ocr or {}
        pipeline = records_run.Pipeline(root, native_workbook_policy=native_workbook_policy,
                                        ocr_tools=ocr.get("tools"), ocr_tool_signature=ocr.get("tool_signature"),
                                        ocr_vision=ocr.get("vision"), ocr_page_timeout=ocr.get("page_timeout"),
                                        ocr_vision_timeout=ocr.get("vision_timeout"))
    else:
        pipeline = pipeline_factory(root)
    ocr_enabled = bool(getattr(pipeline, "ocr_tools", None))
    missing = missing_parsers()
    outcomes = {code: 0 for code in OUTCOMES}
    documents, new_units, new_pages = [], 0, 0
    with records_run.root_lock(pipeline.root.path):
        pipeline.recover()
        subjects = pending_subjects(pipeline)
        stage = None
        alarm_fired = False
        attempted = unexpected = 0
        try:
            for subject, preserved in subjects:
                form, detail = None, {}
                remaining = deadline - clock()
                held, held_key = (_holding_alert(pipeline, subject, ocr_enabled=ocr_enabled)
                                  if preserved else (None, None))
                if not preserved:
                    outcome = PRESERVE_PENDING
                elif held is not None:
                    outcome = held  # counted every run, never parsed again
                    if held == NOT_ACCEPTED:
                        detail = held_refusal_detail(held_key)
                    elif held != ERROR:
                        detail = _issue_detail(alert_codes(held_key))
                elif alarm_fired or remaining < MIN_DOCUMENT_SECONDS:
                    outcome = DEFERRED
                else:
                    units = pages = 0
                    try:
                        form, outcome = classify_form(pipeline, subject, missing=missing, diagnostics=detail)
                        if outcome is None and attempted >= max_documents:
                            outcome = DEFERRED
                        elif outcome is None:
                            if stage is None:
                                stage = pipeline._open_stage_run()
                            attempted += 1
                            timeout = int(max(1, min(document_timeout, remaining - 5)))
                            outcome, form, units, pages, detail = extract_one(pipeline, stage, subject,
                                                                              form=form, timeout=timeout)
                            unexpected += outcome in (ERROR, NOT_ACCEPTED)
                    except StageTimeout:
                        alarm_fired = True  # the one-shot alarm has fired; admit no more work
                        detail = {}
                        outcome, units, pages = _after_stage_alarm(pipeline, subject)
                    if ocr_enabled and outcome == EXTRACTED:
                        resolve_ocr_released(pipeline, subject)
                    new_units += units
                    new_pages += pages
                outcomes[outcome] += 1
                documents.append({"original_sha256": subject, "form": form, "outcome": outcome, **detail})
        finally:
            if stage is not None:
                pipeline._close_stage_run({"stage": "extract", "outcomes": outcomes})
        body = write_private_list(pipeline.root.path, run_id, documents)
        write_failure_manifest(pipeline.root.path, run_id, body)
        queue, images = awaiting_ocr_queue(pipeline, documents)
        write_awaiting_ocr(pipeline.root.path, queue)
    return {"documents": len(subjects), "outcomes": outcomes, "missing_parsers": missing,
            "refusals": {"not_accepted_coded": sum(d['outcome'] == NOT_ACCEPTED and 'refusal_code' in d for d in documents),
                         "unlisted": sum(d.get('refusal_code') == 'unlisted' for d in documents)},
            "attempted": attempted, "unexpected_failures": unexpected,
            "new_units": new_units, "new_pages": new_pages,
            "awaiting_ocr_queued": len(queue), "awaiting_ocr_images": images}
