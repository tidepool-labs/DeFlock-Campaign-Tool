"""Records engine command line; services remain explicit and separately enabled."""
import argparse
import importlib
import os
import sys

COMMANDS = {
    "draft-import": ("draft_import", "main"),
    "agency-draft-export": ("agency_draft_export", "main"),
    "draft-promote": ("draft_promote", "main"),
    "console-export": ("console_export", "export_main"),
    "decisions-apply": ("console_apply", "main"),
    "scheduled-send": ("host_scheduled_sender", "main"),
    "scheduled-refusals": ("send_receipts", "main"),
    "scheduled-claim": ("host_send_claim", "main"),
    "scheduled-host-runner": ("scheduled_host_runner", "main"),
    "console-import": ("console_export", "import_main"),
    "denials": ("denial_log", "main"),
    "deadlines": ("deadline_calc", "main"),
    "followup-engine": ("followup_engine", "main"),
    "followup-route": ("followup_route", "main"),
    "asks-propose": ("asks_propose", "main"),
    "coverage-propose": ("coverage_propose", "main"),
    "followup-state": ("followup_state", "main"),
    "events-import": ("events_import", "main"),
    "requests-import": ("requests_import", "main"),
    "doctor": ("runtime", "main"),
    "validate-findings": "gates.validate_findings",
    "reconcile-coverage": "gates.reconcile_coverage",
    "collect-reviews": "gates.collect_reviews",
    "batch-report": "gates.batch_report",
    "version": "release_manifest",
    "scan-public": "public_scan",
    "run": ("run", "main"),
    "document-import": ("document_import", "main"),
    "status": ("run", "status_main"),
    "arrival": ("arrival", "main"),
    "adopt-mail": ("mail_adoption", "main"),
    "mail-poll": ("mail_poll", "main"),
    "approve": ("publish", "approve_main"),
    "approvals": "approval_queue",
    "drafts": ("approval_queue", "drafts_main"),
    "followups": "followup_clock",
    "next-steps": ("next_steps", "main"),
    "e2e-proof": ("e2e_proof", "main"),
    "golive": ("golive_ledger", "main"),
    "golive-next": ("golive_next", "main"),
    "golive-record": ("golive_record", "main"),
    "golive-gate": ("golive_gate", "main"),
    "rehearse": ("rehearse", "main"),
    "project-init": ("project_init", "main"),
    "mail-drafts": ("mail_drafts", "main"),
    "mail-send": ("mail_send", "main"),
    "publish": ("publish", "publish_main"),
    "reopen": ("publish", "reopen_main"),
    "health": ("schedule", "health_main"),
    "pipeline-health": ("pipeline_health", "main"),
    "console-check": "console_check",
    "release-links": ("outcomes.release_links", "main"),
    "playbook": ("playbook", "main"),
    "ask-parity": ("ask_parity", "main"),
    "items": ("item_tiers", "main"),
    "holds": ("holds", "main"),
    "followup-draft": ("followup_drafter", "main"),
    "precedent": ("precedent", "main"),
    "public-updates": ("public_updates", "main"),
    "public-packets": ("public_packets", "main"),
    "packet-stage": ("packet_staging", "main"),
    "law-package": ("law_package_check", "main"),
    "agency-policies": ("agency_policies", "main"),
    "agency-events": ("agency_run.events_ingest", "main"),
    "agency-policy-matrix": ("agency_policy_matrix", "main"),
    "agency-retention": ("agency_retention", "main"),
    "agency-lint-cites": ("agency_run.lint_cites", "main"),
    "agency-evidence": ("agency_run.evidence_index", "main"),
    "agency-pages": ("agency_run.pages", "main"),
    "agency-status": ("agency_run.status", "main"),
    "agency-cross-logs": ("agency_run.cross_logs", "main"),
    "agency-lint-asks": ("agency_run.lint_asks", "main"),
    "agency-lint": ("agency_run.lint_all", "main"),
    "agency-lint-quotes": ("agency_run.lint_quotes", "main"),
    "agency-lint-out": ("agency_run.lint_out", "main"),
    "agency-lint-precedent": ("agency_run.lint_precedent", "main"),
    "agency-response-sheet": ("agency_response_sheet", "main"),
    "agency-next": ("agency_next", "main"),
    "first-request": ("first_request", "main"),
    "model-advice": ("model_advice", "main"),
    "site-prs": ("site_prs", "main"),
    "panel": ("admin_panel", "main"),
    "phone-key": ("phone_enrol", "main"),
    "calendar": ("console_calendar", "main"),
    "documents": ("console_documents", "main"),
    "schedule": ("schedule", "schedule_main"),
    "analysis-config": ("analysis_config", "main"),
    "analysis-export": ("analysis_export", "main"),
    "analysis-packets-import": ("analysis_packets", "main"),
    "finding-review": ("finding_review", "main"),
    "analysis-sync": ("analysis_bridge", "sync_main"),
    "analysis-tick": ("analysis_bridge", "tick_main"),
    "backup": ("records_backup", "backup_main"),
    "backup-verify": ("records_backup", "verify_main"),
    "backup-check": ("records_backup", "check_main"),
    "campaign-readiness": ("campaign_readiness", "main"),
    "comparison-worksheet": ("comparison_worksheet", "main"),
    "comparison-input": ("comparison_input", "main"),
    "quiescence-audit": ("quiescence_audit", "main"),
    "writer-lease": ("writer_lease", "main"),
    "tracker-proposals": ("tracker_update_proposals", "main"),
    "units-diff": ("units_diff", "main"),
    "outcomes-diff": ("outcomes.changes", "main"),
    "link-evidence": ("outcomes.link_evidence", "main"),
}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command == "run":
        from .runtime import platform_status, require
        # Windows cannot even import the Linux fcntl-based intake module.
        if not platform_status()["supported"]:
            require()
            return 2
    # Worker-side admission (WP-19-1 slice 4), held for this process's lifetime. Exempt: the lease tool itself, and
    # only `arrival mark-pending`, which must queue an arrival that comes in during a window instead of losing it.
    exempt = args.command == "writer-lease" or (args.command == "arrival" and args.arguments[:1] == ["mark-pending"])
    if not exempt:
        from .writer_lease import EXIT_HELD, EXIT_INVALID, HELD, LeaseError, worker_admission
        try:
            worker_admission()
        except LeaseError as error:
            print(f"records {args.command}: {error.code}", file=sys.stderr)
            return EXIT_HELD if error.code == HELD else EXIT_INVALID
    target = COMMANDS[args.command]
    module_name, function = target if isinstance(target, tuple) else (target, "main")
    module = importlib.import_module("." + module_name, __package__)
    sys.argv = [sys.argv[0] + " " + args.command, *args.arguments]
    return getattr(module, function)()
