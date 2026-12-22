"""Synthetic current-extraction selection."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from campaign_tool.records import runner_coverage


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class RunnerCoverageTests(unittest.TestCase):
    def fixture(self, directory, size=3):
        subject = sha(b"synthetic-source")
        identities = [sha(str(i).encode()) for i in range(size)]
        body = json.dumps({"unit_ids": identities})
        extraction = {"schema": "canonical-extraction-content-v1", "original_sha256": subject,
                      "import_id": "synthetic-import", "manifest_sha256": sha(body.encode()),
                      "unit_count": size, "parser": "synthetic", "parser_version": "v1"}
        current = {"id": "synthetic-import", "manifest_sha256": extraction["manifest_sha256"],
                   "manifest_json": body}
        rows = []
        for i, identity in enumerate(identities):
            raw = json.dumps({"text": "synthetic text", "data": {}}).encode()
            path = Path(directory) / str(i)
            path.write_bytes(raw)
            path.chmod(0o600)
            rows.append({"id": identity, "provenance_json": json.dumps({
                "extraction_import_id": current["id"], "payload_sha256": sha(raw)}),
                "locator": json.dumps({"page": i + 1}), "unit_type": "text",
                "derived_path": str(path), "text_sha256": sha(b"synthetic text"), "status": "candidate_extracted"})
        pipeline = SimpleNamespace(_content=lambda *args: extraction,
            _query=lambda sql, values: [current] if "extraction_adapter_current" in sql else rows)
        return pipeline, subject, rows, extraction, current

    def test_selection_cap_retains_the_whole_inventory(self):
        with tempfile.TemporaryDirectory() as d:
            p, subject, rows, extraction, current = self.fixture(d)
            units, inventory, bound = runner_coverage.unit_view(p, subject, 2)
            self.assertEqual((len(units), len(inventory)), (2, 3))
            self.assertEqual(bound, extraction)

    def test_historical_import_units_cannot_replace_current_inventory(self):
        with tempfile.TemporaryDirectory() as d:
            p, subject, rows, extraction, current = self.fixture(d)
            rows.insert(0, {**rows[0], "id": sha(b"historical unit")})
            units, inventory, _ = runner_coverage.unit_view(p, subject, 2)
            self.assertEqual([u["unit_id"] for u in units], json.loads(current["manifest_json"])["unit_ids"][:2])
            self.assertEqual(len(inventory), 3)

    def test_missing_and_changed_derivatives_remain_explicit_gaps(self):
        with tempfile.TemporaryDirectory() as d:
            p, subject, rows, extraction, current = self.fixture(d)
            rows.pop()
            Path(rows[0]["derived_path"]).write_text('{"text":"changed"}')
            units, inventory, _ = runner_coverage.unit_view(p, subject, 3)
            self.assertEqual(len(units), 1)
            self.assertEqual(len(inventory), 3)
            self.assertEqual([u.get("blocked_reason") for u in inventory],
                             ["canonical_unit_unreadable_or_unbound", None, "canonical_unit_missing"])

    def test_a_changed_extraction_snapshot_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            p, subject, rows, extraction, current = self.fixture(d)
            runner_coverage.unit_view(p, subject, 2)
            extraction["manifest_sha256"] = sha(b"changed snapshot")
            with self.assertRaisesRegex(ValueError, "snapshot_changed"):
                runner_coverage.unit_view(p, subject, 2)


if __name__ == "__main__":
    unittest.main()
