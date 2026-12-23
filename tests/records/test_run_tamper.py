"""Tamper probes against a root built by the steps of the daily run.

Replaces the previously env-gated composition test: the state under test is
produced by the pipeline itself (preserve -> extract on one ledger), not
hand-assembled. Every probe is a restored byte edit; the positive path is never
relabelled to pass.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from campaign_tool.records import extraction_ledger
from campaign_tool.records.ledger import stages, store
from campaign_tool.records.run import Pipeline
from tests.records.daily_steps import process
from tests.records.mail_fixture import synthetic_email


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class RunTamperTests(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        self.tmp = tempfile.TemporaryDirectory(prefix="records-tamper-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        os.chmod(self.base, 0o700)
        inbox = self.base / "inbox"
        inbox.mkdir(mode=0o700)
        inbox.joinpath("m.eml").write_bytes(synthetic_email())
        self.root = self.base / "root"
        self.pipeline = Pipeline(self.root)
        process(self.pipeline, inbox)
        self.database = self.root / "ledger.sqlite"
        # The completed run is closed; probes need a live runner on the same root.
        self.probe = Pipeline(self.root)
        self.stage = self.probe._open_stage_run()
        self.addCleanup(self.probe._close_stage_run, {"probe": True})
        with store.ledger(self.database, readonly=True) as con:
            self.subject = con.execute("SELECT original_sha256 FROM stage_state WHERE stage='extract' AND status='done' "
                                       "ORDER BY original_sha256").fetchone()[0]
            self.import_id = con.execute("SELECT import_id FROM extraction_adapter_current WHERE original_sha256=?",
                                         (self.subject,)).fetchone()[0]
            self.units = [dict(row) for row in con.execute("SELECT * FROM units WHERE original_sha256=? ORDER BY id",
                                                           (self.subject,))]
        self.before = self.counts()

    def counts(self):
        return stages.query_counts(self.database)

    def test_accepted_content_names_the_import_and_every_unit(self):
        with store.ledger(self.database, readonly=True) as con:
            content = json.loads(con.execute(
                "SELECT payload FROM stage_content JOIN stage_artifacts ON sha256=content_sha256 WHERE subject_sha256=? AND stage='extract'",
                (self.subject,)).fetchone()[0])
            manifest = con.execute("SELECT manifest_json FROM extraction_adapter_imports WHERE id=?", (self.import_id,)).fetchone()[0]
        self.assertEqual((content["schema"], content["original_sha256"], content["import_id"], content["unit_count"]),
                         ("canonical-extraction-content-v1", self.subject, self.import_id, len(self.units)))
        self.assertEqual(content["manifest_sha256"], digest(manifest.encode()))
        self.assertEqual(sorted(json.loads(manifest)["unit_ids"]), [unit["id"] for unit in self.units])

    def test_tampered_extraction_receipt_hash_and_unit_bytes_are_rejected(self):
        with store.ledger(self.database, readonly=True) as con:
            imported = dict(con.execute("SELECT * FROM extraction_adapter_imports WHERE id=?", (self.import_id,)).fetchone())
            original = dict(con.execute("SELECT storage_path FROM originals WHERE sha256=?", (self.subject,)).fetchone())
        receipt_path = Path(imported["receipt_path"]) if "receipt_path" in imported else None
        enrollment = self.stage["enrollment"]
        if receipt_path is not None:
            with self.assertRaises(extraction_ledger.ExtractionBindingError):
                enrollment.enroll(original_path=Path(original["storage_path"]), receipt_path=receipt_path,
                                  receipt_sha256=digest(b"not the receipt"))
        unit = self.units[0]
        unit_path = Path(unit["derived_path"])
        raw, mode = unit_path.read_bytes(), unit_path.stat().st_mode & 0o777
        unit_path.chmod(0o600)
        try:
            unit_path.write_bytes(raw + b"tampered")
            with self.assertRaises(extraction_ledger.ExtractionBindingError):
                self.stage["extraction"].accept(self.import_id)
        finally:
            unit_path.write_bytes(raw)
            unit_path.chmod(mode)
        self.assertEqual(self.counts(), self.before)
        with store.ledger(self.database, readonly=True) as con:
            self.assertEqual(con.execute("SELECT status FROM stage_state WHERE original_sha256=? AND stage='extract'",
                                         (self.subject,)).fetchone()[0], "done")

    def test_no_test_only_validators_were_installed(self):
        with store.ledger(self.database, readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM stage_validation_authority WHERE test_only=1").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
