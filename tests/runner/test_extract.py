"""extract: the intake worker runs in a subprocess on synthetic PDF/xlsx/zip bytes."""
import json
import subprocess
import unittest
from unittest.mock import patch

from runner.client import FakeWorkspace
from runner.handlers import extract, sha256_hex
from runner.loop import Runner
from tests.runner.helpers import Silent, context, job, settings, tempdir, tiny_pdf, tiny_xlsx, tiny_zip

try:
    import pypdf  # noqa: F401
    import openpyxl  # noqa: F401
    HAVE_PARSERS = True
except ImportError:
    HAVE_PARSERS = False


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempdir()

    def tearDown(self):
        self.tmp.cleanup()

    def run_on(self, data, name, media="application/octet-stream", extra=None):
        ws = FakeWorkspace()
        sha = ws.put_original(data, media)["sha256"]
        ctx = context(self.tmp.name, job("extract", {"sha256": sha, "original_name": name, **(extra or {})}), ws)
        return ws, sha, extract.run(ctx)

    @unittest.skipUnless(HAVE_PARSERS, "pypdf/openpyxl not installed")
    def test_pdf(self):
        data, actual = tiny_pdf(), pypdf.__version__
        with patch.object(pypdf, "__version__", "0.0.0"):
            ws, sha, result = self.run_on(data, "policy.pdf", "application/pdf", {"jurisdiction": "us-ca", "correspondence_id": "cor_1"})
        self.assertEqual(result.status, "done", result.error)
        row = result.outputs["extraction"]
        self.assertEqual(row["status"], "complete")
        self.assertEqual(row["page_count"], 1)
        self.assertEqual(row["pages_with_text"], 1)
        self.assertEqual(row["extractor"], "pypdf " + actual)
        text_sha = result.outputs["text_sha256"]
        self.assertIn(text_sha, ws.originals)
        units = [json.loads(l) for l in ws.originals[text_sha].decode().splitlines()]
        self.assertEqual(units[0]["kind"], "pdf_page")
        self.assertIn("Retained for 30 days", units[0]["text"])
        self.assertEqual(units[0]["locator"], {"page": 1})
        followups = result.outputs["followups"]
        self.assertEqual([f["kind"] for f in followups], ["digest"])
        self.assertEqual(followups[0]["inputs"], {"sha256": sha, "text_sha256": text_sha, "original_name": "policy.pdf", "jurisdiction": "us-ca"})

    @unittest.skipUnless(HAVE_PARSERS, "pypdf/openpyxl not installed")
    def test_xlsx(self):
        data, actual = tiny_xlsx(), openpyxl.__version__
        with patch.object(openpyxl, "__version__", "0.0.0"):
            ws, sha, result = self.run_on(data, "search-log.xlsx")
        self.assertEqual(result.status, "done", result.error)
        row = result.outputs["extraction"]
        self.assertEqual(row["status"], "partial")  # workbook caveat issue is always recorded
        self.assertIn("workbook_cached_values_and_objects_not_reviewed", row["notes"])
        self.assertEqual(row["extractor"], "openpyxl " + actual)
        self.assertEqual(row["page_count"], 1)
        units = [json.loads(l) for l in ws.originals[result.outputs["text_sha256"]].decode().splitlines()]
        kinds = [u["kind"] for u in units]
        self.assertEqual(kinds[0], "workbook_sheet")
        self.assertEqual(units[1]["locator"], {"sheet": "log", "row": 1})
        self.assertIn("7ABC123", units[2]["text"])

    def test_zip_children_become_originals_with_receipts(self):
        data = tiny_zip({"inner/notes.txt": b"synthetic inner text", "ignored.py": b"print(1)"})
        ws, sha, result = self.run_on(data, "production.zip", extra={"correspondence_id": "cor_9"})
        self.assertEqual(result.status, "done", result.error)
        children = result.outputs["children"]
        self.assertEqual([c["name"] for c in children], ["inner/notes.txt"])
        self.assertIn("excluded_executable_or_software_source", result.outputs["extraction"]["notes"])
        child_sha = children[0]["sha256"]
        self.assertEqual(ws.originals[child_sha], b"synthetic inner text")
        self.assertEqual(len(ws.receipts), 1)
        receipt = next(iter(ws.receipts.values()))
        self.assertTrue(receipt["source_id"].startswith(sha + ":"))
        self.assertEqual(receipt["correspondence_id"], "cor_9")
        kinds = [(f["kind"], f["inputs"].get("sha256")) for f in result.outputs["followups"]]
        self.assertIn(("extract", child_sha), kinds)

    def test_missing_malformed_or_failed_parser_readback_does_not_borrow_a_version(self):
        good = {"name": "pypdf", "version": "6.21.4"}
        cases = [{}, {"parser": None}, {"parser": []}, {"parser": dict(good, name="openpyxl")},
                 {"parser": dict(good, version="6.21.4\nprivate-marker")}, {"parser": dict(good, version=6214)},
                 {"parser": dict(good, version="1." + "0" * 40)}, {"parser": dict(good, extra="private-marker")},
                 {"parser": good, "stage": "failed"}]
        for case in cases:
            with self.subTest(case=case):
                row = extract.row_fields("pdf", {"stage": "complete", **case})
                self.assertEqual(row["extractor"], "pypdf (unreported)")
                self.assertNotIn("private-marker", json.dumps(row))
        self.assertEqual(extract.row_fields("pdf", {"stage": "complete", "parser": good})["extractor"], "pypdf 6.21.4")
        self.assertEqual(extract.row_fields("xlsx", {"stage": "partial", "parser": good})["extractor"], "openpyxl (unreported)")
        self.assertEqual(extract.row_fields("txt", {"stage": "complete", "parser": good})["extractor"], "text")

    def test_runner_starts_private_worker_with_no_parent_environment(self):
        with patch.object(extract.folder.subprocess, "run", wraps=subprocess.run) as start:
            _, sha, result = self.run_on(b"sample row\n", "sample.txt", "text/plain")
        self.assertEqual(result.status, "done")
        self.assertEqual(start.call_count, 1)
        command = start.call_args.args[0]
        options = start.call_args.kwargs
        self.assertIn("-I", command[:command.index("_worker")])
        self.assertTrue(options.get("env") == {"TMPDIR": str(options["cwd"])})
        self.assertEqual(options["cwd"].name, sha)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertTrue(options["close_fds"])
        self.assertEqual((options["cwd"] / "stderr.log").stat().st_mode & 0o777, 0o600)
        digest = json.loads((options["cwd"] / "digest.json").read_text())
        self.assertEqual(digest["effective_limits"]["nproc"], 0)

    def test_stopped_worker_cannot_forward_partial_units_or_child_receipts(self):
        for data, name in ((b"row\n" * 24, "rows.txt"), (tiny_zip({"one.txt": b"a"}), "one.zip")):
            with self.subTest(name=name), patch.dict(extract.folder.LIMITS, output_bytes=512):
                ws, sha, result = self.run_on(data, name)
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.error, "worker_output_limit")
                self.assertEqual(result.outputs["extraction"]["units"], 0)
                self.assertIsNone(result.outputs["text_sha256"])
                self.assertEqual(result.outputs["children"], [])
                self.assertEqual(result.outputs["followups"], [])
                self.assertEqual(set(ws.originals), {sha})
                self.assertFalse(ws.receipts)

    def test_worker_stops_before_publishing_an_oversized_digest(self):
        with patch.object(extract.folder.subprocess, "run", wraps=subprocess.run) as start, patch.dict(
            extract.folder.LIMITS, output_bytes=512
        ):
            _, _, result = self.run_on(b"sample row", "sample.txt")
        dest = start.call_args.kwargs["cwd"]
        self.assertEqual(result.error, "worker_output_limit")
        self.assertGreater((dest / "units.jsonl").stat().st_size, 0)
        self.assertFalse((dest / "digest.json").exists())

    def test_parent_checks_aggregate_size_before_decoding_a_worker_response(self):
        def finished(*args, cwd, **kwargs):
            (cwd / "units.jsonl").write_bytes(b"x" * 64)
            (cwd / "text.txt").write_bytes(b"x" * 64)
            (cwd / "digest.json").write_bytes(b"!")
            return subprocess.CompletedProcess(args, 0)

        with patch.dict(extract.folder.LIMITS, output_bytes=128), patch.object(
            extract.folder.subprocess, "run", side_effect=finished
        ):
            ws, sha, result = self.run_on(b"row", "rows.txt")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error, "worker_output_limit")
        self.assertEqual(set(ws.originals), {sha})

    @staticmethod
    def replace_member(blob):
        # Leave the original sealed and stage a different copy of the same length.
        blob.rename(blob.with_suffix(".original"))
        blob.write_bytes(b"stale")

    def test_check_worker_outputs_before_sending_any_of_them(self):
        run = extract.folder.run_parser

        def stale(out, source, sha, *args):
            self.assertIsNone(run(out, source, sha, *args))
            dest = out / "derived" / sha
            path = dest / "digest.json"
            result = json.loads(path.read_bytes())
            self.assertEqual(result["stage"], "complete")
            if case in ("units.jsonl", "text.txt"):
                artifact = dest / case
                artifact.write_bytes(artifact.read_bytes().replace(b"alpha", b"bravo"))
                return
            if case == "truncated":
                path.write_bytes(b"{")
                return
            if case == "missing hash":
                result["artifacts"].pop("units.jsonl")
            elif case == "other input":
                result["sha256"] = result["children"][0]["sha"]
            else:
                member = result["children"][position]
                if case == "member":
                    self.replace_member(out / "blobs" / member["sha"])
                elif case == "length":
                    member["bytes"] += 1
                elif case == "missing":
                    member["sha"] = result["artifacts"]["units.jsonl"]
                elif case == "incomplete":
                    member.pop("locator")
            path.write_text(json.dumps(result))

        archive = tiny_zip({"one.txt": b"alpha", "two.txt": b"bravo"})
        member_cases = ("member", "length", "missing", "incomplete")
        for case in ("units.jsonl", "text.txt", "truncated", "missing hash", "other input", *member_cases):
            for position in ((0, 1) if case in member_cases else (0,)):
                with self.subTest(case=case, position=position), patch.object(extract.folder, "run_parser", stale):
                    if case in ("units.jsonl", "text.txt", "missing hash", "truncated"):
                        ws, sha, result = self.run_on(b"alpha", "note.txt")
                    else:
                        ws, sha, result = self.run_on(archive, "two.zip")
                    self.assertEqual(result.status, "failed")
                    self.assertEqual(result.error, "worker_output_mismatch")
                    self.assertEqual(set(ws.originals), {sha})
                    self.assertFalse(ws.receipts)
                    self.assertIsNone(result.outputs["text_sha256"])
                    self.assertEqual(result.outputs["children"], [])
                    self.assertEqual(result.outputs["followups"], [])

    def test_changed_member_during_delivery_requeues_without_sending_it(self):
        members = {"one.txt": b"alpha", "two.txt": b"bravo"}
        for position, changed in enumerate(members.values()):
            with self.subTest(position=position), tempdir() as tmp:
                ws, config, log = FakeWorkspace(), settings(tmp), Silent()
                sha = ws.put_original(tiny_zip(members))["sha256"]
                parent = ws.enqueue("extract", {"sha256": sha, "original_name": "pair.zip"})
                runner = Runner(ws, config, {"extract": extract.run}, log)
                store = ws.put_original

                def change_after_check(data, media):
                    result = store(data, media)
                    if media == extract.MEDIA_TYPE_UNITS:
                        blob, = config.workdir.glob("scratch/*/intake/blobs/" + sha256_hex(changed))
                        self.replace_member(blob)
                    return result

                with patch.object(ws, "put_original", side_effect=change_after_check):
                    self.assertEqual(runner.step(), "failed")
                self.assertEqual(parent["error"], "worker_output_mismatch")
                self.assertEqual(parent["state"], "queued")
                self.assertEqual(len(ws.jobs), 1)
                self.assertEqual([r["original_name"] for r in ws.receipts.values()], list(members)[:position])
                self.assertEqual(len(ws.originals), 2 + position)  # Parent, units, verified earlier member.
                self.assertNotIn(changed, ws.originals.values())
                self.assertNotIn(b"stale", ws.originals.values())
                self.assertEqual(runner.step(), "done")
                self.assertEqual(parent["attempt"], 2)
                self.assertCountEqual([r["original_name"] for r in ws.receipts.values()], members)
                self.assertEqual(len(ws.originals), 4)
                for content in members.values():
                    self.assertEqual(ws.originals[sha256_hex(content)], content)
                self.assertCountEqual([row["kind"] for row in ws.jobs.values()],
                                      ["extract", "extract", "extract", "digest"])

    def test_matching_members_preserve_identical_bytes_at_different_locations_and_empty_files(self):
        members = {"one.txt": b"same", "two.txt": b"same", "empty.txt": b""}
        ws, sha, result = self.run_on(tiny_zip(members), "three.zip")
        self.assertEqual(result.status, "done", result.error)
        self.assertEqual(len(ws.receipts), 3)
        self.assertEqual({row["original_name"] for row in ws.receipts.values()}, set(members))
        self.assertCountEqual([item["kind"] for item in result.outputs["followups"]],
                              ["extract", "extract", "extract", "digest"])
        children = result.outputs["children"]
        self.assertEqual({c["name"]: ws.originals[c["sha256"]] for c in children}, members)
        self.assertEqual(set(ws.originals), {sha, result.outputs["text_sha256"], *(c["sha256"] for c in children)})
        self.assertEqual(len(ws.originals), 4)

    def test_plain_text_and_unsupported(self):
        ws, sha, result = self.run_on(b"line one\nline two\n", "reply.txt", "text/plain")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.outputs["extraction"]["extractor"], "text")
        self.assertEqual(result.outputs["extraction"]["units"], 2)
        ws, sha, result = self.run_on(b"\x00\x01binary", "blob.qqq")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.outputs["extraction"]["status"], "unsupported")
        self.assertEqual(result.outputs["followups"], [])

    def test_hash_mismatch_is_refused_by_client(self):
        ws = FakeWorkspace()
        ws.originals["a" * 64] = b"wrong bytes"
        ctx = context(self.tmp.name, job("extract", {"sha256": "a" * 64, "original_name": "x.txt"}), ws)
        result = extract.run(ctx)
        # the worker verifies the source hash itself and reports a failed stage
        self.assertEqual(result.status, "failed")
        self.assertIn("extraction_error", result.error)


if __name__ == "__main__":
    unittest.main()
