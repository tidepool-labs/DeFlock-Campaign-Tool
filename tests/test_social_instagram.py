import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path


class InstagramDraftTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        now = datetime.now(timezone(timedelta(hours=-8))).replace(microsecond=0)
        source = {"source": "Cedar Agency", "source_date": (now.date() - timedelta(days=1)).isoformat()}
        self.manifest = {"brand": "Cedar Campaign", "drafts": [
            {"id": "traffic", "kind": "stat", "public_reviewed": True, "value": "42%",
             "context": "Share of searches logged with reason 'traffic' in the sample audit period.",
             **source, "url": "https://audit.example/traffic"},
            {"id": "images", "kind": "stat", "public_reviewed": True, "value": "2 million",
             "context": "Images stored by the agency at the time of the audit.", **source, "url": "https://audit.example/images"},
            {"id": "roundup", "kind": "news", "public_reviewed": True, "items": [
                {"summary": "Cedar City requested a review of its ALPR policy & contract.", **source, "url": "https://news.example/cedar"},
                {"summary": "Oak County received an audit of its camera program.", **source, "url": "https://news.example/oak"}]},
            {"id": "council", "kind": "council", "public_reviewed": True, "meeting": "Cedar City Council",
             "status": "scheduled", "item": "Item 4: Report on ALPR retention", "starts_at": (now + timedelta(days=2)).isoformat(),
             "how_to_comment": "Use the comment form linked from the agenda.", "comment_deadline": (now + timedelta(days=1)).isoformat(),
             **source, "url": "https://council.example/agenda?DocumentId=4#item4"},
        ]}

    def run_cli(self, batch="test-batch"):
        input_path = self.root / "drafts.json"
        input_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        return subprocess.run([sys.executable, "-B", "-m", "campaign_tool", "social-instagram", "--directory", str(self.root),
                               "--input", str(input_path), "--batch", batch], capture_output=True, text=True, timeout=20)

    def test_review_pack_images_captions_and_preview(self):
        run = self.run_cli()
        self.assertEqual(run.returncode, 0, run.stderr)
        output = self.root / "kit/instagram/test-batch"
        preview = (output / "index.html").read_text(encoding="utf-8")
        self.assertIn("not posted", run.stdout)
        self.assertEqual(len(list(output.iterdir())), 13)
        for row in self.manifest["drafts"]:
            for name, size in (("feed", "1350"), ("story", "1920")):
                filename = f"{row['id']}-{name}.svg"
                image = ET.parse(output / filename).getroot()
                self.assertEqual((image.get("width"), image.get("height")), ("1080", size))
                self.assertIn("DRAFT FOR REVIEW", " ".join(image.itertext()))
                self.assertIn(filename, preview)
            caption = (output / f"{row['id']}.txt").read_text(encoding="utf-8")
            for source in row.get("items", [row]):
                self.assertIn(source["url"], caption)
                self.assertIn(source["source_date"], caption)
        self.assertIn("policy &amp; contract", preview)
        for part in ("Cedar City Council", "Item 4", "How to comment:", "Deadline:", "UTC-0800"):
            self.assertIn(part, preview)
        self.assertFalse((self.root / "public").exists())

    def test_missing_deadline_leaves_edited_and_new_batches_untouched(self):
        self.assertEqual(self.run_cli().returncode, 0)
        parent = self.root / "kit/instagram"
        caption = parent / "test-batch/council.txt"
        caption.write_text("Editor's revision\n", encoding="utf-8")
        self.assertNotEqual(self.run_cli().returncode, 0)
        del self.manifest["drafts"][-1]["comment_deadline"]
        run = self.run_cli("next-batch")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("comment_deadline", run.stderr)
        self.assertFalse((parent / "next-batch").exists())
        self.assertEqual(caption.read_text(encoding="utf-8"), "Editor's revision\n")

    def test_unreviewed_and_unsafe_content_never_creates_a_batch(self):
        for i, key, bad, message in (
            (0, "public_reviewed", 1, "public_reviewed"),
            (0, "source_date", "", "source_date"),
            (0, "context", "Personal plate 7ABC123.", "privacy lint"),
            (0, "context", "Morro Bay Flock camera searches.", "Motorola/Vigilant"),
            (0, "url", "https://audit.example/file?download=signed", "stable public HTTPS"),
            (-1, "status", "cancelled", "scheduled"),
            (-1, "comment_deadline", "2001-01-01T17:00:00-08:00", "future time"),
        ):
            with self.subTest(key=key, bad=bad):
                row = self.manifest["drafts"][i]
                old, row[key] = row[key], bad
                run = self.run_cli()
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)
                if key in ("context", "url"):
                    self.assertNotIn(str(bad), run.stderr)
                self.assertFalse((self.root / "kit").exists())
                row[key] = old
