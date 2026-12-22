"""DF0022-14: the read-only private personal-data register (``personal-data --directory D [--json]``).

Offline and synthetic: invented names, aliases, contacts and dates; any socket use fails the test.
Run from the repository root: python3 -m unittest tests.test_personal_data
"""
import ast
import re
import tempfile
import unittest
import warnings
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# --- the writer inventory --------------------------------------------------------------------------------------

_WRITE_FLAGS = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC"}


def _write_kind(call):
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
    base = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
    if name in ("write_text", "write_bytes", "mkstemp", "NamedTemporaryFile") or base == "shutil":
        return name
    if base == "os" and name in ("replace", "rename", "link", "symlink"):
        return "os." + name
    if re.match(r"_?(write|atomic)", name):
        return "helper"
    if name == "open":
        modes = [a.value for a in call.args[1:2] + [k.value for k in call.keywords if k.arg == "mode"]
                 if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        flags = {n.attr for a in call.args[1:2] + [k.value for k in call.keywords if k.arg == "flags"]
                 for n in ast.walk(a) if isinstance(n, ast.Attribute)}
        if any(set(m) & set("wax+") for m in modes) or flags & _WRITE_FLAGS:
            return "open-write"
    return None


def detect_writers(package):
    """``{module: {function identity, ...}}`` for every function in campaign_tool that calls a write-capable operation."""
    found = {}

    def visit(node, qual, module):
        for child in ast.iter_child_nodes(node):
            inner = qual + [child.name] if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else qual
            if isinstance(child, ast.Call) and qual and _write_kind(child):
                found.setdefault(module, set()).add(".".join(qual))
            visit(child, inner, module)
    for path in sorted(Path(package).rglob("*.py")):
        if "tests" in path.parts:
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # an old regex string in the source is not this test's concern
            parsed = ast.parse(path.read_text(encoding="utf-8"))
        visit(parsed, [], ".".join(path.relative_to(package).with_suffix("").parts))
    return found


# Writers of the nine kinds, by function identity, each tied to its catalog kind.
CATALOG_WRITERS = {
}
FUNCTION_UNKNOWN = {
    **{f"kit.{name}": "generated drafts and the agency list; request-settings.json has no writer"
       for name in ("_write_json", "_write_readme", "_write_text", "build_kit", "verify_agencies_csv", "verify_agency")},
}
FUNCTION_LEVEL_MODULES = {"kit"}
_MODULES = {
    "records pipeline: ledger, objects, review queues, runner state; listed unknown at runtime": """
        records.schedule_snapshot records.site_prs records.draft_promote records.agency_draft_export
        records.admin_panel records.agency_reconciliation records.agency_run.events_ingest records.agency_run.evidence_index records.agency_run.pages records.agency_run.lint_all records.agency_run.lint_receipt records.analysis_bridge records.analysis_config records.analysis_packets records.approval_queue records.arrival records.arrival_summary records.catalog records.catalog_links records.finding_review records.finding_review_apply
        records.catalog_stage records.catalog_new records.comparison_input records.comparison_worksheet records.tracker_update_proposals records.console_calendar records.console_documents records.console_export records.e2e_proof records.export_clearance
        records.extract.ocr records.extract.vision records.extraction_ledger records.extraction_routes records.first_request records.agency_policy_matrix records.agency_response_sheet
        records.gates.batch_report records.gates.collect_reviews records.gates.reconcile_coverage
        records.gates.safe_output records.gates.validate_findings records.intake.document_drop
        records.intake.eml_export records.intake.folder records.intake.local_capture records.intake.mail_delta
        records.intake.mail_wire records.intake.repair_intake records.intake.scope_quarantine
        records.ledger.reconcile records.ledger.store records.ledger_catalog records.ledger_catalog_acceptance
        records.legacy_adoption records.mail_adoption records.mail_arrival records.mail_poll records.mail_seen records.mail_resolution_census records.mail_resolution_proposal records.model_advice
        records.native_extract records.ocr_closure records.ocr_model_check records.ocr_review records.ocr_stage
        records.analysis_export records.outcomes.analysis_ready records.outcomes.comparison records.outcomes.received_items records.outcomes.release_links records.outcomes.response_items records.outcomes.factsheets records.outcomes.gap_proposals records.outcomes.reading records.outcomes.register records.outcomes.timeline
        records.outcomes.textstate records.outcomes.unmatched records.pipeline_health records.project_init records.portal.download records.portal.engine records.portal.ledger_adapter
        records.portal.store records.console_apply records.console_journal records.console_manual_events records.console_phone records.public_packets records.packet_changes records.packet_staging records.public_updates records.publish records.recovery.backup
        records.recovery.backup_v2 records.recovery.publication records.quiescence_audit records.records_backup records.daily_backup records.rehearsal_receipt records.review_bundle
        records.holds records.campaign_readiness
        records.run records.run_orchestrator records.run_stages records.runner.canonical_mail records.runner.core
        records.runner.export_proof records.runtime records.understanding.cli""",
    "explicit --out only: new 0600 attended gate receipt with check states and input hashes, no copied evidence bytes or catalog store": "records.golive_gate",
    "explicit --out only: new 0600 gate spec file built from the registered gate packs (pins and static check definitions, no evidence or record bytes, no catalog store)": "records.golive_gate_pack",
    "synthetic probe files only (bytes generated by the command, never record bytes), written only under a private temp dir the command removes": "records.preswitch",
    "synthetic rehearsal runner evidence only, with receipts in fresh private sandboxes under explicit --out": "records.rehearse",
    "synthetic approval rehearsal only, confined to a new or empty private marked sandbox": "records.rehearse_anchor",
    "synthetic engine-switch rehearsal only, confined to a new or empty private marked sandbox": "records.rehearse_engine_switch",
    "synthetic decision apply rehearsal only, confined to a new or empty private marked sandbox": "records.rehearse_decisions",
    "synthetic rehearsal files only, in an explicit empty owner-only sandbox; no catalog store": "records.rehearse_arrival",
    "synthetic stage 19 rehearsal files only, under the caller's private sandbox; no live records or catalog writes": "records.rehearse_backup",
    "synthetic stage 4 rehearsal only: private sandbox and loopback fixture writes": "records.rehearse_portal",
    "arrival wake only: one empty dot-file created and removed at once in the private runtime arrival dir (which it may create 0700); no record bytes, no project or catalog writes": "records.writer_lease",
    "synthetic rehearsal inputs and evidence written only in the caller's private sandbox; no personal-data store": "records.rehearse_monitoring",
    "synthetic phone rehearsal marker and allowed signers only, inside the caller's private sandbox": "records.rehearse_phone_sign",
    "synthetic stage-15 rehearsal files only under an empty private sandbox; no live records or sends": "records.rehearse_followup_engine",
    "first-draft rehearsal from a marked copy; writes only inside a disposable private sandbox": "records.first_draft_rehearsal",
    "synthetic stage-16 analysis-lane rehearsal files only under an empty private sandbox; no live records, approvals or publication": "records.rehearse_findings",
    "synthetic stage-17 packet and staging rehearsal files only under an empty private sandbox; no live records or publication": "records.rehearse_packets",
    "synthetic stage-7 catalogue and adoption rehearsal files only under an empty private sandbox; no live mailbox, records or sends": "records.rehearse_adoption",
    "opt-in private health alerts with fixed failure codes only; no record bytes or catalog store": "records.console_check",
    "synthetic console fixtures and HTTP digests only, under a caller-owned private sandbox": "records.rehearse_console",
    "synthetic stage-10 policy-comparison rehearsal files only, under an empty private sandbox; no live records, sends or catalog store": "records.rehearse_comparison",
    "synthetic stage-2 sync rehearsal files only (stand-in fetch script, fixture mailbox copy, status file) under an empty private sandbox; no live mailbox, records or sends": "records.rehearse_sync",
    "synthetic stage-8 gate result snapshots only, private rehearsal directory, never a canonical store": "records.rehearse_digest_gates",
    "synthetic stage-A4 access classification and marker in private sandbox only, no live observations": "records.rehearse_access_evidence",
    "synthetic stage-A1 host console panel observation only, under the caller's private sandbox; loopback only, no live records": "records.rehearse_host_console",
    "synthetic stage-9 fact-sheet rehearsal inputs only (fictional message, seed and content) under an empty private sandbox; no live records, sends or catalog store": "records.rehearse_facts",
    "synthetic stage-5 save-and-extract rehearsal files only (stdlib-built message, PDF and PNG, stage results, no-send counts) under an empty private sandbox; no live mailbox, records, OCR or sends": "records.rehearse_extract",
    "synthetic stage-6 OCR rehearsal files only (stdlib-built message and two-page PDF, a real local OCR receipt of fictional words, page methods, no-send counts) under an empty private sandbox; no live mailbox, records or sends": "records.rehearse_ocr",
    "review-only stage case exhibit (exhibit.json, EXHIBIT.md) written once into a new caller-named private directory; reads rehearsal outputs, no live records, sends or catalog store": "records.rehearsal_case_exhibit",
    "A6 phone enrolment: public passkey records (no secret material) in the operator's enrolment dir and page response bytes; no catalog store": "records.console_phone_enrol records.phone_enrol",
    "generated drafts, exports and public content, no catalog store": """
        meetings
        outbox outbox_batch social_instagram""",
    "other local files with no catalog store": """
        agency_cards approval cli
        law map_controller sources_cmd records.ask_parity records.asks_propose records.coverage_propose""",
    "agenda PDF bytes to the converter's stdin pipe only; no file written": "meeting_pdf_scan",
    "append-only 0600 go-live evidence metadata in an explicit directory; no copied receipt bytes or catalog store": "records.golive_record",
    "stdout or explicit --out only: plain-text sitting packet of operator-copied metadata (check states, hashes, rollback reference); no copied evidence bytes, catalog store or send": "records.golive_bundle",
    "explicit --out only: new 0600 link-evidence report (message hashes, request/agency ids, sender domains, dates, fixed signals; never Subject text); no catalog store, queue or link write": "records.outcomes.link_evidence",
}
MODULE_UNKNOWN = {module: reason for reason, names in _MODULES.items() for module in names.split()}

# Every write-capable function of a module with no catalog store, by identity; a new or renamed one fails until it is listed here.
MODULE_FUNCTIONS = {
    'records.preswitch': ('probe_forms',),  # synthetic probe files only; generated bytes, never record bytes, under a private temp dir the command removes
    'records.packet_changes': ('export_changes',),  # PUB-BRIDGE-1: 0600 approved-change copies + active manifest in a private host export; never record objects, project writes or publication
    'records.campaign_readiness': ('main',),  # stdout only: states and fixed codes; reads project inputs, writes no store
    'records.ask_parity': ('main',),  # TSV/JSON to stdout only; reads local drafts, writes no store or confirmation
    'records.asks_propose': ('encode', 'propose', 'write_proposals'),  # FLK-REC-3: encode is in-memory TSV; propose/write_proposals create only private agency-asks/K.proposed.tsv (0600, no-clobber, dry run default); never K.tsv, no store
    'records.coverage_propose': ('encode', 'propose', 'write_proposals'),  # FLK-REC-7: encode is in-memory TSV; propose/write_proposals create only private followup-coverage/K.proposed.tsv (0600, no-clobber, dry run default, confirmed_by empty); never K.tsv, no store
    'agency_cards': ('main',),
    'approval': ('verify',),
    'cli': ('initialize',),
    # one whole alpr_policy/contract document (with its stale reading removed on request) or one policy_check/contract_check reading; temp in content/, fsync,
    # identity check, one rename
    # Organizer-maintained public schedule content, not a private-person store.
    'law': (
        '_apply_sheet_output', '_review_sheet_output', '_write_private', 'main', 'write_review_sheet',
        'write_sheet'
    ),
    'map_controller': ('main',),
    'meetings': ('write_matters', 'write_meetings',),
    'meeting_pdf_scan': ('_convert',),  # os.write of in-memory PDF bytes to pdftotext's stdin pipe; no file, no store
    'outbox': ('main',),
    'outbox_batch': ('_write', 'export',),
    'records.agency_reconciliation': ('run',),
    'records.agency_run.events_ingest': ('_write', 'run', 'write_outputs',),  # new 0600 events.tsv, manual-events.jsonl, unclassified.tsv in an empty --out outside the mail store; reads receipts only, sends nothing
    'records.agency_run.evidence_index': ('main', 'write_private',),  # EVIDENCE-INDEX.md and evidence-index.tsv, 0600 exclusive-create in a new empty --out outside the records root; read-only on the root, no network, sends nothing
    'records.agency_run.pages': ('main',),  # pages/*.txt and inventory.tsv, 0600 in a new empty --out outside the records root; read-only on the root, never runs OCR, no network, sends nothing
    'records.agency_run.lint_all': ('main',),  # with --receipt only: one new 0600 receipt of hashes and fixed codes at an owner-chosen path; never writes the draft or inputs
    'records.agency_run.lint_receipt': ('write',),  # exclusive-create 0600 records-agency-lint-receipt-v1; no path, name or matched text inside
    'records.analysis_bridge': ('_log', '_merge_csv', '_place', 'receive',),  # retained 0600 run store, append-only ledger and review-input files under the operator analysis root; writes no fact, sends nothing
    'records.analysis_config': ('_create_candidate', 'main', 'write_config',),  # one 0600 review-config.json under the operator analysis root, only when flock_review --check passes; --scaffold adds only an exclusive 0600 profiles/S.json.candidate; no store, sends nothing
    'records.arrival': ('consume', 'main', 'mark_pending', 'scan_drop_status', 'stamp',),
    'records.arrival_summary': ('capture_baseline',),
    'records.catalog': ('capture_file', 'import_catalog',),
    'records.catalog_links': ('_lock', '_write_new', 'run',),
    'records.catalog_stage': ('CatalogAdapter.preserve_card',),
    'records.e2e_proof': ('replay', 'replay.console', 'replay.telegram_text', '_apply_seed', '_seed_file', '_followup_files', '_private_file',),  # replay writes only under a new --out proof dir (OUT_EXISTS refuses reuse); _apply_seed writes only the replay sandbox ledger and its fact-sheets file (SEED_NOT_SANDBOX refuses any other project); _private_file (--with-adoption, called only by _prepare_adoption after the sandbox-marker guard: ADOPTION_NOT_SANDBOX refuses any other project) writes only the generated synthetic .example.invalid mail export and owner adoption config as new 0600 files under the replay sandbox, or accepts byte-identical existing ones; sends and publishes nothing
    'records.export_clearance': ('clearance',),
    'records.project_init': ('_write', '_starters', 'init_project',),  # one new private records project: campaign.json, .campaign-root, empty records root and queue, plus disabled starters (followup-settings.json, header-only agency-retention.csv, README-only agency-asks/ and followup-coverage/); refuses an existing root; sends nothing
    'records.first_request': ('main',),  # prints a draft to stdout; --queue appends only via the approval journal
    'records.agency_response_sheet': ('main',),  # writes only the new --out sheet outside the project
    'records.agency_policy_matrix': ('main', '_write_new'),  # one new 0600 --out TSV (O_EXCL, no symlink); empty verdict columns; sends and publishes nothing
    'records.extract.ocr': (
        '_hold', '_index', '_link_new', '_page_lock', '_prune_unrecorded', '_publish_blocked_disposition',
        '_reconcile_page', '_write_new', 'extract_image_only_pages'
    ),
    'records.extract.vision': ('run_fallback',),
    'records.extraction_ledger': ('store_blob',),
    'records.extraction_routes': ('_child', '_run_image_ocr', '_run_page_ocr', '_write', 'extract',),
    'records.gates.batch_report': ('main',),
    'records.gates.collect_reviews': ('main',),
    'records.gates.reconcile_coverage': ('main',),
    'records.gates.safe_output': ('write_private',),
    'records.gates.validate_findings': ('main',),
    'records.golive_gate': ('_write_receipt', 'main'),  # new 0600 receipt only in the explicit --out directory
    'records.golive_gate_pack': ('main', 'write_spec'),  # one new 0600 O_EXCL spec file (static gate definition plus operator pins) only in the explicit --out directory
    'records.golive_bundle': ('main',),  # prints the packet to stdout or delegates one new 0600 file to golive_gate._write_receipt under explicit --out
    'records.intake.document_drop': ('capture',),
    'records.intake.eml_export': ('_ensure_private', '_write_private', 'export_message',),
    'records.intake.folder': (
        'atomic', 'extract', 'inventory', 'inventory.record', 'report', 'seal_blob', 'worker', 'worker.child',
        'worker.emit'
    ),
    'records.intake.local_capture': ('_store', 'capture',),
    'records.intake.mail_delta': ('import_receipt', 'stage_source',),
    'records.intake.mail_wire': ('store',),
    'records.admin_panel': ('_Handler._send', '_load_system', 'main', 'write_snapshot',),  # loopback panel: snapshot file + response bytes, owner-only; sends nothing
    'records.approval_queue': ('_append_atomic', '_open_file', 'main',),  # approvals/queue.jsonl drafts and mail-drafts.jsonl placements (records.mail_drafts writes only through it): temp file + rename, whole or nothing; sends nothing
    'records.model_advice': ('_write', 'main', 'write_run_model_advice',),  # private shadow advice files; no item text
    'records.intake.repair_intake': ('run',),
    'records.intake.scope_quarantine': ('first_lock', 'quarantine',),  # first_lock: an empty run.lock, as a run makes it
    'records.ledger.reconcile': ('main',),
    'records.ledger.store': ('capture_database', 'initialize',),
    'records.ledger_catalog': ('_write_new', 'export',),
    'records.console_calendar': ('main', 'serve',),  # main --ics writes one owner-chosen 0600 file; serve answers GET only
    'records.comparison_worksheet': ('_write', 'main',),  # one new 0600 worksheet in a safe existing directory outside the checkout, store and project; candidates are reviewed facts, no store write, sends nothing
    # DF2307-03 scope amendment approved by G (receipt 71829429): retain this writer inventory entry.
    'records.tracker_update_proposals': ('_publish', 'build',),  # one new 0700 directory of two 0600 files outside the project; build only renders bytes in memory; never the live tracker, ledger or a store; sends nothing
    'records.comparison_input': ('main',),  # one new 0600 fact-sheets file via the worksheet's exclusive no-clobber writer; reads the store, never writes it, sends nothing
    'records.console_documents': ('main',),  # --html writes one new owner-chosen review file (open mode x); read-only otherwise, sends nothing
    'records.console_export': (
        '_backup_ledger', '_copy_file', '_unpack', '_write_fd', 'build', 'export_main', 'install', 'write_model', 'write_tar',
    ),  # DFGL-16 private console copy: export only reads the project and writes a new tree (a new --out dir or a temp dir streamed to stdout as tar); import writes only a new sealed 0500/0400 export and the relative current pointer under an owner-only 0700 --out root; never copies approvals, packets, public-update or mail journals; sends nothing
    'records.ledger_catalog_acceptance': ('_connect', '_locked',),
    'records.legacy_adoption': ('apply_batch', 'build_manifest', 'legacy_main', 'manifest_main', 'write_manifest', 'write_proposal',),  # build_manifest only serialises in memory, manifest_main calls write_manifest, legacy_main is the old main; write_manifest creates only the one explicit private 0600 inventory file (exclusive; never overwrites)
    'records.mail_adoption': ('_snapshot_db', 'main',),  # main --write-resolution-policy-proposal writes one new 0600 file via mail_resolution_proposal
    'records.mail_arrival': ('_replace', 'main',),  # metadata-only arrival stamps and atomic 0600 mail-poll health state under the private runtime; no mail or project writes
    'records.mail_poll': ('_poll_receipt', '_write_once', 'poll',),
    'records.mail_seen': ('_mark', '_undo',),  # AGE-6488: 0600 runs/mail-seen-*.json lists of message numbers only; no address, header or text
    'records.records_backup': ('backup_main', 'check_main',),  # backup_main appends DIR/backup-digests.jsonl (0600) after a verified local backup set; check_main is read-only on the backup dir and writes only the pipeline-health alert files in the separate <into>-alerts dir; never off-box
    'records.daily_backup': ('Store.__init__', 'Store.commit', 'Store.copy', 'Store.seal', 'digest', 'fold', 'logged', 'restore'),  # AGE-6674: 0400 copies and private lists under the backup folder, one 0600 row of codes and counts in <into>-alerts, a restore into a new 0700 folder; the project is only read; never off-box
    'records.quiescence_audit': ('main',),  # writes only the 0600 evidence file --out, outside the project
    'records.writer_lease': ('wake',),  # one empty 0600 dot-file created and removed in RUNTIME/arrival; nothing persists
    'records.holds': ('_commit', '_write_receipt',),  # HOLD-RELEASE-1: one new 0600 receipt (sha256 prefixes and codes) in an owner-only dir outside the project; the ledger write is attempt counters only
    'records.mail_resolution_census': ('inventory',),
    'records.mail_resolution_proposal': ('write_proposal',),  # one new 0600 policy proposal outside the project; no ids on stdout
    'records.native_extract': ('_write_private', 'run', 'write_awaiting_ocr', 'write_failure_manifest', 'write_private_list',),
    'records.catalog_new': ('run',),  # stage-8 opt-in: catalog stage via the existing runner + one counts-only 0600 runs/catalog-new-<run>.json
    'records.ocr_closure': ('load_cas_page', 'load_cas_vision',),
    'records.ocr_model_check': ('_write_new', 'correct', 'prepare', 'verify',),  # AGE-2698: page PNGs, exported OCR text and checks.json into one new 0700 operator dir outside the project; AGE-2758: corrections.json in that same dir
    'records.ocr_review': ('_append', 'export',),  # AGE-2758: mark and correct append through _append (reviews.jsonl, corrections.jsonl)
    'records.ocr_stage': (
        'OcrStage._publish', 'OcrStage.locked', 'OcrStage.process', '_copy_verified', '_publish_noreplace',
        '_write_private', 'main', 'transcribe_png_main'
    ),
    'records.outcomes.comparison': ('_publish_pair', '_stage_file',),
    'records.outcomes.received_items': ('write_run_received_items',),
    'records.outcomes.unmatched': ('append_link', 'write_run_unmatched',),  # private link audit (including actor) and unmatched metadata; listed unknown at runtime
    'records.outcomes.release_links': ('write_run_release_links',),
    'records.outcomes.link_evidence': ('main', 'write_new'),  # C1: one new 0600 --out report (O_EXCL, no follow); reads the queue and ledger snapshot read-only
    'records.outcomes.analysis_ready': ('write_run_analysis_ready',),
    'records.analysis_export': ('_run_files', '_tar', '_write', 'main',),  # read-only export: stdout tar or new 0600 folders under an owner-chosen --out outside the project; sends nothing
    'records.draft_promote': ('_receipt',),  # private 0600 append-only promotion receipt; private lock via approval_queue safe primitives; proposes only, never sends or publishes
    'records.agency_draft_export': ('export',),  # new 0600 review-copy JSON files under an owner-chosen --out outside the project; dry-run import only, never applies or sends
    'records.analysis_packets': ('main',),  # appends one 0600 receipt line per packet and calls only public_packets.propose (a pending packet needs G's signed approval); sends nothing
    'records.finding_review': ('_locked_append', 'main',),  # one append-only hash-chained 0600 line per signed approve or reject in .analysis/finding-reviews.jsonl under the operator analysis root; sends and publishes nothing
    'records.outcomes.timeline': ('write_run_timeline',),
    'records.outcomes.response_items': ('write_run_response_items',),
    'records.outcomes.factsheets': ('write_run_factsheets',),
    'records.outcomes.gap_proposals': ('write_run_gap_proposals',),
    'records.outcomes.reading': ('main',),
    'records.outcomes.register': ('write_for_run',),
    'records.outcomes.textstate': ('write_run_textstate',),
    'records.portal.download': ('processing_lock',),
    'records.portal.engine': ('_download',),
    'records.portal.ledger_adapter': ('WP1LedgerAdapter._copy_cas',),
    'records.portal.store': ('Queue.__init__', 'Queue.lock', 'Queue.promote',),
    'records.finding_review_apply': ('_receipt',),  # DF2007-06: one 0600 O_APPEND receipt line (entry id, UTC time, outcome; no signature, claim or reason) per final finding-decision outcome in .analysis/finding-decisions-applied.jsonl; the review writer it calls is the classified finding_review one; sends and publishes nothing
    'records.console_apply': ('_receipt',),  # DFGL-16C: one 0600 O_APPEND receipt line per final decisions-apply outcome under the approval store lock; the writers it calls are the existing classified ones; no send
    'records.console_journal': ('append', '_new_form_token',),  # DFGL-16B decision journal outside the export: one 0600 O_APPEND line per validated console decision under flock; no live-project or export write, no signature check; sends nothing. _new_form_token (G card 54): one 0600 J/form-token holding the console's random CSRF form token, made once without the journal lock (private temp + hard link, temp removed); no personal data
    'records.console_manual_events': ('append_events', 'post',),  # actor-bearing local-console manual events: append-only journal line and timeline refresh; nothing sent or published
    'records.console_phone': ('serve',),  # A6 PHONE-SIGN-2: serve writes only the static tap script bytes to the HTTP response on GET; the POST journals via the classified console_journal.append; no file write, no signature check, sends nothing
    'records.console_phone_enrol': ('serve',),  # A6 PR 3: serve answers GET with page/script response bytes only; the POST record write is phone_enrol.store
    'records.phone_enrol': ('store',),  # A6 PR 3: one new 0600 public passkey record (O_EXCL) in the operator's enrolment dir; no secrets, trusts nothing, sends nothing
    'records.public_packets': (
        '_Locked.__enter__', '_Locked.append', '_replace', 'main',
    ),  # private packet journal (actor/signature history), lock and the site-content change file; nothing is published or deployed
    'records.public_updates': (
        '_Locked.__enter__', '_Locked.append', '_replace', 'advance', 'kill', 'main', 'retract',
    ),  # private journal (actor/signature history), lock, OFF/kill switches and derived feed; no transport or publication
    'records.publish': ('_apply', '_approve_locked', '_restore', '_write',),
    'records.packet_staging': ('stage',),  # AGE-744: one G-signed packet -> private proposal files + ledger rows, then publish.approve/publish to a private staging dir; nothing sent or made public
    'records.recovery.backup': ('backup', 'copy_exact', 'restore', 'snapshot_ledger', 'write_new',),
    'records.recovery.backup_v2': ('_snapshot_quiescent', 'backup_v2', 'restore_v2',),
    'records.recovery.publication': (
        'PublicationOutbox.__init__', 'PublicationOutbox.execute', 'PublicationOutbox.lock',
        'atomic_public_artifact'
    ),
    'records.rehearse_arrival': ('_claim', '_render', 'run.write_stamp',),  # synthetic stamp snapshot, claim and render outputs in the explicit sandbox only
    'records.rehearsal_receipt': ('write',),  # Synthetic receipt only, written privately to an explicit output directory.
    'records.rehearse': ('_run_driver',),  # Synthetic receipt only, inside its fresh private sandbox.
    'records.rehearse_anchor': ('_write_private', 'anchor_missing', 'approve_signed', 'approve_wrong_key', 'make_signer', 'run',),
    'records.rehearse_engine_switch': ('_copy_pair', '_preswitch', '_render_pairs', '_save_json',),
    'records.rehearse_decisions': ('_apply_locked', 'run.init_project',),
    'records.rehearse_phone_sign': ('_enrol', 'run',),  # Sandbox allowed-signers file and marker only.
    'records.rehearse_backup': ('_capture_units', '_mark_sandbox', '_seed_project', '_write', 'run.verify'),  # synthetic sandbox only
    'records.rehearse_portal': ('_Handler.do_GET', '_mark_sandbox'),  # synthetic sandbox and loopback only
    'records.rehearse_monitoring': ('_add_report', '_observe', '_write_json',),
    'records.rehearse_followup_engine': ('_init_project', '_seed_inputs', '_write_json',),
    'records.first_draft_rehearsal': ('copy_inputs', 'run', 'seal_and_join', 'seal_and_join.seal'),
    'records.rehearse_findings': ('_csv_bytes', '_packet_import', '_put', '_seed',),  # sandbox marker, synthetic inputs, outbox move; _csv_bytes builds bytes in memory
    'records.rehearse_packets': ('_Rehearsal.project_approved_change', '_put',),  # synthetic sandbox only
    'records.rehearse_comparison': ('_inputs',),  # synthetic message, seed and content in the sandbox only
    'records.rehearse_sync': ('_mode', '_prepare_mailbox', '_unreadable_status_warns',),  # stand-in fetch mode file, sandbox project + stand-in script, a deliberately broken then restored status file; sandbox only
    'records.rehearse_digest_gates': ('run.observe',),  # counts-only rehearsal output in a fresh private sandbox
    'records.rehearse_access_evidence': ('run',),  # synthetic classification and marker only
    'records.rehearse_host_console': ('run',),  # synthetic export and panel observation in the sandbox only
    'records.rehearse_facts': ('_inputs',),  # fictional message, seed and content in the sandbox only
    'records.rehearse_extract': ('_Rehearsal._extract', '_Rehearsal._save', '_Rehearsal._write', '_Rehearsal.no_sends', 'run',),  # synthetic mail, extract stage results and no-send counts in the sandbox only
    'records.rehearse_ocr': ('_Rehearsal._write', '_Rehearsal.native_page_not_counted_as_ocr', '_Rehearsal.no_sends', '_Rehearsal.ocr_page_bound', '_Rehearsal.save_mail', '_Rehearsal.tools_ready', '_raster', 'run',),  # synthetic scan, real OCR receipt of fictional words, page methods and no-send counts in the sandbox only
    'records.rehearse_adoption': ('_fenced', '_flip', '_marker',),  # sandbox marker, child audit hook inside the sandbox, one flipped byte of the synthetic export
    'records.review_bundle': ('_locked', '_new',),
    'records.run': (
        'Pipeline.stage_catalog', 'root_lock'
    ),
    'records.run_orchestrator': (
        'atomic_write_json', 'cmd_abort', 'cmd_notify_fallback', 'execute',
        # cmd_notify_suppressed (G64 attended run): fixed skipped status only;
        # no record bytes, new personal-data kind, or send.
        'cmd_notify_suppressed', 'write_notify_alert'
    ),
    'records.run_stages': ('backup_adoption_dbs', 'stage_outputs',),
    # Both entry points call _write_alerts_locked under the private directory lock.
    # _put still writes only the 0600 health alert and its clearance, without message content.
    'records.pipeline_health': ('_put', 'main', 'write_alerts'),
    'records.console_check': ('_record_alerts',),
    'records.rehearse_console': ('_build_export', '_get'),
    'records.rehearsal_case_exhibit': ('_write_new', 'main'),  # exhibit.json + EXHIBIT.md into a new 0700 dir, mode 0600
    'records.runner.canonical_mail': ('CanonicalMailBackend._capture_verification',),
    'records.runner.core': ('journal', 'run', 'writer_lock',),
    'records.runner.export_proof': ('ExporterWrapper.prepare', 'export_lock',),
    'records.runtime': ('check',),
    'records.schedule_snapshot': ('main',),  # validated metadata-only host snapshot, mode 0600 + atomic replace
    'records.site_prs': ('_write', 'snapshot',),  # DF2007-09: validated captured-PR metadata only, mode 0600 + atomic replace
    'records.understanding.cli': ('_write', 'run',),
    'social_instagram': ('_png', 'build_instagram',),  # AGE-6605/6607: offline drafts (SVG, optional PNG, caption and alt text, index.html) from an organizer-reviewed public manifest in a new 0700 kit/instagram/<batch>; _png draws in a temporary folder it removes; no store read, nothing posted
    'sources_cmd': ('_batch_write', '_rewrite', '_write_atomic', 'add_source',),
    'records.golive_record': ('append',),
}


def inventory_problems(detected, module_functions=None):
    """What is not pinned: a writer function the constants above do not classify by identity, a module with no
    classification reason, or a pin that is stale."""
    module_functions = MODULE_FUNCTIONS if module_functions is None else module_functions
    problems = []
    for module, functions in sorted(detected.items()):
        if module not in FUNCTION_LEVEL_MODULES and module not in MODULE_UNKNOWN:
            problems.append(f"unclassified writer module {module}")
        for function in sorted(functions):
            name = f"{module}.{function}"
            if name in CATALOG_WRITERS or name in FUNCTION_UNKNOWN or function in module_functions.get(module, ()):
                continue
            problems.append(f"unclassified writer {name}")
    pinned = {f"{m}.{f}" for m, fs in detected.items() for f in fs}
    listed = {f"{m}.{f}" for m, fs in module_functions.items() for f in fs}
    problems += [f"stale pin {name}" for name in sorted((set(CATALOG_WRITERS) | set(FUNCTION_UNKNOWN) | listed) - pinned)]
    problems += [f"stale module pin {m}" for m in sorted(set(MODULE_UNKNOWN) - set(detected))]
    problems += [f"module pinned twice {m}" for m in sorted(set(module_functions) & FUNCTION_LEVEL_MODULES)]
    return problems


class WriterInventoryTests(unittest.TestCase):
    package = REPO_ROOT / "campaign_tool"

    def test_writer_inventory_cannot_silently_grow(self):
        detected = detect_writers(self.package)
        self.assertEqual(inventory_problems(detected), [])
        # Synthetic additions fail the same check (it is not a registry-only comparison).
        self.assertEqual(inventory_problems({**detected, "kit_brand_new": {"save"}}),
                         ["unclassified writer module kit_brand_new",
                          "unclassified writer kit_brand_new.save"])
        grown = {**detected, "social_instagram": detected["social_instagram"] | {"brand_new_save"}}
        self.assertEqual(inventory_problems(grown), ["unclassified writer social_instagram.brand_new_save"])
        self.assertEqual(inventory_problems(detected, {**MODULE_FUNCTIONS, "kit": ("x",)}),
                         ["stale pin kit.x", "module pinned twice kit"])

    def test_detector_sees_a_new_writer_in_source(self):
        with tempfile.TemporaryDirectory(prefix="synthetic-writers-") as tmp:
            (Path(tmp) / "newmod.py").write_text(
                "import os\n\ndef save(p):\n    with open(p, 'w') as f:\n        f.write('x')\n\n"
                "def keep(p):\n    os.replace(p, p + '.old')\n\ndef read(p):\n    return open(p).read()\n", encoding="utf-8")
            self.assertEqual(detect_writers(tmp), {"newmod": {"save", "keep"}})


if __name__ == "__main__":
    unittest.main()
