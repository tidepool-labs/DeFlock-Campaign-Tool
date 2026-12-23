import argparse, contextlib, csv, hashlib, importlib.util, io, json, os, random, shutil, stat, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from tests.flock.test_report import LINE1
from tests.flock.test_review import FIX, ROOT, SLUG, WAITS, make_review, mark_all, tool, tree, write_stub

VERIFY = ROOT / "tools" / "flock_review_verify.py"
REASON = "private-reason-text"
SAID, OTHER = b"The sample search log has no search-purpose field.", b"The sample search log names no search purpose."  # the same finding in other words
HEAD = "row_id,result,reason,page_cite\n"
COUNTS = "included=5 verified_agree=5 unchecked=6 withheld_analysis_only=1 withheld_verify=0 sources=3 errors=0"  # report.log
BAD_LOG = ('if "verify-recount" in a[1]:\n    Path(a[1]).mkdir(parents=True, exist_ok=True)\n'
           '    (Path(a[1]) / "LOG-SUMMARY-by-user.csv").write_text("user,count\\nx,1\\n")\n    sys.exit(0)')
with open(FIX / "review-findings.csv", newline="") as handle:  # stage 28: one REQUIREMENTS row per finding req_id
    RULES = "REQS = %r" % "".join("%s,%s,%s,%s,\n" % (r["source"], r["version"], r["section"], r["req_id"]) for r in csv.DictReader(handle))


def vtool(*args):
    done = subprocess.run([sys.executable, "-B", str(VERIFY), *map(str, args)], capture_output=True, text=True, check=False)
    return done.returncode, done.stdout


def compare_build(edit=None):  # copies the two fixtures into CO; edit = (file, old, new) changes one of them
    body = ('out = Path(json.loads(Path(a[0]).read_text())["compare"]["out"]); out.mkdir(parents=True, exist_ok=True)\n'
            'for name, fixture in (("FINDINGS.csv", "review-findings.csv"), ("BUILD-REPORT.txt", "review-build-report.txt")):\n'
            '    text = (FIX / fixture).read_text()\n')
    if edit:
        body += '    text = text.replace(%r, %r) if name == %r else text\n' % (edit[1], edit[2], edit[0])
    return body + '    (out / name).write_text(text)\nsys.exit(0)'


class FlockReviewVerifyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def reach_verify(self, stubs=None, ids=("99999999",), **extra):
        stubs = {"compare_build": compare_build(), "rules_build": RULES, **(stubs or {})}
        config, p = make_review(self.tmp, stubs=stubs, review__verify_sample=3, not_posted_analysis_only_ids=ids, **extra)
        for stage, _, key, rel in WAITS:
            self.assertEqual(tool("run", config, full=True)[0], 3)
            if key:
                (p[key] / rel).parent.mkdir(parents=True, exist_ok=True)
                (p[key] / rel).write_text(stage + " input\n")
            self.assertEqual(mark_all(config, {stage: "anthropic"}), [0])
        code, out = tool("run", config, full=True)
        return config, p, code, out

    def plan(self, p):
        return json.loads((p["CO"] / "VERIFY-PLAN.json").read_text())

    def write_verify(self, p, ids=None, result="agree", md="notes\n"):
        spec = self.plan(p)
        rows = "".join("%s,%s,%s,p.2\n" % (i, result, REASON) for i in (spec["priority_ids"] + spec["sample_ids"] if ids is None else ids))
        (p["CO"] / "VERIFY.csv").write_text(HEAD + rows)
        (p["CO"] / "VERIFY.md").write_text(md)

    def test_plan_reuses_identical_parameters_without_writing(self):
        plan = self.tmp / "plan.json"
        args = ("plan", FIX / "review-findings.csv", "--seed", 17, "--size", 3, "--out", plan)
        self.assertEqual(vtool(*args)[0], 0)
        # Non-default formatting makes any regeneration visible in the bytes.
        plan.write_text(json.dumps(json.loads(plan.read_text()), indent=4) + "\n")
        frozen, before = plan.read_bytes(), plan.stat()
        code, out = vtool(*args)
        self.assertEqual(code, 0, out)
        self.assertEqual(plan.read_bytes(), frozen)
        after = plan.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertFalse(plan.with_name(plan.name + ".tmp").exists())

    def test_plan_rejects_parameter_changes(self):
        for seed, size in ((18, 3), (17, 4)):
            with self.subTest(seed=seed, size=size):
                plan = self.tmp / ("plan-%s-%s.json" % (seed, size))
                args = ("plan", FIX / "review-findings.csv")
                self.assertEqual(vtool(*args, "--seed", 17, "--size", 3, "--out", plan)[0], 0)
                frozen = plan.read_bytes()
                code, out = vtool(*args, "--seed", seed, "--size", size, "--out", plan)
                self.assertEqual(code, 1, out)
                self.assertIn("parameters", out)
                self.assertEqual(plan.read_bytes(), frozen)

    def test_plan_and_happy_path(self):
        config, p, code, out = self.reach_verify()
        self.assertEqual(code, 3, out)
        self.assertIn("stage verify WAITING (not marked)", out)
        self.assertNotIn("stage report", out)
        self.assertFalse((p["CO"] / "report").exists())
        spec = self.plan(p)
        pool = ["R001", "R004", "R005", "R007", "R008", "R010", "R011", "R012"]
        self.assertEqual((spec["priority_ids"], spec["pool_size"], spec["seed"]), (["R002", "R003", "R009"], 8, 20261030))
        self.assertEqual(spec["sample_ids"], random.Random(20261030).sample(pool, 3))
        self.assertEqual((p["CO"] / "VERIFY-PLAN.json").stat().st_mode & 0o777, 0o600)
        self.write_verify(p)
        self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
        code, out = tool("run", config, full=True)
        self.assertEqual(code, 3, out)
        self.assertIn("stage f4 WAITING (not marked)", out)
        self.assertIn("planned=6 rows=6 agree=6 disagree=0 needs_source=0 missing=0 extra=0 errors=0", (p["CO"] / "VERIFY-CHECK.txt").read_text())
        self.assertEqual(json.loads((p["RUN"] / "VERIFY.json").read_text())["verifier_provider"], "openai")
        shutil.copy(FIX / "verify-sample.csv", p["RUN"] / "VERIFY.csv")
        self.assertEqual(mark_all(config, {"f4": "openai"}), [0])
        code, out = tool("run", config, full=True)
        self.assertEqual(code, 0, out)
        self.assertIn("public_ok=4 questions=2", (p["out"] / ".review/logs/f4-finish.log").read_text())
        self.assertIn("stage report done rc=0", out)
        report = [p["CO"] / "report" / name for name in ("REPORT-DRAFT.md", "SOURCES.json")]
        self.assertEqual([path.stat().st_mode & 0o777 for path in report], [0o600, 0o600])
        self.assertEqual(report[0].read_text().splitlines()[0], LINE1)
        self.assertEqual((p["out"] / ".review/logs/report.log").read_text().splitlines()[-1], COUNTS)
        code, out = tool("run", config, full=True)
        self.assertEqual((code, out.count("rc="), out.count("WAITING")), (0, 0, 0), out)
        self.assertTrue(tool("status", config)[1].endswith("stages=28 done=26 stale=0 waiting=0 pending=0 failed=0 skip=2 next=- locked=no\n"))
        (p["RUN"] / "VERIFY.csv").write_text("edited\n")  # the file that the f4 mark covers
        self.assertIn("\n26 f4 wait waiting openai/gpt-5.5 (changed since mark)\n", tool("status", config)[1])

    def test_changed_tool_bytes_keep_a_marked_verification(self):  # an engine switch brings another flock_verify.py
        engine = self.tmp / "engine"
        shutil.copytree(ROOT / "tools", engine / "tools")
        (engine / "campaign_tool").symlink_to(ROOT / "campaign_tool", target_is_directory=True)
        golden, changed = engine / "tests/fixtures/flock/morrobay-golden.csv", engine / "tools/flock_verify.py"
        golden.parent.mkdir(parents=True)
        shutil.copyfile(FIX / golden.name, golden)

        def switch():
            changed.write_bytes(changed.read_bytes() + b"\n# later engine revision\n")
            return tool("run", config, full=True)

        with patch("tests.flock.test_review.TOOL", engine / "tools/flock_review.py"):
            config, p, _, _ = self.reach_verify()
            self.write_verify(p)
            self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
            self.assertEqual(tool("run", config, full=True)[0], 3)
            table, findings, state = p["RUN"] / "VERIFY.csv", p["RUN"] / "FINDINGS.csv", p["out"] / "REVIEW-STATE.json"
            shutil.copy(FIX / "verify-sample.csv", table)
            self.assertEqual(mark_all(config, {"f4": "openai"}), [0])
            self.assertEqual(tool("run", config, full=True)[0], 0)
            verdicts, reviewed = table.read_bytes(), findings.read_bytes()

            code, out = switch()
            self.assertEqual((code, out.count("WAITING")), (0, 0), out)
            self.assertIn("stage f4-start cached\nstage f4 done\nstage f4-finish done rc=0", out)

            # what a switch before this rule left behind: a mark without the hash of its findings, and a failed start
            old = json.loads(state.read_text())
            del old["stages"]["f4"]["mark"]["findings"]
            old["stages"]["f4-start"].update(status="failed", fp="0", outputs={}, rc=1)
            state.write_text(json.dumps(old))
            code, out = switch()
            self.assertEqual((code, table.read_bytes()), (0, verdicts), out)
            self.assertTrue(tool("status", config)[1].endswith(
                "stages=28 done=26 stale=0 waiting=0 pending=0 failed=0 skip=2 next=- locked=no\n"))

            # such a mark counts only while the findings are older than it
            old["stages"]["f4"]["mark"]["at"] = "2026-01-01T00:00:00Z"
            state.write_text(json.dumps(old))
            code, out = switch()
            self.assertEqual((code, table.read_bytes()), (1, verdicts), out)
            self.assertIn("stage f4-start failed rc=1", out)

            # other findings with the verdicts written again after them: f3-write puts back the ones that were verified
            self.assertEqual(mark_all(config, {"f4": "openai"}), [1])  # no mark over a failed start
            old["stages"]["f4"]["mark"]["findings"] = hashlib.sha256(reviewed).hexdigest()
            state.write_text(json.dumps(old))
            findings.write_bytes(reviewed.replace(SAID, OTHER))
            self.assertNotEqual(findings.read_bytes(), reviewed)
            table.write_bytes(verdicts)
            code, out = switch()
            self.assertEqual((code, findings.read_bytes(), table.read_bytes()), (0, reviewed, verdicts), out)

            # a verdict file that changed after its mark waits for a new mark
            kept = state.read_bytes()
            table.write_bytes(verdicts + b"\n")
            code, out = switch()
            self.assertEqual(code, 3, out)
            self.assertIn("stage f4 WAITING (changed since mark)", out)
            table.write_bytes(verdicts)

            # another verifier starts again, and the old verdicts move aside
            self.assertEqual(mark_all(config, {"verify": "google"}), [0])
            code, out = switch()
            self.assertEqual((code, len(table.read_text().splitlines())), (3, 1), out)
            self.assertEqual([path.read_bytes() for path in (p["out"] / ".review/superseded").glob("f4-start-*/VERIFY.csv")], [verdicts])

            # findings that the method now writes differently: the verdicts are not about them
            state.write_bytes(kept)
            table.write_bytes(verdicts)
            (p["RUN"] / "VERIFY.json").write_text(json.dumps({"schema": 1, "verifier_provider": "openai", "verifier_model": "gpt-5.5"}) + "\n")
            write_stub(p["method"], "f3_from_yaml", "(Path(a[1]) / 'FINDINGS.csv').write_text((FIX / 'findings-sample.csv').read_text().replace(%r, %r))\nsys.exit(0)"
                       % (SAID.decode(), OTHER.decode()))
            code, out = switch()
            self.assertEqual((code, table.read_bytes()), (1, verdicts), out)
            self.assertIn("stage f4-start failed rc=1", out)

    def test_another_writer_between_the_f4_mark_and_finish_writes_nothing(self):
        engine = self.tmp / "engine"
        shutil.copytree(ROOT / "tools", engine / "tools")
        (engine / "campaign_tool").symlink_to(ROOT / "campaign_tool", target_is_directory=True)
        golden, tool_copy = engine / "tests/fixtures/flock/morrobay-golden.csv", engine / "tools/flock_verify.py"
        golden.parent.mkdir(parents=True)
        shutil.copyfile(FIX / golden.name, golden)
        source, main = tool_copy.read_text(), 'if __name__ == "__main__":'
        with patch("tests.flock.test_review.TOOL", engine / "tools/flock_review.py"):
            config, p, _, _ = self.reach_verify()
            self.write_verify(p)
            self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
            self.assertEqual(tool("run", config, full=True)[0], 3)
            shutil.copy(FIX / "verify-sample.csv", p["RUN"] / "VERIFY.csv")
            self.assertEqual(mark_all(config, {"f4": "openai"}), [0])
            kept = (p["out"] / "REVIEW-STATE.json").read_bytes()
            for name, old, new in (("FINDINGS.csv", SAID, OTHER), ("VERIFY.csv", b"\n", b"\r\n")):
                with self.subTest(name):  # the writer strikes after the runner's last look, as finish's --check step runs
                    table = p["RUN"] / name
                    before = table.read_bytes()
                    hook = ("if sys.argv[1:2] == ['--check']:\n    other = Path(sys.argv[2]) / %r\n"
                            "    other.write_bytes(other.read_bytes().replace(%r, %r))\n") % (name, old, new)
                    tool_copy.write_text(source.replace(main, hook + main))
                    code, out = tool("run", config, full=True)
                    self.assertIn("stage f4-finish failed rc=1", out)
                    self.assertNotEqual(table.read_bytes(), before)
                    self.assertIn("%s is not what F4 was marked on" % name, (p["out"] / ".review/logs/f4-finish.log").read_text())
                    self.assertEqual([(p["RUN"] / n).exists() for n in ("PUBLIC-OK.csv", "QUESTIONS.md")], [False, False])
                    table.write_bytes(before)
                    (p["out"] / "REVIEW-STATE.json").write_bytes(kept)
            tool_copy.write_text(source)
            self.assertEqual(tool("run", config, full=True)[0], 0)
            self.assertTrue((p["RUN"] / "PUBLIC-OK.csv").is_file())

    def test_cached_report_invalidates_when_inventory_becomes_analysis_only(self):
        config, p, code, out = self.reach_verify()
        self.assertEqual(code, 3, out)
        self.write_verify(p)
        self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
        self.assertEqual(tool("run", config, full=True)[0], 3)
        shutil.copy(FIX / "verify-sample.csv", p["RUN"] / "VERIFY.csv")
        self.assertEqual(mark_all(config, {"f4": "openai"}), [0])
        code, out = tool("run", config, full=True)
        self.assertEqual(code, 0, out)
        self.assertIn("stage report done rc=0", out)
        self.assertIn("stage report cached", tool("run", config, full=True)[1])
        report = p["CO"] / "report" / "REPORT-DRAFT.md"
        self.assertIn("document 1", report.read_text())
        state_path = p["out"] / "REVIEW-STATE.json"
        before = json.loads(state_path.read_text())["stages"]

        write_stub(p["method"], "inventory", 'ONLY = "yes"')
        code, out = tool("run", config, full=True)
        self.assertEqual(code, 3, out)
        self.assertIn("stage fact-drafts WAITING (upstream changed)", out)
        self.assertEqual(mark_all(config, {"fact-drafts": "anthropic"}), [0])
        for _ in range(2):
            code, out = tool("run", config, full=True)
            self.assertEqual(code, 1, out)
            self.assertIn("stage report failed rc=1", out)
            self.assertIn("cite resolves to an analysis-only record",
                          (p["out"] / ".review/logs/report.log").read_text())
            self.assertFalse(report.exists())
            self.assertFalse((p["CO"] / "report" / "SOURCES.json").exists())
        after = json.loads(state_path.read_text())["stages"]
        for stage in ("facts-import", "compare-build", "verify-plan", "verify", "verify-check"):
            self.assertEqual(before[stage]["outputs"], after[stage]["outputs"], stage)
        self.assertNotEqual(before["report"]["fp"], after["report"]["fp"])
        self.assertIn("28 report run failed", tool("status", config)[1])

    @contextlib.contextmanager
    def finished(self):  # a finished review that names a text state, run by an engine copy; switch() brings another flock_report.py
        engine = self.tmp / "engine"
        shutil.copytree(ROOT / "tools", engine / "tools")
        (engine / "campaign_tool").symlink_to(ROOT / "campaign_tool", target_is_directory=True)
        golden, script = engine / "tests/fixtures/flock/morrobay-golden.csv", engine / "tools/flock_report.py"
        golden.parent.mkdir(parents=True)
        shutil.copyfile(FIX / golden.name, golden)
        saved = self.tmp / "text-state.json"
        saved.write_text(json.dumps({"schema": "records-text-state-v1", "records": [
            {"sha256": "b" * 64, "state": "ocr_unreviewed", "words": "Text came from scanning (OCR) and has not been visually checked yet."}]}))

        def switch():
            script.write_bytes(script.read_bytes() + b"\n# later engine revision\n")
            return tool("run", config, full=True)

        with patch("tests.flock.test_review.TOOL", engine / "tools/flock_review.py"):
            config, p, _, _ = self.reach_verify(review__text_state_file=str(saved))
            self.write_verify(p)
            self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
            self.assertEqual(tool("run", config, full=True)[0], 3)
            shutil.copy(FIX / "verify-sample.csv", p["RUN"] / "VERIFY.csv")
            self.assertEqual(mark_all(config, {"f4": "openai"}), [0])
            self.assertEqual(tool("run", config, full=True)[0], 0)
            yield config, p, saved, switch

    def kept_copies(self, p):
        return len(list((p["out"] / ".review/superseded").glob("report-*")))

    def test_changed_report_script_runs_only_the_report_and_needs_its_text_state(self):  # AGE-7997
        with self.finished() as (config, p, saved, switch):
            report, state = p["CO"] / "report", p["out"] / "REVIEW-STATE.json"
            made, before, text = {f.name: f.read_bytes() for f in report.iterdir()}, json.loads(state.read_text())["stages"], saved.read_bytes()
            code, out = switch()
            self.assertEqual((code, [line.split()[1] for line in out.splitlines() if "rc=" in line], out.count("WAITING")), (0, ["report"], 0), out)
            self.assertEqual({f.name: f.read_bytes() for f in report.iterdir()}, made)
            after = json.loads(state.read_text())["stages"]
            self.assertEqual([sid for sid in after if after[sid] != before[sid]], ["report"])
            self.assertEqual(self.kept_copies(p), 1)

            placed = tree(report)
            for broken in (None, b"{"):  # gone, then unreadable; each time a later run fails the same way
                saved.unlink() if broken is None else saved.write_bytes(broken)
                for code, out in (switch(), tool("run", config, full=True)):
                    self.assertEqual((code, [line.split()[1] for line in out.splitlines() if "rc=" in line]), (1, ["report"]), out)
                    self.assertIn("stage report failed rc=1", out)
                    self.assertEqual(tree(report), placed)
                    self.assertTrue((p["out"] / ".review/logs/report.log").read_text().startswith("# flock_report.py\nconfig: review.text_state_file "))
            store = p["FO"] / "store"  # a person checks a fact meanwhile: that says nothing about what may be shown
            with open(store / "agencies" / SLUG / "FACTS.csv", newline="") as handle:
                fact = next(csv.DictReader(handle))["fact_id"]
            subprocess.run([sys.executable, "-B", ROOT / "tools/flock_facts.py", "review", "--store", store, "--agency", SLUG, "--ids", fact,
                            "--set", "disputed", "--reviewer", "ben"], check=True, capture_output=True)
            self.assertEqual((tool("run", config, full=True)[0], tree(report)), (1, placed))
            self.assertIn("\n28 report run failed (rc=1)\n", tool("status", config)[1])
            self.assertEqual(self.kept_copies(p), 1)

            saved.write_bytes(text)
            code, out = tool("run", config, full=True)
            self.assertEqual((code, {f.name: f.read_bytes() for f in report.iterdir()}, self.kept_copies(p)), (0, made, 2), out)

    def test_the_report_stays_when_its_text_state_goes_during_the_build(self):  # AGE-7997
        with self.finished() as (config, p, saved, switch):
            switch()  # an older copy lies in superseded: it never comes back
            report, script = p["CO"] / "report", self.tmp / "engine/tools/flock_report.py"
            placed, plain, text, start = tree(report), script.read_text(), saved.read_bytes(), 'if __name__ == "__main__":\n'
            self.assertEqual(plain.count(start), 1)
            for change in ("os.unlink(%r)", "open(%r, 'w').close()"):  # only the build does this, after the review tool has read the file
                with self.subTest(change=change):
                    saved.write_bytes(text)
                    script.write_text(plain.replace(start, start + "    " + change % str(saved) + "\n"))
                    code, out = tool("run", config, full=True)
                    self.assertEqual((code, "stage report failed rc=1" in out, tree(report), self.kept_copies(p)), (1, True, placed, 1), out)
                    self.assertIn("\nconfig: review.text_state_file ", (p["out"] / ".review/logs/report.log").read_text())
                    self.assertEqual((tool("run", config, full=True)[0], tree(report)), (1, placed))
            saved.write_bytes(text)
            self.assertEqual(plain.count("found = ["), 1)
            script.write_text(plain.replace("found = [", "found = ['new rule'] + ["))  # the text state is there, the new script refuses the report
            code, out = tool("run", config, full=True)
            self.assertEqual((code, report.exists(), self.kept_copies(p)), (1, False, 2), out)
            script.write_text(plain + "\n# later engine revision\n")
            code, out = tool("run", config, full=True)
            self.assertEqual((code, self.kept_copies(p)), (0, 2), out)

    def test_no_report_comes_back_when_what_may_be_shown_changes_during_the_build(self):  # AGE-7997
        with self.finished() as (config, p, saved, _):
            report, script, before = p["CO"] / "report", self.tmp / "engine/tools/flock_report.py", self.tmp / "before"
            plain, settings, text, end = script.read_text(), config.read_bytes(), saved.read_bytes(), "    sys.exit(main())\n"
            shutil.copytree(p["out"], before)
            edit = "p = Path(%r); p.write_text(p.read_text().replace(%r, %r, 1)); "
            for name, path, old, new in (("denied", config, '"review": {', '"review": {"report_denylist": ["document 1"], '),
                                         ("disputed", p["CO"] / "VERIFY.csv", "R002,agree", "R002,disagree"),
                                         ("rewritten", p["CO"] / "FINDINGS.csv", "R002", "R902"),
                                         ("unreadable", config, "{", "")):
                with self.subTest(name):  # the build has stopped at the text state; only then this changes
                    self.assertIn(old, path.read_text())
                    self.assertEqual(plain.count(end), 1)
                    script.write_text(plain.replace(end, "    os.unlink(%r); code = main(); " % str(saved) + edit % (str(path), old, new) + "sys.exit(code)\n"))
                    code, out = tool("run", config, full=True)
                    self.assertEqual((code, "stage report failed rc=1" in out, report.exists(), self.kept_copies(p)), (1, True, False, 1), out)
                    self.assertIn("\nconfig: review.text_state_file ", (p["out"] / ".review/logs/report.log").read_text())
                    script.write_text(plain)
                    config.write_bytes(settings)
                    saved.write_bytes(text)
                    p["out"].rename(self.tmp / name)
                    shutil.copytree(before, p["out"])

    def test_no_report_stays_without_its_text_state_when_what_may_be_shown_changed(self):  # AGE-7997
        with self.finished() as (config, p, saved, switch):
            report, before, text, plain = p["CO"] / "report", self.tmp / "before", saved.read_bytes(), config.read_bytes()
            shutil.copytree(p["out"], before)

            def hidden():  # the cited record is not posted any more
                write_stub(p["method"], "inventory", 'ONLY = "yes"')
                self.assertIn("stage fact-drafts WAITING (upstream changed)", tool("run", config, full=True)[1])
                self.assertEqual(mark_all(config, {"fact-drafts": "anthropic"}), [0])

            def disputed():  # the verifier takes back a row that the report shows; a build from these inputs has no error
                table = p["CO"] / "VERIFY.csv"
                table.write_text(table.read_text().replace("R002,agree", "R002,disagree"))
                self.assertEqual(mark_all(config, {"verify": "openai"}), [0])

            def denied():  # a new word on the denylist: every stage runs again and writes what it wrote before
                for word in ("a word nobody uses", "document 1"):  # twice: from the second time on, only the config differs for the report
                    cfg = json.loads(plain)
                    cfg["review"]["report_denylist"] = [word]
                    config.write_text(json.dumps(cfg))
                    saved.write_bytes(text)
                    for stage in ("fact-drafts", "rules-read", "assess", "f3-findings", "verify", "f4"):
                        tool("run", config, full=True)
                        if stage == "f4":
                            shutil.copy(FIX / "verify-sample.csv", p["RUN"] / "VERIFY.csv")
                        self.assertEqual(mark_all(config, {stage: "openai" if stage in ("verify", "f4") else "anthropic"}), [0], stage)
                    if word != "document 1":
                        self.assertEqual(tool("run", config, full=True)[0], 0)
                saved.unlink()

            def by_hand():  # nobody knows what this file rests on
                (report / "REPORT-DRAFT.md").write_text("another draft\n")

            for change in (hidden, disputed, denied, by_hand):
                with self.subTest(change.__name__):
                    saved.unlink()
                    self.assertIn("stage report failed rc=1", switch()[1])  # nothing else changed yet: the report stays
                    self.assertTrue((report / "REPORT-DRAFT.md").is_file())
                    change()
                    for _ in range(2):
                        code, out = tool("run", config, full=True)
                        self.assertEqual(code, 1, out)
                        self.assertIn("stage report failed rc=1", out)
                        self.assertFalse(report.exists())
                    self.assertEqual(self.kept_copies(p), 2 if change is denied else 1)
                    saved.write_bytes(text)
                    config.write_bytes(plain)
                    write_stub(p["method"], "inventory")
                    p["out"].rename(self.tmp / change.__name__)
                    shutil.copytree(before, p["out"])

    def test_report_fail_closed_and_recovers(self):
        config, p, _, out = self.reach_verify({"inventory": 'ONLY = "yes"'}, ids=None)  # the cited record is analysis-only; the config lists none
        self.write_verify(p)
        self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
        self.assertEqual(tool("run", config, full=True)[0], 3)
        shutil.copy(FIX / "verify-sample.csv", p["RUN"] / "VERIFY.csv")
        self.assertEqual(mark_all(config, {"f4": "openai"}), [0])
        for _ in range(2):  # a failed report stage re-runs, still fails and writes nothing
            code, out = tool("run", config, full=True)
            self.assertEqual(code, 1, out)
            self.assertIn("stage report failed rc=1", out)
            self.assertFalse((p["CO"] / "report" / "REPORT-DRAFT.md").exists())
        self.assertIn("cite resolves to an analysis-only record", (p["out"] / ".review/logs/report.log").read_text())
        lines = tool("status", config)[1].splitlines()
        self.assertEqual({line.split()[3] for line in lines[:27]}, {"done", "skip"})
        self.assertEqual((lines[27], lines[28]), ("28 report run failed (rc=1)",
                                                  "stages=28 done=25 stale=0 waiting=0 pending=0 failed=1 skip=2 next=report locked=no"))
        write_stub(p["method"], "inventory")  # fixed: the record is posted
        code, out = tool("run", config, full=True)
        self.assertEqual(code, 3, out)
        self.assertIn("stage fact-drafts WAITING (upstream changed)", out)
        self.assertEqual(mark_all(config, {"fact-drafts": "anthropic"}), [0])
        code, out = tool("run", config, full=True)
        self.assertEqual(code, 0, out)
        self.assertIn("stage report done rc=0", out)
        self.assertEqual((p["CO"] / "report" / "REPORT-DRAFT.md").read_text().splitlines()[0], LINE1)

    def test_fail_closed(self):
        config, p, code, out = self.reach_verify()
        state = (p["out"] / "REVIEW-STATE.json").read_bytes()
        self.assertEqual([tool("mark", config, "verify", "--provider", x, "--model", "m")[0] for x in ("anthropic", "local")], [3, 3])
        self.assertEqual((p["out"] / "REVIEW-STATE.json").read_bytes(), state)
        plan, md = p["CO"] / "VERIFY-PLAN.json", p["CO"] / "VERIFY.md"
        self.write_verify(p)
        self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
        state = (p["out"] / "REVIEW-STATE.json").read_bytes()
        self.assertEqual(tool("mark", config, "f4", "--provider", "xai", "--model", "m")[0], 3)
        self.assertEqual((p["out"] / "REVIEW-STATE.json").read_bytes(), state)
        ids = self.plan(p)["priority_ids"] + self.plan(p)["sample_ids"]
        args = (plan, p["CO"] / "FINDINGS.csv", p["CO"] / "VERIFY.csv", "--not-posted", "99999999", "--md", md)
        for ids_in, result, expected in ((ids[:-1], "agree", "missing=1"), (ids + ["R999"], "agree", "extra=1"), (ids, "maybe", "row 2: result")):
            self.write_verify(p, ids_in, result)
            code, out = vtool("check", *args)
            self.assertEqual(code, 1)
            self.assertIn(expected, out)
        self.write_verify(p, md="see 99999999\n")
        code, out = vtool("check", *args)
        self.assertEqual(code, 1)
        self.assertIn("not-posted: VERIFY.md", out)
        self.assertNotIn("99999999", out)
        self.assertEqual(tool("--check", config)[0], 0)
        bad, _ = make_review(self.tmp / "cfg", review__verify_sample=0)
        self.assertIn("config: review.verify_sample", tool("--check", bad)[1])

    def test_fail_closed_upstream(self):
        config, p, _, _ = self.reach_verify()
        self.write_verify(p)
        self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
        old = self.plan(p)["findings_sha256"]
        write_stub(p["method"], "compare_build", compare_build(("FINDINGS.csv", "Request the sample record.", "Request the record.")))
        code, out = tool("run", config, full=True)
        self.assertEqual(code, 3, out)
        self.assertIn("stage verify WAITING (upstream changed)", out)
        self.assertEqual(len(list(p["out"].glob(".review/superseded/verify-plan-*/VERIFY-PLAN.json"))), 1)
        self.assertNotEqual(self.plan(p)["findings_sha256"], old)

    def test_counts_and_recount_fail(self):
        self.tmp = self.tmp / "counts"
        config, p, code, out = self.reach_verify({"compare_build": compare_build(("BUILD-REPORT.txt", "'met': 3", "'met': 4"))})
        self.assertEqual(code, 1, out)
        self.assertIn("stage verify-plan failed rc=1", out)
        self.assertIn("counts: requirement differs", (p["out"] / ".review/logs/verify-plan.log").read_text())
        self.tmp = self.tmp.parent / "recount"
        config, p, code, out = self.reach_verify({"log_summary": BAD_LOG})
        self.assertEqual(code, 1, out)
        self.assertIn("stage verify-recount failed rc=1", out)
        self.assertIn("recount: LOG-SUMMARY-by-user.csv differs", out)

    def test_text_hygiene(self):
        config, p, _, out = self.reach_verify()
        seen = [out]
        self.write_verify(p)
        self.assertEqual(mark_all(config, {"verify": "openai"}), [0])
        seen.append(tool("run", config, full=True)[1])
        self.write_verify(p, result="maybe")
        seen += [vtool("check", p["CO"] / "VERIFY-PLAN.json", p["CO"] / "FINDINGS.csv", p["CO"] / "VERIFY.csv")[1], tool("run", config, full=True)[1]]
        self.assertFalse([text for text in seen if REASON in text])
        self.assertNotIn(REASON, (p["CO"] / "VERIFY-CHECK.txt").read_text())

    def test_plan_writes_through_fresh_temp(self):  # BL-DF-1: a planted or stale <name>.tmp is never followed, reused or left
        spec = importlib.util.spec_from_file_location("_bl_df_1_verify", VERIFY)
        spec.loader.exec_module(verify := importlib.util.module_from_spec(spec))
        folder, sentinel, rows = self.tmp / "o", self.tmp / "sentinel", self.tmp / "FINDINGS.csv"
        folder.mkdir()
        shutil.copy(FIX / "review-findings.csv", rows)
        sentinel.write_bytes(b"keep\n")
        (folder / "A.json.tmp").symlink_to(sentinel)
        plan = lambda name: verify.plan(argparse.Namespace(findings=rows, seed=7, size=2, out=folder / name))  # noqa: E731
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(plan("A.json"), 0)
        self.assertRegex(printed.getvalue(), r"\Apriority=\d+ pool=\d+ sample=2 findings_sha256=[0-9a-f]{64}\n\Z")
        self.assertEqual((sentinel.read_bytes(), os.readlink(folder / "A.json.tmp")), (b"keep\n", str(sentinel)))
        st = os.lstat(folder / "A.json")
        self.assertEqual((stat.S_ISREG(st.st_mode), stat.S_IMODE(st.st_mode)), (True, 0o600))
        self.assertEqual(json.loads((folder / "A.json").read_text(encoding="utf-8"))["sample_size"], 2)
        (folder / "B.json.tmp").write_bytes(b"stale\n")
        (folder / "B.json.tmp").chmod(0o644)
        before = os.lstat(folder / "B.json.tmp")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(plan("B.json"), 0)
        after, out = os.lstat(folder / "B.json.tmp"), os.lstat(folder / "B.json")
        self.assertEqual(((folder / "B.json.tmp").read_bytes(), stat.S_IMODE(after.st_mode), after.st_ino), (b"stale\n", 0o644, before.st_ino))
        self.assertEqual((stat.S_IMODE(out.st_mode), out.st_ino != before.st_ino), (0o600, True))
        self.assertEqual((folder / "B.json").read_bytes(), (folder / "A.json").read_bytes())
        listing, kept = sorted(os.listdir(folder)), ((folder / "A.json").read_bytes(), os.lstat(folder / "A.json").st_ino)
        with patch.object(verify.os, "replace", side_effect=OSError("replace failed")), self.assertRaises(OSError), \
                contextlib.redirect_stdout(io.StringIO()):
            plan("C.json")
        self.assertEqual(((folder / "A.json").read_bytes(), os.lstat(folder / "A.json").st_ino), kept)
        self.assertEqual(sorted(os.listdir(folder)), listing)


if __name__ == "__main__":
    unittest.main()
