import contextlib
import importlib.util
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("python_dependency_audit", REPO / "tools/python_dependency_audit.py")
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


class FakeOSV:
    """Synthetic OSV: affected maps (package, version) to ids; records maps id to its record."""

    def __init__(self, affected, records, paged=None, raw=None):
        self.affected, self.records, self.paged, self.calls = affected, records, paged, 0
        self.raw = raw or {}

    def post(self, url, body):
        self.calls += 1
        assert url.endswith("/querybatch"), url
        results = []
        for query in body["queries"]:
            key = (query["package"]["name"], query["version"])
            # Real OSV omits "vulns" when no advisory affects the version.
            vids = self.affected.get(key, [])
            item = {"vulns": [{"id": vid} for vid in vids]} if vids else {}
            if key == self.paged:
                item["next_page_token"] = "more"
            results.append(self.raw.get(key, item))
        return {"results": results}

    def get(self, url):
        self.calls += 1
        return self.records[url.rsplit("/", 1)[1]]


def ghsa(vid, level, aliases=(), **extra):
    return {"id": vid, "aliases": list(aliases), "summary": f"synthetic {vid}",
            "database_specific": {"severity": level} if level else {}, **extra}


class PythonDependencyAuditTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self.git("init", "-q", "-b", "main")
        self.write({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==13.0.0\n",
                    "requirements-runner.txt": "pypdf==6.21.4\n", "README.md": "x\n"})
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args):
        subprocess.run([*GIT, *args], cwd=self.repo, check=True, capture_output=True)

    def write(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def commit_head(self, files):
        self.write(files)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "head")

    def run_audit(self, fake):
        out = io.StringIO()
        with mock.patch.object(tool, "post_json", fake.post), mock.patch.object(tool, "get_json", fake.get), \
                contextlib.redirect_stdout(out):
            code = tool.main([], repo=str(self.repo))
        return code, out.getvalue()

    def test_parse_pins_reads_exact_pins_only(self):
        text = ("# comment\nPillow==13.0.0  # trailing\nextract_msg[all] == 0.56.1 ; python_version >= '3.11'\n"
                "pypdf==6.21.4 \\\n    --hash=sha256:" + "a" * 64 + "\n-r other.txt\nrequests>=2\nx===1.0\n")
        self.assertEqual(tool.parse_pins(text),
                         {"pillow": {"13.0.0"}, "extract-msg": {"0.56.1"}, "pypdf": {"6.21.4"}})

    def test_no_pin_change_skips_without_network(self):
        self.commit_head({"README.md": "y\n"})
        fake = FakeOSV({}, {})
        code, out = self.run_audit(fake)
        self.assertEqual((code, fake.calls), (0, 0))
        self.assertIn("skipped", out)

    def test_new_high_advisory_fails_and_names_it(self):
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        fake = FakeOSV({("pillow", "12.3.0"): ["GHSA-aaaa-bbbb-cccc"]},
                       {"GHSA-aaaa-bbbb-cccc": ghsa("GHSA-aaaa-bbbb-cccc", "HIGH")})
        code, out = self.run_audit(fake)
        self.assertEqual(code, 1)
        self.assertIn("::error::New HIGH GHSA-aaaa-bbbb-cccc pillow 12.3.0 (requirements-records-test.txt)", out)

    def test_fix_that_removes_advisories_passes(self):
        self.git("checkout", "-q", "-b", "old")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        self.git("checkout", "-q", "-b", "fix")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==13.0.0\n"})
        fake = FakeOSV({("pillow", "12.3.0"): ["GHSA-aaaa-bbbb-cccc"]},
                       {"GHSA-aaaa-bbbb-cccc": ghsa("GHSA-aaaa-bbbb-cccc", "CRITICAL")})
        code, out = self.run_audit(fake)
        self.assertEqual(code, 0, out)

    def test_advisory_already_on_base_does_not_block(self):
        self.git("checkout", "-q", "-b", "old")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        self.git("checkout", "-q", "-b", "partial")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.4.0\n"})
        fake = FakeOSV({("pillow", "12.3.0"): ["GHSA-aaaa-bbbb-cccc", "GHSA-dddd-eeee-ffff"],
                        ("pillow", "12.4.0"): ["GHSA-aaaa-bbbb-cccc"]},
                       {})
        code, out = self.run_audit(fake)
        self.assertEqual(code, 0, out)

    def test_only_the_new_advisory_is_named_in_either_order(self):
        self.git("checkout", "-q", "-b", "old")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        self.git("checkout", "-q", "-b", "mixed")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.4.0\n"})
        records = {"GHSA-nnnn-nnnn-nnnn": ghsa("GHSA-nnnn-nnnn-nnnn", "HIGH")}
        for order in (["GHSA-kkkk-kkkk-kkkk", "GHSA-nnnn-nnnn-nnnn"], ["GHSA-nnnn-nnnn-nnnn", "GHSA-kkkk-kkkk-kkkk"]):
            with self.subTest(order=order):
                fake = FakeOSV({("pillow", "12.3.0"): ["GHSA-kkkk-kkkk-kkkk"], ("pillow", "12.4.0"): order}, records)
                code, out = self.run_audit(fake)
                self.assertEqual(code, 1)
                self.assertIn("GHSA-nnnn-nnnn-nnnn pillow 12.4.0", out)
                self.assertNotIn("GHSA-kkkk", out)
        # One fact changed: the same new advisory rated MODERATE is the nearest allowed result.
        moderate = FakeOSV({("pillow", "12.3.0"): ["GHSA-kkkk-kkkk-kkkk"],
                            ("pillow", "12.4.0"): ["GHSA-kkkk-kkkk-kkkk", "GHSA-nnnn-nnnn-nnnn"]},
                           {"GHSA-nnnn-nnnn-nnnn": ghsa("GHSA-nnnn-nnnn-nnnn", "MODERATE")})
        self.assertEqual(self.run_audit(moderate)[0], 0)

    def test_moderate_and_withdrawn_advisories_pass(self):
        self.commit_head({"requirements-records-test.txt": "pypdf==6.22.0\nPillow==13.0.0\n"})
        fake = FakeOSV({("pypdf", "6.22.0"): ["GHSA-mmmm-mmmm-mmmm", "GHSA-wwww-wwww-wwww"]},
                       {"GHSA-mmmm-mmmm-mmmm": ghsa("GHSA-mmmm-mmmm-mmmm", "MODERATE"),
                        "GHSA-wwww-wwww-wwww": ghsa("GHSA-wwww-wwww-wwww", "CRITICAL", withdrawn="2026-01-01T00:00:00Z")})
        code, out = self.run_audit(fake)
        self.assertEqual(code, 0, out)

    def test_unrated_advisory_blocks(self):
        self.commit_head({"requirements-runner.txt": "pypdf==6.21.4\nolefile==0.40\n"})
        fake = FakeOSV({("olefile", "0.40"): ["PYSEC-2026-1"]}, {"PYSEC-2026-1": ghsa("PYSEC-2026-1", None)})
        code, out = self.run_audit(fake)
        self.assertEqual(code, 1)
        self.assertIn("UNRATED PYSEC-2026-1 olefile 0.40 (requirements-runner.txt)", out)

    def test_pysec_uses_its_ghsa_alias_once(self):
        self.commit_head({"requirements-runner.txt": "pypdf==6.21.4\nolefile==0.40\n"})
        both = FakeOSV({("olefile", "0.40"): ["PYSEC-2026-2", "GHSA-gggg-hhhh-iiii"]},
                       {"PYSEC-2026-2": ghsa("PYSEC-2026-2", None, aliases=["GHSA-gggg-hhhh-iiii"]),
                        "GHSA-gggg-hhhh-iiii": ghsa("GHSA-gggg-hhhh-iiii", "HIGH", aliases=["PYSEC-2026-2"])})
        code, out = self.run_audit(both)
        self.assertEqual(code, 1)
        self.assertEqual(out.count("::error::New"), 1, out)
        only_pysec = FakeOSV({("olefile", "0.40"): ["PYSEC-2026-3"]},
                             {"PYSEC-2026-3": ghsa("PYSEC-2026-3", None, aliases=["GHSA-jjjj-kkkk-llll"]),
                              "GHSA-jjjj-kkkk-llll": ghsa("GHSA-jjjj-kkkk-llll", "LOW")})
        self.assertEqual(self.run_audit(only_pysec)[0], 0)

    def test_alias_of_a_base_advisory_is_not_new(self):
        self.git("checkout", "-q", "-b", "old")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        self.git("checkout", "-q", "-b", "renamed")
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.1\n"})
        fake = FakeOSV({("pillow", "12.3.0"): ["PYSEC-2026-9"], ("pillow", "12.3.1"): ["GHSA-pppp-qqqq-rrrr"]},
                       {"GHSA-pppp-qqqq-rrrr": ghsa("GHSA-pppp-qqqq-rrrr", "HIGH", aliases=["PYSEC-2026-9"])})
        self.assertEqual(self.run_audit(fake)[0], 0)

    def test_ocr_lock_and_new_requirement_files_are_audited(self):
        self.commit_head({"container/flock-ocr/requirements.lock": "pypdf==6.10.0 \\\n    --hash=sha256:" + "b" * 64 + "\n",
                          "requirements-extra.txt": "Pillow==12.3.0\n"})
        fake = FakeOSV({("pypdf", "6.10.0"): ["GHSA-ssss-tttt-uuuu"], ("pillow", "12.3.0"): ["GHSA-vvvv-wwww-xxxx"]},
                       {"GHSA-ssss-tttt-uuuu": ghsa("GHSA-ssss-tttt-uuuu", "HIGH"),
                        "GHSA-vvvv-wwww-xxxx": ghsa("GHSA-vvvv-wwww-xxxx", "CRITICAL")})
        code, out = self.run_audit(fake)
        self.assertEqual(code, 1)
        self.assertIn("GHSA-ssss-tttt-uuuu pypdf 6.10.0 (container/flock-ocr/requirements.lock)", out)
        self.assertIn("GHSA-vvvv-wwww-xxxx pillow 12.3.0 (requirements-extra.txt)", out)

    def test_fixture_requirement_files_are_not_audited(self):
        self.commit_head({"tests/fixtures/requirements-old.txt": "Pillow==12.3.0\n"})
        fake = FakeOSV({}, {})
        self.assertEqual(self.run_audit(fake), (0, "No Python pin change against HEAD^1; dependency audit skipped.\n"))

    def test_paged_or_malformed_reply_fails_closed(self):
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        code, out = self.run_audit(FakeOSV({}, {}, paged=("pillow", "12.3.0")))
        self.assertEqual(code, 2)
        self.assertIn("failing closed", out)
        short = FakeOSV({}, {})
        short.post = lambda url, body: {"results": []}
        self.assertEqual(self.run_audit(short)[0], 2)

    def test_malformed_vulns_field_fails_closed(self):
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        key = ("pillow", "12.3.0")
        for bad in ({"vulns": {}}, {"vulns": None}, {"vulns": "GHSA-aaaa-bbbb-cccc"},
                    {"vulns": ["GHSA-aaaa-bbbb-cccc"]}, {"vulns": [{}]}, {"vulns": [{"id": ""}]}):
            with self.subTest(result=bad):
                code, out = self.run_audit(FakeOSV({}, {}, raw={key: bad}))
                self.assertEqual(code, 2, out)
                self.assertIn("failing closed: OSV result for pillow 12.3.0 has a malformed vulns field", out)
        # Before and after a valid sibling in the batch (pillow < pypdf), with a real advisory present.
        for bad_key in (("pillow", "12.3.0"), ("pypdf", "6.21.4")):
            with self.subTest(bad_key=bad_key):
                fake = FakeOSV({("pillow", "12.3.0"): ["GHSA-aaaa-bbbb-cccc"]},
                               {"GHSA-aaaa-bbbb-cccc": ghsa("GHSA-aaaa-bbbb-cccc", "MODERATE")},
                               raw={bad_key: {"vulns": None}})
                code, out = self.run_audit(fake)
                self.assertEqual(code, 2, out)
                self.assertIn(f"OSV result for {bad_key[0]} {bad_key[1]} has a malformed vulns field", out)
        # One fact changed: the valid no-advisory shapes (field absent or an empty list) pass.
        for good in ({}, {"vulns": []}):
            with self.subTest(result=good):
                self.assertEqual(self.run_audit(FakeOSV({}, {}, raw={key: good}))[0], 0)

    def test_malformed_advisory_record_fails_closed(self):
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        vid = "GHSA-aaaa-bbbb-cccc"
        for bad in ([], {"id": vid, "aliases": vid}, {"id": vid, "aliases": [None]},
                    {"id": vid, "database_specific": "HIGH"}):
            with self.subTest(record=bad):
                code, out = self.run_audit(FakeOSV({("pillow", "12.3.0"): [vid]}, {vid: bad}))
                self.assertEqual(code, 2, out)
                self.assertIn(f"OSV record {vid} is malformed", out)
        # A malformed GHSA alias fetched only for its severity fails closed too.
        alias = FakeOSV({("pillow", "12.3.0"): ["PYSEC-2026-4"]},
                        {"PYSEC-2026-4": ghsa("PYSEC-2026-4", None, aliases=[vid]), vid: {"id": vid, "aliases": 7}})
        self.assertEqual(self.run_audit(alias)[0], 2)

    def test_network_failure_fails_closed(self):
        self.commit_head({"requirements-records-test.txt": "pypdf==6.21.4\nPillow==12.3.0\n"})
        out = io.StringIO()
        with mock.patch.object(tool.urllib.request, "urlopen", side_effect=tool.urllib.error.URLError("down")), \
                mock.patch.object(tool.time, "sleep") as sleep, contextlib.redirect_stdout(out):
            code = tool.main([], repo=str(self.repo))
        self.assertEqual(code, 2)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("failing closed", out.getvalue())

    def test_unknown_base_fails_closed(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tool.main(["--base", "no-such-rev"], repo=str(self.repo))
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
