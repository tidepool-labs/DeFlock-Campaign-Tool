"""Synthetic checks for effective-budget invalidation and preserved provenance."""
import hashlib
import io
import json
from pathlib import Path
import resource
from subprocess import run as launch_process
import unittest
from unittest.mock import patch
import zipfile
from campaign_tool.records.intake import folder
from tests.records import test_intake_reconciliation as support


def archive_bytes(name, contents):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(name, contents)
    return stream.getvalue()


def launch_with_caps(*args, **kwargs):
    """Give only the test subprocess a tighter launch environment."""
    def stricter():
        for kind, limit in (
            (resource.RLIMIT_CPU, 12), (resource.RLIMIT_FSIZE, 4 * 1024**2), (resource.RLIMIT_NOFILE, 64),
        ):
            cap = folder.inherited_limit(kind, limit)
            resource.setrlimit(kind, (cap, cap))

    return launch_process(*args, preexec_fn=stricter, **kwargs)


class ExtractionBudgetTests(unittest.TestCase):
    def setUp(self):
        self.fixture = support.ReconciliationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture

    def test_nested_container_arriving_directly_preserves_newly_reachable_leaf(self):
        leaf = b"synthetic formerly unreachable document"
        inner = archive_bytes("leaf.txt", leaf)
        nested = inner
        for level in range(5):
            nested = archive_bytes("level.zip", nested)
        (self.f.root / "outer.zip").write_bytes(nested)
        self.f.cli()
        db = self.f.db()
        sha = hashlib.sha256(inner).hexdigest()
        leaf_sha = hashlib.sha256(leaf).hexdigest()
        before = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
        self.assertIn("nesting_limit", [issue["code"] for issue in before["issues"]])
        self.assertFalse((self.f.out / "blobs" / leaf_sha).exists())
        (self.f.root / "direct.zip").write_bytes(inner)
        self.f.cli()
        self.assertEqual((self.f.out / "blobs" / leaf_sha).read_bytes(), leaf)
        self.assertEqual(db.execute("SELECT count(*) FROM edges WHERE parent=? AND child=?", (sha, leaf_sha)).fetchone()[0], 1)
        attempts = db.execute("SELECT digest,artifact_dir FROM extraction_attempts WHERE sha=? ORDER BY rowid", (sha,)).fetchall()
        self.assertEqual(len(attempts), 2)
        self.assertEqual([json.loads(a[0])["invocation_depth"] for a in attempts], [5, 0])
        self.assertTrue(all((Path(a[1]) / "digest.json").exists() for a in attempts))
        self.assertEqual(json.loads(self.f.cli("extract").stdout.splitlines()[-1])["processed"], 0)

    def test_increased_member_limit_retries_without_explicit_retry(self):
        sha = self.f.archive("response.zip", {"leaf.txt": "synthetic leaf"})
        self.f.cli("run", "--limits", '{"member_bytes":1}')
        leaf_sha = hashlib.sha256(b"synthetic leaf").hexdigest()
        self.assertFalse((self.f.out / "blobs" / leaf_sha).exists())
        self.f.cli("extract", "--sha", sha)
        self.assertTrue((self.f.out / "blobs" / leaf_sha).exists())
        self.assertEqual(json.loads(self.f.cli("extract", "--sha", sha).stdout.splitlines()[-1])["processed"], 0)

    def test_worker_reports_its_caps_and_keeps_stricter_inherited_limits(self):
        source = self.f.root / "small.txt"
        source.write_bytes(b"synthetic line")
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        # A caller cannot enlarge the fixed one-shot process budget.
        limits = dict(folder.LIMITS, seconds=20.25, nproc=1000)
        cpu, size, files = resource.RLIMIT_CPU, resource.RLIMIT_FSIZE, resource.RLIMIT_NOFILE
        parent = {kind: resource.getrlimit(kind) for kind in (cpu, size, files, resource.RLIMIT_NPROC)}
        for lower in (False, True):
            with self.subTest(lower=lower):
                out = self.f.base / str(lower)
                dest = out / "derived" / sha
                dest.mkdir(parents=True)
                with patch.object(folder.subprocess, "run", launch_with_caps if lower else launch_process):
                    self.assertIsNone(folder.run_parser(out, source, sha, "txt", limits, 0, []))
                result = json.loads((dest / "digest.json").read_text())
                self.assertEqual(result["stage"], "complete")
                actual = result["effective_limits"]
                self.assertEqual(actual["seconds"], 20.25)
                self.assertEqual(actual["cpu_seconds"], folder.inherited_limit(cpu, 12 if lower else 21))
                expected = 4 * 1024**2 if lower else folder.MAX_OUTPUT_BYTES
                self.assertEqual(actual["file_bytes"], folder.inherited_limit(size, expected))
                self.assertEqual(actual["open_files"], folder.inherited_limit(files, 64 if lower else 1024))
                self.assertEqual(actual["nproc"], 0)
                self.assertEqual({kind: resource.getrlimit(kind) for kind in parent}, parent)

    def test_default_budget_stays_reusable_and_tighter_process_caps_retry_once(self):
        (self.f.root / "one.txt").write_text("synthetic line")
        self.f.cli()
        db = self.f.db()
        before = db.execute("SELECT digest FROM docs").fetchone()[0]
        budget = json.loads(before)["extraction_budget"]["limits"]
        self.assertNotIn("cpu_seconds", budget)
        self.assertNotIn("file_bytes", budget)
        self.assertNotIn("nproc", budget)
        self.assertEqual(json.loads(before)["effective_limits"]["nproc"], 0)
        with patch.object(support.subprocess, "run", launch_with_caps):
            for count in (1, 0):
                self.assertEqual(json.loads(self.f.cli("extract").stdout.splitlines()[-1])["processed"], count)
        attempts = db.execute("SELECT digest FROM extraction_attempts ORDER BY rowid").fetchall()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0][0], before)
        effective = json.loads(attempts[1][0])
        for key in ("cpu_seconds", "file_bytes", "open_files"):
            self.assertEqual(effective["extraction_budget"]["limits"][key], effective["effective_limits"][key])
        for count in (1, 0):
            self.assertEqual(json.loads(self.f.cli("extract").stdout.splitlines()[-1])["processed"], count)

    def test_only_a_tighter_descriptor_limit_changes_the_budget(self):
        default = folder.extraction_budget("zip", folder.LIMITS, 0)
        same = folder.extraction_budget("zip", dict(folder.LIMITS, open_files=1024), 0)
        lower = folder.extraction_budget("zip", dict(folder.LIMITS, open_files=64), 0)
        self.assertEqual(same, default)
        self.assertEqual(lower, dict(default, limits=dict(default["limits"], open_files=64)))

    def test_per_file_cap_preserves_allowed_members_and_native_mail_streams(self):
        mib = 1024**2
        limits = dict(folder.LIMITS, member_bytes=256 * mib)
        for form, expected in (("txt", 128), ("zip", 256), ("eml", 512), ("msg", 512)):
            with self.subTest(form=form):
                self.assertEqual(folder.parser_ceilings(form, limits)["file_bytes"], expected * mib)
        self.assertEqual(folder.parser_ceilings("eml", dict(limits, expanded_bytes=140 * mib))["file_bytes"], 140 * mib)

    def test_stopped_child_cannot_commit_units_or_new_links_even_with_a_finished_inventory(self):
        sha = self.f.archive("two.zip", {"leaf.txt": "synthetic leaf"})
        self.f.cli("inventory")
        db = self.f.db()
        run = folder.run_parser

        def stopped(*args):
            self.assertIsNone(run(*args))
            return "worker_exit_-9"

        with patch.object(folder, "run_parser", stopped):
            folder.extract(db, self.f.out, folder.LIMITS, config=self.f.settings)
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
        self.assertEqual(digest["stage"], "failed")
        self.assertEqual(digest["issues"], [{"code": "worker_exit_-9"}])
        self.assertEqual(digest["children"], [])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM units").fetchone()[0], 0)
        self.f.cli("extract", "--retry", "--sha", sha)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM units").fetchone()[0], 1)

    def test_equivalent_remaining_depth_has_same_budget(self):
        first = folder.extraction_budget("zip", {**folder.LIMITS, "depth": 5}, 2)
        second = folder.extraction_budget("zip", {**folder.LIMITS, "depth": 7}, 4)
        self.assertEqual(first, second)
        self.assertNotEqual(first, folder.extraction_budget("zip", folder.LIMITS, 0))
        self.assertEqual(folder.extraction_budget("txt", folder.LIMITS, 0),
                         folder.extraction_budget("txt", {**folder.LIMITS, "depth": 20}, 10))

    def test_legacy_container_refreshes_but_recorded_text_budget_is_reused(self):
        sha = self.f.archive("response.zip", {"leaf.txt": "synthetic leaf"})
        self.f.cli()
        db = self.f.db()
        for row in db.execute("SELECT sha,digest FROM docs").fetchall():
            digest = json.loads(row["digest"])
            for key in ("extraction_budget", "extraction_budget_sha256", "invocation_depth"):
                digest.pop(key, None)
            db.execute("UPDATE docs SET digest=? WHERE sha=?", (json.dumps(digest), row["sha"]))
        db.commit()
        self.assertEqual(json.loads(self.f.cli("extract").stdout.splitlines()[-1])["processed"], 1)
        self.assertEqual(db.execute("SELECT count(*) FROM extraction_attempts WHERE sha=?", (sha,)).fetchone()[0], 2)
        self.assertEqual(json.loads(self.f.cli("extract").stdout.splitlines()[-1])["processed"], 0)

    def test_legacy_unknown_text_budget_refreshes_once(self):
        (self.f.root / "leaf.txt").write_text("synthetic text")
        self.f.cli()
        db = self.f.db()
        row = db.execute("SELECT sha,digest FROM docs").fetchone()
        digest = json.loads(row["digest"])
        for key in ("extraction_budget", "extraction_budget_sha256", "effective_limits"):
            digest.pop(key, None)
        db.execute("UPDATE docs SET digest=? WHERE sha=?", (json.dumps(digest), row["sha"]))
        db.commit()
        self.assertEqual(json.loads(self.f.cli("extract").stdout.splitlines()[-1])["processed"], 1)
        self.assertEqual(json.loads(self.f.cli("extract").stdout.splitlines()[-1])["processed"], 0)

    def test_failed_attempt_records_budget_without_erasing_unseen_edges(self):
        sha = self.f.archive("response.zip", {"leaf.txt": "synthetic leaf"})
        self.f.cli()
        db = self.f.db()
        before = [tuple(r) for r in db.execute("SELECT * FROM edges")]
        self.f.cli("extract", "--sha", sha, "--limits", '{"source_bytes":1}')
        self.assertEqual(before, [tuple(r) for r in db.execute("SELECT * FROM edges")])
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
        self.assertEqual(digest["stage"], "failed")
        self.assertEqual(digest["extraction_budget"]["limits"]["source_bytes"], 1)
        self.assertEqual(digest["extraction_budget_sha256"], folder.hid(folder.js(digest["extraction_budget"])))
        self.assertEqual(digest, json.loads(db.execute("SELECT digest FROM extraction_attempts WHERE sha=? ORDER BY rowid DESC LIMIT 1", (sha,)).fetchone()[0]))


if __name__ == "__main__":
    unittest.main()
