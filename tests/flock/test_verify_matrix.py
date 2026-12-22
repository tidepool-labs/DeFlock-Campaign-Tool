"""flock_verify matrix: checked ratings of several agencies -> COMPARE-MATRIX.csv, and from there the draft of flock_report region."""
import contextlib, csv, importlib.util, io, json, shutil, unittest
from unittest import mock

from tests.flock import test_report as report, test_report_region as region, test_verify as base

A, B, A_NAME, B_NAME = region.A, region.B, region.A_NAME, region.B_NAME
_spec = importlib.util.spec_from_file_location("_matrix_verify", base.TOOLS / "flock_verify.py")
verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify)
CELLS = (("audit", "record-gap", "strong"), ("na-search-purposes", "duty-concern", "medium"), ("na-search-purposes", "record-gap", "strong"),
         ("retention", "record-gap", "medium"), ("sharing", "duty-concern", "rejected"), ("sharing", "record-gap", "strong"),
         ("withheld-training", "record-gap", "strong"))
TOPICS = ((",audits,", ",audit,"), (",retention-changes,", ",retention,"), (",outside-agency-access,", ",sharing,"))  # the words of the report fixtures


class FlockVerifyMatrixTest(unittest.TestCase):
    stage, agency_b, two, run_region, outputs = (getattr(region.FlockReportRegionTest, n) for n in ("stage", "agency_b", "two", "run_region", "outputs"))

    def setUp(self):
        report.FlockReportTest.setUp(self)
        self.run_a, self.run_b, self.out = self.finished(A, A_NAME), self.finished(B, B_NAME), self.tmp / "ratings"

    def finished(self, slug, name, date="2026-10-30"):  # the sample run, checked and finished, in a store of its own under this agency's name
        store, ids = self.tmp / ("store-" + slug), []
        for file, new_id in (("compare-facts.csv", verify.compare.facts_tool.fact_id), ("policy-sample.csv", verify.compare.law_policy.derived_id)):
            with open(base.FIXTURES / file, newline="") as handle:  # ids hash the agency name
                ids += [(new_id(r), new_id(dict(r, agency=name))) for r in csv.DictReader(handle)]

        def text(file, *more):
            body = (base.FIXTURES / file).read_text().replace(A_NAME, name)
            for old, new in (*ids, *more):
                body = body.replace(old, new)
            return body
        (self.tmp / "facts.csv").write_text(text("compare-facts.csv"))
        self.ok("flock_facts.py", "import", self.tmp / "facts.csv", "--store", store, "--added-by", "tester", "--date", "2026-10-30")
        shutil.copy(base.FIXTURES / "law-sample.csv", store / "LAW.csv")
        (store / "agencies" / slug / "POLICY.csv").write_text(text("policy-sample.csv"))
        self.ok("flock_compare.py", "scaffold", "--store", store, "--agency", slug, "--date", date, "--provider", "anthropic",
                "--model", "m", "--applicability", "Sample policy applies")
        run = store / "agencies" / slug / "runs" / date
        (run / "FINDINGS.csv").write_text(text("findings-sample.csv", *TOPICS))
        self.ok("flock_verify.py", "start", run, "--provider", "openai", "--model", "m")
        (run / "VERIFY.csv").write_text(text("verify-sample.csv"))
        self.ok("flock_verify.py", "finish", run)
        return run

    def ok(self, *args):
        code, out = base.run(*map(str, args))
        self.assertEqual(code, 0, out)

    def matrix(self, *runs, out=None):
        return base.run("flock_verify.py", "matrix", *map(str, runs or (self.run_a, self.run_b)), "--out", str(out or self.out))

    def refused(self, line, runs=(), out=None):
        self.assertEqual(self.matrix(*runs, out=out), (1, "matrix: %s\n" % line))
        self.assertFalse(self.out.exists())

    def later_b(self):  # a later run of agency B, finished; its audit finding was dropped
        shutil.copytree(self.run_b, later := self.run_b.with_name("2026-10-31"))
        for name in ("FINDINGS.csv", "VERIFY.csv"):
            (later / name).write_text("".join(x for x in (later / name).read_text().splitlines(True) if not x.startswith("A1,")))
        return later

    def test_ratings_of_two_agencies_reach_the_region_report(self):
        self.assertEqual(self.matrix(), (0, "matrix rows=7 agencies=2\n"))
        path = self.out / "COMPARE-MATRIX.csv"
        self.assertEqual(path.read_text(), "topic,claim_class,%s,%s\n" % (A, B) + "".join("%s,%s,%s,%s\n" % (t, c, r, r) for t, c, r in CELLS))
        self.assertEqual((path.stat().st_mode & 0o777, self.out.stat().st_mode & 0o777), (0o600, 0o700))
        agencies, _, draft = self.two()
        self.assertEqual(self.run_region(agencies, self.out, draft), (0, "region topics=5 agencies=2 current=2 excluded=0 sources=6\n", ""))
        lines = self.outputs(draft)[0].splitlines()
        for start in ("- audit: strong %s [" % A_NAME, "- retention: strong none; medium %s [" % A_NAME, "- sharing: strong %s [" % A_NAME):
            self.assertEqual(sum(line.startswith(start) and "%s [" % B_NAME in line for line in lines), 1, start)

        # A later run of one agency replaces the matrix, and the draft made from the older one is stale.
        later = self.later_b()
        self.assertEqual(self.matrix(), (1, "matrix: %s has a later run\n" % B))
        self.assertEqual(self.matrix(self.run_a, later), (0, "matrix rows=7 agencies=2\n"))
        self.assertIn("\naudit,record-gap,strong,-\n", path.read_text())
        self.assertEqual(self.run_region(agencies, self.out, draft, "--check")[0], 1)

    def test_a_slow_call_never_puts_an_older_table_over_a_newer_one(self):
        tool, lock, write, done = verify.compare.facts_tool, verify.compare.facts_tool.store_lock, verify.write, (0, "matrix rows=7 agencies=2\n")

        def call(*runs):  # in this process, so that it can be stopped half way
            with contextlib.redirect_stdout(io.StringIO()) as said:
                return verify.main(["matrix", *map(str, runs), "--out", str(self.out)]), said.getvalue()

        def overtaken(folder):  # after the first look of the slow call: a later run is finished, and another call writes its table
            self.assertEqual(self.matrix(self.run_a, self.later_b()), done)
            return lock(folder)

        def slow_write(path, text):  # between the last look and the write no other call gets in
            with mock.patch.object(tool, "LOCK_WAIT", 0), mock.patch.object(verify, "write", write):
                self.assertEqual(call(*runs), (1, "matrix: --out is busy, another call writes there\n"))
            write(path, text)

        with mock.patch.object(tool, "store_lock", overtaken):
            self.assertEqual(call(self.run_a, self.run_b), (1, "matrix: %s has a later run\n" % B))
        self.assertIn("\naudit,record-gap,strong,-\n", (path := self.out / "COMPARE-MATRIX.csv").read_text())
        path.unlink()
        runs = self.run_a, self.run_b.with_name("2026-10-31")
        with mock.patch.object(verify, "write", slow_write):
            self.assertEqual(call(*runs), done)
        self.assertIn("\naudit,record-gap,strong,-\n", path.read_text())

    def test_a_topic_keeps_its_best_checked_rating(self):
        for name in ("FINDINGS.csv", "VERIFY.csv"):  # R1 (medium) becomes a second finding of the audit row, which A1 rates strong
            path = self.run_a / name
            path.write_text(path.read_text().replace(",retention,", ",audit,"))
        self.assertEqual(self.matrix(self.run_a), (0, "matrix rows=6 agencies=1\n"))
        self.assertIn("\naudit,record-gap,strong\n", (self.out / "COMPARE-MATRIX.csv").read_text())

    def test_only_the_latest_finished_run_is_rated(self):
        policy = self.run_b.parents[1] / "POLICY.csv"
        cases = ((lambda: policy.write_text(policy.read_text().replace("\n", "\n\n", 1)), "has 1 error(s); run --check first"),  # an input changed since
                 (lambda: (self.run_b / "PUBLIC-OK.csv").unlink(), "is not finished"),
                 (lambda: (self.run_b / "QUESTIONS.md").unlink(), "is not finished"),
                 (lambda: (self.run_b / "REMAINING.md").write_text("A1\n"), "is not finished"),
                 (lambda: (self.run_b / "VERIFY.json").unlink(), "refused: family unknown"),
                 (lambda: (self.run_b / "VERIFY.json").write_text(json.dumps({"verifier_provider": "anthropic"})),
                  "refused: verifier family equals author family"),
                 (lambda: self.run_b.with_name("2026-11-01").mkdir(), "has a later run"))
        store = self.run_b.parents[3]
        shutil.copytree(store, whole := self.tmp / "whole")
        for damage, why in cases:
            with self.subTest(why=why):
                shutil.rmtree(store)
                shutil.copytree(whole, store)
                damage()
                self.refused("%s %s" % (B, why))
        shutil.rmtree(store)
        shutil.copytree(whole, store)
        for name in ("FINDINGS.csv", "VERIFY.csv"):
            (self.run_b / name).write_text((self.run_b / name).read_text().splitlines(True)[0])
        self.refused("%s is not finished" % B)  # no findings at all

    def test_refused_before_anything_is_written(self):
        self.refused("give one run per agency", runs=(self.run_a, self.run_a))
        shutil.copytree(self.run_b, undated := self.run_b.with_name("old"))  # no dated run: not rated, and not a later one either
        for wrong in (self.run_a / self.run_a.name, undated):
            self.refused("RUNDIR must be <store>/agencies/<slug>/runs/<date>", runs=(self.run_a, wrong))
        self.assertEqual(self.matrix(out=self.tmp / "facts.csv"), (1, "io: FileExistsError\n"))
        for out in (self.run_a.parents[3], self.run_b, base.ROOT / "matrix-out"):
            self.refused("--out is inside the repository or a store", out=out)
            self.assertFalse((out / "COMPARE-MATRIX.csv").exists())
        self.out.mkdir()
        (self.out / "COMPARE-MATRIX.csv").write_text("the last one\n")
        (self.run_b / "PUBLIC-OK.csv").unlink()
        self.assertEqual(self.matrix(), (1, "matrix: %s is not finished\n" % B))
        self.assertEqual([(p.name, p.read_text()) for p in self.out.iterdir()], [("COMPARE-MATRIX.csv", "the last one\n")])


if __name__ == "__main__":
    unittest.main()
