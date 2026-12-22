"""DOC-IMPORT-1: intake-only document drop on a root whose persistent unattended-safety state holds."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from campaign_tool.records import cli, document_import, unattended
from campaign_tool.records.intake import document_drop as drop
from campaign_tool.records.ledger import store
from campaign_tool.records.run import Pipeline
from campaign_tool.records.run_safety import STATE_KEY, RunSafety, RunSafetyPolicy
from campaign_tool.records.runner.canonical_documents import CanonicalDocumentsBackend
from tests.records.private_fixture import private_fixture_parent


def xlsx_bytes(label):
    from openpyxl import Workbook
    book = Workbook()
    book.active.title = "Synthetic"
    book.active.append(["Item", "Count"])
    book.active.append([label, 3])
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


class DocumentImportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="records-document-import-", dir=private_fixture_parent())
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.input = self.base / "documents"
        self.input.mkdir(mode=0o700)
        self.root = self.base / "records"
        self.shas = []
        for n in range(3):
            path = self.input / f"synthetic-{n}.xlsx"
            path.write_bytes(xlsx_bytes(f"Example {n}"))
            path.chmod(0o600)
            self.shas.append(hashlib.sha256(path.read_bytes()).hexdigest())
        self.manifest = drop.snapshot(str(self.input))["sha256"]
        Pipeline(str(self.root))  # an existing root with its ledger
        # The live project's state: the unattended safety holds after an unexpected run fault.
        RunSafety(self.root / "ledger.sqlite", RunSafetyPolicy()).stop("unexpected_run_fault")
        self.hold_before = self.meta(STATE_KEY)

    def readonly(self):
        return patch.object(drop.os, "fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY))

    def meta(self, key):
        with store.ledger(self.root / "ledger.sqlite", readonly=True) as con:
            row = con.execute("SELECT value FROM ledger_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def stage(self, subject, name):
        with store.ledger(self.root / "ledger.sqlite", readonly=True) as con:
            row = con.execute("SELECT status FROM stage_state WHERE original_sha256=? AND stage=?",
                              (subject, name)).fetchone()
        return row[0] if row else None

    def originals(self):
        with store.ledger(self.root / "ledger.sqlite", readonly=True) as con:
            return {r[0] for r in con.execute("SELECT sha256 FROM originals")}

    def test_documented_unattended_route_preserves_nothing_while_held(self):
        # Why the new command exists: the documented route defers every entry on a held root.
        pipeline = unattended.UnattendedPipeline(str(self.root))
        with self.readonly():
            report = pipeline.run(documents=str(self.input), document_manifest_sha256=self.manifest)
        self.assertNotEqual(report["status"], "completed")
        self.assertEqual(self.originals(), set())

    def test_imports_every_entry_without_touching_the_hold_or_advancing(self):
        with self.readonly():
            report = document_import.run_import(str(self.root), str(self.input), self.manifest)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(sorted(x["original_sha256"] for x in report["preserved"]), sorted(self.shas))
        self.assertEqual((report["failures"], report["deferred"], report["safety_hold"]), ([], 0, None))
        self.assertEqual(self.originals(), set(self.shas))
        for subject in self.shas:
            self.assertEqual(self.stage(subject, "preserve"), "done")
            self.assertEqual(self.stage(subject, "extract"), "pending")  # left for the scheduled pipeline
        self.assertEqual(self.meta(STATE_KEY), self.hold_before)
        # A second import of the same drop replays; nothing new, still complete.
        with self.readonly():
            again = document_import.run_import(str(self.root), str(self.input), self.manifest)
        self.assertEqual((again["status"], len(again["replayed"]), again["preserved"]), ("completed", 3, []))

    def test_first_fault_stops_and_persists_nothing(self):
        real = CanonicalDocumentsBackend.preserve_document
        calls = []

        def flaky(backend, path, manifest, entry):
            calls.append(entry["sha256"])
            if len(calls) == 1:
                raise ValueError("synthetic_fault")
            return real(backend, path, manifest, entry)

        with self.readonly(), patch.object(CanonicalDocumentsBackend, "preserve_document", flaky):
            report = document_import.run_import(str(self.root), str(self.input), self.manifest)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual((len(calls), len(report["failures"]), report["deferred"]), (1, 1, 2))
        self.assertEqual((report["safety_hold"], report["failures"][0]["code"]), ("fetch_or_preserve_failed",) * 2)
        self.assertEqual(self.originals(), set())
        self.assertEqual(self.meta(STATE_KEY), self.hold_before)

    def test_csv_original_reverifies_for_extraction_and_replays_without_mail(self):
        raw = b'\xef\xbb\xbfName,Note\r\n"One, Two","second\nline"\r\nThree,=1+2\r\n'
        csv_path = self.input / "export.CSV"
        csv_path.write_bytes(raw)
        csv_path.chmod(0o600)
        sha = hashlib.sha256(raw).hexdigest()
        manifest = drop.snapshot(str(self.input))["sha256"]
        with self.readonly():
            report = document_import.run_import(str(self.root), str(self.input), manifest)
            again = document_import.run_import(str(self.root), str(self.input), manifest)
        self.assertEqual((report["status"], len(report["preserved"])), ("completed", 4))
        self.assertEqual((again["status"], len(again["replayed"]), again["preserved"]), ("completed", 4, []))
        pipeline = Pipeline(str(self.root))
        original = pipeline._original(sha)
        self.assertEqual(original["mime_detected"], "text/csv")
        self.assertEqual(Path(original["storage_path"]).read_bytes(), raw)
        self.assertEqual(pipeline._form(sha, original), "csv")
        self.assertEqual(self.stage(sha, "extract"), "pending")
        self.assertEqual(self.meta(STATE_KEY), self.hold_before)
        with store.ledger(self.root / "ledger.sqlite", readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM mail_messages").fetchone()[0], 0)

    def test_malformed_csv_stops_before_enrollment(self):
        path = self.input / "first.csv"
        path.write_bytes(b"name,value\none,2\nbad\n")
        path.chmod(0o600)
        with self.readonly():
            manifest = drop.snapshot(str(self.input))["sha256"]
            report = document_import.run_import(str(self.root), str(self.input), manifest)
        self.assertEqual((report["status"], len(report["failures"])), ("incomplete", 1))
        self.assertEqual(self.originals(), set())
        self.assertEqual(self.meta(STATE_KEY), self.hold_before)
        path.rename(self.input / "z-last.csv")
        with self.readonly():
            manifest = drop.snapshot(str(self.input))["sha256"]
            report = document_import.run_import(str(self.root), str(self.input), manifest)
        self.assertEqual((report["status"], len(report["failures"])), ("incomplete", 1))
        self.assertEqual(self.originals(), set(self.shas))
        self.assertEqual(self.meta(STATE_KEY), self.hold_before)

    def test_csv_bounds_and_invalid_shapes(self):
        for raw in (b"name\nvalue\n", b"a,b\n", b"a, A \n1,2\n", b",b\n1,2\n", b'a,b\n"open,2',
                    b"a,b\n\xff,2\n", b"a,b\n\x00,2\n", b"a,b\n\n", b"a," * 128 + b"z\n1,2\n",
                    b"a,b\n" + b"z" * 65537 + b",2\n", b"a,b\n" + b"1,2\n" * 50001,
                    b"a,b,c,d,e,f\n" + b"1,2,3,4,5,6\n" * 41667):
            with self.subTest(size=len(raw)), self.assertRaisesRegex(ValueError, "^document_format_invalid$"):
                drop.inspect_format("test.csv", raw)
        path = self.input / "large.csv"
        path.write_bytes(b"x" * (drop.CSV_LIMIT + 1))
        path.chmod(0o600)
        with self.assertRaises(document_import.Rejected):
            drop.snapshot(str(self.input))

    def test_manifest_mismatch_and_writable_input_refused(self):
        out = io.StringIO()
        with self.readonly(), patch("sys.stdout", out):
            code = document_import.main(["--root", str(self.root), "--documents", str(self.input),
                                         "--document-manifest-sha256", "0" * 64, "--json"])
        self.assertEqual((code, json.loads(out.getvalue())["status"]), (2, "refused"))
        with patch("sys.stdout", io.StringIO()):
            code = document_import.main(["--root", str(self.root), "--documents", str(self.input),
                                         "--document-manifest-sha256", self.manifest])
        self.assertEqual(code, 2)  # not on a read-only filesystem
        self.assertEqual(self.originals(), set())

    def test_missing_root_is_never_created(self):
        missing = self.base / "no-such-root"
        with self.readonly(), patch("sys.stdout", io.StringIO()):
            code = document_import.main(["--root", str(missing), "--documents", str(self.input),
                                         "--document-manifest-sha256", self.manifest])
        self.assertEqual(code, 2)
        self.assertFalse(missing.exists())

    def test_manifest_command_gives_the_bytes_and_refusals_of_the_old_one(self):
        # AGE-6674: container_host and the comparison with it go in PR 5; the new command keeps the expected values.
        from campaign_tool.records import container_host
        self.assertEqual(cli.COMMANDS["document-manifest"], ("document_import", "manifest_main"))
        for name in ("empty", "nested", "nested/inner.pdf", "Pr\u00fcfung und  Ma\u00df", "link", "closed"):
            (self.base / name).mkdir(mode=0o700)
        accents = self.base / "Pr\u00fcfung und  Ma\u00df" / "R\u00e9ponse n\u00b0 1 .pdf"
        accents.write_bytes(b"%PDF-synthetic")
        accents.chmod(0o600)
        (self.base / "link" / "a.pdf").symlink_to(accents)
        (self.base / "linked-folder").symlink_to(self.input)
        closed = self.base / "closed" / "a.pdf"
        closed.write_bytes(b"%PDF-synthetic")
        closed.chmod(0)
        refused = (30, {"schema": 1, "status": "invalid_state", "quiescent": False, "healthy": False, "cards": 0})
        for folder, count in ((self.input, 3), (self.base / "empty", 0), (accents.parent, 1), (self.base / "nested", None),
                              (self.base / "link", None), (self.base / "linked-folder", None), (self.base / "closed", None),
                              (self.base / "missing", None), (os.path.relpath(self.input), None), ("", None)):
            with self.subTest(folder=str(folder)[-20:]):
                given = []
                for command, first in ((container_host.main, ["document-manifest"]), (document_import.manifest_main, [])):
                    with redirect_stdout(io.StringIO()) as out:
                        given.append((command([*first, "--documents", str(folder)]), out.getvalue()))
                self.assertEqual(*given)
                expected = refused
                if count is not None:
                    drop_ = drop.snapshot(str(folder))
                    self.assertEqual(drop_["documents"], count)
                    expected = (0, {"schema": 1, "status": "document_manifest", "documents": count,
                                    "sha256": drop_["sha256"], "bytes": drop_["bytes"]})
                self.assertEqual((given[1][0], json.loads(given[1][1])), expected)

    def test_cli_exit_codes_and_registration(self):
        self.assertEqual(cli.COMMANDS["document-import"], ("document_import", "main"))
        out = io.StringIO()
        with self.readonly(), patch("sys.stdout", out):
            code = document_import.main(["--root", str(self.root), "--documents", str(self.input),
                                         "--document-manifest-sha256", self.manifest, "--json"])
        self.assertEqual((code, json.loads(out.getvalue())["status"]), (0, "completed"))


if __name__ == "__main__":
    unittest.main()
