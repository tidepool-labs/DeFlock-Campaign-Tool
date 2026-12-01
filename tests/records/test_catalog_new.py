"""Stage 8 opt-in catalog of this run's adopted documents (catalog_new). Fictional mail only."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from campaign_tool.records import catalog_new, run_stages
from campaign_tool.records.rehearse_extract import _mail, _pdf
from tests.records.private_fixture import private_fixture_parent

RID = "run_20261130T210000Z_78fbced6"
OTHER = "run_20261130T150000Z_88597b1b"


class CatalogNewTests(unittest.TestCase):
    def setUp(self):
        from campaign_tool.records.run import Pipeline
        self.tmp = tempfile.TemporaryDirectory(dir=private_fixture_parent())
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "project"
        self.processing = self.project / "processing-v1"
        self.processing.mkdir(parents=True, mode=0o700)
        Pipeline(self.processing)  # an initialised root with nothing adopted yet
        self.number = 0

    def adopt(self, *, run_id=RID, backup=True):
        """Stand-in for this run's adoption stage: pre-apply backup, then one saved message."""
        from campaign_tool.records.run import Pipeline
        if backup:
            run_stages.backup_adoption_dbs(self.processing, run_id)
        self.number += 1
        inbox = Path(self.tmp.name) / f"inbox-{self.number}"
        inbox.mkdir(mode=0o700)
        (inbox / "00.eml").write_bytes(_mail(self.number, "response.pdf", ("application", "pdf"), _pdf()))
        report = Pipeline(self.processing).ingest_inbox(inbox)
        self.assertEqual(report["failures"], [])

    def insert_original(self, scope):
        """A further original adopted this run whose (immutable) scope is not in_scope."""
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(originals)")]
            values = {"sha256": format(self.number, "064x"), "bytes": 1, "first_seen_at": "2026-11-30T21:00:01+00:00",
                      "role": "original", "scope": scope, "preservation_status": "captured",
                      "provenance_json": "{}"}
            values = {key: value for key, value in values.items() if key in columns}
            db.execute(f"INSERT INTO originals({','.join(values)}) VALUES({','.join('?' * len(values))})",
                       tuple(values.values()))
            db.commit()
            return values["sha256"]

    def extract(self, *extra, run_id=RID):
        out = io.StringIO()
        with redirect_stdout(out):
            code = run_stages.main(["extract", "--project", str(self.project), "--timeout", "300",
                                    "--run-id", run_id, *extra])
        line = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(code, 0, line)
        return line

    def summary(self, run_id=RID):
        path = self.processing / "runs" / f"catalog-new-{run_id}.json"
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        return json.loads(path.read_text())

    def gates(self, run_id=RID):
        line, code = run_stages.stage_digest_gates(SimpleNamespace(project=str(self.project), run_id=run_id))
        self.assertEqual(code, 0, line)
        return [o for o in line.get("outcomes", []) if o["code"] == "GATE_COMPLETED_THIS_RUN"]

    def catalog_rows(self):
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:
            return db.execute("SELECT run_id, status FROM stage_state WHERE stage='catalog' AND status='done'").fetchall()

    def test_one_adoption_one_same_run_completion_and_replay_zero(self):
        self.adopt()
        line = self.extract("--catalog-new-adoptions")
        summary = self.summary()
        self.assertIsNone(summary["code"], summary)
        self.assertGreaterEqual(summary["outcomes"]["CATALOGED"], 1, summary)
        done = summary["outcomes"]["CATALOGED"]
        self.assertEqual(self.gates(), [{"code": "GATE_COMPLETED_THIS_RUN", "count": done}])
        self.assertEqual({row[0] for row in self.catalog_rows()}, {RID})
        self.assertNotIn("catalog_new", line)  # the extract result line keeps its schema
        # Replay of the same run: refused before any write, completions unchanged.
        before = self.catalog_rows()
        self.extract("--catalog-new-adoptions")
        self.assertEqual(self.summary()["code"], "CATALOG_RUN_REPLAYED")
        self.assertEqual(self.catalog_rows(), before)
        self.assertEqual(self.gates(), [{"code": "GATE_COMPLETED_THIS_RUN", "count": done}])
        # Another report id never sees this run's completion.
        self.assertEqual(self.gates(OTHER), [])

    def test_flag_off_catalogs_nothing(self):
        self.adopt()
        self.extract()
        self.assertFalse((self.processing / "runs" / f"catalog-new-{RID}.json").exists())
        self.assertEqual(self.catalog_rows(), [])
        self.assertEqual(self.gates(), [])

    def test_missing_or_other_run_binding_catalogs_nothing(self):
        self.adopt(run_id=OTHER)  # backup belongs to another run
        self.extract("--catalog-new-adoptions")
        self.assertEqual(self.summary()["code"], "CATALOG_NO_ADOPTION_BACKUP")
        self.assertEqual(self.catalog_rows(), [])
        self.assertEqual(self.gates(), [])

    def test_tampered_backup_catalogs_nothing(self):
        self.adopt()
        manifest = self.processing / "backups" / RID / "manifest.json"
        doc = json.loads(manifest.read_text())
        doc["run_id"] = OTHER
        manifest.write_text(json.dumps(doc))
        self.extract("--catalog-new-adoptions")
        self.assertEqual(self.summary()["code"], "CATALOG_ADOPTION_BACKUP_MISMATCH")
        self.assertEqual(self.catalog_rows(), [])

    def test_backlog_document_is_never_selected(self):
        self.adopt(run_id=OTHER, backup=False)  # adopted by an earlier run
        self.extract()  # ordinary earlier extraction, flag off
        run_stages.backup_adoption_dbs(self.processing, RID)  # this run adopts nothing new
        self.extract("--catalog-new-adoptions")
        summary = self.summary()
        self.assertEqual((summary["code"], summary["selected"]), (None, 0))
        self.assertEqual(self.catalog_rows(), [])
        self.assertEqual(self.gates(), [])

    def test_out_of_scope_and_unresolved_are_not_selected(self):
        run_stages.backup_adoption_dbs(self.processing, RID)
        self.number = 7
        for scope in ("out_of_scope", "unresolved"):
            self.number += 1
            self.insert_original(scope)
        self.assertEqual(catalog_new.adopted_this_run(self.processing, RID), [])
        self.extract("--catalog-new-adoptions")
        summary = self.summary()
        self.assertEqual((summary["code"], summary["selected"]), (None, 0))
        self.assertEqual(self.catalog_rows(), [])

    def test_only_this_runs_in_scope_adoptions_are_selected(self):
        self.adopt()
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:
            adopted = sorted(row[0] for row in db.execute("SELECT sha256 FROM originals WHERE scope='in_scope'"))
        self.assertTrue(adopted)
        self.assertEqual(catalog_new.adopted_this_run(self.processing, RID), adopted)

    def test_extract_not_done_is_counted_not_cataloged(self):
        self.adopt()
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:
            subjects = [row[0] for row in db.execute("SELECT sha256 FROM originals WHERE scope='in_scope'")]
        summary = catalog_new.run(self.processing, run_id=RID, deadline=10**9, clock=lambda: 0, max_documents=200)
        self.assertEqual(summary["selected"], len(subjects))
        self.assertEqual(summary["outcomes"]["EXTRACT_NOT_DONE"], len(subjects))
        self.assertEqual(self.catalog_rows(), [])

    def test_wrong_shape_run_id_refused(self):
        self.adopt()
        summary = catalog_new.run(self.processing, run_id="run-" + "a" * 32, deadline=10**9,
                                  clock=lambda: 0, max_documents=200)
        self.assertEqual(summary["code"], "CATALOG_RUN_ID_INVALID")
        self.assertEqual(self.catalog_rows(), [])

    def test_flag_only_valid_on_extract(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = run_stages.main(["digest_gates", "--project", str(self.project), "--run-id", RID,
                                    "--catalog-new-adoptions"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["error_code"], "STAGE_CONFIG_INVALID")


if __name__ == "__main__":
    unittest.main()
