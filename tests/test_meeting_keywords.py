"""BF-df-meeting-keywords: one ALPR keyword list (data/meeting-keywords.json)."""
import importlib.util, json, re, subprocess, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("_test_keywords_monitor", ROOT / "tools" / "flock_monitor.py")
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)
KEYWORDS = monitor.keywords()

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
        spec = json.loads(monitor.KEYWORDS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(KEYWORDS.pattern, "|".join(spec["alternatives"]))
        self.assertTrue(KEYWORDS.flags & re.IGNORECASE)


class LoadErrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "meeting-keywords.json"
        patch = mock.patch.object(monitor, "KEYWORDS_FILE", self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def assert_refused(self, content):
        if content is not None:
            self.path.write_text(content, encoding="utf-8")
        with self.assertRaises(monitor.Fail) as ctx:
            monitor.keywords()
        self.assertIn(str(self.path), str(ctx.exception))

    def test_missing_malformed_and_invalid_files_raise_naming_the_file(self):
        good = {"schema_version": 1, "flags": "i", "alternatives": ["flock"]}
        self.path.write_text(json.dumps(good), encoding="utf-8")
        self.assertTrue(monitor.keywords().search("FLOCK"))
        self.path.unlink()
        self.assert_refused(None)
        self.assert_refused("{not json")
        self.assert_refused("[]")
        for change in ({"schema_version": 2}, {"schema_version": True}, {"flags": ""}, {"alternatives": []},
                       {"alternatives": "flock"}, {"alternatives": [""]}, {"alternatives": [1]},
                       {"alternatives": ["(unclosed"]}):
            with self.subTest(change=sorted(change)):
                self.assert_refused(json.dumps({**good, **change}))


class OneCopyTest(unittest.TestCase):
    def test_keyword_literals_live_only_in_the_json(self):
        listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT,
                                capture_output=True, check=True).stdout.decode().split("\0")
        needles = ("license" + "[ -]?plate", "|" + "surveillance", "surveillance" + "|", "\\b" + "ALPRs?")
        holders = [n for n in listed if Path(n).suffix in {".py", ".ts", ".mjs", ".js", ".json", ".md", ".sql"}
                   and (ROOT / n).is_file()
                   and any(s in (ROOT / n).read_text(encoding="utf-8", errors="replace") for s in needles)]
        self.assertEqual(holders, ["data/meeting-keywords.json"])


if __name__ == "__main__":
    unittest.main()
