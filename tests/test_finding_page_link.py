"""Finding sources[].page links to the public copy (DF2037-04), built from a temp copy of the fictional example.

Synthetic content only; no network. Hex fixtures are generated at test time (no hash literals in this file).
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from campaign_tool import content
from campaign_tool.content import ContentError, check_source_pages

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "fictional-campaign"
SLUG = "cedar-policy-posted"
PDF = "https://records.example.invalid/files/contract.pdf"


class FindingPageLinkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="synthetic-page-link-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "campaign"
        shutil.copytree(EXAMPLE, self.root, ignore=shutil.ignore_patterns("public"))
        self.content = self.root / "content"
        self.library = json.loads((self.content / "sources.json").read_text(encoding="utf-8"))
        self.sha = self.library[0]["sha256"]  # the example finding cites library entry 0

    def test_check_source_pages_is_the_shared_rule(self):
        findings = [{"slug": "s", "sources": [{"sha256": self.sha, "page": None}, {"sha256": self.sha, "page": 5}]}]
        library = [{"sha256": self.sha, "public_url": PDF, "pages": 4}]
        self.assertEqual(check_source_pages(findings, library), ["findings/s.sources[1].page: above the copy's 4 pages"])

    # 5. load_finding refuses anything but a whole number from 1 to 100000.
    def test_load_finding_refuses_bad_pages(self):
        document = json.loads((self.content / "findings" / f"{SLUG}.json").read_text(encoding="utf-8"))
        for bad in (0, -1, 1.5, "7", True, False, None, 100001, [7]):
            with self.subTest(page=bad):
                document["sources"][0]["page"] = bad
                with self.assertRaisesRegex(ContentError, r"^f\.sources\[0\]\.page: a whole number of 1 or more$"):
                    content.load_finding(document, "f")
        for good in (1, 100000):
            document["sources"][0]["page"] = good
            self.assertEqual(content.load_finding(document, "f")["sources"][0]["page"], good)
        del document["sources"][0]["page"]
        self.assertIsNone(content.load_finding(document, "f")["sources"][0]["page"])

if __name__ == "__main__":
    unittest.main()
