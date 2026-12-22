"""Synthetic regression coverage for PR10's reviewed intake fixes."""
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from campaign_tool.records.intake import folder
from tests.runner.helpers import tiny_pdf

try:
    import openpyxl
    import pypdf
except ImportError:
    openpyxl = pypdf = None


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "draft-host-name" / "originals"
        self.root.mkdir(parents=True)
        self.out = self.base / "out"
        self.config_path = self.base / "private.json"
        self.settings = {
            "roots": [str(self.root)], "output": str(self.out),
            "agency_patterns": {"synthetic-agency": "originals"},
            "excluded_path_fragments": [],
        }
        self.write_config()

    def test_worker_only_receives_document_inputs_and_exclusions(self):
        self.write_config(excluded_path_fragments=["skip-me"])
        data = b"synthetic worker input"
        (self.root / "one.txt").write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        self.cli("inventory")
        with patch.object(folder.subprocess, "run", wraps=subprocess.run) as start:
            folder.extract(self.db(), self.out, folder.LIMITS, config=self.settings)
        self.assertEqual(start.call_count, 1)
        command = start.call_args.args[0]
        options = start.call_args.kwargs
        dest = self.out / "derived" / sha
        self.assertEqual(options["cwd"], dest)
        self.assertIn("-I", command[:command.index("_worker")])
        self.assertTrue(options.get("env") == {"TMPDIR": str(dest)})
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertTrue(options["close_fds"])
        self.assertEqual((dest / "stderr.log").stat().st_mode & 0o777, 0o600)
        snapshot = json.loads(command[command.index("--worker-config") + 1])
        self.assertEqual(snapshot, {"excluded_path_fragments": ["skip-me"]})
        self.assertEqual(json.loads((dest / "digest.json").read_text())["stage"], "complete")

    @unittest.skipUnless(pypdf and openpyxl, "pypdf/openpyxl not installed")
    def test_digest_names_the_library_and_version_the_worker_loaded(self):
        (self.root / "policy.pdf").write_bytes(tiny_pdf())
        book = openpyxl.Workbook()
        book.active.append(["plate", "reason"])
        book.save(self.root / "log.xlsx")
        (self.root / "note.txt").write_bytes(b"synthetic note")
        self.cli("inventory")
        actual = {"pdf": {"name": "pypdf", "version": pypdf.__version__}, "xlsx": {"name": "openpyxl", "version": openpyxl.__version__}}
        # The version is the worker's own observation: what the parent has loaded never reaches the digest.
        with patch.object(pypdf, "__version__", "0.0.0"), patch.object(openpyxl, "__version__", "0.0.0"):
            folder.extract(self.db(), self.out, folder.LIMITS, config=self.settings)
        found = {form: json.loads(digest).get("parser") for form, digest in self.db().execute("SELECT format, digest FROM docs")}
        self.assertEqual(found, {**actual, "txt": None})

    def test_a_malformed_parser_version_is_left_out(self):
        for form, version in (("pdf", None), ("pdf", 6214), ("pdf", "6"), ("pdf", "6.21.4\nprivate-marker"), ("pdf", "1." + "0" * 40),
                              ("txt", "6.21.4")):
            with self.subTest(form=form, version=version):
                self.assertIsNone(folder.parser_receipt(form, version))
        self.assertEqual(folder.parser_receipt("pdf", "6.21.4"), {"name": "pypdf", "version": "6.21.4"})

    def test_combined_output_stop_is_byte_exact_and_preserves_earlier_attempt(self):
        data = ("é" * 40 + "\nsecond line\n").encode()
        (self.root / "one.txt").write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        self.cli()
        db = self.db()
        dest = self.out / "derived" / sha
        first_unit = (dest / "units.jsonl").read_bytes().splitlines(keepends=True)[0]
        first_text = (dest / "text.txt").read_bytes().splitlines(keepends=True)[:2]
        limit = len(first_unit) + len(b"".join(first_text))
        for delta in (-1, 0):
            with self.subTest(delta=delta):
                self.cli("extract", "--sha", sha, "--limits", json.dumps({"output_bytes": limit + delta}))
                digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
                self.assertEqual(digest["stage"], "failed")
                self.assertEqual(digest["issues"], [{"code": "worker_output_limit"}])
                self.assertFalse(digest["children_inventory_complete"])
                self.assertEqual(digest["extraction_budget"]["limits"]["output_bytes"], limit + delta)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM units WHERE sha=?", (sha,)).fetchone()[0], 0)
                self.assertEqual((dest / "units.jsonl").read_bytes(), first_unit if not delta else b"")
                self.assertEqual((dest / "text.txt").read_bytes(), b"".join(first_text) if not delta else b"")
                self.assertEqual(json.loads((dest / "digest.json").read_text()), digest)
        old, = db.execute("SELECT artifact_dir FROM extraction_attempts WHERE stage='complete'").fetchone()
        self.assertEqual(len((Path(old) / "units.jsonl").read_bytes().splitlines()), 2)
        self.cli("extract", "--sha", sha)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM units WHERE sha=?", (sha,)).fetchone()[0], 2)

    def test_digest_counts_toward_limit_and_incomplete_inventory_preserves_edges(self):
        sha = self.archive("parent.zip", {"child.txt": "synthetic child"})
        self.cli()
        db = self.db()
        edges = [tuple(row) for row in db.execute("SELECT * FROM edges")]
        self.assertEqual(len(edges), 1)
        self.cli("extract", "--sha", sha, "--limits", '{"output_bytes":512}')
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
        self.assertEqual(digest["stage"], "failed")
        self.assertEqual(digest["issues"], [{"code": "worker_output_limit"}])
        self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM edges")], edges)
        # The trusted parent still records a failure receipt for each attempt.
        self.assertEqual(json.loads((self.out / "derived" / sha / "digest.json").read_text()), digest)
        self.assertNotIn("artifacts", digest)

    def test_stale_outputs_never_become_current_units_and_a_clean_retry_recovers(self):
        data = b"alpha\n"
        (self.root / "one.txt").write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        self.cli()
        db = self.db()
        original = db.execute("SELECT digest FROM docs").fetchone()[0]
        run = folder.run_parser
        dest = self.out / "derived" / sha

        def incomplete(*args):
            self.assertIsNone(run(*args))
            path = dest / changed
            if changed == "digest.json":
                path.write_bytes(b"{")
            else:
                self.assertIn(b"alpha", path.read_bytes())
                path.write_bytes(path.read_bytes().replace(b"alpha", b"bravo"))

        for changed in ("units.jsonl", "text.txt", "digest.json"):
            with self.subTest(changed=changed), patch.object(folder, "run_parser", incomplete):
                folder.extract(db, self.out, folder.LIMITS, retry=True, selection=sha, config=self.settings)
                result = json.loads(db.execute("SELECT digest FROM docs").fetchone()[0])
                self.assertEqual(result["stage"], "failed")
                self.assertEqual(result["issues"], [{"code": "worker_output_mismatch"}])
                self.assertFalse(result["children_inventory_complete"])
                self.assertEqual(db.execute("SELECT count(*) FROM units").fetchone()[0], 0)
                self.assertEqual(json.loads((dest / "digest.json").read_text()), result)
        self.cli("extract", "--retry", "--sha", sha)
        self.assertEqual(db.execute("SELECT text FROM units").fetchone()[0], "alpha")
        attempts = db.execute("SELECT stage, digest FROM extraction_attempts ORDER BY rowid").fetchall()
        self.assertEqual([r[0] for r in attempts], ["complete", "failed", "failed", "failed", "complete"])
        self.assertEqual(attempts[0][1], original)

    def test_entire_inventory_checked_before_registering_any_child(self):
        sha = self.archive("pair.zip", {"one.txt": "alpha", "two.txt": "bravo"})
        self.cli("inventory")
        db = self.db()
        run = folder.run_parser
        for position, value in enumerate((b"alpha", b"bravo")):
            blob = self.out / "blobs" / hashlib.sha256(value).hexdigest()
            kept = blob.with_suffix(".kept")

            def stale(*args):
                self.assertIsNone(run(*args))
                blob.rename(kept)
                blob.write_bytes(b"stale")

            with self.subTest(position=position), patch.object(folder, "run_parser", stale):
                try:
                    folder.extract(db, self.out, folder.LIMITS, retry=True, selection=sha, config=self.settings)
                    row = db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()
                    result = json.loads(row[0])
                    self.assertEqual(result["stage"], "failed")
                    self.assertEqual(result["issues"], [{"code": "worker_output_mismatch"}])
                    self.assertEqual(result["children"], [])
                    self.assertEqual(db.execute("SELECT count(*) FROM edges").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT count(*) FROM docs").fetchone()[0], 1)
                    self.assertEqual(db.execute("SELECT count(*) FROM preservations WHERE sha<>?", (sha,)).fetchone()[0], 0)
                finally:
                    if kept.exists():
                        blob.rename(blob.with_suffix(".stale"))
                        kept.rename(blob)
        self.cli("extract", "--retry", "--sha", sha)
        self.assertCountEqual([r[0] for r in db.execute("SELECT name FROM edges")], ["one.txt", "two.txt"])
        self.assertEqual(db.execute("SELECT count(*) FROM preservations WHERE sha<>?", (sha,)).fetchone()[0], 2)

    def test_only_positive_lower_output_limits_change_the_cached_budget(self):
        default = folder.extraction_budget("txt", folder.LIMITS, 0)
        self.assertNotIn("output_bytes", default["limits"])
        same = dict(folder.LIMITS, output_bytes=folder.MAX_OUTPUT_BYTES)
        self.assertEqual(default, folder.extraction_budget("txt", same, 0))
        for value in (True, 0, -1, 1.5, "16", None, folder.MAX_OUTPUT_BYTES + 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "output_bytes"):
                folder.extraction_budget("txt", dict(folder.LIMITS, output_bytes=value), 0)

    def write_config(self, **changes):
        self.settings.update(changes)
        self.config_path.write_text(json.dumps(self.settings))
        return self.config_path

    def cli(self, command="run", *args, module="folder"):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "campaign_tool.records.intake." + module,
             *([command] if module == "folder" else []),
             "--config", str(self.config_path), *map(str, args)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def db(self):
        db = sqlite3.connect(self.out / "intake.sqlite")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        return db

    def queue(self):
        return [json.loads(line) for line in
                (self.out / "all-agency-document-queue.jsonl").read_text().splitlines()]

    def archive(self, name, members):
        with zipfile.ZipFile(self.root / name, "w") as z:
            for member, value in members.items():
                z.writestr(member, value)
        return hashlib.sha256((self.root / name).read_bytes()).hexdigest()

    def test_exclusions_apply_to_relative_paths_not_absolute_root(self):
        (self.root / "policy.txt").write_text("retained")
        (self.root / "draft").mkdir()
        (self.root / "draft" / "note.txt").write_text("excluded")
        self.write_config(excluded_path_fragments=["draft"])
        self.cli()
        self.assertEqual([row["sha256"] for row in self.queue()],
                         [hashlib.sha256(b"retained").hexdigest()])

    def test_changed_policy_retires_edges_preserves_provenance_and_is_idempotent(self):
        parent = self.archive("response.zip", {"omit/note.txt": "retire", "keep.txt": "keep"})
        self.cli()
        db = self.db()
        child = hashlib.sha256(b"retire").hexdigest()
        before = [tuple(row) for row in db.execute(
            "SELECT oid,sha,receipt,first_seen FROM occurrences ORDER BY oid,sha")]
        self.write_config(excluded_path_fragments=["omit"])
        result = self.cli("extract")
        self.assertEqual(json.loads(result.stdout.splitlines()[-1])["processed"], 1)
        self.assertNotIn(child, folder.active(db)[0])
        self.assertEqual(db.execute("SELECT count(*) FROM edge_history WHERE child=?", (child,)).fetchone()[0], 1)
        self.assertEqual(before, [tuple(row) for row in db.execute(
            "SELECT oid,sha,receipt,first_seen FROM occurrences ORDER BY oid,sha")])
        self.assertEqual((self.out / "blobs" / child).read_bytes(), b"retire")
        self.assertEqual(db.execute("SELECT text FROM units WHERE sha=?", (child,)).fetchone()[0], "retire")
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (parent,)).fetchone()[0])
        self.assertEqual(digest["stage"], "partial")  # Exclusion is still disclosed.
        self.assertTrue(digest["children_inventory_complete"])
        self.assertEqual(json.loads(self.cli("extract").stdout.splitlines()[-1])["processed"], 0)
        attempts = db.execute("SELECT artifact_dir FROM extraction_attempts WHERE sha=?", (parent,)).fetchall()
        self.assertEqual(len(attempts), 2)
        self.assertTrue(all((Path(row[0]) / "digest.json").exists() for row in attempts))
        self.write_config(excluded_path_fragments=[])
        self.cli("extract")
        self.assertIn(child, folder.active(db)[0])
        self.assertEqual(db.execute("SELECT count(*) FROM extraction_attempts WHERE sha=?", (child,)).fetchone()[0], 1)

    def test_shared_child_survives_other_container_and_direct_original(self):
        first = self.archive("first.zip", {"omit/shared.txt": "shared", "omit/only.txt": "only"})
        second = self.archive("second.zip", {"retained.txt": "shared"})
        (self.root / "direct.txt").write_text("only")
        self.cli()
        db = self.db()
        self.write_config(excluded_path_fragments=["omit"])
        self.cli("extract")
        self.assertEqual(db.execute("SELECT count(*) FROM edges WHERE parent=?", (first,)).fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM edges WHERE parent=?", (second,)).fetchone()[0], 1)
        active, _ = folder.active(db)
        self.assertIn(hashlib.sha256(b"shared").hexdigest(), active)
        self.assertIn(hashlib.sha256(b"only").hexdigest(), active)
        self.assertEqual(db.execute("SELECT count(*) FROM edge_history").fetchone()[0], 2)

    def test_failed_retry_does_not_treat_missing_children_as_absent(self):
        parent = self.archive("response.zip", {"one.txt": "one", "two.txt": "two"})
        self.cli()
        db = self.db()
        edges = [tuple(row) for row in db.execute("SELECT * FROM edges")]
        self.cli("extract", "--sha", parent, "--retry", "--limits", '{"source_bytes":1}')
        self.assertEqual(edges, [tuple(row) for row in db.execute("SELECT * FROM edges")])
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (parent,)).fetchone()[0])
        self.assertEqual(digest["stage"], "failed")
        self.assertFalse(digest["children_inventory_complete"])
        self.assertEqual(db.execute("SELECT count(*) FROM edge_history").fetchone()[0], 0)

    def test_partial_retry_preserves_unseen_children_but_retires_explicit_exclusions(self):
        parent = self.archive("response.zip", {"omit.txt": "omit", "keep.txt": "longer-content"})
        self.cli()
        db = self.db()
        self.write_config(excluded_path_fragments=["omit"])
        self.cli("extract", "--sha", parent, "--limits", '{"member_bytes":1}')
        self.assertEqual([row[0] for row in db.execute("SELECT name FROM edges")], ["keep.txt"])
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (parent,)).fetchone()[0])
        self.assertEqual(digest["stage"], "partial")
        self.assertFalse(digest["children_inventory_complete"])
        self.assertEqual(db.execute("SELECT count(*) FROM edge_history").fetchone()[0], 1)

    def test_completed_inventory_removes_obsolete_link_and_retains_history(self):
        parent = self.archive("response.zip", {"keep.txt": "keep"})
        self.cli()
        db = self.db()
        child = hashlib.sha256(b"keep").hexdigest()
        db.execute("INSERT INTO edges VALUES(?,?,?,?)", (parent, '{"member_index":999}', child, "old.txt"))
        db.commit()
        self.cli("extract", "--sha", parent, "--retry")
        self.assertEqual(db.execute("SELECT count(*) FROM edges").fetchone()[0], 1)
        reason = db.execute("SELECT reason FROM edge_history").fetchone()[0]
        self.assertEqual(reason, "absent_from_completed_child_inventory")

    def test_routing_changes_do_not_reextract_finished_documents(self):
        self.archive("response.zip", {"keep.txt": "keep"})
        self.cli()
        self.write_config(agency_patterns={"rerouted": "originals"})
        result = self.cli("extract")
        self.assertEqual(json.loads(result.stdout.splitlines()[-1])["processed"], 0)
        self.assertTrue(all(row["agency_hints"] == ["rerouted"] for row in self.queue()))

    def test_legacy_text_retained_but_container_policy_and_docx_locators_refreshed(self):
        parent = self.archive("response.zip", {"keep.txt": "keep"})
        self.cli()
        db = self.db()
        for row in db.execute("SELECT sha,digest FROM docs").fetchall():
            digest = json.loads(row["digest"])
            digest.pop("extraction_policy_sha256")
            db.execute("UPDATE docs SET digest=? WHERE sha=?", (json.dumps(digest), row["sha"]))
        db.commit()
        result = self.cli("extract")
        self.assertEqual(json.loads(result.stdout.splitlines()[-1])["processed"], 1)
        self.assertEqual(db.execute("SELECT count(*) FROM extraction_attempts WHERE sha=?", (parent,)).fetchone()[0], 2)
        self.assertEqual(db.execute("SELECT count(*) FROM extraction_attempts WHERE sha!=?", (parent,)).fetchone()[0], 1)

    def test_docx_blank_and_table_paragraphs_keep_part_local_source_ordinals(self):
        ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        body = ('<w:document ' + ns + '><w:body><w:p/>'
                '<w:p><w:r><w:t>Second</w:t></w:r></w:p>'
                '<w:tbl><w:tr><w:tc><w:p/><w:p><w:r><w:t>Fourth</w:t>'
                '</w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
        header = ('<w:hdr ' + ns + '><w:p/><w:p><w:r><w:t>Header second</w:t>'
                  '</w:r></w:p></w:hdr>')
        self.archive("policy.docx", {"[Content_Types].xml": "<Types/>",
                                   "word/document.xml": body, "word/header1.xml": header})
        self.cli()
        db = self.db()
        locators = {row["text"]: json.loads(row["locator"])
                    for row in db.execute("SELECT text,locator FROM units WHERE kind='docx_paragraph'")}
        self.assertEqual(locators["Second"], {"part": "word/document.xml", "paragraph": 2})
        self.assertEqual(locators["Fourth"], {"part": "word/document.xml", "paragraph": 4})
        self.assertEqual(locators["Header second"], {"part": "word/header1.xml", "paragraph": 2})
        row = db.execute("SELECT sha,digest FROM docs").fetchone()
        digest = json.loads(row["digest"])
        digest.pop("extraction_policy_sha256")
        db.execute("UPDATE docs SET digest=? WHERE sha=?", (json.dumps(digest), row["sha"]))
        db.commit()
        self.assertEqual(json.loads(self.cli("extract").stdout.splitlines()[-1])["processed"], 1)

    def test_docx_separators_refresh_legacy_policy_and_preserve_attempts(self):
        ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        body = ('<w:document ' + ns + '><w:body><w:p/>'
                '<w:p><w:r><w:t>Alpha</w:t><w:tab/><w:t>Beta</w:t>'
                '<w:br/><w:t>Gamma</w:t><w:cr/><w:t>Delta</w:t>'
                '</w:r></w:p></w:body></w:document>')
        sha = self.archive("separators.docx", {"[Content_Types].xml": "<Types/>",
                                               "word/document.xml": body})
        self.cli()
        db = self.db()
        row = db.execute("SELECT text,locator FROM units WHERE sha=?", (sha,)).fetchone()
        self.assertEqual(row["text"], "Alpha\tBeta\nGamma\nDelta")
        self.assertEqual(json.loads(row["locator"]), {"part": "word/document.xml", "paragraph": 2})
        # Simulate a completed extraction carrying the pre-fix policy identity.
        legacy_policy = folder.hid(folder.js(dict(format="docx", paragraph_ordinals=2,
                                                   excluded_path_fragments=[])))
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
        self.assertNotEqual(digest["extraction_policy_sha256"], legacy_policy)
        digest["extraction_policy_sha256"] = legacy_policy
        db.execute("UPDATE docs SET digest=? WHERE sha=?", (json.dumps(digest), sha))
        db.commit()
        self.assertEqual(json.loads(self.cli("extract").stdout.splitlines()[-1])["processed"], 1)
        attempts = db.execute("SELECT artifact_dir FROM extraction_attempts WHERE sha=?", (sha,)).fetchall()
        self.assertEqual(len(attempts), 2)
        self.assertTrue(all(Path(row[0]).is_dir() for row in attempts))
        self.assertTrue(any("history" in Path(row[0]).parts for row in attempts))
        self.assertEqual(json.loads(self.cli("extract").stdout.splitlines()[-1])["processed"], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM extraction_attempts WHERE sha=?", (sha,)).fetchone()[0], 2)

    def altchunk_members(self, target="afchunk.html", mode="Internal", payload="<html>Omitted</html>"):
        ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        body = ('<w:document ' + ns + '><w:body><w:p><w:r><w:t>Visible</w:t></w:r></w:p>'
                '<w:altChunk r:id="rChunk"/></w:body></w:document>')
        members = {"[Content_Types].xml":"<Types/>", "word/document.xml":body,
                   "word/_rels/document.xml.rels":
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rChunk" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/aFChunk" '
                   'Target="' + target + '" TargetMode="' + mode + '"/></Relationships>'}
        if payload is not None and mode == "Internal":
            members["word/" + target] = payload
        return members

    def test_docx_altchunk_targets_are_partial_without_fetching(self):
        for label, target, mode, payload in (
                ("html", "afchunk.html", "Internal", "<html>Omitted HTML</html>"),
                ("rtf", "afchunk.rtf", "Internal", r"{\rtf1 Omitted RTF}"),
                ("missing", "missing.html", "Internal", None),
                ("external", "https://example.invalid/never-fetch", "External", None)):
            with self.subTest(label=label):
                name = label + ".docx"
                sha = self.archive(name, self.altchunk_members(target, mode, payload))
                source = self.root / name
                before = source.read_bytes()
                dest = self.base / (label + "-derived")
                # Keep resource changes inside real workers in other tests. These
                # in-process network tripwires prove no target resolution/fetch.
                with patch.object(folder, "apply_resource_limit", return_value=folder.LIMITS["memory_bytes"]), \
                     patch("urllib.request.urlopen") as fetch, patch("socket.create_connection") as connect:
                    folder.worker(source, sha, "docx", dest, self.out, folder.LIMITS, 0,
                                  config=self.settings)
                    fetch.assert_not_called()
                    connect.assert_not_called()
                digest = json.loads((dest / "digest.json").read_text())
                self.assertEqual(digest["stage"], "partial")
                self.assertFalse(digest["children_inventory_complete"])
                self.assertEqual(digest["review_status"], "not_reviewed")
                self.assertEqual(digest["issues"][0]["code"], "docx_altchunk_content_not_extracted")
                self.assertEqual(digest["issues"][0]["locator"], {"part":"word/document.xml", "altchunk":1})
                units = [json.loads(s) for s in (dest / "units.jsonl").read_text().splitlines()]
                self.assertEqual([u["text"] for u in units], ["Visible"])
                self.assertEqual(source.read_bytes(), before)

    def test_docx_altchunk_ordinals_are_part_local_even_without_relationship_id(self):
        members = self.altchunk_members()
        members["word/document.xml"] = members["word/document.xml"].replace('</w:body>', '<w:altChunk/></w:body>')
        members["word/header1.xml"] = ('<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                                       '<w:altChunk/></w:hdr>')
        sha = self.archive("parts.docx", members)
        self.cli()
        digest = json.loads(self.db().execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
        self.assertEqual(digest["stage"], "partial")
        self.assertEqual([x["locator"] for x in digest["issues"]], [
            {"part":"word/document.xml", "altchunk":1},
            {"part":"word/document.xml", "altchunk":2},
            {"part":"word/header1.xml", "altchunk":1}])

    def test_docx_altchunk_policy_refresh_preserves_history_and_idempotence(self):
        sha = self.archive("legacy.docx", self.altchunk_members())
        before = (self.root / "legacy.docx").read_bytes()
        self.cli()
        db = self.db()
        digest = json.loads(db.execute("SELECT digest FROM docs WHERE sha=?", (sha,)).fetchone()[0])
        legacy_policy = folder.hid(folder.js(dict(format="docx", paragraph_ordinals=2,
                                docx_text_separators=1, excluded_path_fragments=[])))
        self.assertNotEqual(digest["extraction_policy_sha256"], legacy_policy)
        legacy = dict(digest, stage="complete", issues=[], children_inventory_complete=True,
                      extraction_policy_sha256=legacy_policy)
        legacy_raw = json.dumps(legacy)
        (self.out / "derived" / sha / "digest.json").write_text(legacy_raw)
        db.execute("UPDATE docs SET stage='complete',digest=? WHERE sha=?", (legacy_raw, sha))
        db.execute("UPDATE extraction_attempts SET stage='complete',digest=? WHERE sha=?", (legacy_raw, sha))
        db.commit()
        occurrences = [tuple(r) for r in db.execute("SELECT * FROM occurrences ORDER BY oid")]
        self.assertEqual(json.loads(self.cli("extract").stdout.splitlines()[-1])["processed"], 1)
        attempts = db.execute("SELECT stage,digest,artifact_dir FROM extraction_attempts WHERE sha=?", (sha,)).fetchall()
        self.assertEqual(sorted(r["stage"] for r in attempts), ["complete", "partial"])
        historical = next(r for r in attempts if r["stage"] == "complete")
        self.assertIn("history", Path(historical["artifact_dir"]).parts)
        self.assertEqual(json.loads((Path(historical["artifact_dir"]) / "digest.json").read_text()), legacy)
        self.assertEqual(json.loads(historical["digest"]), legacy)
        self.assertEqual(json.loads(self.cli("extract").stdout.splitlines()[-1])["processed"], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM extraction_attempts WHERE sha=?", (sha,)).fetchone()[0], 2)
        self.assertEqual(occurrences, [tuple(r) for r in db.execute("SELECT * FROM occurrences ORDER BY oid")])
        self.assertEqual((self.root / "legacy.docx").read_bytes(), before)

    def test_helpers_keep_agency_config_and_legacy_output_cli(self):
        (self.root / "keep.txt").write_text("retained")
        personal = self.root / "personal.txt"
        personal.write_text("synthetic personal placeholder")
        self.cli()
        self.cli(module="repair_intake")
        self.assertTrue(all(row["agency_hints"] == ["synthetic-agency"] for row in self.queue()))
        self.cli(None, personal, module="scope_quarantine")
        self.assertEqual(len(self.queue()), 1)
        self.assertEqual(self.queue()[0]["agency_hints"], ["synthetic-agency"])
        self.assertEqual(personal.read_text(), "synthetic personal placeholder")

    def test_invalid_helper_config_rejected_before_lock_or_database_creation(self):
        self.write_config(agency_patterns={"bad": "["})
        for module in ("repair_intake", "scope_quarantine"):
            args = ["unused.txt"] if module == "scope_quarantine" else []
            result = subprocess.run(
                [sys.executable, "-B", "-m", "campaign_tool.records.intake." + module,
                 "--config", str(self.config_path), *args],
                capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
