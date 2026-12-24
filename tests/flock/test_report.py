import csv, hashlib, json, os, re, shutil, stat, subprocess, sys, tempfile, unittest
from pathlib import Path

from campaign_tool.records.outcomes.textstate import OWN_UNREVIEWED
from tests.flock.test_review import FIX, ROOT, SLUG, make_review

TOOL, RFIX, HIDDEN = ROOT / "tools" / "flock_report.py", FIX / "report", "c" * 64
LINE1 = "Research draft - not legal advice. Built from independently checked findings; review required before any use."
HAPPY = "included=3 verified_agree=3 unchecked=3 withheld_analysis_only=1 withheld_verify=1 sources=3 errors=0\n"
BASIS = "Plate reads are kept for 365 days."


def build(config, *extra):
    done = subprocess.run([sys.executable, "-B", str(TOOL), "build", str(config), *map(str, extra)],
                          capture_output=True, text=True, check=False)
    return done.returncode, done.stdout


DERIVED = "private_report_derived_counts"
ANNEX = {"schema": "flock-derived-counts-v1", "agency_slug": SLUG, "release_request": "REQ-202", "release_item": 2,
         "original_sha256": HIDDEN, "analyst": "sample-analyst", "reviewer": "sample-reviewer", "workbook_rows": 42,
         "distinct_recorded_organization_labels": 7}


def bind_annex(config, path, data=None):
    raw = data if data is not None else json.dumps(ANNEX).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    decl = {"file": str(path), "approved_sha256": hashlib.sha256(raw).hexdigest()}
    cfg = json.loads(config.read_text())
    config.write_text(json.dumps(dict(cfg, **{DERIVED: decl})))
    return decl


def checked(config):
    done = subprocess.run([sys.executable, "-B", str(TOOL), "check", str(config), "--json"],
                          capture_output=True, text=True, check=False, timeout=10)
    return done.returncode, json.loads(done.stdout)


class FlockReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp, self.n = Path(tmp.name), 0

    def stage(self, edit=None, drop=None, plan_sha=None, verify=True, **overrides):
        self.n += 1
        config, p = make_review(self.tmp / str(self.n), **overrides)
        for key, names in (("FO", ["INVENTORY.csv"]), ("RO", ["REQUIREMENTS.csv"]), ("CO", ["FINDINGS.csv", "VERIFY.csv"])):
            p[key].mkdir(parents=True, exist_ok=True)
            for name in names:
                shutil.copyfile(RFIX / name, p[key] / name)
        src = self.tmp / str(self.n) / "facts-v1.csv"
        src.write_text((FIX / "compare-facts.csv").read_text()
                       + "Sample City Police Department,REQ-101,search_reasons,none,%s,1,No reason field is shown.\n" % HIDDEN)
        subprocess.run([sys.executable, "-B", str(ROOT / "tools" / "flock_facts.py"), "import", str(src), "--store", str(p["FO"] / "store"),
                        "--added-by", "tester", "--date", "2026-10-30"], capture_output=True, check=True)
        with open(p["FO"] / "store" / "agencies" / SLUG / "FACTS.csv", newline="") as handle:
            hidden_fact = next(r["fact_id"] for r in csv.DictReader(handle) if r["source_sha256"] == HIDDEN)
        findings, verify_csv = p["CO"] / "FINDINGS.csv", p["CO"] / "VERIFY.csv"
        if edit:
            findings.write_text(edit(findings.read_text(), hidden_fact))
        if drop:
            verify_csv.write_text("".join(l for l in verify_csv.read_text().splitlines(True) if not l.startswith(drop + ",")))
        if not verify:
            verify_csv.unlink()
        plan = {"schema": 1, "findings_sha256": plan_sha or hashlib.sha256(findings.read_bytes()).hexdigest(),
                "priority_ids": ["SC-01", "SC-02", "SC-03"], "sample_ids": ["SC-06", "SC-04"]}
        (p["CO"] / "VERIFY-PLAN.json").write_text(json.dumps(plan))
        return config, p

    def outputs(self, p):
        report = p["CO"] / "report"
        return (report / "REPORT-DRAFT.md").read_text(), json.loads((report / "SOURCES.json").read_text()), report

    def test_happy_path(self):
        config, p = self.stage()
        self.assertEqual(build(config), (0, HAPPY))
        text, sources, report = self.outputs(p)
        lines = text.splitlines()
        self.assertEqual(lines[0], LINE1)
        bullets = [line for line in lines if line.startswith("- ")]
        self.assertEqual(len(bullets), 3)
        cited = set()
        for line in bullets:
            group = re.search(r"\[([^\[\]]+)\]$", line)
            self.assertIsNotNone(group, line)
            cited |= {int(item.split()[0]) for item in group.group(1).split(", ")}
        self.assertEqual(cited, {e["n"] for e in sources})
        self.assertEqual([e["n"] for e in sources], [1, 2, 3])
        record = next(e for e in sources if e["kind"] == "record")
        self.assertEqual(record["label"], "Request REQ-101, document 1001 (Sample retention schedule), page 3, 4, 5")
        self.assertIn("[%d] %s" % (record["n"], record["label"]), lines)
        self.assertIn("- **Plate reads are deleted after 30 days** - the records show the opposite. %s [1 p.5, 2 section 4.2 page 2]"
                      % BASIS, lines)
        self.assertEqual({stat.S_IMODE(f.stat().st_mode) for f in report.iterdir()}, {0o600})
        before = {f.name: f.read_bytes() for f in report.iterdir()}
        self.assertEqual(build(config), (0, HAPPY))
        self.assertEqual({f.name: f.read_bytes() for f in report.iterdir()}, before)

    def test_blocking(self):
        basis = lambda extra: {"edit": lambda text, _: text.replace(BASIS, BASIS + " " + extra)}  # noqa: E731
        cases = [("99999999", "row SC-01: denylisted string", basis("See 99999999.")),
                 ("Sample hidden log", "row SC-01: denylisted string", basis("See Sample hidden log.")),
                 ("LOG-SUMMARY-by-user", "row SC-01: denylisted string",
                  dict(basis("See LOG-SUMMARY-by-user."), review__report_denylist=["LOG-SUMMARY-by-user"])),
                 ("name@city.example", "row SC-01: email-like string", basis("Ask name@city.example.")),
                 (HIDDEN, "row SC-01: cite resolves to an analysis-only record",
                  {"edit": lambda text, fact: text.replace("F-53baa6f20643", fact)}),
                 (None, "row SC-02: priority row has no verify result", {"drop": "SC-02"}),
                 (None, "verify: VERIFY-PLAN findings_sha256 does not match FINDINGS.csv",
                  {"plan_sha": hashlib.sha256(b"older findings").hexdigest()}),
                 (None, "verify: missing (run the G2 verify first)", {"verify": False})]
        for offending, expected, kwargs in cases:
            with self.subTest(expected=expected, offending=offending):
                config, p = self.stage(**kwargs)
                code, out = build(config)
                self.assertEqual(code, 1, out)
                self.assertIn(expected + "\n", out)
                self.assertFalse((p["CO"] / "report").exists())
                for secret in (offending or HIDDEN, "99999999", "sample hidden log", HIDDEN):
                    self.assertNotIn(secret.lower(), out.lower())
        # DF-4 ruling 1 (alert-only): quote-gated wording is a review-required note; the report is still written and the
        # offending word is never echoed.
        config, p = self.stage(**basis("The agency violated it."))
        code, out = build(config)
        self.assertEqual(code, 0, out)
        self.assertIn("review-required: line 13: quote-gated wording\n", out)
        self.assertIn("review-required: line 13: legal-claim wording (violation-verb)\n", out)
        self.assertTrue(out.endswith("errors=0\n"), out)
        self.assertNotIn("violated", out.lower())
        self.assertTrue((p["CO"] / "report").exists())
        inside = ROOT / "tests" / "fixtures" / "flock" / "report" / "out"
        config, p = self.stage()
        self.assertEqual(build(config, "--out", inside), (1, "out: is inside the repository\nincluded=0 verified_agree=0 unchecked=0 "
                                                          "withheld_analysis_only=0 withheld_verify=0 sources=0 errors=1\n"))
        self.assertFalse(inside.exists())

    def test_preexisting_temp_names(self):
        config, p = self.stage()
        report, findings = p["CO"] / "report", p["CO"] / "FINDINGS.csv"
        report.mkdir()
        before = findings.read_bytes()
        (report / ".REPORT-DRAFT.md.tmp").symlink_to(findings)
        (report / ".SOURCES.json.tmp").write_text("stale")
        (report / ".SOURCES.json.tmp").chmod(0o644)
        self.assertEqual(build(config), (0, HAPPY))
        self.assertEqual(findings.read_bytes(), before)
        self.assertEqual((report / ".SOURCES.json.tmp").read_text(), "stale")
        self.assertEqual({stat.S_IMODE((report / n).lstat().st_mode) for n in ("REPORT-DRAFT.md", "SOURCES.json")}, {0o600})

    def test_review_file_cites(self):  # a claim row with no fact and no rule cites its review file and line, never the text
        row = "SC-04,claim,SC-ACC-1,Sample City ALPR policy,2026-01-01,4.5,claim,sharing,The policy lists each outside agency with access,met," \
              "Twelve outside agencies have query access.,F-76dbe8a9b4ac,1001,1001 p3,,,no,"
        refs = lambda other: {"edit": lambda text, _: text.replace(row, row.replace("SC-ACC-1", "").replace("F-76dbe8a9b4ac", "")
                                                                  .replace("1001 p3,,", "1001 p3,%s," % other))}
        config, p = self.stage(**refs("facts/priorreview/minutes.txt#L12~quoted words stay out;see:SC-01"))
        code, out = build(config)
        self.assertEqual(code, 0, out)
        text, sources, _ = self.outputs(p)
        entry = next(e for e in sources if e["kind"] == "file")
        self.assertEqual(entry["label"], "Review file minutes.txt")
        bullet = next(line for line in text.splitlines() if "lists each outside agency" in line)
        self.assertTrue(bullet.endswith("[%d line 12]" % entry["n"]), bullet)
        self.assertNotIn("quoted words stay out", text + json.dumps(sources))
        config, p = self.stage(**refs("see:SC-01"))  # no file reference: still no cite, still refused
        code, out = build(config)
        self.assertEqual(code, 1, out)
        self.assertIn("row SC-04: bullet has no cite\n", out)

    def test_withholding(self):
        config, p = self.stage()
        self.assertEqual(build(config)[0], 0)
        text, sources, _ = self.outputs(p)
        both = text + json.dumps(sources)
        for withheld in ("Users complete annual system training", "Every search records a stated reason", "Training materials are withheld",
                         "date and plate only"):
            self.assertNotIn(withheld, both)
        self.assertIn("| kind | met | not met | contradicted | cannot tell | n/a | total |", text)
        self.assertIn("| requirement | 1 | 1 | 2 | 1 | 1 | 6 |", text)
        self.assertIn("| setting | 0 | 0 | 0 | 1 | 0 | 1 |", text)

    def test_approved_counts_are_separate_and_bound_to_exact_receipt(self):
        config, p = self.stage()
        original_config = config.read_bytes()
        self.assertEqual(build(config), (0, HAPPY))
        original, native_sources, _ = self.outputs(p)
        path = self.tmp / "annex.json"
        decl = bind_annex(config, path)
        self.assertEqual(checked(config)[1]["state"], "stale")
        self.assertEqual(build(config), (0, HAPPY.replace("sources=3", "sources=4")))
        code, state = checked(config)
        self.assertEqual((code, state["state"]), (0, "current"))
        text, sources, out = self.outputs(p)
        e = sources[-1]
        self.assertEqual(sources[:-1], native_sources)
        self.assertEqual(e, {"n": 4, "kind": "derived-counts", "label": "Private analyst-derived counts from release REQ-202, "
                             "Item 2 (not an agency-authored source)", "request": "REQ-202", "release_item": 2, "document_id": None,
                             "sha256": None, "pages": [], "approved_derivative_sha256": decl["approved_sha256"]})
        before, section = text.split("\n## Private analyst-derived counts\n")
        self.assertEqual(before, original.split("\n## Sources\n")[0])
        self.assertIn("42 workbook rows and 7 distinct recorded organization labels", section)
        self.assertIn("not counts of distinct agencies or searches", section)
        self.assertEqual(section.count("[4]"), 2)
        self.assertNotIn(HIDDEN, text + json.dumps(sources))  # the original remains held and is only bound inside the annex
        self.assertNotIn("sample-reviewer", text + json.dumps(sources))
        frozen = {f: f.read_bytes() for f in out.iterdir()}
        data = path.read_bytes()
        path.write_bytes(data + b"\n")  # same logical counts, different private evidence bytes
        self.assertEqual(checked(config)[1]["state"], "invalid")
        self.assertEqual(build(config)[0], 1)
        self.assertEqual({f: f.read_bytes() for f in out.iterdir()}, frozen)
        bind_annex(config, path, data + b"\n")
        code, state = checked(config)
        self.assertEqual((code, state["files"]), (1, {"REPORT-DRAFT.md": "current", "SOURCES.json": "stale"}))
        config.write_bytes(original_config)
        self.assertEqual(build(config), (0, HAPPY))
        self.assertEqual(self.outputs(p)[:2], (original, native_sources))

    def test_private_counts_refuse_schema_and_unsafe_input_without_echoing(self):
        config, p = self.stage()
        path = self.tmp / "annex.json"
        for fields in ({"agency_slug": "another-agency"}, {"workbook_rows": True}, {"workbook_rows": 6}, {"workbook_rows": -5},
                       {"original_sha256": "invalid"}, {"reviewer": ANNEX["analyst"]}, {"release_request": "private text"},
                       {"row_labels": ["private text"]}):
            with self.subTest(fields=fields):
                bind_annex(config, path, json.dumps(ANNEX | fields).encode())
                code, state = checked(config)
                self.assertEqual((code, state["state"]), (1, "invalid"))
                self.assertIn("not a valid independently reviewed counts receipt", state["errors"][0])
                self.assertNotIn("private text", json.dumps(state))
        for data, reason in ((b'{"workbook_rows":1,' + json.dumps(ANNEX).encode()[1:], "not valid JSON"),
                             (b"x" * 4097, "exceeds 4096 bytes")):
            bind_annex(config, path, data)
            self.assertIn(reason, build(config)[1])
        bind_annex(config, path)
        for replacement, reason in (("missing", "file cannot be read"), ("fifo", "requires a private regular file"),
                                    ("link", "requires a canonical absolute JSON path"), ("open mode", "requires a private regular file")):
            with self.subTest(replacement=replacement):
                path.unlink(missing_ok=True)
                if replacement == "fifo":
                    os.mkfifo(path, 0o600)
                elif replacement == "link":
                    path.symlink_to(RFIX / "text-state.json")
                elif replacement == "open mode":
                    path.write_text(json.dumps(ANNEX))
                    path.chmod(0o644)
                code, state = checked(config)
                self.assertEqual((code, state["state"]), (1, "invalid"))
                self.assertIn(reason, state["errors"][0])
                self.assertNotIn(str(path), json.dumps(state))
        self.assertFalse((p["CO"] / "report").exists())


OCR, TS = "OCR text, not visually reviewed", RFIX / "text-state.json"
OWN = "text state: Text came from the file itself and has not been visually checked yet."
B64 = "b" * 64


class FlockReportTextStateTest(unittest.TestCase):  # DOC-3: review.text_state_file labels cited records, never relaxes a gate
    setUp, stage, outputs = FlockReportTest.setUp, FlockReportTest.stage, FlockReportTest.outputs

    def ts(self, edit=None, raw=None):  # -> a text-state file outside the repository (a copy of the fixture, edited)
        doc = json.loads(TS.read_text())
        for r in doc["records"]:
            r.update((edit or {}).get(r["sha256"][0], {}))
        path = self.tmp / ("ts-%d.json" % len(list(self.tmp.glob("ts-*.json"))))
        path.write_text(raw if raw is not None else json.dumps(doc))
        return path

    def labelled(self, path):
        config, p = self.stage(review__text_state_file=str(path))
        self.assertEqual(build(config), (0, HAPPY))  # same inclusion and counts as without the file
        return (config,) + self.outputs(p)

    def test_ocr_unreviewed_travels_to_bullet_sources_and_json(self):
        _, text, sources, _ = self.labelled(self.ts())
        bullets = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(bullets), 3)
        self.assertTrue(all(line.endswith("] (%s)" % OCR) and line.count(OCR) == 1 for line in bullets), bullets)
        self.assertIn("- **Plate reads are deleted after 30 days** - the records show the opposite. %s [1 p.5, 2 section 4.2 page 2] (%s)"
                      % (BASIS, OCR), text.splitlines())
        record = next(e for e in sources if e["kind"] == "record")
        self.assertEqual(record["label"], "Request REQ-101, document 1001 (Sample retention schedule), page 3, 4, 5 (%s)" % OCR)
        self.assertEqual(record["text_state"], OCR)
        self.assertIn("[%d] %s" % (record["n"], record["label"]), text.splitlines())
        for rule in (e for e in sources if e["kind"] == "rule"):  # a rule source is never suffixed
            self.assertNotIn("text_state", rule)
            self.assertNotIn("text state", rule["label"])
            self.assertNotIn("OCR", rule["label"])
        self.assertEqual(text.count(OCR), 4)  # 3 bullets + 1 Sources line: the uncited unreviewed record adds nothing
        for absent in ("c" * 64, "d" * 64, "waiting for OCR", "Users complete annual system training", "date and plate only"):
            self.assertNotIn(absent, text + json.dumps(sources))

    def test_reviewed_is_unlabelled_and_byte_equal(self):
        config, p = self.stage()
        self.assertEqual(build(config), (0, HAPPY))
        plain = {f.name: f.read_bytes() for f in (p["CO"] / "report").iterdir()}
        _, text, sources, report = self.labelled(self.ts({"b": {"state": "text_reviewed"}}))
        self.assertEqual({f.name: f.read_bytes() for f in report.iterdir()}, plain)
        self.assertFalse([e for e in sources if "text_state" in e])

    def test_not_recorded_and_words_cleaned(self):
        cases = [({"b": {"sha256": "e" * 64}}, "text state not recorded"),
                 ({"b": {"state": "awaiting_ocr", "words": "A scan with no text yet; waiting for OCR."}},
                  "text state: A scan with no text yet; waiting for OCR."),
                 ({"b": {"state": "could_not_be_read", "words": "Could not be read: the [file], looks damaged."}},
                  "text state: Could not be read: the file looks damaged."),
                 ({"b": {"state": "unknown_state", "words": "[,]"}}, "text state: unknown state"),
                 ({"b": {"state": OWN_UNREVIEWED[0], "words": OWN_UNREVIEWED[1], "own_text": True}}, OWN)]
        for edit, want in cases:
            with self.subTest(want=want):
                _, text, sources, _ = self.labelled(self.ts(edit))
                record = next(e for e in sources if e["kind"] == "record")
                self.assertEqual((record["text_state"], record["label"].endswith(" (%s)" % want)), (want, True))
                self.assertEqual(text.count("(%s)" % want), 4)
                self.assertNotIn(OCR, text)

    def test_bad_file_fails_closed(self):
        link, folder, big = self.tmp / "link.json", self.tmp / "folder", self.tmp / "big.json"
        link.symlink_to(self.ts())
        folder.mkdir()
        with open(big, "wb") as handle:
            handle.truncate((64 << 20) + 1)
        cases = [str(self.tmp / "missing.json"), str(link), str(folder), str(big), "relative/ts.json", str(TS), None,
                 str(self.ts(raw="{not json")), str(self.ts(raw=json.dumps({"schema": "records-text-state-v2", "records": []}))),
                 str(self.ts({"b": {"state": "reviewed"}})), str(self.ts({"b": {"state": "Text_Reviewed"}})),
                 str(self.ts({"b": {"words": None}})), str(self.ts({"c": {"sha256": B64}}))]
        for value in cases:
            with self.subTest(value=value):
                config, p = self.stage(review__text_state_file=value)
                code, out = build(config)
                self.assertEqual(code, 1, out)
                self.assertTrue(out.startswith("config: review.text_state_file "), out)
                self.assertTrue(out.endswith(" errors=1\n"), out)
                self.assertFalse((p["CO"] / "report").exists())

    def test_check_current_then_stale_when_the_label_changes(self):
        path = self.ts()
        config, _, _, _ = self.labelled(path)
        check = lambda: subprocess.run([sys.executable, "-B", str(TOOL), "check", str(config)],  # noqa: E731
                                       capture_output=True, text=True, check=False)
        done = check()
        self.assertEqual((done.returncode, done.stdout.splitlines()[-1]), (0, HAPPY.strip() + " state=current"))
        path.write_text(self.ts({"b": {"state": "text_reviewed"}}).read_text())  # same path, label removed
        done = check()
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertTrue(done.stdout.splitlines()[-1].endswith(" state=stale"), done.stdout)


if __name__ == "__main__":
    unittest.main()
