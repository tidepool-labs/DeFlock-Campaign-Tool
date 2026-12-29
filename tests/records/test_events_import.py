"""Synthetic staged events: mapping, refusals, idempotency and timeline integration."""
import contextlib
import csv
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from campaign_tool.records import events_import as ei
from campaign_tool.records import approval_queue, cli, console_board, followup_clock, followup_state
from campaign_tool.records import console_manual_events as cm
from campaign_tool.records.outcomes import timeline as tl

EXPECTED = ("sent", "acknowledged", "extension notice", "promised date", "determination",
            "production", "production", "denial", "no records", "fee estimate",
            "our follow-up sent", "our follow-up sent", "our follow-up sent",
            "clarification requested", "call", "portal check", "closed")


def row(ident, kind, ref="REF-1", **changes):
    return dict.fromkeys(ei.COLUMNS, "") | dict(event_id=ident, event_type=kind, request_ref=ref,
        agency="Synthetic Alpha PD", date="2026-11-05", what_happened="Synthetic event") | changes


def tsv(rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=ei.COLUMNS, delimiter="\t")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode()


class EventsImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        self.stage = self.project / "agency-events"
        self.stage.mkdir()
        (self.stage / "request-map.csv").write_text(
            "request_ref,agency_key,request_id\nREF-1,alpha-pd,req-1\nREF-1,beta-pd,req-2\n")
        self.journal = self.project / "manual-events.jsonl"
        self.rows = [row("E-" + str(i), kind) for i, kind in enumerate(ei.TYPE_MAP)]
        self.rows += [row("clock1", "clock_start"), row("clock2", "clock_due"),
                      row("context", "unknown", "context"),
                      row("third", "request_sent", "Other (third party)"),
                      row("unknown", "not_a_type"), row("missing", "request_sent", "REF-404")]
        self.stage_rows(self.rows)

    def stage_rows(self, rows):
        (self.stage / "alpha-pd.tsv").write_bytes(tsv(rows))

    def command(self, *args, agency_key="alpha-pd", project=None):
        output = io.StringIO()
        with patch.object(sys, "argv", ["records", "events-import", "--project", str(project or self.project),
                                        "--agency-key", agency_key, *args]), contextlib.redirect_stdout(output):
            code = cli.main()
        return code, output.getvalue()

    def test_closure_requires_unique_request(self):
        from tests.records.test_timeline import clock, make_project, row as request

        self.stage_rows([row("close", "closed")])
        code, output = self.command("--apply")
        self.assertEqual((code, json.loads(output)["added"]), (0, 1))
        original = self.journal.read_bytes()
        late = clock(state="past_due_reminder", due="2026-10-20")
        for case, canonical, other_ref, closed, overdue, held in (
                ("overlap", "req-1", "req-1", [], ["REF-1", "REF-2", "req-1"], ["REF-1", "req-1"]),
                ("canonical", "req-1", "REF-3", ["REF-1"], ["REF-2", "REF-3"], []),
                ("external", "req-4", "REF-3", ["req-1"], ["REF-2", "REF-3"], []),
                ("same ID on one row", "req-1", "REF-3", ["req-1"], ["REF-2", "REF-3"], [])):
            with self.subTest(case=case):
                first_ref = "req-1" if case in ("external", "same ID on one row") else "REF-1"
                first = request(first_ref, "alpha-pd", canonical, late)
                second = dict(request(other_ref, "alpha-pd", deadline=late), ledger_request_id=None)
                other_office = request("REF-2", "beta-pd", "req-1", late)
                doc = {"schema": followup_clock.REGISTER_SCHEMA, "as_of": "2026-11-06",
                       "requests": [first, second, other_office]}
                project = make_project(self.project / case, doc)
                journal = project / self.journal.name
                journal.write_bytes(original)
                tl.write_run_timeline(project, "run1")
                timeline_file = project / "run-outputs" / "run1" / "outcomes" / "timeline.json"
                report = json.loads(timeline_file.read_text())
                self.assertEqual(sorted(r["request_id"] for r in report["requests"] if r["closed"]), closed)
                self.assertEqual(report["unmatched"]["manual"], int(bool(held)))
                model = {"timeline": {"state": "ok", "doc": report}, "tiers": {"state": "absent"}}
                board = console_board.board_rows(model, tl._day(doc["as_of"]))
                self.assertEqual(sorted(r["request_id"] for r in board if console_board.keep(r, "overdue")), overdue)
                self.assertEqual(sorted(r["request_id"] for r in board if r["owner"] == "coordinator"
                                        and "identity" in r["next_action"]), held)
                states = followup_state.classify_run(project, "run1")["requests"]
                self.assertEqual(sorted(r["request_id"] for r in states if r["state"] == "closed"), closed)
                if held:
                    self.assertEqual(sorted(r["request_id"] for r in states if r["state"] == "unknown"), held)
                self.assertEqual(journal.read_bytes(), original)

    def test_ambiguous_clocks_held_before_queue_write(self):
        from tests.records.test_timeline import clock, make_project, row as request

        late = clock(state="past_due_reminder", due="2026-10-20")
        first = request("REF-1", "alpha-pd", "req-1", late)
        second = dict(request("req-1", "alpha-pd", deadline=late), ledger_request_id=None)
        other_office = request("REF-2", "beta-pd", "req-1", late)
        project = make_project(self.project, {"schema": followup_clock.REGISTER_SCHEMA, "as_of": "2026-11-06",
                                              "requests": [first, second, other_office]})
        settings_file = project / followup_clock.SETTINGS_FILE
        settings_file.write_text(json.dumps({"schema": followup_clock.SETTINGS_SCHEMA,
                                             "default": {"autonomy": "draft"}}))
        settings_file.chmod(0o600)
        queued = followup_clock.queue_followups(project, "run1")
        self.assertEqual([(r["agency_id"], r["request_id"]) for r in approval_queue.load_queue(project)],
                         [("beta-pd", "REF-2")])
        self.assertEqual((queued["created"], queued["skipped_issue"]), (1, 2))

    def test_other_timeline_evidence_uses_same_unique_binding(self):
        from tests.records.test_timeline import build, reg, row as request

        scope = {"agency_id": "ag1", "request_id": "L-1"}
        approved = {**scope, "id": "draft-1", "kind": "followup", "status": "approved", "created_at": "2026-11-04"}
        sent = {**scope, "state": "sent", "sent_at": "2026-11-04", "idempotency_key": "sent-1"}
        received = {"items": [{**scope, "item_id": "in-1", "kind": "records", "received_at": "2026-11-05"}]}
        unresolved = build(reg(request(), request("L-1", ledger="L-2")), received, drafts=[approved], outbox=[sent])
        self.assertEqual(unresolved["unmatched"], {"item": 1, "draft": 1, "outbox": 1, "manual": 0})
        self.assertTrue(all(not r["events"] for r in unresolved["requests"]))
        resolved = build(reg(request(), request("R-2", ledger="L-2")), received, drafts=[approved], outbox=[sent])
        self.assertEqual(resolved["unmatched"], {"item": 0, "draft": 0, "outbox": 0, "manual": 0})
        self.assertEqual([len(r["events"]) for r in resolved["requests"]], [3, 0])

    def test_dry_run_refusal_allow_apply_timeline_and_repeat(self):
        code, output = self.command()
        result = json.loads(output)
        self.assertEqual(code, 1)
        self.assertEqual(result["skipped"], 4)
        self.assertEqual(result["unmapped"], ["unknown", "missing"])
        from collections import Counter
        self.assertEqual(result["mapped"], dict(Counter(EXPECTED)))
        self.assertEqual(result["already_present"], 0)
        self.assertEqual(self.command("--apply")[0], 1)
        self.assertFalse(self.journal.exists())
        self.assertFalse((self.project / "approvals").exists())
        self.assertEqual(self.command("--allow-unmapped")[0], 0)
        self.assertFalse(self.journal.exists())
        code, output = self.command("--apply", "--allow-unmapped")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["added"], 17)
        events = tl.read_manual_events(self.journal)
        self.assertEqual([e["type"] for e in events], list(EXPECTED))
        self.assertTrue(all(e["agency_id"] == "alpha-pd" and e["request_id"] == "req-1"
                            and e["actor"] == "events.tsv import" for e in events))
        self.assertEqual(events[0]["event_id"], "tsv-alpha-pd-E-0")
        self.assertEqual(events[3]["new_date"], "2026-11-05")
        register = {"as_of": "2026-11-06", "requests": [
            {"agency_key": "alpha-pd", "ledger_request_id": "req-1"},
            {"agency_key": "beta-pd", "ledger_request_id": "req-2"}]}
        report = tl.build_timeline(register, {}, [], [], events, run_id="synthetic")
        self.assertEqual(len(report["requests"][0]["events"]), 17)
        self.assertEqual(report["requests"][1]["events"], [])
        self.assertNotIn("clarification requested", tl.EVENT_STAGE)
        original = self.journal.read_bytes()
        self.rows[0]["what_happened"] = "Changed source does not rewrite an existing id"
        self.stage_rows(self.rows)
        result = ei.run(self.project, "alpha-pd", apply=True, allow_unmapped=True)
        self.assertEqual((result["added"], result["already_present"]), (0, 17))
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)

    def collision_stage(self, stage, first, second):
        (stage / "request-map.csv").write_text(
            "request_ref,agency_key,request_id\nREF-1,a-b,req-long\nREF-1,a,req-short\n")
        ids = {"a-b": "c", "a": "b-c"}
        (stage / (first + ".tsv")).write_bytes(tsv([row(ids[first], "call")]))
        (stage / (second + ".tsv")).write_bytes(tsv([
            row("new", "portal_check"), row(ids[second], "closed", what_happened="Do not print this summary")]))
        return ids[second]

    def test_conflicting_import_refuses_both_orders_without_partial_append(self):
        for first, second in (("a-b", "a"), ("a", "a-b")):
            with self.subTest(first=first), tempfile.TemporaryDirectory(dir=self.project) as directory:
                project = Path(directory)
                stage = project / "agency-events"
                stage.mkdir()
                journal = project / "manual-events.jsonl"
                source_id = self.collision_stage(stage, first, second)
                self.assertEqual(self.command("--apply", agency_key=first, project=project)[0], 0)
                before = journal.read_bytes()
                for flags in ((), ("--apply", "--allow-unmapped")):
                    with self.subTest(flags=flags):
                        code, output = self.command(*flags, agency_key=second, project=project)
                        result = json.loads(output)
                        self.assertEqual((code, result["blocked"], result["refused"], result["already_present"]),
                                         (1, True, [source_id], 0))
                        self.assertNotIn("Do not print", output)
                        self.assertEqual(journal.read_bytes(), before)
                (stage / (second + ".tsv")).write_bytes(tsv([row("unique-close", "closed")]))
                code, output = self.command("--apply", agency_key=second, project=project)
                self.assertEqual((code, json.loads(output)["added"]), (0, 1))
                register = {"as_of": "2026-11-06", "requests": [
                    {"agency_key": "a-b", "ledger_request_id": "req-long"},
                    {"agency_key": "a", "ledger_request_id": "req-short"}]}
                timeline = tl.build_timeline(register, {}, [], [], tl.read_manual_events(journal), run_id="synthetic")
                self.assertEqual({r["agency_key"]: r["closed"] for r in timeline["requests"]},
                                 {first: False, second: True})

    def test_distinct_closures_close_both_requests_in_one_journal(self):
        closures = [("alpha-pd", "req-1", "close-alpha"), ("beta-pd", "req-2", "close-beta")]
        for agency, _, ident in closures:
            (self.stage / (agency + ".tsv")).write_bytes(tsv([row(ident, "closed")]))
            code, output = self.command("--apply", agency_key=agency)
            self.assertEqual((code, json.loads(output)["added"]), (0, 1))

        events = tl.read_manual_events(self.journal)
        self.assertEqual([(e["agency_id"], e["request_id"], e["event_id"], e["type"]) for e in events],
                         [(agency, request, f"tsv-{agency}-{ident}", "closed")
                          for agency, request, ident in closures])
        register = {"as_of": "2026-11-06", "requests": [
            {"agency_key": agency, "ledger_request_id": request} for agency, request, _ in closures]}
        timeline = tl.build_timeline(register, {}, [], [], events, run_id="synthetic")
        self.assertEqual({r["agency_key"]: r["closed"] for r in timeline["requests"]},
                         {"alpha-pd": True, "beta-pd": True})

    def test_conflict_after_preflight_is_refused_by_locked_writer(self):
        self.collision_stage(self.stage, "a-b", "a")
        seed = ei.plan((self.stage / "a-b.tsv").read_bytes(), {("REF-1", "a-b"): "req-long"}, "a-b")["events"]
        self.assertEqual(self.command(agency_key="a")[0], 0)
        self.assertFalse(self.journal.exists())

        def race(project, events, **kwargs):
            cm.append_events(project, seed, reject_conflicts=True)
            before = self.journal.read_bytes()
            try:
                return cm.append_events(project, events, **kwargs)
            finally:
                self.assertEqual(self.journal.read_bytes(), before)

        with patch.object(ei, "append_events", side_effect=race):
            self.assertEqual(self.command("--apply", agency_key="a"), (1, "events_import_invalid_input\n"))
        self.assertEqual(tl.read_manual_events(self.journal), seed)

    def test_same_agency_changed_type_date_or_request_is_not_a_replay(self):
        self.stage_rows([row("old", "call")])
        self.assertEqual(self.command("--apply")[0], 0)
        before = self.journal.read_bytes()
        for changes in ({"event_type": "closed"}, {"date": "2026-11-06"}):
            with self.subTest(changes=changes):
                self.stage_rows([row("old", "call") | changes])
                code, output = self.command("--apply")
                self.assertEqual((code, json.loads(output)["refused"]), (1, ["old"]))
        self.stage_rows([row("old", "call")])
        (self.stage / "request-map.csv").write_text("request_ref,agency_key,request_id\nREF-1,alpha-pd,req-other\n")
        code, output = self.command("--apply")
        self.assertEqual((code, json.loads(output)["refused"]), (1, ["old"]))
        self.assertEqual(self.journal.read_bytes(), before)

    def test_skips_all_fixed_types_and_clips_summary(self):
        rows = [row(str(i), kind, "not-mapped") for i, kind in enumerate(ei.SKIP)]
        rows.append(row("mapped", "request_sent", what_happened="a" * 250))
        result = ei.plan(tsv(rows), {("REF-1", "alpha-pd"): "req-1"}, "alpha-pd")
        self.assertEqual(result["skipped"], 7)
        self.assertEqual(result["unmapped"], [])
        self.assertEqual(len(result["events"][0]["summary"]), 200)

    def test_composed_id_must_fit_correction_field_without_truncation(self):
        for agency in ("a1", "fable-bay", "longer-fictional-office"):
            request_map = {("REF-1", agency): "req-1"}
            prefix = f"tsv-{agency}-"
            for length in (127, 128, 129):
                with self.subTest(agency=agency, length=length):
                    source_id = "r" * (length - len(prefix))
                    result = ei.plan(tsv([row(source_id, "closed")]), request_map, agency)
                    if length <= 128:
                        self.assertEqual([event["event_id"] for event in result["events"]],
                                         [prefix + source_id])
                        self.assertEqual(result["refused"], [])
                    else:
                        self.assertEqual(result["events"], [])
                        self.assertEqual(result["refused"], [source_id])

    def test_overlong_id_preview_blocks_mixed_batch_and_preserves_history(self):
        self.stage_rows([row("old", "call")])
        self.assertEqual(self.command("--apply")[0], 0)
        before = self.journal.read_bytes()
        long_id = "r" * (129 - len("tsv-alpha-pd-"))
        self.stage_rows([row("old", "call"), row("new", "closed"),
                         row(long_id, "closed", what_happened="Do not print this summary"),
                         row("missing", "call", "REF-404")])
        for flags in ((), ("--apply", "--allow-unmapped")):
            with self.subTest(flags=flags):
                code, output = self.command(*flags)
                result = json.loads(output)
                self.assertEqual((code, result["blocked"], result["refused"]), (1, True, [long_id]))
                self.assertEqual((result["added"], result["already_present"]), (0, 1))
                self.assertEqual(result["unmapped"], ["missing"])
                self.assertNotIn("Do not print", output)
                self.assertEqual(self.journal.read_bytes(), before)

    def test_refused_rows_never_print_content_or_apply_even_when_allowed(self):
        for changes in ({"what_happened": "private > content"}, {"source": "private < content"},
                        {"date": "2026-02-30"}, {"date": "2026-11-05extra"},
                        {"what_happened": "line\u2028break"}, {"what_happened": "a\u2029b"},
                        {"what_happened": "a\u0085b"}):
            with self.subTest(changes=changes):
                self.stage_rows([row("bad", "call", **changes), row("good", "call")])
                code, output = self.command("--apply", "--allow-unmapped")
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(output)["refused"], ["bad"])
                self.assertNotIn("private", output)
                self.assertFalse(self.journal.exists())
        self.stage_rows([row("bad>id", "call")])
        self.assertNotIn(">", self.command("--apply")[1])

    def test_duplicate_source_ids_and_malformed_map_refuse(self):
        self.stage_rows([row("same", "call"), row("same", "denial")])
        self.assertEqual(json.loads(self.command("--apply")[1])["refused"], ["same"])
        self.assertFalse(self.journal.exists())
        (self.stage / "request-map.csv").write_text(
            "request_ref,agency_key,request_id\nREF-1,alpha-pd,r1\nREF-1,alpha-pd,r2\n")
        self.assertEqual(self.command("--apply")[0], 1)
        self.assertFalse(self.journal.exists())

    def test_corrupt_journal_and_batch_limit_preserve_existing_bytes(self):
        self.stage_rows([row("good", "call"), row("second", "call")])
        self.journal.write_bytes(b"{}\n")
        os.chmod(self.journal, 0o600)
        self.assertEqual(self.command("--apply")[0], 1)
        self.assertEqual(self.journal.read_bytes(), b"{}\n")
        self.journal.unlink()
        incoming = ei.plan(tsv([row("a", "call"), row("b", "call")]),
                           {("REF-1", "alpha-pd"): "req-1"}, "alpha-pd")["events"]
        with patch.object(tl, "MAX_MANUAL", 1):
            with self.assertRaises(cm.ManualError):
                cm.append_events(self.project, incoming)
        self.assertEqual(self.journal.read_bytes(), b"")

    def test_bad_headers_and_unsafe_staging_refuse_without_writes(self):
        (self.stage / "alpha-pd.tsv").write_bytes(b"event_id\nwrong\n")
        self.assertEqual(self.command("--apply")[0], 1)
        (self.stage / "alpha-pd.tsv").unlink()
        target = self.project / "untouched"
        target.write_bytes(b"unchanged")
        (self.stage / "alpha-pd.tsv").symlink_to(target)
        self.assertEqual(self.command("--apply")[0], 1)
        self.assertEqual(target.read_bytes(), b"unchanged")
        self.assertFalse(self.journal.exists())
        with self.assertRaises(ValueError):
            ei.run(self.project, "../escape", apply=True)
