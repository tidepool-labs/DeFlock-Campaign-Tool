---
name: flock-review
description: Use when driving one agency through the agency-review method (facts, rules, compare, F3) with tools/flock_review.py. One resumable command; never runs a model.
---
# flock-review: one agency config -> facts -> rules -> compare

`tools/flock_review.py` walks a fixed 28-stage table (facts-intake 1-7, rules-intake 8-11, compare and F3 12-20, verify and F4 21-27, report 28). It runs the
private agency-review method scripts (outside this repository; they need PyYAML) and the repo tools F1/F3, skips every stage whose
inputs are unchanged, and stops at each model-authored step (`wait` stage) until that step is marked. It never runs a model, makes
no network call and never deletes: superseded outputs move to `<out>/.review/superseded/`.

## Convert
- Convert the agency YAML to JSON once with the private method helper
  `config_to_json.py CONFIG.yaml OUT.json` (run with the method python). Keep the JSON outside the repository.

## Configure
- Add the `review` block (schema 1, slug, method_dir, method_python, out, run_date, added_by, roster_doc_id, ocr_log_doc_ids,
  training_join, region_config, f3_findings). `out` and the config stay outside the repository.

## Check
- `python3 tools/flock_review.py --check CONFIG` must end `errors=0`. Fix the named `config: <field>` first.

## Run
- `python3 tools/flock_review.py run CONFIG`. Exit 3 prints `stage <id> WAITING (<reason>)`:
  - `fact-drafts`: the named model card writes `FO/drafts/*.yaml` per the facts-intake skill;
  - `rules-read`: the card reads every rules source and spec per the rules-intake skill;
  - `assess`: the card writes `compare.assessments` per the compare skill;
  - `f3-findings`: the card writes `review.f3_findings`; its provider/model become the F3 run author.
- `run` again after a mark. Unchanged stages print `cached`; a changed input re-runs only what depends on it.

## Mark
- The card that wrote the input runs
  `python3 tools/flock_review.py mark CONFIG <stage> --provider <its provider> --model <its actual model>`.
  The operator uses `--provider local` only for input it wrote itself.

## Status
- `python3 tools/flock_review.py status CONFIG` is read-only and shows each stage, its mark and `next=`.

Exit codes: 0 done, 1 failed/validation/lock, 2 usage, 3 waiting. Logs: `<out>/.review/logs/<stage>.log`.

## Never
- Mark a stage for a model that did not write it.
- Edit outputs by hand to pass a check; fix the input and re-run.
- Run two `run`s at once (the LOCK refuses the second).
- Put a config or the out root inside the repository.
- Treat `done` as reviewed or publishable: machine-valid output is review-required, and the public-output rules still apply.

## Verify
After `counts`, stages 21-27 plan and check an independent verify pass (a different model family than the author), then run F4.
1. `run` writes `<CO>/VERIFY-PLAN.json` (seed = run_date digits, `review.verify_sample` rows, default 30: every contradicted / not met
   row plus a seeded sample of met / cannot tell rows; FINDINGS sha256 frozen), recounts FINDINGS vs BUILD-REPORT and re-runs the
   log summary into `<CO>/verify-recount` (byte-compared), then stops at `verify` (exit 3).
2. A card of another provider prepares a candidate CSV (`row_id,result,reason,page_cite`; result agree / disagree / needs-source)
   and `<CO>/VERIFY.md` covering every planned id, priority first, each with a page cite. Not-posted ids stay out of both files.
   Install the CSV with `python3 tools/flock_review.py set-report-input CONFIG verify CANDIDATE.csv`, not a direct edit of `VERIFY.csv`.
3. `mark CONFIG verify --provider <its provider> --model <its actual model>`: refused (exit 3) for `local` or the assess /
   f3-findings provider. `run` writes `VERIFY-CHECK.txt` (counts only; errors name rows and fields, never text) and starts F4.
4. The same card writes `<RUN>/VERIFY.csv` per `skills/flock-verify/PROMPT.md`, then `mark CONFIG f4` with the same provider; `run`
   checks and finishes F4 (`PUBLIC-OK.csv`, `QUESTIONS.md`).
Changed FINDINGS: the old plan moves aside, a new plan is made and the verify mark waits again (upstream changed).

Never: re-sample after seeing results; edit FINDINGS after the plan; verify in the author's family; treat `agree` as acceptance of
unreviewed rows (disagree / needs-source rows are withheld downstream, and verify is not review or release).

## Report
1. After verify-check passes, `flock_review.py run CONFIG` builds the draft as stage 28 `report` with `tools/flock_report.py build
   CONFIG` (output `<compare.out>/report/`, never inside the repository; log `.review/logs/report.log`). It writes `REPORT-DRAFT.md`
   and `SOURCES.json` only when its final lint passes; a lint error fails the stage, which re-runs on the next `run`. The manual
   `flock_review.py run CONFIG` owns active output; use `flock_report.py build CONFIG --out DIR` outside the review for a separate draft.
2. Before handing the draft on, `python3 tools/flock_report.py check CONFIG` exits 0 (last line ends `state=current`).
   For a machine copy add `--json` (`check CONFIG --json`: flock-report-check-v1; `region --check ... --json`: flock-report-region-check-v1).
   Several agencies in one private draft: `python3 tools/flock_verify.py matrix RUNDIR ... --out DIR` writes COMPARE-MATRIX.csv from
   each agency's latest run. If one of these is not finished, nothing is written: leave that agency out (make the file again after a new run).
   Then `python3 tools/flock_report.py region --matrix DIR --agency SLUG=CONFIG ... --out DIR2` (one `--agency` per column; stale drafts
   are left out and counted; `--replace` supersedes).
3. Shown: priority rows (contradicted / not met) and sample rows the independent check agreed with, each with numbered cites to a
   record page or rule section. Withheld and only counted: not-posted rows and rows the check disputed or could not source.
4. On `row <id>: <rule>` or `line N: <rule>`, fix the wording in ASSESSMENTS (G1 `assess` re-mark) or add the derived name to
   `review.report_denylist` in a copy of CONFIG, then use `flock_review.py set-report-input CONFIG config CANDIDATE.json` and re-run.
   Use the same command for `not_posted_analysis_only_ids`. Both input commands refuse while the review lock is held and move any active
   report pair aside before writing a changed input. Do not directly edit the live CONFIG deny lists or `<CO>/VERIFY.csv`.
5. REPORT-DRAFT.md is a private research draft, not legal advice. Publication goes through F9, redaction, review and G.
   Outputs: `check` writes nothing and names each file that is stale, missing or a link (refused); rerun `build` to refresh.
- **Never:** hand-edit the report, include unchecked rows as findings, or name, quote or cite a not-posted record.
