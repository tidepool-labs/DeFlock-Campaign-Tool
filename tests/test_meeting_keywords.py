"""BF-df-meeting-keywords: one ALPR keyword list (data/meeting-keywords.json)."""
import json, os, re, shutil, subprocess, sys, tempfile, unittest  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from campaign_tool.meetings import KEYWORDS, KEYWORDS_FILE, MeetingsError, load_keywords  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "meeting-keyword-parity.json"


def cases():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]


class ParityTest(unittest.TestCase):
    def test_fixture_covers_the_spec(self):
        texts = [c["text"].lower() for c in cases()]
        self.assertGreaterEqual(len(texts), 24)
        for needle in ("license plate", "license-plate", "licenseplate", "alprs", "flocking", "alprx", "surveillance"):
            self.assertTrue(any(needle in t for t in texts), needle)
        self.assertIn(False, [c["match"] for c in cases()])

    def test_python_verdicts_match_fixture(self):
        for index, case in enumerate(cases()):
            with self.subTest(case=index):  # index only: fixture text is never echoed
                self.assertIs(bool(KEYWORDS.search(case["text"])), case["match"])

    def test_pattern_is_the_json_joined(self):
        spec = json.loads(KEYWORDS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(KEYWORDS.pattern, "|".join(spec["alternatives"]))
        self.assertTrue(KEYWORDS.flags & re.IGNORECASE)


class LoadErrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "meeting-keywords.json"

    def assert_refused(self, content):
        if content is not None:
            self.path.write_text(content, encoding="utf-8")
        with self.assertRaises(MeetingsError) as ctx:
            load_keywords(self.path)
        self.assertIn(str(self.path), str(ctx.exception))

    def test_missing_malformed_and_invalid_files_raise_naming_the_file(self):
        good = {"schema_version": 1, "flags": "i", "alternatives": ["flock"]}
        self.path.write_text(json.dumps(good), encoding="utf-8")
        self.assertTrue(load_keywords(self.path).search("FLOCK"))
        self.path.unlink()
        self.assert_refused(None)
        self.assert_refused("{not json")
        self.assert_refused("[]")
        for change in ({"schema_version": 2}, {"schema_version": True}, {"flags": ""}, {"alternatives": []},
                       {"alternatives": "flock"}, {"alternatives": [""]}, {"alternatives": [1]},
                       {"alternatives": ["(unclosed"]}):
            with self.subTest(change=sorted(change)):
                self.assert_refused(json.dumps({**good, **change}))

    def test_import_without_the_file_raises_instead_of_falling_back(self):
        root = Path(self.tmp.name).resolve() / "repo"
        shutil.copytree(ROOT / "campaign_tool", root / "campaign_tool", ignore=shutil.ignore_patterns("__pycache__"))
        packaged = root / "campaign_tool" / "_resources" / "data" / "meeting-keywords.json"
        packaged.unlink()
        result = subprocess.run([sys.executable, "-B", "-c", "import campaign_tool.meetings"], cwd=root,
                                capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONPATH": str(root)})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MeetingsError", result.stderr)
        self.assertIn(str(packaged), result.stderr)

    def test_installed_package_reads_the_packaged_mirror_of_the_canonical_list(self):
        # The wheel ships campaign_tool/ only; the list must resolve inside the package, byte-equal to data/.
        self.assertEqual(KEYWORDS_FILE, ROOT / "campaign_tool" / "_resources" / "data" / "meeting-keywords.json")
        self.assertEqual(KEYWORDS_FILE.read_bytes(), (ROOT / "data" / "meeting-keywords.json").read_bytes())


class OneCopyTest(unittest.TestCase):
    def test_keyword_literals_live_only_in_the_json(self):
        listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT,
                                capture_output=True, check=True).stdout.decode().split("\0")
        needles = ("license" + "[ -]?plate", "|" + "surveillance", "surveillance" + "|", "\\b" + "ALPRs?")
        mirror = "campaign_tool/_resources/data/meeting-keywords.json"  # byte-equal packaged copy, checked below
        holders = [n for n in listed if Path(n).suffix in {".py", ".ts", ".mjs", ".js", ".json", ".md", ".sql"}
                   and n != mirror and (ROOT / n).is_file()
                   and any(s in (ROOT / n).read_text(encoding="utf-8", errors="replace") for s in needles)]
        self.assertEqual(holders, ["data/meeting-keywords.json"])
        self.assertEqual((ROOT / mirror).read_bytes(), (ROOT / holders[0]).read_bytes())


if __name__ == "__main__":
    unittest.main()
