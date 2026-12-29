"""records panel --export-root DIR --run-id auto: one pinned real export per request, read through the
nonmutating snapshot readers over its console-model (DFGL-16A)."""
import hashlib
import html
import http.client
import io
import json
import os
import re
import smtplib
import sqlite3
import threading
import unittest
import urllib.parse
from contextlib import closing, redirect_stderr
from datetime import datetime, timedelta, timezone
from unittest import mock

from campaign_tool.records import admin_panel as ap
from campaign_tool.records import approval_queue as aq
from campaign_tool.records import console_calendar, console_export, console_holds, console_home, console_layout
from campaign_tool.records import console_manual_events, console_page_approve, console_review, console_snapshot
from campaign_tool.records import mail_send
from campaign_tool.records import public_packets as pp
from campaign_tool.records import public_updates as pu
from campaign_tool.records.ledger import store
from tests.records.export_console import install_export, serve_export
from tests.records.test_console_calendar import put, register, tl
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_export import tree_state, unlock
from tests.records.test_console_model import RUN, SEND_ROW, LiveBase

RUN2, RUN3, RUN4 = (RUN + "-" + c for c in "234")
WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


class OpenSpy:
    """Replaces os.open for a whole test and records every writing open below root (relative opens resolved)."""

    def __init__(self, root):
        self.root, self.real, self.writes, self.opened = str(root), os.open, [], 0

    def __call__(self, path, flags, mode=0o777, *, dir_fd=None):
        base = os.readlink("/proc/self/fd/%d" % dir_fd) if dir_fd is not None else ""
        full = os.path.join(base, os.fsdecode(path))
        if full.startswith(self.root):
            self.opened += 1
            if flags & WRITE:
                self.writes.append((full, flags))
        return self.real(path, flags, mode, dir_fd=dir_fd)


class Panel(LiveBase):
    def setUp(self):
        super().setUp()
        for run in (RUN2, RUN3, RUN4):
            (self.live / "run-outputs" / run).mkdir()
            (self.live / "run-outputs" / run / "text-state.json").write_text("{}")
        store.initialize(self.live / "processing-v1" / "ledger.sqlite")
        self.root = self.tmp / "root"
        self.root.mkdir(mode=0o700)
        self.addCleanup(unlock, self.root)
        self.pid = aq._project_id(self.live)
        self.server = None

    def make_export(self, run=RUN, mutate=None):
        """Export the live project and install it under the root; mutate(dest) may alter it before sealing."""
        dest = self.tmp / ("dest%d" % len(list(self.tmp.glob("dest*"))))
        dest.mkdir(mode=0o700)

        def change(dest):
            mutate(dest)
            manifest = json.loads((dest / "EXPORT.json").read_text())
            manifest["files"] = {str(p.relative_to(dest)): hashlib.sha256(p.read_bytes()).hexdigest()
                                 for p in sorted(dest.rglob("*")) if p.is_file() and p.name != "EXPORT.json"}
            (dest / "EXPORT.json").write_text(json.dumps(manifest))
        return install_export(self.live, run, dest, self.root, change if mutate else bool)

    def up(self, **kw):
        self.server = ap.build_server(export_root=str(self.root), run_id="auto", actor="operator", system=False, **kw)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), thread.join()))

    def request(self, method, path, fields=None):
        origin = "http://127.0.0.1:%d" % self.server.server_port
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(method, path, urllib.parse.urlencode(fields) if fields is not None else None,
                               {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"})
            response = connection.getresponse()
            return response.status, response.read().decode()
        finally:
            connection.close()

    def get(self, path, status=200):
        code, page = self.request("GET", path)
        self.assertEqual(code, status, (path, page[:300]))
        return page

    def drop_queue(self, dest):
        (dest / "console-model" / "queue.json").unlink()

    def foreign_queue(self, dest):
        path = dest / "console-model" / "queue.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "source_project_id": "0" * 16}))


class ServedExport(Panel):
    def test_home_review_and_packets_show_the_exported_data_read_only_and_change_nothing(self):
        self.make_export()
        spy = OpenSpy(self.root)
        with mock.patch.object(os, "open", spy):
            self.up()
            before = tree_state(self.root)
            home = self.get("/")
            self.assertIn("Follow-ups 1", home)  # the one pending draft
            self.assertIn("Packets 1", home)  # the proposed packet awaits a decision
            approval_path = "/approve?id=" + self.pending_id
            self.assertIn(approval_path, home)
            queue_page = self.get(approval_path)
            self.assertIn('<p id="approve-queue">Letter 1 of 1.</p>', queue_page)  # AGE-3184: no order sentence for one letter
            self.assertIn('/review?id=' + self.pending_id, queue_page)
            for source in ("the list of drafts", "update packets", "the record of sent letters", "public updates"):
                self.assertNotIn(source + ": unavailable", home)
            pending = html.unescape(self.get("/review?id=" + self.pending_id))
            self.assertIn(aq.approval_payload(self.live, self.pending_id).decode(), pending)
            self.assertIn("\nproject: " + self.pid + "\n", pending)
            approved = self.get("/review?id=" + self.approved_id)
            self.assertIn("Approved by owner@example.invalid. The signature was checked.", approved)
            self.assertIn("<dt>Project</dt><dd>%s</dd>" % self.pid, approved)  # kept in Technical details
            self.assertIn(self.signer.principal, approved)
            evidence = next(r for r in aq.load_queue(self.live) if r["id"] == self.approved_id)["approval_evidence"]
            self.assertIn("<dt>Signature fingerprint</dt><dd>" + evidence["signature_sha256"][:12], approved)
            self.assertIn("Approved, not sent", approved)  # the mail kind reads the exported send results
            for page in (pending, approved):
                for tag in ("<form", "<button", "csrf_token", 'href="#draft-editor"'):
                    self.assertNotIn(tag, page)  # a read-only draft must not advertise an editor
                self.assertIn('name="body" rows="28" readonly', page)
                self.assertIn("export " + os.listdir(self.root / "exports")[0], page)
                self.assertIn("Run " + RUN, page)
            packets = html.unescape(self.get("/packets"))
            self.assertIn(pp.payload(self.live, self.proposed).decode(), packets)
            self.assertNotIn("<form", packets)
            for row in pp.pending(self.live):
                self.assertIn(row["id"], packets)
            for path in ("/next-steps", "/oversight", "/public-updates", "/settings", "/calendar",
                         "/board", "/documents"):
                page = self.get(path)
                self.assertNotIn("<form", page, path)
            self.assertIn("/review?id=" + self.pending_id, self.get("/drafts"))
            self.get("/next-steps")
        self.assertGreater(spy.opened, 20)  # the wrapper saw the model reads, so an empty write list means something
        self.assertEqual(spy.writes, [])
        self.assertEqual(tree_state(self.root), before)
        for _, _, names in os.walk(self.root):
            self.assertEqual([n for n in names if n.endswith(("-journal", "-wal", "-shm"))], [])

    def test_every_post_is_refused_before_any_writer_runs(self):
        self.make_export()
        self.up()
        before = tree_state(self.root)
        token = self.server.csrf_token
        calls = [(aq, "approve"), (aq, "reject"), (aq, "edit"), (pp, "approve"), (pp, "decide"), (pu, "retract"),
                 (pu, "turn_off"), (pu, "kill"), (smtplib, "SMTP"), (console_manual_events, "append_events"),
                 (console_manual_events, "append")]
        boom = AssertionError("a writer ran")
        with mock.patch.multiple(aq, approve=mock.DEFAULT, reject=mock.DEFAULT, edit=mock.DEFAULT) as writers:
            for fn in writers.values():
                fn.side_effect = boom
            patches = [mock.patch.object(m, n, side_effect=boom) for m, n in calls[3:]]
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            for path, fields in (
                    ("/approvals/approve", {"id": self.pending_id, "signature": "x"}),
                    ("/approvals/reject", {"id": self.pending_id, "reason": "no"}),
                    ("/approvals/edit", {"id": self.pending_id, "body": "b", "expected_revision": "0"}),
                    ("/packets/approve", {"id": self.proposed, "revision": "0", "signature": "x"}),
                    ("/packets/reject", {"id": self.proposed, "revision": "0", "reason": "no"}),
                    ("/public-updates/off", {}), ("/public-updates/kill", {}),
                    ("/public-updates/retract", {"id": "0" * 16}), ("/send", {"id": self.approved_id}),
                    ("/manual-event", {"id": "0" * 32, "ticket": "t"}), ("/holds", {})):
                status, page = self.request("POST", path, {"csrf_token": token, **fields})
                self.assertEqual(status, 503, path)
                self.assertIn("read_only_export", page)
            for fn in writers.values():
                fn.assert_not_called()
        self.assertEqual(tree_state(self.root), before)

    def test_no_export_yet_is_503_and_a_missing_queue_or_foreign_model_is_unavailable_not_empty(self):
        self.up()
        with redirect_stderr(io.StringIO()):
            self.assertIn("export_unavailable", self.get("/", 503))
        self.make_export(RUN3, self.drop_queue)
        home = self.get("/")
        # AGE-3184: G reads why in words; the code stays out of Home's words
        self.assertIn(console_layout.reason("console_model_missing"), home)
        self.assertNotIn("console_model_missing", home)
        self.assertNotIn("0 waiting", home)
        self.assertIn("Approval queue: unavailable (console_model_missing)", self.get("/next-steps"))  # the code, folded
        self.get("/review?id=" + self.pending_id, 503)
        self.make_export(RUN4, self.foreign_queue)
        mismatch = self.get("/")
        self.assertIn(console_layout.reason("console_model_mismatch"), mismatch)
        self.assertNotIn("console_model_mismatch", mismatch)
        self.get("/review?id=" + self.pending_id, 503)
        self.make_export(RUN2, lambda dest: (dest / "console-model" / "queue.json").write_text("[]"))
        invalid = self.get("/")
        self.assertIn(console_layout.reason("console_model_invalid"), invalid)
        self.assertNotIn("console_model_invalid", invalid)
        self.get("/review?id=" + self.pending_id, 503)

    def test_an_unavailable_packets_model_is_unavailable_never_an_empty_list(self):
        (self.live / pp.JOURNAL).write_text("not json\n")
        self.make_export()
        self.up()
        self.assertIn("update packets: unavailable", self.get("/"))
        self.get("/packets", 503)

    def test_a_swap_during_a_request_cannot_mix_exports_and_the_next_request_follows_without_restart(self):
        self.make_export()
        self.up()
        original, swapped = console_snapshot.SnapshotSource.queue_rows, []

        def swapping(source):
            if not swapped:
                swapped.append(None)  # claim the swap first: the export build now reads the copy through queue_rows too
                swapped[0] = self.make_export(RUN2)  # `current` now points at the second export
            return original(source)

        with mock.patch.object(console_snapshot.SnapshotSource, "queue_rows", swapping):
            first = self.get("/")
        self.assertEqual(len(swapped), 1)
        self.assertIn("Run " + RUN + ",", first)
        self.assertNotIn(RUN2, first)
        second = self.get("/")
        self.assertIn("Run " + RUN2 + ",", second)
        self.assertIn(swapped[0], second)

    def test_an_invalid_new_export_keeps_serving_the_last_good_one(self):
        name = self.make_export()
        self.up()
        self.assertIn(name, self.get("/"))
        bad = self.root / "exports" / ("20991231T235959Z-" + RUN2)
        bad.mkdir(mode=0o700)
        (bad / "EXPORT.json").write_text("{not json")
        os.chmod(bad, 0o500)
        os.symlink("exports/" + bad.name, self.root / ".t")
        os.replace(self.root / ".t", self.root / "current")
        with redirect_stderr(io.StringIO()) as err:
            self.assertIn(name, self.get("/"))
        self.assertIn("export_pin_failed", err.getvalue())

    def test_fallback_and_historical_pins_hold_the_export_directory_lock(self):
        import fcntl

        name = self.make_export()
        pinner = console_snapshot.Pinner(str(self.root))
        self.assertEqual(pinner.pin().name, name)
        fd = os.open(self.root / "exports" / name, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (self.root / "current").unlink()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(pinner.pin().name, name)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            historical = pinner.historical(name)
            copy = historical._replace(ask_digest=None)
            del historical
            self.make_export(RUN2)
            self.assertEqual(pinner.pin().run_id, RUN2)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            del copy
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_a_tampered_export_file_fails_the_hash_check(self):
        name = self.make_export()
        unlock(self.root)
        export = self.root / "exports" / name
        manifest_path = export / console_export.MANIFEST
        raw = manifest_path.read_bytes()
        manifest = json.loads(raw)
        pinner = console_snapshot.Pinner(str(self.root))
        with mock.patch.object(pinner, "_verify", wraps=pinner._verify) as verify:
            good = pinner.pin()
            self.assertEqual((good.run_id, good.source_project_id, good.name, good.exported_at),
                             (RUN, self.pid, name, manifest["exported_at"]))
            self.assertEqual(pinner.historical(name), good)
            verify.assert_called_once()

        with self.subTest(tampered="manifest digest on a warm cache"):
            # An in-place rewrite leaves the directory key intact: a directory-only cache
            # would accept a changed digest claim without checking the unchanged payload.
            before = export.stat()
            rel = "console-model/queue.json"
            digest = manifest["files"][rel]
            manifest["files"][rel] = ("1" if digest[0] == "0" else "0") + digest[1:]
            manifest_path.write_text(json.dumps(manifest))
            after = export.stat()
            self.assertEqual((before.st_dev, before.st_ino, before.st_mtime_ns),
                             (after.st_dev, after.st_ino, after.st_mtime_ns))
            with self.assertRaisesRegex(console_snapshot.SnapshotError, "^export_hash_mismatch$"):
                pinner.historical(name)

        manifest_path.write_bytes(raw)
        path = export / "console-model" / "queue.json"
        path.write_text(path.read_text().replace("pending", "approved"))
        pinner = console_snapshot.Pinner(str(self.root))
        with self.assertRaises(console_snapshot.SnapshotError), redirect_stderr(io.StringIO()) as err:
            pinner.pin()
        self.assertIn("export_hash_mismatch", err.getvalue())


CANARY = "/srv/canary-agency/jane.doe@example.org/secret.pdf"
# (n, preserved, alert key tail, alert count, run-list row): one held document per non-EXTRACTED outcome, plus an unlisted
# detail canary (3), a two-detail row (2) and a retryable error still below its attempt limit (12).
DOCS = ((1, True, "ocr_runtime_unconfigured", 1, None),
        (2, True, None, 0, ("CORRUPT_DOCUMENT", ["no_text_after_ocr", "invalid_or_bounded_parser_output"])),
        (3, True, None, 0, ("EXTRACT_INCOMPLETE", ["zz_canary_code"])),
        (4, True, None, 0, ("WORKBOOK_POLICY_REQUIRED", ["workbook_policy_refused"])),
        (5, True, None, 0, ("PARSER_MISSING", ["parser_missing"])),
        (6, True, None, 0, ("DECODER_NEEDED", ["decoder_needed"])),
        (7, True, "extraction_timeout", 3, None),
        (8, True, "extraction_check_refused:accept_status_rejected", 1, None),
        (9, True, "extraction_stage_error", 3, None),
        (10, False, None, 0, None),
        (11, True, None, 0, ("DEFERRED_RUN_BUDGET", ["deferred_run_budget"])),
        (12, True, "extraction_stage_error", 1, ("EXTRACT_ERROR", ["extraction_stage_error"])))
RETRY, WAIT, SCOPE = "retry with records holds release (attended)", "wait for the next run", "G scope decision"
# (prefix, outcome, detail code, attempts, route, next step), sorted by outcome order then prefix.
ROWS = (("111111111111", "AWAITING_OCR", "ocr_runtime_unconfigured", 1, None, "review OCR readiness"),
        ("222222222222", "CORRUPT_DOCUMENT", "invalid_or_bounded_parser_output,no_text_after_ocr", 0, None, "review required"),
        ("333333333333", "EXTRACT_INCOMPLETE", "unlisted", 0, None, "review required"),
        ("444444444444", "WORKBOOK_POLICY_REQUIRED", "workbook_policy_refused", 0, None, "review required"),
        ("555555555555", "PARSER_MISSING", "parser_missing", 0, None, "operator checks parser availability"),
        ("666666666666", "DECODER_NEEDED", "decoder_needed", 0, None, "review required"),
        ("777777777777", "EXTRACT_TIMEOUT", "extraction_timeout", 3, None, RETRY),
        ("888888888888", "EXTRACT_NOT_ACCEPTED", "accept_status_rejected", 1, None, "review required"),
        ("999999999999", "EXTRACT_ERROR", "extraction_stage_error", 3, None, RETRY),
        ("cccccccccccc", "EXTRACT_ERROR", "extraction_stage_error", 1, None, WAIT),
        ("aaaaaaaaaaaa", "PRESERVE_PENDING", "preserve_pending", 0, "R5", SCOPE),
        ("bbbbbbbbbbbb", "DEFERRED_RUN_BUDGET", "deferred_run_budget", 0, None, WAIT))


class HoldsView(Panel):
    """DF2222-07: console-model/holds.json and the read-only GET /holds page of a pinned export."""

    def seed(self):
        """A synthetic ledger holding one document per outcome, with the extract outcome list of the run."""
        processing = self.live / "processing-v1"
        (processing / "runs").mkdir(mode=0o700)
        (self.live / "mail-history" / "objects").mkdir(parents=True)
        listed = []
        with closing(sqlite3.connect(processing / "ledger.sqlite")) as db:
            db.execute("INSERT INTO runs VALUES ('r1','records-runner','2026-11-01T00:00:00Z',NULL,'e',NULL,NULL,NULL,'completed','{}')")
            for n, preserved, tail, count, row in DOCS:
                sha = f"{n:x}" * 64
                db.execute("INSERT INTO originals(sha256,bytes,first_seen_at,role,scope,storage_path,preservation_status,"
                           "provenance_json) VALUES (?,1,'2026-10-01T00:00:00+00:00','agency_original','in_scope',?,?,?)",
                           (sha, CANARY if preserved else None, "preserved" if preserved else "pending",
                            json.dumps({"subject": CANARY})))
                db.execute("INSERT INTO stage_state VALUES (?,'extract','pending',NULL,'runtime','t','r1',NULL)", (sha,))
                db.execute("INSERT INTO stage_state VALUES (?,'preserve',?,?,'runtime','t','r1',NULL)",
                           (sha, "done" if preserved else "pending", "x" if preserved else None))
                if tail:
                    db.execute("INSERT INTO alerts VALUES (?,?,'2026-11-01T07:00:00+00:00','2026-11-13T07:00:00+00:00',?,"
                               "'runtime','open')", (sha[-32:], f"extract:{sha}:{tail}", count))
                if row:
                    listed.append({"original_sha256": sha, "outcome": row[0], "issue_codes": row[1]})
            db.commit()
        (processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps(
            {"schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": listed}))

    def live_page(self):
        self.start()
        return self.get("/holds")

    def start(self):
        self.server = serve_export(str(self.live), RUN, actor="operator", system=False)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda server=self.server: (server.shutdown(), server.server_close(), thread.join()))

    def tables(self, page):
        return re.findall(r"<table>.*?</table>", page, re.S)

    def holds_json(self):
        return json.loads((self.root / "current" / "console-model" / "holds.json").read_text())

    def test_golden_model_and_page_live_equals_export(self):
        self.seed()
        self.make_export()
        model = self.holds_json()
        items = [{"sha256_prefix": p, "code": c, "detail_code": d, "attempts": a, "route": r} for p, c, d, a, r, _ in ROWS]
        self.assertEqual(model, {
            "schema": console_export.MODEL_SCHEMA, "source_project_id": self.pid, "state": "ok", "items": items,
            "counts": {"AWAITING_OCR": 1, "CORRUPT_DOCUMENT": 1, "EXTRACT_INCOMPLETE": 1, "WORKBOOK_POLICY_REQUIRED": 1,
                       "PARSER_MISSING": 1, "DECODER_NEEDED": 1, "EXTRACT_TIMEOUT": 1, "EXTRACT_NOT_ACCEPTED": 1,
                       "EXTRACT_ERROR": 2, "PRESERVE_PENDING": 1, "DEFERRED_RUN_BUDGET": 1},
            "detail_counts": {"AWAITING_OCR": {"ocr_runtime_unconfigured": 1},
                              "CORRUPT_DOCUMENT": {"invalid_or_bounded_parser_output": 1, "no_text_after_ocr": 1},
                              "EXTRACT_INCOMPLETE": {"unlisted": 1}, "WORKBOOK_POLICY_REQUIRED": {"workbook_policy_refused": 1},
                              "PARSER_MISSING": {"parser_missing": 1}, "DECODER_NEEDED": {"decoder_needed": 1},
                              "EXTRACT_TIMEOUT": {"extraction_timeout": 1}, "EXTRACT_NOT_ACCEPTED": {"accept_status_rejected": 1},
                              "EXTRACT_ERROR": {"extraction_stage_error": 2}, "PRESERVE_PENDING": {"preserve_pending": 1},
                              "DEFERRED_RUN_BUDGET": {"deferred_run_budget": 1}}})  # CORRUPT: one row, two detail counts
        self.assertTrue(all(set(i) == {"sha256_prefix", "code", "detail_code", "attempts", "route"}
                            and re.fullmatch(r"[0-9a-f]{12}", i["sha256_prefix"]) for i in items))
        self.up()
        page = self.get("/holds")
        for text in (json.dumps(model), page):
            self.assertNotRegex(text, r"[0-9a-f]{64}")
            for canary in ("/srv", "canary", "jane.doe", "secret.pdf", "zz_canary_code"):
                self.assertNotIn(canary, text)
        for tag in ("<form", "<button", "csrf_token"):
            self.assertNotIn(tag, page)
        self.assertIn("read only; the coordinator owns these documents", page)
        self.assertLess(page.index("Totals"), page.index("<h3>AWAITING_OCR</h3>"))
        order = [page.index(">%s<" % row[0]) for row in ROWS]
        self.assertEqual(order, sorted(order))
        for row in ROWS:
            self.assertIn("<td>%s</td>" % row[5], page)
        self.assertEqual(self.tables(page), self.tables(console_holds.render(console_holds.model(self.live))))  # every column
        # A filter must not narrow the totals or leave unrelated detail tables.
        target = "/holds?outcome=EXTRACT_ERROR"
        filtered = self.get(target)
        totals, errors = self.tables(filtered)
        self.assertEqual(totals, self.tables(page)[0])
        self.assertIn(f'<a href="{target}">EXTRACT_ERROR</a>', totals)
        self.assertIn('<a href="/holds">Show all</a>', filtered)
        self.assertIn("<h3>EXTRACT_ERROR</h3>", filtered)
        self.assertNotIn("aaaaaaaaaaaa", filtered)
        self.assertIn("<td>999999999999</td>", errors)
        self.assertIn("<td>cccccccccccc</td>", errors)

    def test_page_says_in_plain_words_what_is_held_and_who_acts(self):
        # AGE-3184: G reads how many documents are on hold, whether one needs his decision, and one line per document
        # under the kind of hold. Outcome and detail codes, prefixes and routes appear only under Technical details.
        # The believable bug: a code such as EXTRACT_ERROR or a prefix in the visible text, a retryable document that
        # has used its attempts told it will simply be tried again, or a filter that renumbers the documents.
        self.seed()
        page = self.live_page()
        self.assertIn('<section class="task"><h2>Needs your decision</h2><p>12 documents on hold. 1 document needs you '
                      'to decide whether it belongs in the records. Tell the team. The team handles the other 11.</p>'
                      '<a class="task-primary" href="#needs-you">See which one</a></section>', page)
        self.assertEqual(page.count('class="task-primary"'), 1)  # one button: to the block G must act on, open
        self.assertEqual(page.count('id="needs-you"'), 1)
        self.assertIn('<details id="needs-you" open><summary>Not saved to the archive yet\u00a0·\u00a01</summary>', page)
        shown = visible_text(page)
        for line in ("Scanned pages waiting to be read · 1 The team checks the scanned-page reader. Tried 1 time. Document 1",
                     "Reading took too long · 1 It failed 3 times. The team decides whether to try again. "
                     "Tried 3 times. Document 7",
                     "Something went wrong while reading · 2 It failed 3 times. The team decides whether to "
                     "try again. Tried 3 times. Document 9 It is tried again on the next update. Tried 1 time. Document 10",
                     "Not saved to the archive yet · 1 You decide whether it belongs in the records. Document 11",
                     "Left for the next update · 1 It is tried again on the next update. Document 12"):
            self.assertIn(line, shown)
        self.assertEqual(banned_words(page), [])
        filtered = self.get("/holds?outcome=EXTRACT_ERROR")
        self.assertIn("Showing only: something went wrong while reading.", visible_text(filtered))
        self.assertIn("Tried 3 times. Document 9 ", visible_text(filtered))  # same numbers as the full page
        self.assertNotIn("Document 11", visible_text(filtered))
        self.assertEqual(banned_words(filtered), [])
        # The task button must reach the document G decides on from any filtered view, never a missing anchor.
        for target in ("/holds", "/holds?outcome=EXTRACT_ERROR", "/holds?outcome=PRESERVE_PENDING"):
            view = self.get(target)
            href = html.unescape(re.search(r'<a class="task-primary" href="([^"]*)"', view).group(1))
            path, _, anchor = href.partition("#")
            self.assertEqual(anchor, "needs-you", target)
            landing = self.get(path) if path else view
            if path:
                self.assertEqual(path, "/holds?outcome=PRESERVE_PENDING", target)
            block = re.search(r'<details id="needs-you" open>.*?</details>', landing, re.S)
            self.assertIsNotNone(block, target)
            self.assertIn("You decide whether it belongs in the records. Document 11", visible_text(block.group(0)))
        items = [{"sha256_prefix": p, "code": c, "detail_code": d, "attempts": a, "route": "R1" if r else r}
                 for p, c, d, a, r, _ in ROWS]  # the same documents with no scope decision left for G
        task = console_holds._task(items)
        self.assertIn("<h2>Nothing needs you</h2><p>12 documents on hold. The team is fixing them; 2 are tried again "
                      "on the next update.</p></section>", task)  # and no button

    def test_each_next_step_is_said_once_with_the_documents_it_applies_to(self):
        # AGE-3184 live census 12-17: one block of 27 documents said "The team checks it by hand. Tried 1 time." 27
        # times; the page had a line per document, 371 in all, and its button said "See which one" over 142
        # documents. Each next step (with its tries) is now said once per block, with the documents it applies to;
        # a step G takes and one the team takes stay apart in either order, and every number stays the same.
        def doc(route, attempts=0, code="PRESERVE_PENDING"):
            return {"sha256_prefix": "0" * 12, "code": code, "detail_code": "x", "attempts": attempts, "route": route}
        yours, team = doc("R5"), doc("R1")
        block = console_holds._group("PRESERVE_PENDING", [yours, yours, yours, team, yours, team, yours], 28)
        self.assertEqual(visible_text(block).split(), (
            "Not saved to the archive yet · 7 You decide whether it belongs in the records. Documents 28 to 30, 32 "
            "and 34 The team checks the copy saved from the email. Documents 31 and 33").split())
        first = console_holds._group("PRESERVE_PENDING", [team, yours], 1)  # the other order: G's step still first
        self.assertIn("<li>You decide whether it belongs in the records.<span>Document 2</span></li>"
                      "<li>The team checks the copy saved from the email.<span>Document 1</span></li>", first)
        tries = console_holds._group("EXTRACT_ERROR", [doc(None, 1, "EXTRACT_ERROR"), doc(None, 3, "EXTRACT_ERROR"),
                                                       doc(None, 1, "EXTRACT_ERROR")], 9)
        self.assertEqual(visible_text(tries).split(), (
            "Something went wrong while reading · 3 It is tried again on the next update. Tried 1 time. Documents 9 "
            "and 11 It failed 3 times. The team decides whether to try again. Tried 3 times. Document 10").split())
        self.assertIn(">See which ones</a>", console_holds._task([yours, team, yours]))
        self.assertIn(">See which one</a>", console_holds._task([yours, team]))

    def test_the_page_never_says_it_only_shows_documents_that_wait_for_g(self):
        # AGE-3184 live census 12-18 (engine def35ccd, 390 px): the line under "Documents on hold" said "The team fixes
        # these; this page only shows them." right above "Needs your decision ... 142 documents need you to decide".
        # Who acts is now said once, in the box: G's documents, then the team's share when there is one. Fails if the
        # purpose line claims the team fixes them all, or if the team's share is counted wrong in either order.
        def doc(route):
            return {"sha256_prefix": "0" * 12, "code": "PRESERVE_PENDING", "detail_code": "x", "attempts": 0,
                    "route": route}
        yours, team = doc("R5"), doc("R1")
        self.assertEqual(console_holds.PURPOSE, "Documents an office sent that we could not read or save yet.")
        page = console_holds.render({"state": "ok", "items": [yours, team, yours],
                                     "counts": {"PRESERVE_PENDING": 3}, "detail_counts": {"PRESERVE_PENDING": {"x": 3}}})
        shown = visible_text(page)
        self.assertNotIn("only shows them", shown)
        self.assertNotIn("The team fixes these", shown)
        self.assertIn("3 documents on hold. 2 documents need you to decide whether they belong in the records. Tell the "
                      "team. The team handles the other one.", shown)
        for items, tail in (([team, yours, team], "Tell the team. The team handles the other 2.</p>"),
                            ([yours, team, team], "Tell the team. The team handles the other 2.</p>"),
                            ([yours, yours], "Tell the team.</p>")):  # all G's: no team share named
            self.assertIn(tail, console_holds._task(items))
        self.assertIn("<h2>Nothing needs you</h2><p>2 documents on hold. The team is fixing them.</p>",
                      console_holds._task([team, team]))  # the team's own line is unchanged

    def test_a_long_list_of_document_numbers_folds_under_its_count(self):
        # AGE-3184 live census 12-18 (/holds, 371 documents): the open block G acts on began with a run of 115
        # scattered document numbers, and G's own line ("You decide ...") came third, after two team lines and about
        # 250 numbers. G's step now comes first in its block, each line says what happens before which documents, and a
        # list too long to read at a glance folds under its count. A short list stays in the line.
        def doc(route):
            return {"sha256_prefix": "0" * 12, "code": "PRESERVE_PENDING", "detail_code": "x", "attempts": 0, "route": route}
        items = [doc("R1" if n % 2 else "R5") for n in range(1, 21)]  # alternate, so no run shortens either list
        block = console_holds._group("PRESERVE_PENDING", items, 1)
        lines = re.findall(r"<li>.*?</li>", block)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("<li>You decide whether it belongs in the records."), lines[0])
        self.assertIn("<details><summary>10 documents</summary>Documents 2, 4, 6, 8, 10, 12, 14, 16, 18 and 20"
                      "</details>", lines[0])
        self.assertIn("<summary>10 documents</summary>Documents 1, 3, 5", lines[1])
        short = console_holds._group("PRESERVE_PENDING", [doc("R5"), doc("R1"), doc("R5"), doc("R5"), doc("R1"),
                                                          doc("R5")], 1)
        self.assertIn("<span>Documents 1, 3, 4 and 6</span>", short)  # 4 parts: still read at a glance
        self.assertNotIn("<details><summary>", short)
        self.assertEqual(console_holds._group("PRESERVE_PENDING", [doc("R5")] * 300, 1).count("<details"), 1)  # one run

    def test_missing_invalid_or_empty_is_unavailable_never_none(self):
        self.make_export(RUN2)
        self.up()
        empty = self.get("/holds")  # control: an exported empty listing is a real zero
        self.assertIn("<h2>Nothing on hold</h2><p>No documents are on hold.</p>", empty)
        self.assertIn("No documents are on hold.", self.get("/holds?outcome=EXTRACT_ERROR"))
        self.assertEqual(banned_words(empty), [])
        self.seed()

        def edit(change):
            def mutate(dest):
                path = dest / "console-model" / "holds.json"
                doc = json.loads(path.read_text())
                path.write_text(json.dumps(change(doc)))
            return mutate
        item = lambda doc: doc["items"][0]  # noqa: E731
        cases = {"missing": lambda dest: (dest / "console-model" / "holds.json").unlink(),
                 "extra field": edit(lambda doc: item(doc).update(path=CANARY) or doc),
                 "long hash": edit(lambda doc: item(doc).update(sha256_prefix="1" * 64) or doc),
                 "bad outcome": edit(lambda doc: item(doc).update(code="EXTRACTED") or doc),
                 "bad count": edit(lambda doc: doc["counts"].update(AWAITING_OCR=True) or doc),
                 "total off": edit(lambda doc: doc["counts"].update(EXTRACT_ERROR=1) or doc),
                 "foreign project": edit(lambda doc: {**doc, "source_project_id": "0" * 16}),
                 "unavailable": edit(lambda doc: {**doc, "state": "unavailable", "code": "holds_unreadable", "items": []})}
        for n, (name, mutate) in enumerate(cases.items()):
            run = RUN + "-%d" % (n + 5)
            (self.live / "run-outputs" / run).mkdir()
            (self.live / "run-outputs" / run / "text-state.json").write_text("{}")
            self.make_export(run, mutate)
            page = self.get("/holds")
            self.assertIn("holds: unavailable", page, name)  # the code stays, in the technical box
            self.assertIn("We could not load the list of documents on hold. This does not mean there are none.", page)
            self.assertEqual(banned_words(page), [], name)
            for text in ("No documents are on hold.", "Nothing on hold", "<table>", CANARY, "AWAITING_OCR"):
                self.assertNotIn(text, page, name)
            self.get("/oversight")  # the rest of the console still serves

    def test_post_to_holds_is_refused_on_a_write_capable_panel_and_changes_nothing(self):
        self.seed()
        self.start()
        before = self.server.kept()
        fields = {"csrf_token": self.server.csrf_token}
        for path in ("/holds", "/holds?outcome=EXTRACT_ERROR"):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", path, fields)[0], 404)

        # Reject ambiguity (including blank fields parse_qs can otherwise drop) and never echo rejected input.
        for query in ("outcome=NOT_AN_OUTCOME", "outcome=EXTRACTED", "outcome=extract_error", "outcome=", "outcome",
                      "outcome=+", "outcome=EXTRACT_ERROR&outcome=EXTRACT_ERROR",
                      "outcome=EXTRACT_ERROR&outcome=PRESERVE_PENDING", "outcome=&outcome=EXTRACT_ERROR",
                      "outcome=EXTRACT_ERROR&%6Futcome=", "outcome=EXTRACT_ERROR&id=", "id=1",
                      "outcome=EXTRACT_ERROR&id", "outcome=EXTRACT_ERROR&", "outcome=EXTRACT_ERROR;id=1",
                      "outcome=EXTRACT_ERROR%ZZ", "outcome=%FF", "outcome=%3Cdfg3-canary%3E"):
            with self.subTest(query=query):
                self.assertNotIn("dfg3-canary", self.get("/holds?" + query, status=400))
        self.assertIn("<h3>EXTRACT_ERROR</h3>", self.get("/holds?outcome=EXTRACT%5FERROR"))
        self.assertEqual(self.server.kept(), before)


class SendResults(Panel):
    """DFGL-16R design 2: an unavailable sends.json stays an error and fails the review page closed."""

    def check(self, code):
        self.make_export()
        self.up()
        source = console_snapshot.SnapshotSource(console_snapshot.Pinner(str(self.root)).pin())
        with self.assertRaises(mail_send.MailSendError) as caught:
            source.send_results()
        self.assertEqual(caught.exception.code, code)
        self.get("/review?id=" + self.approved_id, 503)
        self.get("/review?id=" + self.pending_id)  # a pending row never reads the send results

    def test_valid_row_then_non_json_line(self):
        self.write_sends(json.dumps(SEND_ROW).encode() + b"\nnot json\n")
        self.check("send_results_invalid")

    def test_unreadable_journal(self):
        copy = self.live / "approvals" / "copy.jsonl"
        copy.write_bytes(json.dumps(SEND_ROW).encode() + b"\n")
        os.chmod(copy, 0o600)
        self.send_journal().unlink()
        self.send_journal().symlink_to(copy)
        self.check("send_io")

    def home_and_calendar(self, mutate=None):
        self.make_export(RUN3, mutate)
        self.up()
        home, calendar = self.get("/"), self.get("/calendar")
        return home, calendar

    def drop_sends(self, dest):
        (dest / "console-model" / "sends.json").unlink()

    def check_unavailable(self, home, calendar, wording):
        self.assertIn("the record of sent letters: unavailable. " + wording, html.unescape(home))
        self.assertIn("We cannot tell what needs your decision", home)  # never a numeric count over unreadable send state
        self.assertNotRegex(home, r"\d+ need your decision")
        self.assertIn(console_layout.unavailable_note("follow-up planned sends", "sends_unreadable"), calendar)

    def test_home_and_calendar_show_a_missing_sends_document_unavailable(self):
        """The snapshot's own sends state reaches Home and the calendar."""
        home, calendar = self.home_and_calendar(self.drop_sends)
        self.check_unavailable(home, calendar, console_layout.reason("console_model_missing"))

    def test_home_and_calendar_show_an_invalid_sends_document_unavailable(self):
        home, calendar = self.home_and_calendar(lambda dest: (dest / "console-model" / "sends.json").write_text("[]"))
        self.check_unavailable(home, calendar, console_layout.reason("console_model_invalid"))

    def test_home_and_calendar_show_an_exported_unavailable_send_journal(self):
        self.write_sends(json.dumps(SEND_ROW).encode() + b"\nnot json\n")
        home, calendar = self.home_and_calendar()
        self.check_unavailable(home, calendar, console_layout.reason("send_results_invalid"))

    def test_no_journal_is_an_empty_list_and_the_approved_row_renders(self):
        self.send_journal().unlink()
        self.make_export()
        self.up()
        source = console_snapshot.SnapshotSource(console_snapshot.Pinner(str(self.root)).pin())
        self.assertEqual(source.send_results(), [])
        self.assertIn("Approved, not sent", self.get("/review?id=" + self.approved_id))


class SentLetters(Panel):
    """RETURN #2670: an approved follow-up that went out, or may have gone out, is never shown as one to send, on a
    live project and in a copy of it alike: the log is a real file, read by each page's own load."""
    PLAIN = "Approved. You send it yourself. We cannot tell here if it already went out. Check before you send."
    WARNING = ("Approved, but we cannot tell if it already went out. Do not send it again until someone checks what "
               "happened.")

    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        put(self.live / "run-outputs" / RUN / "outcomes" / "timeline.json",  # without one Home has no list of the next 7 days
            tl.build_timeline(register([]), {"items": []}, [], [], [], run_id=RUN))
        planned = (self.now + timedelta(days=5)).date().isoformat()
        self.ident = aq.add_draft(self.live, item_id="c" * 64, kind="followup-playbook", agency_id="caltrans",
                                  request_id="req-1", body="Synthetic follow-up.", source_run_id=RUN,
                                  evidence={"pattern": "partial", "planned_send_date": planned})["id"]
        aq.approve(self.live, self.ident, {"kind": "ssh", "signature": self.signer.sign(aq.approval_payload(self.live, self.ident))})
        self.revision = next(r["revision"] for r in aq.load_queue(self.live) if r["id"] == self.ident)

    def log(self, *states, version=0):
        return "".join(json.dumps({"schema": mail_send.SCHEMA, "queue_id": self.ident, "revision": self.revision + version, "state": state,
                                   "code": "kill_switch" if state == "refused" else None,
                                   "at": "2026-11-10T15:00:00Z"}) + "\n" for state in states).encode()

    def copy(self, label):
        """(project, run, source) of a fresh export of the project."""
        self.root = self.tmp / ("root-" + label)
        self.root.mkdir(mode=0o700)
        self.addCleanup(unlock, self.root)
        self.make_export()
        pin = console_snapshot.Pinner(str(self.root)).pin()
        return pin.path, pin.run_id, console_snapshot.SnapshotSource(pin)

    def shown(self, project, run, source):
        """The follow-up's calendar labels, the calendar's notes, then the words on Calendar and Home and the letter's own line."""
        today = self.now.date()
        model = console_calendar.load(project, run, self.now, source=source)
        items, notes = console_calendar.build(model, today)
        pages = (console_calendar.render(model, today, today.replace(day=1)),
                 console_home.render_home(console_home.load(project, run, now=self.now, source=source), ""),
                 self.line(project, source))
        return ([e["label"] for e in items if e["kind"] == "followup_planned_send"], notes,
                *(" ".join(html.unescape(page).split()) for page in pages))

    def line(self, project, source):
        """What the letter's own page and the page Approve say about where it is."""
        (row,) = [r for r in source.queue_rows() if r["id"] == self.ident]
        try:
            status = console_review.approval_status(row, source)
        except mail_send.MailSendError as error:
            status = "refused: " + error.code
        return status + " | " + console_page_approve.receipt(source, row)[0]

    def test_each_result_live_and_in_a_copy(self):
        unresolved = "partial follow-up: approved; sending is yours (delivery unresolved; reconcile in the outbox before any retry)"
        plain = "partial follow-up: approved; sending is yours (send not tracked)"
        unseen = ("Approved, not sent. We have not seen a copy in your Drafts folder yet. | Approved. We do not know yet whether it "
                  "is in your mail Drafts. Look there before you save or send another copy.")
        unknown = console_review.UNRESOLVED + (" | We do not know yet whether this letter was sent. Check Draft history before "
                                               "sending it.")
        for name, data, label, sentence, line in (
                ("sent", self.log("attempt", "sent"), [], None,
                 "Approved and sent on Nov 10, 2026, 7:00 AM. | This letter, or an earlier version of it, was already sent. "
                 "Check Draft history before sending again."),
                ("attempt", self.log("attempt"), [unresolved], self.WARNING, unknown),
                ("unknown", self.log("attempt", "unknown"), [unresolved], self.WARNING, unknown),
                ("refused", self.log("refused"), [plain], self.PLAIN, unseen),
                ("other-version", self.log("sent", version=1), [plain], self.PLAIN,
                 unseen.partition(" | ")[0] + " | This letter, or an earlier version of it, was already sent. Check Draft history "
                 "before sending again."),
                ("no-log", None, [plain], self.PLAIN, unseen)):
            self.send_journal().unlink(missing_ok=True)
            if data is not None:
                self.write_sends(data)
            where = self.copy(name)
            with self.subTest(result=name):
                labels, notes, calendar, home, own = self.shown(*where)
                self.assertEqual(labels, label)
                self.assertFalse([n for n in notes if "planned sends" in n])
                for text in (self.PLAIN, self.WARNING):
                    self.assertEqual(text in calendar, text == sentence, text)
                    self.assertEqual(text in home, text == sentence, text)  # its list of the next 7 days
                self.assertEqual(console_home.UNCLEAR_SEND in home, sentence == self.WARNING)
                self.assertEqual(own, line)

    def test_a_log_that_cannot_be_read_lists_nothing_to_send_and_says_so(self):
        sent = self.log("sent")
        for name, data, mode, code in (("damaged", sent + b"not json\n", 0o600, "send_results_invalid"),
                                       ("cut-short", sent[:-1], 0o600, "send_results_invalid"),
                                       ("open-to-others", sent, 0o644, "send_io")):
            self.write_sends(data, mode)
            where = self.copy(name)
            with self.subTest(log=name):
                labels, notes, calendar, home, own = self.shown(*where)
                self.assertEqual(labels, [])
                self.assertIn("follow-up planned sends: unavailable (sends_unreadable)", notes)
                self.assertIn(console_layout.unavailable_note("follow-up planned sends", "sends_unreadable"), calendar)
                self.assertRegex(calendar, "We could not load the [^.]*sent emails")
                self.assertIn("the record of sent letters: unavailable. " + console_layout.reason(code), home)
                self.assertEqual(own, "refused: %s | Approved. We could not check whether it is in your mail Drafts." % code)
                for text in (self.PLAIN, self.WARNING):
                    self.assertNotIn(text, calendar + home)


class StartRefusals(Panel):
    def refused(self, **kw):
        with self.assertRaises(ap.PanelError) as caught:
            ap.build_server(actor="operator", system=False, **kw)
        self.assertEqual(caught.exception.code, "export_mode_invalid")

    def test_export_mode_is_exclusive_and_needs_a_real_private_root(self):
        self.refused(run_id=RUN, export_root=str(self.root))
        for option in ("project", "mail_drafts_config", "phone_enrol_dir"):
            with self.assertRaises(TypeError):
                ap.build_server(export_root=str(self.root), run_id="auto", actor="operator", **{option: str(self.live)})
        link = self.tmp / "link"
        link.symlink_to(self.root)
        self.refused(run_id="auto", export_root=str(link))
        self.refused(run_id="auto", export_root="relative")
        os.chmod(self.root, 0o750)
        self.refused(run_id="auto", export_root=str(self.root))
        os.chmod(self.root, 0o700)
        inside = self.root / "events"
        inside.mkdir(mode=0o700)
        with self.assertRaises(ap.PanelError) as caught:
            ap.build_server(run_id="auto", export_root=str(self.root), actor="operator", manual_events_dir=str(inside))
        self.assertEqual(caught.exception.code, "manual_events_dir_invalid")

    def test_command_line_refusals(self):
        base = ["--run-id", "auto", "--actor", "operator", "--port", "1"]
        for args in (["--export-root", str(self.root), "--run-id", RUN], ["--run-id", "auto"],
                     ["--decisions-dir", str(self.live)] + base):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ap.main(args), 2, args)
            self.assertIn("export_mode_invalid", err.getvalue())

    def test_an_option_of_the_old_console_stops_the_start_before_anything_is_opened(self):
        self.make_export()
        right = ["--export-root", str(self.root), "--run-id", "auto", "--actor", "operator", "--port", "1"]
        for option in ("--project", "--mail-drafts-config", "--phone-enrol-dir"):
            for args in ([option, str(self.live)], right + [option, str(self.live)], [option + "=x"] + right, right + [option],
                         ["--help", option, "x"], ["--run-id", option, "x"], ["--port", "none", "--unknown", option + "=x"]):
                with self.subTest(args=args), redirect_stderr(io.StringIO()) as err, mock.patch("os.open") as opened, \
                        mock.patch("os.lstat") as looked, mock.patch.object(ap, "build_server") as built, \
                        self.assertRaises(SystemExit) as stopped:
                    ap.main(args)
                self.assertEqual(stopped.exception.code, 2)
                self.assertEqual(err.getvalue(), "records panel: %s is gone: the console only opens an exported copy (--export-root "
                                 "DIR --run-id auto) and saves decisions in --decisions-dir J\n" % option)
                for touched in (opened, looked, built):
                    touched.assert_not_called()


if __name__ == "__main__":
    unittest.main()
