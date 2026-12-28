"""Synthetic genuine document acquisition, canonical receipts and extraction tests."""
import contextlib
import csv
from datetime import datetime, timezone
from email.message import EmailMessage
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from campaign_tool.records import analysis_export, approval_queue, console_documents, document_import, run
from campaign_tool.records.extraction_ledger import ExtractionLedgerAdapter
from campaign_tool.records.intake import document_drop as drop, eml_export
from campaign_tool.records.ledger import store, stages
from campaign_tool.records.ledger.occurrence_projection import project_occurrences
from campaign_tool.records.original_store import Store, load_item
from campaign_tool.records.outcomes import analysis_ready, received_items, textstate, unmatched
from campaign_tool.records.recovery import backup_v2
from tests.records.daily_steps import process
from tests.records.ocr_fixtures import mixed_pdf
from tests.records import test_ledger_occurrences
from tests.records.test_outcome_factsheets import FactSheetsTests as _Facts
from tests.records.test_outcome_textstate import mark_ocr, write_extract_list
from tests.records.private_fixture import private_fixture_parent


def xlsx_bytes():
    from openpyxl import Workbook
    book = Workbook()
    book.active.title = "Synthetic"
    book.active.append(["Item", "Count"])
    book.active.append(["Example", 3])
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def fixture_parent():
    """Use a trusted fixture parent and require it to be owned by this user."""
    parent = private_fixture_parent()
    drop.require(parent.stat().st_uid == os.getuid())
    return parent


class DocumentDropTests(unittest.TestCase):
    private, enroll = _Facts.private, _Facts.enroll

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="records-document-drop-", dir=fixture_parent())
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        with drop.PrivateDir(str(self.base)):
            pass
        self.input = self.base / "documents"
        self.input.mkdir(mode=0o700)
        self.root = self.base / "records"

    def add(self, name="sample.xlsx", raw=None):
        path = self.input / name
        path.write_bytes(xlsx_bytes() if raw is None else raw)
        path.chmod(0o600)
        return path

    def readonly(self):
        return patch.object(drop.os, "fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY))

    def manifest(self):
        return drop.snapshot(str(self.input))

    def backend(self, suffix):
        pipeline = run.Pipeline(str(self.root))
        backend = Store(pipeline.root.sub("mail"), pipeline.root.intake, pipeline.root.ledger)
        identity = pipeline._identity()
        identity["run_id"] = "document-test-" + suffix
        backend.start_run(identity)
        return pipeline, backend, identity

    def test_manifest_is_bounded_exact_bytes(self):
        path = self.add()
        manifest = self.manifest()
        self.assertEqual(manifest["documents"], 1)
        self.assertEqual(manifest["entries"][0]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        with self.assertRaises(Exception):
            drop.snapshot(str(self.input), expected="0" * 64)

    def test_no_readonly_exemption(self):
        self.add()
        with patch.object(drop.os, "fstatvfs", return_value=SimpleNamespace(f_flag=0)):
            with self.assertRaises(Exception):
                drop.snapshot(str(self.input), readonly=True)

    def test_file_readonly_checked_not_only_directory(self):
        self.add()
        with patch.object(drop.os, "fstatvfs", side_effect=[
                SimpleNamespace(f_flag=os.ST_RDONLY), SimpleNamespace(f_flag=0)]):
            with self.assertRaises(Exception):
                drop.snapshot(str(self.input), readonly=True)

    def test_mutated_source_rejected(self):
        path = self.add()
        manifest = self.manifest()
        path.write_bytes(b"changed")
        with self.readonly(), self.assertRaises(Exception):
            drop.read_entry(str(self.input), manifest, manifest["entries"][0])

    def test_symlink_rejected(self):
        source = self.base / "outside.pdf"
        source.write_bytes(b"%PDF-synthetic")
        (self.input / "linked.pdf").symlink_to(source)
        with self.assertRaises(Exception):
            self.manifest()

    def test_hardlink_rejected(self):
        path = self.add()
        os.link(path, self.input / "other.xlsx")
        with self.assertRaises(Exception):
            self.manifest()

    def test_wrong_mode_rejected(self):
        self.add().chmod(0o644)
        with self.assertRaises(Exception):
            self.manifest()

    def test_nested_and_unknown_format_rejected(self):
        (self.input / "nested").mkdir(mode=0o700)
        with self.assertRaises(Exception):
            self.manifest()

    def test_png_not_claimed_supported(self):
        self.add("sample.png", b"synthetic")
        with self.assertRaises(Exception):
            self.manifest()

    def test_empty_drop_valid(self):
        manifest = self.manifest()
        self.assertEqual((manifest["documents"], manifest["bytes"]), (0, 0))

    def test_canonical_preserve_and_replay(self):
        self.add()
        manifest = self.manifest()
        pipeline, backend, identity = self.backend("first")
        with self.readonly():
            self.assertFalse(backend.save_document(str(self.input), manifest, manifest["entries"][0]))
        backend.finish_run(identity, "slice_completed", {"documents": 1})
        with store.ledger(pipeline.root.ledger, readonly=True) as con:
            rows = con.execute("SELECT * FROM occurrences").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "local")
            self.assertIsNone(rows[0]["parent_occurrence_id"])
            self.assertEqual(con.execute("SELECT count(*) FROM mail_messages").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT status FROM stage_state WHERE stage='preserve'").fetchone()[0], "done")
            source = json.loads(rows[0]["source_ref"])
            self.assertNotIn("agency", source)
            self.assertNotIn("request", source)
            self.assertEqual(drop.verify_local_occurrence(rows[0], pipeline.root.intake, manifest["entries"][0]["sha256"])[1], "xlsx")
        _, replay, identity = self.backend("second")
        with self.readonly():
            self.assertTrue(replay.save_document(str(self.input), manifest, manifest["entries"][0]))
        replay.finish_run(identity, "slice_completed", {"documents": 0})
        stages.counts(pipeline.root.ledger)

    def declare(self, sha, size, *, role="unresolved", scope="unresolved", storage=None):
        """A legacy import row that only declares these bytes, as on the live ledger."""
        pipeline = run.Pipeline(str(self.root))
        stamp = "2026-09-22T00:00:00+00:00"
        with store.ledger(pipeline.root.ledger) as con:
            con.execute("INSERT INTO runs(run_id,kind,started_at,ended_at,engine_version,status,summary) "
                        "VALUES('synthetic-legacy','legacy_import',?,?,'synthetic','complete','{}')", (stamp, stamp))
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (sha, size, None, stamp, role, scope, storage, "receipt_validation_pending", None, "{}"))
            for stage in store.STAGES:
                con.execute("INSERT INTO stage_state VALUES(?,?,'pending',NULL,'synthetic',?,'synthetic-legacy','legacy')",
                            (sha, stage, stamp))
            con.commit()
        return pipeline

    def test_declared_original_without_a_copy_is_resolved_and_attributed(self):
        self.project, self.root = self.base / "project", self.base / "project" / "processing-v1"
        self.project.mkdir(mode=0o700)
        text = "Item,Count\nExample,3\n"
        document = self.add("sample.csv", text.encode())
        self.add(drop.RELEASE_FILE, drop.encoded({document.name: {
            "agency_id": "example-police", "source_url": "https://records.example.org/42", "released_on": "2026-10-13"}}))
        manifest = self.manifest()
        sha = manifest["entries"][0]["sha256"]
        # The live case: a real legacy import whose projected occurrences only declare these bytes.
        legacy = test_ledger_occurrences.OccurrenceProjectionTests()
        legacy.setUp()
        self.addCleanup(legacy.doCleanups)
        self.assertEqual(legacy.add_doc(text), sha)
        legacy.add_occurrence("first", sha)
        legacy.add_occurrence("second", sha)
        project_occurrences(legacy.database, legacy.capture())
        pipeline = run.Pipeline(str(self.root))
        with contextlib.closing(sqlite3.connect(legacy.database)) as source, \
                contextlib.closing(sqlite3.connect(pipeline.root.ledger)) as target:
            source.backup(target)

        def row(table):
            with store.ledger(pipeline.root.ledger, readonly=True) as con:
                return [tuple(r) for r in con.execute(f"SELECT * FROM {table}")]

        before, declared = row("originals"), row("occurrences")
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), manifest["sha256"])["status"], "completed")
        self.assertEqual(row("originals"), before)  # the import row is evidence and stays as it was
        self.assertEqual([r for r in row("occurrences") if r[6].startswith("captured_legacy_")], declared)
        self.assertEqual(len(row("occurrences")), len(declared) + 1)
        resolved, = row("original_resolutions")
        with store.ledger(pipeline.root.ledger, readonly=True) as con:
            original = store.effective_original(con, sha)
            self.assertEqual((original["role"], original["scope"], original["storage_path"]),
                             ("original", "in_scope", str(pipeline.root.intake / "blobs" / sha)))
            self.assertEqual(con.execute("SELECT status FROM stage_state WHERE stage='preserve' AND original_sha256=?",
                                         (sha,)).fetchone()[0], "done")
            refs = backup_v2._resolution_refs(con, {"original_resolutions"})
        receipt, = (pipeline.root.intake / "document-receipts").iterdir()
        self.assertEqual(refs, [("original_blob", original["storage_path"], sha), ("receipt", str(receipt), receipt.name)])
        with self.readonly():
            replay = document_import.run_import(str(self.root), str(self.input), manifest["sha256"])
        self.assertEqual(replay["replayed"], [{"original_sha256": sha}])
        self.assertEqual(row("original_resolutions"), [resolved])
        (self.project / "run-outputs/after").mkdir(mode=0o700, parents=True)
        item, = [i for i in received_items.write_run_received_items(self.project, "after")["items"]
                 if i["original_sha256"] == sha]
        self.assertEqual((item["agency_id"], item["request_id"], item["public_release"]), ("example-police", None, True))
        receipt.write_bytes(b"{}")
        with store.ledger(pipeline.root.ledger, readonly=True) as con, \
                self.assertRaisesRegex(ValueError, "original_resolution_capture_unbound"):
            store.effective_original(con, sha)

    def test_other_declarations_still_conflict_and_write_nothing(self):
        self.add()
        manifest = self.manifest()
        entry = manifest["entries"][0]
        cases = ((entry["bytes"] + 1, "unresolved", "unresolved", None),
                 (entry["bytes"], "unresolved", "unresolved", "/elsewhere/blobs/x"),
                 (entry["bytes"], "original", "out_of_scope", None),
                 (entry["bytes"], "original", "in_scope", "/elsewhere/blobs/x"))
        for number, (size, role, scope, storage) in enumerate(cases):
            with self.subTest(size=size, role=role, scope=scope, storage=storage):
                self.root = self.base / f"records-{number}"
                self.declare(entry["sha256"], size, role=role, scope=scope, storage=storage)
                pipeline, backend, _ = self.backend(f"conflict-{number}")
                with self.readonly(), self.assertRaisesRegex(ValueError, "canonical_original_binding_conflict"):
                    backend.save_document(str(self.input), manifest, entry)
                with store.ledger(pipeline.root.ledger, readonly=True) as con:
                    self.assertEqual(con.execute("SELECT count(*) FROM occurrences").fetchone()[0], 0)

    def test_receipt_tamper_fails_closed(self):
        self.add()
        manifest = self.manifest()
        pipeline, backend, _ = self.backend("tamper")
        with self.readonly():
            backend.save_document(str(self.input), manifest, manifest["entries"][0])
        with store.ledger(pipeline.root.ledger, readonly=True) as con:
            row = con.execute("SELECT * FROM occurrences").fetchone()
            path = Path(json.loads(row["evidence"])["verification_receipt_path"])
            path.write_bytes(b"{}")
            with self.assertRaises(Exception):
                drop.verify_local_occurrence(row, pipeline.root.intake, manifest["entries"][0]["sha256"])

    def test_malformed_public_release_refused_before_capture(self):
        document = self.add("sample.pdf", b"%PDF-synthetic")
        manifest = self.manifest()
        entry = manifest["entries"][0]
        valid = {"agency_id": "example-police", "source_url": "https://records.example.org/42",
                 "released_on": "2026-10-13"}
        for bad in (None, {}, {"agency_id": "example-police"}, dict(valid, agency_id=" "),
                    dict(valid, source_url="file:///example.pdf"), dict(valid, released_on="2026-02-30"),
                    dict(valid, request_id="rq1")):
            with self.subTest(bad=bad):
                self.add(drop.RELEASE_FILE, drop.encoded({document.name: bad}))
                with self.assertRaises(drop.Rejected):
                    self.manifest()
                with self.assertRaises(drop.Rejected):
                    drop.capture(self.root, str(self.input), manifest, dict(entry, public_release=bad))
        self.assertFalse(self.root.exists())

    def _outside_group(self):
        self._tie_fixture(mixed_pdf())
        releases = {}
        for n in range(6):
            name = "sample.pdf" if not n else self.add(f"{n}.csv", f"id,note\n{n},audit log\n".encode()).name
            releases[name] = {"agency_id": f"outside-{n % 5}", "source_url": f"https://records.example.org/{n}",
                              "released_on": "2026-10-13", "external": {
                                  "requester_ref": "other-reader", "reading_sha256": drop.digest(f"review-{n}".encode())}}
        self.add(drop.RELEASE_FILE, drop.encoded(releases))
        return releases

    def test_outside_group_refuses_wrong_office_changed_file_and_replay_before_writing(self):
        releases = self._outside_group()
        pin = self.manifest()["sha256"]
        record = releases["sample.pdf"]
        with self.readonly():
            for wrong in (dict(record, agency_id="outside-1"), dict(record, agency_id="example-police"),
                          dict(record, source_url=releases["1.csv"]["source_url"]),
                          dict(record, external={}), dict(record, external=None)):
                self.add(drop.RELEASE_FILE, drop.encoded(dict(releases, **{"sample.pdf": wrong})))
                with self.assertRaises(drop.Rejected):
                    # A swapped office must fail at the reviewed pin. Even a fresh pin cannot admit a
                    # campaign office, split attribution on one request or an incomplete declaration.
                    expected = pin if wrong["agency_id"] == "outside-1" else self.manifest()["sha256"]
                    document_import.run_import(self.root, self.input, expected)
            self.add(drop.RELEASE_FILE, drop.encoded(releases))
            original = (self.input / "5.csv").read_bytes()
            self.add("5.csv", original.replace(b"5,", b"8,"))
            with self.assertRaises(drop.Rejected):
                document_import.run_import(self.root, self.input, pin)
            with store.ledger(self.pipeline.root.ledger, readonly=True) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM originals").fetchone()[0], 0)
            self.add("5.csv", original)
            result = document_import.run_import(self.root, self.input, pin)
            self.assertEqual((result["status"], len(result["preserved"])), ("completed", 6))
            with self.assertRaises(drop.Rejected):
                document_import.run_import(self.root, self.input, pin)
            renamed = self.input.rename(self.base / "renamed")
            with self.assertRaises(drop.Rejected):
                document_import.run_import(self.root, renamed, pin)

    def test_outside_group_must_cover_every_file_once(self):
        releases = self._outside_group()
        record = releases["1.csv"]
        for ref in (None, {}, {"requester_ref": "", "reading_sha256": "1" * 64},
                    {"requester_ref": "someone", "reading_sha256": "short"}):
            self.add(drop.RELEASE_FILE, drop.encoded({**releases, "1.csv": dict(record, external=ref)}))
            with self.assertRaises(drop.Rejected):
                self.manifest()
        releases.pop("1.csv")
        self.add(drop.RELEASE_FILE, drop.encoded(releases))
        with self.assertRaises(drop.Rejected):
            self.manifest()
        self.add(drop.RELEASE_FILE, drop.encoded({**releases, "1.csv": record}))
        self.add("1.csv", (self.input / "2.csv").read_bytes())
        with self.assertRaises(drop.Rejected):
            self.manifest()

    def test_outside_repeat_through_ordinary_drops_stays_out_of_campaign_even_with_later_mail(self):
        from campaign_tool.records.extraction_ledger import ensure_schema
        self._outside_group()
        self._import()
        with store.ledger(self.pipeline.root.ledger) as db:
            ensure_schema(db)
        raw = (self.input / "sample.pdf").read_bytes()
        subject = drop.digest(raw)
        ordinary = set()
        for declared in (False, True):
            with self.subTest(declared=declared):
                run_id = "repeat-declared" if declared else "repeat-plain"
                self.input = self.base / run_id
                self.input.mkdir(mode=0o700)
                document = self.add("again.pdf", raw)
                other = self.add("other.csv", f"ordinary,count\nlocal,{int(declared)}\n".encode())
                ordinary.add(drop.digest(other.read_bytes()))
                if declared:
                    self._declare(document)
                else:
                    self._import()
                (self.project / "run-outputs" / run_id).mkdir(mode=0o700, parents=True)
                report = received_items.write_run_received_items(self.project, run_id)
                self.assertEqual([r["sha256"] for r in report["external_releases"]].count(subject), 1)
                self.assertEqual({r["original_sha256"] for r in report["items"]}, ordinary)
                messages = unmatched.write_run_unmatched(self.project, run_id)["messages"]
                self.assertEqual({m["message_sha256"] for m in messages}, ordinary)
                ready = analysis_ready.write_run_analysis_ready(self.project, run_id)
                self.assertEqual(ready["agencies"], [])
                self.assertEqual([r["sha256"] for r in ready["external_releases"]].count(subject), 1)
        self._mail(raw)
        item, listed, (tie,) = self._ties("later-real-mail", subject)
        self.assertEqual((item["agency_id"], item["request_id"], listed, tie["status"]), (None, None, True, "pending"))
        self.assertNotIn("public_release", item)

    def test_outside_readings_export_once_without_local_work_and_keep_subsequent_mail(self):
        from campaign_tool.records import analysis_bridge, next_steps
        from campaign_tool.records.outcomes import gap_proposals
        releases = self._outside_group()
        pin = self.manifest()["sha256"]
        self._import()
        run_id = "run_20261201T000000Z_aaaaaaaa"
        (self.project / "run-outputs" / run_id).mkdir(mode=0o700, parents=True)
        received = received_items.write_run_received_items(self.project, run_id)
        self.assertEqual(received["items"], [])
        rows = received["external_releases"]
        self.assertEqual({(r["agency_id"], r["sha256"], r["manifest_sha256"], r["reading_sha256"]) for r in rows},
                         {(d["agency_id"], drop.digest((self.input / name).read_bytes()), pin, d["external"]["reading_sha256"])
                          for name, d in releases.items()})
        self.assertNotIn("other-reader", json.dumps(received))
        self.assertEqual(unmatched.write_run_unmatched(self.project, run_id)["messages"], [])
        gaps = gap_proposals.propose(received, {}, None, run_id=run_id)
        self.assertEqual(next_steps.recommend(gaps, [], run_id=run_id, received=received)["drafts"], [])
        ready = analysis_ready.write_run_analysis_ready(self.project, run_id)
        self.assertEqual(ready["agencies"], [])
        self.assertEqual(ready["external_releases"], [dict(r, text_state="unknown") for r in rows])
        export = self.base / "export"
        export.mkdir(mode=0o700)
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(analysis_export.main(["--project", str(self.project), "--run", run_id, "--out", str(export)]), 0)
            files = analysis_bridge._load(export / run_id)
            self.assertTrue(analysis_bridge.receive(self.base / "analysis", {run_id: files}))
        self.assertEqual(json.loads(files["analysis-ready.json"]), ready)
        self.assertEqual(analysis_bridge._rows(files["TEXTS.csv"]), [])
        model = console_documents.load(self.project, run_id)
        self.assertEqual(console_documents.agencies(model), [])
        page = console_documents.render(model, datetime.now(timezone.utc))
        self.assertIn("6 documents from 5 offices", page)
        self.assertIn("Releases outside this campaign", page)
        selected = console_documents.render(model, datetime.now(timezone.utc), "outside-0")
        self.assertIn("2 documents from 1 office", selected)
        self.assertNotIn("Our campaign", selected)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(console_documents.main(["--project", str(self.project), "--run-id", run_id,
                                                     "--agency", "outside-0", "--json"]), 0)
        filtered = json.loads(output.getvalue())
        self.assertEqual(filtered["agencies"], [])
        self.assertEqual(filtered["external_releases"], [r for r in rows if r["agency_id"] == "outside-0"])
        for row in rows:
            self.assertIn(row["reading_sha256"][:12], page)
        self.assertNotIn("records.example.org", page)
        # A broken receipt can supply neither an external reading nor a local action.
        side = next(path for path in (self.pipeline.root.intake / "document-receipts").iterdir()
                    if json.loads(path.read_bytes())["source"]["name"] == "5.csv")
        side.write_bytes(b"{}")
        (self.project / "run-outputs/broken").mkdir(mode=0o700)
        broken = received_items.write_run_received_items(self.project, "broken")
        self.assertIn("external_release_receipt_unavailable", broken["diagnostics"])
        self.assertEqual((len(broken["external_releases"]), broken["items"]), (5, []))
        raw = (self.input / "sample.pdf").read_bytes()
        self._mail(raw)
        item, listed, (tie,) = self._ties("later", drop.digest(raw))
        self.assertEqual((item["agency_id"], item["request_id"], listed, tie["status"]), (None, None, True, "pending"))
        self.assertNotIn("public_release", item)

    def test_public_release_on_older_original_reaches_export_and_preserves_our_links(self):
        # Exercise the real import caller twice: existing CAS and its old receipt must survive the new declaration.
        self.project, self.root, self.serial = self.base / "project", self.base / "project" / "processing-v1", 0
        self.project.mkdir(mode=0o700)
        document = self.add("sample.pdf", mixed_pdf())
        pipeline = run.Pipeline(str(self.root))
        self.adapter = ExtractionLedgerAdapter(database=pipeline.root.ledger, evidence_root=self.root / "artifacts/evidence")
        manifest = self.manifest()
        sha = manifest["entries"][0]["sha256"]
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), manifest["sha256"])["status"], "completed")
        receipts = pipeline.root.intake / "document-receipts"
        old_receipt, = receipts.iterdir()
        old_body = old_receipt.read_bytes()
        self.assertEqual(old_body, drop.encoded({
            "schema": "document-drop-receipt-v1", "form": "pdf", "sha256": sha,
            "bytes": document.stat().st_size, "source_stat": dict(manifest["signature"][1])[document.name],
            "source": {"schema": "document-drop-source-v1", "root": str(self.input),
                       "name": document.name, "manifest_sha256": manifest["sha256"]}}))
        (self.project / "run-outputs/legacy").mkdir(mode=0o700, parents=True)
        legacy = received_items.write_run_received_items(self.project, "legacy")
        legacy_path = self.project / "run-outputs/legacy/outcomes/received-items.json"
        legacy_body = legacy_path.read_bytes()
        self.assertNotIn("public_release", legacy["items"][0])
        self.assertEqual((legacy["items"][0]["agency_id"], legacy["items"][0]["request_id"]), (None, None))
        received_items.write_run_received_items(self.project, "legacy")
        self.assertEqual(legacy_path.read_bytes(), legacy_body)
        self.assertEqual(analysis_ready.write_run_analysis_ready(self.project, "legacy")["agencies"], [])

        details = {"agency_id": "example-police", "source_url": "https://records.example.org/42",
                   "released_on": "2026-10-13"}
        sidecar = self.add(drop.RELEASE_FILE, drop.encoded({document.name: details}))
        declared = self.manifest()
        self.assertEqual((declared["documents"], declared["entries"][0]["public_release"]), (1, details))
        self.assertNotEqual(declared["sha256"], manifest["sha256"])
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), declared["sha256"])["status"], "completed")
            replay = document_import.run_import(str(self.root), str(self.input), declared["sha256"])
        self.assertEqual(replay["replayed"], [{"original_sha256": sha}])
        new_receipt, = set(receipts.iterdir()) - {old_receipt}
        self.assertEqual(json.loads(new_receipt.read_bytes())["public_release"], details)
        self.assertEqual((old_receipt.read_bytes(), legacy_path.read_bytes()), (old_body, legacy_body))

        self.enroll(pipeline.root.intake / "blobs" / sha, ["Example document body"])
        self.assertEqual(mark_ocr(self.project, sha, "confirmed"), 0)
        run_id = "run_20261201T000000Z_aaaaaaaa"
        write_extract_list(self.project, run_id, [sha])
        textstate.write_run_textstate(self.project, run_id)
        report = received_items.write_run_received_items(self.project, run_id)
        item, = report["items"]
        self.assertEqual((item["agency_id"], item["request_id"], item["release_acquired"], item["public_release"], item["kind"]),
                         ("example-police", None, True, True, "other"))
        entry, = analysis_ready.write_run_analysis_ready(self.project, run_id)["agencies"]
        self.assertEqual((entry["agency_id"], entry["request_id"], entry["records"]),
                         ("example-police", None, [{"sha256": sha, "text_state": "text_reviewed"}]))
        export = self.base / "export"
        export.mkdir(mode=0o700)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(analysis_export.main(["--project", str(self.project), "--run", run_id, "--out", str(export)]), 0)
        target = export / run_id
        self.assertEqual((target / "texts" / (sha + ".txt")).read_text(), "[[PAGE 1]]\nExample document body\n")
        with (target / "TEXTS.csv").open(newline="") as rows:
            row, = csv.DictReader(rows)
        self.assertEqual((row["agency_id"], row["request_id"], row["state"]), ("example-police", "", "exported"))
        page = console_documents.render(console_documents.load(self.project, run_id), datetime.now(timezone.utc))
        self.assertIn("publicly released", page)
        self.assertNotIn("released to another requester", page)
        self.assertNotIn(details["source_url"], page)

        with store.ledger(pipeline.root.ledger) as db:
            for agency, request in (("example-police", "ours"), ("another-office", "other-request")):
                db.execute("INSERT INTO agencies VALUES(?,?,NULL,NULL)", (agency, agency))
                db.execute("INSERT INTO requests(id,agency_id,status) VALUES(?,?,'fixture')", (request, agency))
            db.execute("INSERT INTO joins VALUES(?,?,?,?,?,?,?,?)", ("join", sha, "example-police", "ours", "fixture", "{}", "typed", None))
            db.commit()
            dual, = received_items.collect(db, self.root, None, run_id="dual")["items"]
            self.assertEqual((dual["agency_id"], dual["request_id"], dual["public_release"]), ("example-police", "ours", True))
            self.assertNotIn("public_release_agency_conflict", dual["diagnostics"])
            db.execute("UPDATE joins SET agency_id='another-office', request_id='other-request'")
            db.commit()
            # Test the typed join, then the approved-link projection independently of any join.
            for links in (None, {sha: ("another-office", "other-request")}):
                if links:
                    db.execute("DELETE FROM joins")
                    db.commit()
                conflict, = received_items.collect(db, self.root, None, run_id="conflict", links=links)["items"]
                self.assertEqual((conflict["agency_id"], conflict["request_id"], conflict["public_release"]),
                                 ("another-office", "other-request", True))
                self.assertIn("public_release_agency_conflict", conflict["diagnostics"])
            with patch.object(unmatched, "current_link_rows", return_value=({sha: {"request_id": "not_a_response"}}, False)):
                held, = received_items.collect(db, self.root, None, run_id="held", mail_project=self.project)["items"]
            self.assertEqual((held["agency_id"], held["request_id"], held["message_link_held"]), (None, None, True))
            with self.readonly():
                sidecar.write_bytes(drop.encoded({document.name: dict(details, agency_id="another-office")}))
                with self.assertRaises(drop.Rejected):
                    drop.read_entry(str(self.input), declared, declared["entries"][0])
            new_receipt.write_bytes(b"{}")
            refused, = received_items.collect(db, self.root, None, run_id="bad-receipt")["items"]
            self.assertIsNone(refused["agency_id"])
            self.assertNotIn("public_release", refused)
            self.assertIn("public_release_receipt_unavailable", refused["diagnostics"])

    def test_public_release_is_never_offered_after_its_declaration(self):
        # Live 12-21: originals dropped before their declaration were queued as "Which request is this message a
        # response to?" with our own requests as choices. A pick would tie another requester's release to our request.
        # After the declaration no run lists, creates or recandidates the tie; the journal gets no new event (H7).
        self.project, self.root, self.serial = self.base / "project", self.base / "project" / "processing-v1", 0
        self.project.mkdir(mode=0o700)
        document = self.add("sample.pdf", b"%PDF-synthetic")
        pipeline = run.Pipeline(str(self.root))
        self.adapter = ExtractionLedgerAdapter(database=pipeline.root.ledger, evidence_root=self.root / "artifacts/evidence")
        sha = self.manifest()["entries"][0]["sha256"]
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), self.manifest()["sha256"])["status"],
                             "completed")
        with store.ledger(pipeline.root.ledger) as db:
            db.execute("INSERT INTO agencies VALUES(?,?,NULL,NULL)", ("example-police", "example-police"))
            db.execute("INSERT INTO requests(id,agency_id,status) VALUES(?,?,'fixture')", ("ours", "example-police"))
            db.commit()
        self.enroll(pipeline.root.intake / "blobs" / sha, ["Example document body"])

        def outputs(run_id):
            (self.project / "run-outputs" / run_id).mkdir(mode=0o700, parents=True)
            received_items.write_run_received_items(self.project, run_id)
            report, created, _ = unmatched.write_run_unmatched(self.project, run_id, include_created=True)
            return report["messages"], created, [r for r in approval_queue.load_queue(self.project)
                                                  if r["kind"] == "message_link"]

        messages, created, (row,) = outputs("plain")
        self.assertEqual(([m["message_sha256"] for m in messages], created, row["status"], row["item_id"]),
                         ([sha], 1, "pending", sha))
        journal = (self.project / "approvals" / "queue.jsonl").read_bytes()
        details = {"agency_id": "example-police", "source_url": "https://records.example.org/42",
                   "released_on": "2026-10-13"}
        self.add(drop.RELEASE_FILE, drop.encoded({document.name: details}))
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), self.manifest()["sha256"])["status"],
                             "completed")
        self.assertEqual(outputs("declared"), ([], 0, [row]))
        self.assertEqual(outputs("replay"), ([], 0, [row]))
        self.assertEqual((self.project / "approvals" / "queue.jsonl").read_bytes(), journal)  # no journal write
        self.assertFalse(unmatched.links_path(self.project).exists())  # no tie and no no-tie line is written

    def _tie_fixture(self, raw):
        self.project, self.root, self.serial = self.base / "project", self.base / "project" / "processing-v1", 0
        self.project.mkdir(mode=0o700)
        document = self.add("sample.pdf", raw)
        self.pipeline = run.Pipeline(str(self.root))
        self.adapter = ExtractionLedgerAdapter(database=self.pipeline.root.ledger,
                                               evidence_root=self.root / "artifacts/evidence")
        with store.ledger(self.pipeline.root.ledger) as db:
            db.execute("INSERT INTO agencies VALUES(?,?,NULL,NULL)", ("example-police", "example-police"))
            db.execute("INSERT INTO requests(id,agency_id,status) VALUES(?,?,'fixture')", ("ours", "example-police"))
            db.commit()
        return document, hashlib.sha256(raw).hexdigest()

    def _import(self):
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), self.manifest()["sha256"])["status"],
                             "completed")

    def _declare(self, document):
        self.add(drop.RELEASE_FILE, drop.encoded({document.name: {
            "agency_id": "example-police", "source_url": "https://records.example.org/42", "released_on": "2026-10-13"}}))
        self._import()

    def _mail(self, raw):
        # The same bytes arrive independently as a real mail attachment (one mail run per test).
        message = EmailMessage()
        message["Subject"] = "Synthetic attachment"
        message.set_content("Synthetic")
        message.add_attachment(raw, maintype="application", subtype="pdf", filename="sample.pdf")
        receipt = eml_export.export_message(message.as_bytes(), mail_root=self.pipeline.root.sub("mail"),
                                            account="local", mailbox="inbox", uidvalidity=1, uid=1)
        mail = Store(self.pipeline.root.sub("mail"), self.pipeline.root.intake, self.pipeline.root.ledger)
        identity = self.pipeline._identity()
        identity["run_id"] = "mail-" + self.pipeline.run_id
        mail.start_run(identity)
        mail.save(load_item(receipt))

    def _ties(self, run_id, sha, unmatched_too=True):
        (self.project / "run-outputs" / run_id).mkdir(mode=0o700, parents=True)
        item, = [i for i in received_items.write_run_received_items(self.project, run_id)["items"]
                 if i["original_sha256"] == sha]
        listed = None
        if unmatched_too:
            report = unmatched.write_run_unmatched(self.project, run_id)
            listed = sha in [m["message_sha256"] for m in report["messages"]]
        rows = [r for r in approval_queue.load_queue(self.project) if r["kind"] == "message_link" and r["item_id"] == sha]
        return item, listed, rows

    def _events(self, ident):
        lines = (self.project / "approvals" / "queue.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, lines) if e["id"] == ident]

    def test_public_release_keeps_the_tie_of_bytes_that_first_arrived_by_mail(self):
        # #2635 RETURN 1, mail first: a declaration must not retire the tie of a genuine attachment.
        raw = mixed_pdf()
        document, sha = self._tie_fixture(raw)
        self._mail(raw)
        self.enroll(self.pipeline.root.intake / "blobs" / sha, ["Example document body"])
        _, listed, (row,) = self._ties("mail", sha)
        self.assertEqual((listed, row["status"]), (True, "pending"))
        self._declare(document)
        item, listed, (kept,) = self._ties("declared", sha)
        self.assertEqual((item["public_release"], item["release_acquired"], item["request_id"]), (True, False, None))
        self.assertEqual((listed, kept["status"], kept["actor"]), (True, "pending", approval_queue.PIPELINE_ACTOR))
        self.assertNotIn("reject", [e["event"] for e in self._events(kept["id"])])

    def test_declared_release_gets_its_tie_once_the_bytes_also_arrive_by_mail(self):
        # Drop first: no tie while the bytes are only another requester's release; the same bytes then arrive as a
        # real mail attachment and get the ordinary tie, with our request among the choices.
        raw = mixed_pdf()
        document, sha = self._tie_fixture(raw)
        self._declare(document)
        self.enroll(self.pipeline.root.intake / "blobs" / sha, ["Example document body"])
        self.assertEqual(self._ties("declared", sha)[1:], (False, []))
        self._mail(raw)
        item, listed, (row,) = self._ties("mailed", sha)
        self.assertEqual((item["public_release"], item["release_acquired"]), (True, False))
        self.assertEqual((listed, row["status"], row["actor"]), (True, "pending", approval_queue.PIPELINE_ACTOR))
        self.assertIn(["ours", "example-police"], [[c["request_id"], c["agency_id"]] for c in
                                                   row["evidence"].get("candidates", []) +
                                                   row["evidence"].get("any_request", [])])

    def test_no_declaration_can_land_between_the_tie_decision_and_its_write(self):
        # #2636 RETURN 1: the outputs stage holds the ledger writer lock from its ledger read to the queue append.
        raw = mixed_pdf()
        document, sha = self._tie_fixture(raw)
        self._import()
        self.enroll(self.pipeline.root.intake / "blobs" / sha, ["Example document body"])
        stale, _, _ = self._ties("old", sha, unmatched_too=False)
        self.assertIsNone(stale.get("public_release"))
        self.add(drop.RELEASE_FILE, drop.encoded({document.name: {
            "agency_id": "example-police", "source_url": "https://records.example.org/42", "released_on": "2026-10-13"}}))
        # (a) The import tries to commit the declaration after the decision, before the append: it is refused.
        refused, real = [], approval_queue.queue_message_links

        def interleave(*args, **kwargs):
            with self.readonly(), self.assertRaises(run.RunError) as caught:
                document_import.run_import(str(self.root), str(self.input), self.manifest()["sha256"])
            refused.append(caught.exception.args)
            return real(*args, **kwargs)
        with patch.object(approval_queue, "queue_message_links", interleave):
            unmatched.write_run_unmatched(self.project, "old")
        self.assertEqual(refused, [("root_locked",)])
        (row,) = [r for r in approval_queue.load_queue(self.project) if r["kind"] == "message_link"]
        self.assertEqual((row["item_id"], row["status"]), (sha, "pending"))  # decided with no declaration: correct
        # (b) An import holding the lock: the outputs stage waits, then appends nothing.
        journal = (self.project / "approvals" / "queue.jsonl").read_bytes()
        (self.project / "run-outputs" / "old2").mkdir(mode=0o700)
        (self.project / "run-outputs" / "old2" / "outcomes").mkdir(mode=0o700)
        (self.project / "run-outputs" / "old2" / "outcomes" / "received-items.json").write_text(json.dumps(
            dict(json.loads((self.project / "run-outputs" / "old" / "outcomes" / "received-items.json").read_text()),
                 run_id="old2")))
        fd = os.open(self.root / "run.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(unmatched, "WRITER_LOCK_SECONDS", 0.3), self.assertRaises(run.RunError) as busy:
                unmatched.write_run_unmatched(self.project, "old2")
        finally:
            os.close(fd)
        self.assertEqual(busy.exception.args, ("root_locked",))
        self.assertEqual((self.project / "approvals" / "queue.jsonl").read_bytes(), journal)
        self.assertFalse((self.project / "run-outputs" / "old2" / "outcomes" / "unmatched-messages.json").exists())

    def test_stale_run_cannot_create_a_tie_after_the_declaration(self):
        # #2635 RETURN 2: an older run whose received-items snapshot predates the declaration writes after a newer run
        # that found no row; the release set read from the current ledger refuses the stale tie.
        raw = mixed_pdf()
        document, sha = self._tie_fixture(raw)
        self._import()
        self.enroll(self.pipeline.root.intake / "blobs" / sha, ["Example document body"])
        stale, _, rows = self._ties("old", sha, unmatched_too=False)
        self.assertEqual((stale.get("public_release"), rows), (None, []))
        self._declare(document)
        self.assertEqual(self._ties("new", sha)[1:], (False, []))
        report = unmatched.write_run_unmatched(self.project, "old")  # the stale draft still lists it ...
        self.assertIn(sha, [m["message_sha256"] for m in report["messages"]])
        self.assertEqual([r for r in approval_queue.load_queue(self.project) if r["kind"] == "message_link"], [])
        self.assertFalse(unmatched.links_path(self.project).exists())

    def test_public_release_of_bytes_also_received_by_mail_reaches_analysis_ready(self):
        # AGE-6573 RETURN: the same original first arrived as a real mail attachment (release_acquired false), then
        # in a declared public-release drop. The verified declaration admits it; an undeclared drop does not.
        self.project, self.root, self.serial = self.base / "project", self.base / "project" / "processing-v1", 0
        self.project.mkdir(mode=0o700)
        raw = mixed_pdf()
        document = self.add("sample.pdf", raw)
        sha = hashlib.sha256(raw).hexdigest()
        pipeline = run.Pipeline(str(self.root))
        self.adapter = ExtractionLedgerAdapter(database=pipeline.root.ledger, evidence_root=self.root / "artifacts/evidence")
        message = EmailMessage()
        message["Subject"] = "Synthetic attachment"
        message.set_content("Synthetic")
        message.add_attachment(raw, maintype="application", subtype="pdf", filename="sample.pdf")
        receipt = eml_export.export_message(message.as_bytes(), mail_root=pipeline.root.sub("mail"),
                                            account="local", mailbox="inbox", uidvalidity=1, uid=1)
        mail = Store(pipeline.root.sub("mail"), pipeline.root.intake, pipeline.root.ledger)
        identity = pipeline._identity()
        identity["run_id"] = "mail-" + pipeline.run_id
        mail.start_run(identity)
        mail.save(load_item(receipt))
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), self.manifest()["sha256"])["status"],
                             "completed")
        self.enroll(pipeline.root.intake / "blobs" / sha, ["Example document body"])
        self.assertEqual(mark_ocr(self.project, sha, "confirmed"), 0)

        def projected(run_id):
            write_extract_list(self.project, run_id, [sha])
            textstate.write_run_textstate(self.project, run_id)
            item, = [i for i in received_items.write_run_received_items(self.project, run_id)["items"]
                     if i["original_sha256"] == sha]
            return item, analysis_ready.write_run_analysis_ready(self.project, run_id)["agencies"]

        item, agencies = projected("run_20261201T000000Z_aaaaaaaa")
        self.assertEqual((item["kind"], item["release_acquired"], item["agency_id"]), ("other", False, None))
        self.assertNotIn("public_release", item)
        self.assertEqual(agencies, [])  # mail plus an undeclared drop stays out, as before

        details = {"agency_id": "example-police", "source_url": "https://records.example.org/42",
                   "released_on": "2026-10-13"}
        self.add(drop.RELEASE_FILE, drop.encoded({document.name: details}))
        with self.readonly():
            self.assertEqual(document_import.run_import(str(self.root), str(self.input), self.manifest()["sha256"])["status"],
                             "completed")
        with store.ledger(pipeline.root.ledger, readonly=True) as con:
            kinds = {row[0] for row in con.execute("SELECT kind FROM occurrences WHERE original_sha256=?", (sha,))}
        self.assertEqual(kinds, {"local", "attachment"})
        item, agencies = projected("run_20261201T000000Z_bbbbbbbb")
        self.assertEqual((item["kind"], item["release_acquired"], item["public_release"], item["agency_id"],
                          item["request_id"]), ("other", False, True, "example-police", None))
        entry, = agencies
        self.assertEqual((entry["agency_id"], entry["request_id"], entry["records"]),
                         ("example-police", None, [{"sha256": sha, "text_state": "text_reviewed"}]))

    def test_bad_format_retained_but_not_enrolled(self):
        path = self.add("broken.xlsx", b"not a workbook")
        manifest = self.manifest()
        pipeline, backend, _ = self.backend("bad")
        with self.readonly(), self.assertRaises(Exception):
            backend.save_document(str(self.input), manifest, manifest["entries"][0])
        subject = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual((pipeline.root.intake / "blobs" / subject).read_bytes(), path.read_bytes())
        with store.ledger(pipeline.root.ledger, readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM originals").fetchone()[0], 0)

    def ingest(self, manifest, *, safety=None, root=None):
        pipeline = run.Pipeline(str(root or self.root))
        safety = safety or document_import.RunScopedSafety(limit=1)
        with self.readonly():
            return drop.ingest(pipeline, str(self.input), manifest["sha256"], safety), safety

    def test_failed_attempt_consumes_budget(self):
        self.add("broken.pdf", b"not pdf")
        report, safety = self.ingest(self.manifest(), safety=document_import.RunScopedSafety())
        self.assertEqual((len(report["failures"]), report["preserved"]), (1, []))
        self.assertEqual((safety.attempted, safety.hold), (1, "fetch_or_preserve_failed"))

    def extracted(self):
        """Import the drop with the command, then extract it as the daily run does."""
        output = io.StringIO()
        with self.readonly(), contextlib.redirect_stdout(output):
            run.Pipeline(str(self.root))
            code = document_import.main(["--root", str(self.root), "--documents", str(self.input),
                                         "--document-manifest-sha256", self.manifest()["sha256"], "--json"])
        report = json.loads(output.getvalue())
        self.assertEqual((code, report["documents"], len(report["preserved"])), (0, 1, 1))
        with store.ledger(run.Root(str(self.root)).ledger, readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM originals").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT count(*) FROM mail_messages").fetchone()[0], 0)
        process(run.Pipeline(str(self.root)))
        receipts = list((self.root / "extract").glob("extract-*/extraction.json"))
        self.assertEqual(len(receipts), 1)
        return json.loads(receipts[0].read_text())

    def test_genuine_cli_xlsx_extraction(self):
        path = self.add()
        receipt = self.extracted()
        with store.ledger(run.Root(str(self.root)).ledger, readonly=True) as con:
            self.assertEqual(con.execute("SELECT status FROM stage_state WHERE stage='extract'").fetchone()[0], "pending")
            self.assertEqual(con.execute("SELECT count(*) FROM units").fetchone()[0], 0)
        self.assertEqual(receipt["status"], "partial")
        self.assertEqual(receipt["parser"], "legacy-intake:xlsx")
        self.assertEqual(receipt["original_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        warnings = [issue for issue in receipt["issues"]
                    if issue["code"] == "workbook_cached_values_and_objects_not_reviewed"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("no recalculation", warnings[0]["detail"])
        self.assertIn("object rendering", warnings[0]["detail"])
        self.assertIn("cached-value comparison", warnings[0]["detail"])
        self.assertTrue(any(unit["kind"] == "workbook_sheet" for unit in receipt["units"]))
        self.assertTrue(any(unit["kind"] == "workbook_row" and unit["locator"]["sheet"] == "Synthetic"
                            for unit in receipt["units"]))

    def test_csv_extraction_keeps_quoted_and_formula_like_values_literal(self):
        self.add("sample.csv", b'field,note\r\n"two, words",=1+2\r\n')
        receipt = self.extracted()
        self.assertEqual(receipt["parser"], "legacy-intake:csv")
        rows = [unit for unit in receipt["units"] if unit["kind"] == "csv_row"]
        self.assertEqual([r["data"]["values"] for r in rows], [["two, words", "=1+2"]])

    def test_pdf_partial_is_not_full_review(self):
        self.add("scan.pdf", mixed_pdf())
        self.assertNotEqual(self.extracted()["status"], "complete")
        with store.ledger(run.Root(str(self.root)).ledger, readonly=True) as con:
            self.assertNotEqual(con.execute("SELECT status FROM stage_state WHERE stage='extract'").fetchone()[0], "done")

    def test_missing_manifest_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            document_import.main(["--root", str(self.root), "--documents", str(self.input)])
        self.assertEqual(caught.exception.code, 2)

    def test_mixed_mail_and_local_shared_bytes_both_orders(self):
        raw = xlsx_bytes()
        self.add(raw=raw)
        manifest = self.manifest()
        for mail_first in (True, False):
            with self.subTest(mail_first=mail_first):
                root = self.base / ("mail-first" if mail_first else "local-first")
                pipeline = run.Pipeline(str(root))
                message = EmailMessage()
                message["Subject"] = "Synthetic attachment"
                message.set_content("Synthetic")
                message.add_attachment(raw, maintype="application", subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="sample.xlsx")
                receipt = eml_export.export_message(message.as_bytes(), mail_root=pipeline.root.sub("mail"),
                                                     account="local", mailbox="inbox", uidvalidity=1, uid=1)
                mail = Store(pipeline.root.sub("mail"), pipeline.root.intake, pipeline.root.ledger)
                docs = Store(pipeline.root.sub("mail"), pipeline.root.intake, pipeline.root.ledger)
                for backend, label in ((mail, "mail"), (docs, "docs")):
                    identity = pipeline._identity()
                    identity["run_id"] = label + "-" + pipeline.run_id
                    backend.start_run(identity)
                def local():
                    with self.readonly():
                        docs.save_document(str(self.input), manifest, manifest["entries"][0])
                def mailed():
                    mail.save(load_item(receipt))
                for acquire in ((mailed, local) if mail_first else (local, mailed)):
                    acquire()
                summary = stages.counts(pipeline.root.ledger)
                self.assertEqual(summary["originals"], 2)
                subject = hashlib.sha256(raw).hexdigest()
                with store.ledger(pipeline.root.ledger, readonly=True) as con:
                    kinds = {row[0] for row in con.execute("SELECT kind FROM occurrences WHERE original_sha256=?", (subject,))}
                self.assertEqual(kinds, {"local", "attachment"})
                self.assertEqual(pipeline._form(subject, pipeline._original(subject)), "xlsx")

    def test_cap_one_manifest_bound_progress_prevents_starvation(self):
        self.add("first.xlsx")
        self.add("second.xlsx", xlsx_bytes() + b"synthetic ZIP trailing bytes")
        manifest = self.manifest()
        def intake():
            report, safety = self.ingest(manifest)
            self.assertEqual((safety.attempted, safety.hold), (1, None))
            return report
        one, two = intake(), intake()
        self.assertEqual((one["cursor_start"], one["cursor_next"], one["deferred"]), (0, 1, 1))
        self.assertEqual((two["cursor_start"], two["cursor_next"], two["deferred"]), (1, 0, 0))
        self.assertEqual(len(one["preserved"]), 1)
        self.assertEqual(len(two["preserved"]), 1)
        with store.ledger(run.Root(str(self.root)).ledger, readonly=True) as con:
            subjects = {row[0] for row in con.execute("SELECT sha256 FROM originals")}
        self.assertEqual(subjects, {entry["sha256"] for entry in manifest["entries"]})
        three, four = intake(), intake()
        self.assertEqual(len(three["replayed"]), 1)
        self.assertEqual(len(four["replayed"]), 1)
        self.assertNotEqual(three["replayed"][0], four["replayed"][0])

    def test_progress_never_reused_for_changed_manifest(self):
        self.add("first.xlsx")
        self.add("second.xlsx", xlsx_bytes() + b"synthetic ZIP trailing bytes")
        self.assertEqual(self.ingest(self.manifest())[0]["cursor_next"], 1)
        self.add("third.xlsx", xlsx_bytes() + b"another synthetic ZIP tail")
        changed = self.manifest()
        report, safety = self.ingest(changed)
        self.assertEqual(report["cursor_start"], 0)
        self.assertEqual(report["manifest_sha256"], changed["sha256"])
        self.assertEqual(safety.attempted, 1)

    def test_failed_attempt_does_not_advance_progress(self):
        self.add("broken.xlsx", b"not a workbook")
        report, safety = self.ingest(self.manifest())
        self.assertEqual((report["cursor_start"], report["cursor_next"]), (0, 0))
        self.assertEqual((safety.attempted, safety.hold), (1, "fetch_or_preserve_failed"))

    def test_fixture_root_passes_real_owner_and_ancestor_guards(self):
        self.assertEqual(self.base.parent, fixture_parent())
        with drop.PrivateDir(str(self.base)) as directory:
            self.assertEqual(os.fstat(directory.fd).st_uid, os.getuid())
        with drop.PrivateDir(str(self.input)):
            pass

    def test_world_writable_synthetic_ancestor_still_rejected(self):
        unsafe = self.base / "deliberately-unsafe-parent"
        unsafe.mkdir(mode=0o700)
        # Only this newly owned negative fixture is made unsafe, never CI/home ancestors.
        unsafe.chmod(0o777)
        child = unsafe / "documents"
        child.mkdir(mode=0o700)
        with self.assertRaises(Exception):
            drop.snapshot(str(child))

    def test_private_directory_refuses_open_shared_linked_and_root_paths(self):
        shared, readable, link = self.base / "shared", self.base / "readable", self.base / "link"
        for path, mode in ((shared, 0o777), (readable, 0o755)):
            path.mkdir(mode=0o700)
            path.chmod(mode)
        link.symlink_to(self.input, target_is_directory=True)
        for path in (shared, readable, "/", "relative", str(self.base) + "/../" + self.base.name):
            with self.subTest(path=str(path)), self.assertRaises(drop.Rejected):
                drop.PrivateDir(path)
        with self.assertRaises(OSError):
            drop.PrivateDir(link)

    def test_private_directory_notices_a_swap_and_refuses_unsafe_files(self):
        path = self.add()
        with drop.PrivateDir(self.input) as directory:
            os.link(path, self.input / "second-name.pdf")
            with self.assertRaises(drop.Rejected):
                directory.open_file(path.name)
            os.unlink(self.input / "second-name.pdf")
            os.close(directory.open_file(path.name))
            path.chmod(0o640)
            with self.assertRaises(drop.Rejected):
                directory.open_file(path.name)
            self.input.rename(self.base / "moved-away")
            self.input.mkdir(mode=0o700)
            with self.assertRaises(drop.Rejected):
                directory.check()

    def test_symlink_synthetic_ancestor_still_rejected(self):
        alias = self.base / "parent-alias"
        alias.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(Exception):
            drop.snapshot(str(alias / "documents"))

    def set_progress(self, manifest, cursor, root=None):
        key = "document-drop-progress-v1:" + drop.identity_digest(["local", str(self.input.absolute())])
        with store.ledger(run.Pipeline(str(root or self.root)).root.ledger) as con:
            con.execute("INSERT INTO ledger_meta(key,value) VALUES(?,?)", (key, json.dumps({
                "schema": "document-drop-progress-v1", "manifest_sha256": manifest["sha256"], "next": cursor})))
            con.commit()

    def test_nonempty_end_or_overrun_cursor_rejected_across_fresh_instances(self):
        self.add()
        manifest = self.manifest()
        for bad in (manifest["documents"], manifest["documents"] + 1):
            with self.subTest(next=bad):
                case_root = self.base / ("cursor-" + str(bad))
                self.set_progress(manifest, bad, case_root)
                for repeat in range(2):
                    safety = document_import.RunScopedSafety()
                    with self.assertRaisesRegex(ValueError, "invalid_safety_state"):
                        self.ingest(manifest, safety=safety, root=case_root)
                    self.assertEqual((safety.hold, safety.attempted), ("invalid_safety_state", 0))
                    with store.ledger(run.Root(str(case_root)).ledger, readonly=True) as con:
                        self.assertEqual(con.execute("SELECT count(*) FROM originals").fetchone()[0], 0)

    def test_empty_matching_zero_cursor_remains_valid(self):
        manifest = self.manifest()
        self.set_progress(manifest, 0)
        report, safety = self.ingest(manifest)
        self.assertEqual((report["documents"], report["cursor_start"], report["cursor_next"]), (0, 0, 0))
        self.assertEqual((safety.stopped, safety.attempted), (False, 0))

    def test_invalid_cursor_never_clears_existing_hold(self):
        self.add()
        manifest = self.manifest()
        self.set_progress(manifest, manifest["documents"])
        safety = document_import.RunScopedSafety()
        safety.stop("failure_rate_exceeded")
        with self.assertRaisesRegex(ValueError, "invalid_safety_state"):
            self.ingest(manifest, safety=safety)
        self.assertEqual((safety.hold, safety.attempted), ("failure_rate_exceeded", 0))
