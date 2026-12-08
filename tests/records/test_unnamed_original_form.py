"""Originals stored without a file name (portal downloads, kept under their digest) get a format from their bytes."""
import csv
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records.intake import folder
from campaign_tool.records.run import Pipeline, sniff_unnamed

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
# A comma-separated export whose quoted field contains ", ": the strict CSV extraction splits that row into a ragged
# row (csv_ragged_row_ambiguous), so a format guessed from bytes must never route it to the header-mapped CSV route.
CSV = b"ID, Date, Camera, Searches\r\n1, 2026-10-01, North, 4\r\n2, 2026-10-02, \"South, Main\", 7\r\n"


def extract(raw, form):
    """folder.worker's digest.json and text lines for ``raw`` extracted as ``form`` in a private temp directory."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        source = root / hashlib.sha256(raw).hexdigest()
        source.write_bytes(raw)
        dest, out = root / "derived", root / "out"
        dest.mkdir(mode=0o700)
        (out / "blobs").mkdir(parents=True, mode=0o700)
        out.chmod(0o700)
        with mock.patch("resource.setrlimit"):
            limit = csv.field_size_limit()  # the csv route raises this process-wide limit; restore the default
            try:
                folder.worker(source, hashlib.sha256(raw).hexdigest(), form, dest, out, folder.LIMITS, 0)
            finally:
                csv.field_size_limit(limit)
        return json.loads((dest / "digest.json").read_bytes()), (dest / "text.txt").read_bytes().decode().splitlines()


class SniffUnnamedTests(unittest.TestCase):
    def test_images_text_and_binary(self):
        self.assertEqual(sniff_unnamed(PNG), "png")
        self.assertEqual(sniff_unnamed(b"\xff\xd8\xff\xe0" + b"\x00" * 8), "jpg")
        self.assertEqual(sniff_unnamed(b"GIF89a" + b"\x00" * 8), "gif")
        self.assertEqual(sniff_unnamed(b"II*\x00" + b"\x00" * 8), "tif")
        self.assertEqual(sniff_unnamed(b"RIFF\x10\x00\x00\x00WEBPVP8 "), "webp")
        self.assertEqual(sniff_unnamed(CSV), "txt")  # never 'csv' from a guess
        self.assertEqual(sniff_unnamed(b"ID,Name\n1,a\n2,b\n"), "txt")
        self.assertEqual(sniff_unnamed("Name;Note\ncaf\u00e9;ok\n".encode()), "txt")
        self.assertEqual(sniff_unnamed(b"Released records follow.\n"), "txt")
        for raw in (b"", b" \n", b"text\x00more", b"\xc3\x28 invalid utf-8", b"\x00\x01\x02\x03", b"ok \xc3"):
            self.assertIsNone(sniff_unnamed(raw), raw)

    def test_a_character_cut_at_the_read_limit_does_not_change_the_answer(self):
        rows = b"".join(b"%d, caf\xc3\xa9, %d\n" % (i, i * 7) for i in range(2000))
        for pad in range(12):  # moves the 16 KiB boundary across a line end and inside the two-byte character
            head = (b"ID" + b"_" * pad + b", Name, Count\n" + rows)[:16384]
            self.assertEqual(len(head), 16384)
            self.assertEqual(sniff_unnamed(head), "txt", pad)

    def test_named_formats_are_unchanged(self):
        self.assertEqual(folder.fmt("/cas/" + "a" * 64, CSV), "unknown")  # fmt itself stays name based
        self.assertEqual(folder.fmt("export.csv", PNG), "csv")

    def test_the_sniffed_form_extracts_complete_where_the_csv_route_would_not(self):
        digest, lines = extract(CSV, sniff_unnamed(CSV))
        self.assertEqual((digest["stage"], digest["issues"]), ("complete", []))
        self.assertEqual(lines[1::2], CSV.decode().splitlines())  # every source line kept as a text_line unit
        self.assertEqual(lines[::2], ['{"line": %d}' % n for n in (1, 2, 3)])  # by line number, not header-mapped
        digest, _ = extract(CSV, "csv")  # the hazard the sniffer avoids
        self.assertIn("csv_ragged_row_ambiguous", {issue["code"] for issue in digest["issues"]})


@unittest.skipIf(importlib.util.find_spec("campaign_tool.records.ledger") is None, "WP1 ledger not in tree")
class PipelineFormTests(unittest.TestCase):
    def setUp(self):
        from campaign_tool.records.ledger import store
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.ledger = root / "ledger.sqlite"
        store.initialize(self.ledger)
        self.cas = root / "cas"
        self.cas.mkdir(mode=0o700)

    def tearDown(self):
        self.temp.cleanup()

    def form(self, raw):
        path = self.cas / hashlib.sha256(raw).hexdigest()
        path.write_bytes(raw)
        os.chmod(path, 0o400)
        pipeline = SimpleNamespace(root=SimpleNamespace(ledger=self.ledger), _query=lambda sql, args=(): [])
        return Pipeline._form(pipeline, "0" * 64, {"storage_path": str(path), "mime_detected": None})

    def test_portal_original_without_a_naming_occurrence(self):
        self.assertEqual(self.form(CSV), "txt")
        self.assertEqual(self.form(PNG), "png")
        self.assertEqual(self.form(b"%PDF-1.7\n" + b"x" * 40), "pdf")
        self.assertEqual(self.form(b"\x00\x01binary" * 4), "unknown")


if __name__ == "__main__":
    unittest.main()
