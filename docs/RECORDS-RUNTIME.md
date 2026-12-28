# Records runtime

The records engine is supported on **Linux with Python 3.11 or newer**, on a filesystem supporting descriptor-relative no-follow opens,
directory fsync and atomic `renameat2(RENAME_NOREPLACE)` publication. macOS and
Windows are not supported intake hosts. Do not replace this primitive with
check-then-rename: concurrent writers must never replace an existing receipt.

On an isolated Linux host, from a checkout pinned to the desired commit:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-records-parsers.txt
.venv/bin/python -B -m campaign_tool.records doctor --root /private-work/records
```

Use an existing private work filesystem outside the software checkout. The doctor
uses the nearest existing parent of the planned root, creates a temporary synthetic
probe there, and removes it. It does not create the records root, read originals,
inspect credentials, contact a service or send data. It tests initial publication,
refusal to replace a published directory, preservation of the original contents,
and cleanup. A symlink ancestor or unsupported filesystem fails with a stable
reason code. If the missing root will later be a new mount, rerun doctor after
mounting it.

Exit 0 means the supported platform and tested filesystem primitives passed;
exit 2 means unsupported or unavailable. Parser package versions are reported
separately, with absent packages represented as null. This does not certify parser
coverage, OCR tools, legal review, hosted services or production readiness. Install
the pinned parser requirements for full format support. OCR additionally needs
Tesseract and Poppler; their existing extraction doctor checks those executables.

The `Records run slice` CI uses disposable Ubuntu 24.04 hosts, Python 3.11/3.12/3.13,
pinned parser packages and synthetic fixtures. It runs the real filesystem probes
and the publication, context and extraction suites with **zero skips**. This is the
supported validation path when developing on macOS. CI does not read a live
campaign or reuse development/production services. The runner container is a
separate scheduler runtime; building it alone is not validation of full records
intake.

## Host preflight

```sh
python3 tools/records_host_check.py --target RUNTIME_DIR --wrapper RUNTIME_DIR/run-records.sh [--json-out NEWFILE]
```

Read-only and stdlib only. One row per requirement, in this order, each `pass`,
`fail` or `unknown` with the measured value, the requirement and the attended
remedy: `os-kernel` (Linux, kernel 5.11+), `user-namespaces`, `cgroup-v2`,
`container-runtime` (Docker 20.10+), `rootless-ok` (daemon reports rootless),
`image-pin` (a local image equal to the wrapper's `EXPECTED_IMAGE`, the run's own
pin; no pull, no registry call), `parsers` (`requirements-records-parsers.txt`),
`ocr-engine` (tesseract 5.3), `disk-headroom` (free bytes on `--target` against the
wrapper's `MIN_FREE_BYTES`, else 2 GiB), `tmp-space`, `locale-utf8`. Blocking rows are
`os-kernel` to `image-pin` and `disk-headroom`: `host ready` (exit 0) needs each `pass`;
otherwise `not ready — <first blocking fail>` or `not ready — unverified:
<row>` (exit 1). `unknown` means not measured and is never a pass. On a non-Linux
host (macOS) `os-kernel` fails and `user-namespaces`, `cgroup-v2`, `rootless-ok` are
`unknown`, not `fail`: the answer is that this machine cannot be the records host.
Version probes are fixed argv with a timeout and byte cap; empty, failed or
oversized output is `unknown`. `--json-out` writes a `records-host-check-v1` file
(0600, new, outside the checkout) or prints `NEWFILE: not written` and exits 1.

It cannot establish: that a rootless container actually starts (no container is
started), seccomp/mount UID access, egress restrictions, or any acceptance.
It installs, pulls, starts, restarts, loads and changes nothing; every remedy is
an attended operator step, and where the pipeline runs is G's decision.

## Unmatched agency mail

Open **Timeline** and find the message by its Pacific arrival time. **Check choices** opens the
pending review for that original. A review can predate a new request. If the right request is
missing, leave the message open. An unknown number alone is no reason to classify mail as unrelated.

For a new portal number, the records owner checks the original notice and the earlier approved
Sent letter against the office history. The private filing input (`mail-filings.json`) pairs the
two original message digests with the verified ticket. A duplicate also needs its own notice.
Use the reviewed records intake process. Never infer a match from a shared portal address.
On the next export, check the original message on the correct office timeline, the request clock
and the remaining unmatched count. A quiet Changes page cannot confirm filing.

## Coded adoption gap breakdown (`stages[].outcomes` on adoption)

`adoption` (and `delta`, in a report with eight stages) records which coded adoption gaps hold messages back, not only how many, in the run report v1
`stages[].outcomes` field (and `outcomes` in the stage result); no schema version changed. Each `{code, count}` row is a wire code:
`GA_<CODE>` (a gap code in `mail_adoption.ACCEPTED_GAP_CODES`, reported but not blocking), `GB_<CODE>` (blocking) with `<CODE>` the
upper-cased adopter gap code, and `GAP_NONE` for the receipts with no coded gap (a count of receipts, not a success count). At most 32
named codes are kept per stage (highest count, then code); the rest are summed into `GA_OTHER` and `GB_OTHER`. Positive counts only, so
the rows sum to `counts.input`; the gap rows sum to the `ADOPTION_CODED_GAPS` item and the `GB_` rows to the `ADOPTION_UNACCEPTED_GAP`
item. `run_report.adoption_gap_breakdown(stage)` returns `[{code, count, accepted}]`; `run_coverage`'s coded-gap count is its sum.
`[]` is a measured stage with no input; a missing field means unavailable (older report or a gap payload that did not add up).
Older validators accept the shape; an older standalone `run_report_check` can flag these codes as unknown outcomes until updated.

## Blocked portal links in the run report

An idle live download pass reports zero new failures and an `ok` portal step when its only issue is an
already accepted set of blocked links. Each link stays blocked and counted in the `PORTAL_FETCH_BLOCKED`
action and `portal-held` coverage. The run makes no claim that it downloaded those documents.

The count must exactly match the target's `accepted-gaps.json`. Every block needs a completed attempt for
the current link generation before the file's modification time, which must precede the run. Recheck the
holds before replacing that file. A fresh block even at the same count, a 404, missing evidence, or another
portal issue keeps the warning. The stage holds the queue writer lock while reading the final inventory
and its attempt evidence together. It passes only the latest block time to the host for this check.

## Pipeline health watch

`records pipeline-health --runtime-dir ABS --target NAME --root RECORDS_ROOT [--mail-store DIR] [--analysis-root DIR [--analysis-max-minutes 60]] [--console-export-root DIR] [--disk-warn-gib 100] [--disk-stop-gib 30] [--outputs-streak 3] [--now ISO] [--json] [--record-alerts]`
reads the existing state files and prints one line, `Run health: <state> - <reason>`, for the console, the run summary or a
Telegram line elsewhere. It never runs, retries, restarts, notifies or clears anything, and reads no credentials. **This unit
installs no timer or service**; wiring it to one is a separate deploy step. Exit codes: `ok` 0, `warn` 1, `unknown` 2, `stop` 3
(a bad `--target` or `--now` also exits 2 with a fixed refusal). Unknown is never reported as ok. The only write is
`--record-alerts`: one `alerts/health-<check>-<reason>.json` per open problem (mode 0600, `count` and `last_seen` updated on each pass,
so a frequent timer does not flood), renamed to `.cleared.json` once the problem is gone. Alert files written by the run wrapper
are never touched; a symlinked or foreign-owned alert directory or file is refused (`alerts_unsafe`).

When mail tracking is enabled, read **unhandled agency mail** on the health line before reporting that the inbox is clear.
The private export counts active inbox receipts independently of intake, excluding reviewed non-case messages.
Each one needs a dated event in the corresponding request or a verified entry in the office history.
A pending decision or a quiet Changes page cannot clear the count. No names, addresses or contents go to the alert.

The clock starts at mailbox delivery. The page reassesses when opened and alert files update when the health command runs.
Mail still at the provider is invisible until a successful sync and export. No timer is installed or changed here.
Check the last inbox time alongside the count and investigate stale or missing coverage.

| Reason code | State | What to check |
| --- | --- | --- |
| `arrival_not_consumed` | stop | A mail or drop-folder arrival stamp has waited over 30 min: is a run being started on arrival (`records arrival`)? |
| `arrival_unreadable` | unknown | The `arrival/` state is malformed or unsafe: inspect it; do not delete stamps. |
| `mail_poll_stale` | daily service and console warn over 26 h, stop over 50 h. Standalone defaults are 6/24 h. | Check the last successful mailbox check in `mail-poll/state.json`. This check is independent of each message’s one-hour filing deadline. |
| `mail_poll_never`, `mail_poll_unreadable`, `mail_poll_not_configured` | unknown | No poll state to judge (or no `--mail-store` given). |
| `agency_mail_waiting` | warn | Open Timeline and check unmatched agency mail. The alert records the exact time the oldest item will reach one hour. |
| `agency_mail_overdue` | stop | At least one delivery has no dated entry on its request or verified office history after 60 minutes. Check the original, request and sender before filing. |
| `agency_mail_late_intake` | warn | A message filed in the last day took at least 60 minutes from delivery to its first mail acquisition. Check the mailbox poll and records runs. |
| `agency_mail_old_snapshot` | warn | The exported inbox check is at least an hour old. A zero count covers only the time shown. With `--mail-store`, the health command counts a later mailbox poll as that check when `mail-poll/quiet.json` shows no newer mail and no failed or missed poll since. |
| `agency_mail_unavailable` | stop | The inbox or its timeline could not be verified. Check the export and original run before relying on the count. |
| `no_recent_run` | stop | The latest run report finished over 26 h ago. |
| `run_report_invalid` | stop | `run-report.json` fails the run-report schema. |
| `run_report_future` | stop | `run-report.json` is schema-valid but finished after the assessment clock (compared as UTC instants; finishing exactly at now is accepted). Check the host clock and the report's source; nothing corrects it. No older report is used instead, and the oversight panel shows Runs unavailable and the latest pending count unknown. |
| `run_report_missing` | unknown | No run report yet. |
| `repeated_failures` | stop | The last 3 run reports all ended `fail`. `latest_run_failed` (warn): only the latest did. |
| `notify_failed` | warn | A `notify-failed-*` alert is newer than the last successful report. |
| `schedule_missed`, `schedule_failed`, `schedule_stalled`, `schedule_held` | stop | The slot health from the calendar; `schedule_degraded` is warn, `schedule_never` unknown. |
| `schedule_gaps` | warn | The newest slot's only gaps are the coded document gaps of its own run report (mail adoption, extraction, blocked or missing portal links). Any other gap is `stop`. |
| `schedule_gaps_accepted` | ok | As above, and `<runtime>/<target>/accepted-gaps.json` covers every one: `{"schema": "records-accepted-gaps-v1", "accepted": {"<needs_g code>": <count>}}`. Only named gaps of single messages and documents can be accepted: `ADOPTION_CODED_GAPS`, `PORTAL_FETCH_BLOCKED`, `PORTAL_HTTP_404`, and `EXTRACT_` `CORRUPT_DOCUMENT`, `NOT_ACCEPTED`, `ERROR`, `INCOMPLETE`, `TIMEOUT`, `DECODER_NEEDED`, `PRESERVE_PENDING`. Each of them that the report holds must be listed with a count no smaller than the report's, and each warning stage's counts must cover its failures (`DECODER_NEEDED` and `PRESERVE_PENDING` are no failures). `PRESERVE_PENDING`, the standing backlog of documents not yet preserved, is accepted only at exactly the report's count: after it moves, read why and write the new count. Any other item keeps the warning, on whatever stage it sits and whatever its severity (deferred documents included), as does any `blocking` item; only the finished-work notes `ADOPT_BACKUP_SKIPPED` and `MAIL_MARKED_READ` are ignored. The operator writes the file after reading the gaps; health never writes it, and without a readable one the warning stays. Counts stay in every run report. A count is no identity: after accepted items are resolved, lower the file, or as many new ones would pass unseen. |
| `lane_off` | ok | `--analysis-root` has no `.analysis/LANE-ON`: the analysis lane is switched off, so nothing is expected of it. `analysis_ticking` (ok): on and recent. |
| `analysis_stale` | stop | LANE-ON exists but `.analysis/cycle.log` (appended by `run-analysis.sh` every cycle it holds the lock; LANE-ON's own time until the first cycle) is older than `--analysis-max-minutes` (60): check `records-analysis.timer`, a lock held by a dead process, docker. |
| `analysis_error` | warn | In `.analysis/analysis-ledger.jsonl` (read whole), the newest entry of some agency tick, packet, received run or run x agency pair failed (`ERROR ...` other than `ERROR LOCKED`, `EXPORT_INVALID`, `EXPORT_CONFLICT`) or left its sync pending (any sync outcome but `SYNCED`, `UNCHANGED`, `NO_AGENCIES`, `ANALYSIS_READY_MISSING`, for example `PROFILE_MISSING`); it clears when that pair syncs: read `cycle.log`, `records analysis-sync --pending`. |
| `console_export_stale` | stop | `--console-export-root`'s `current/EXPORT.json` (absent counts) names another run than `run-report.json`, which finished over 15 min ago: the console shows an older run; check the run log's `console export` line. `console_export_pending` (ok): within the 15 min. |
| `analysis_unreadable`, `console_export_unreadable`, `console_export_no_run` | unknown | The analysis root, cycle log or ledger, or the export manifest, cannot be read; or there is no valid run report to compare. |
| `analysis_not_configured`, `console_export_not_configured` | unknown | The root was not given. These two are listed in `--json` but, unlike the other unknowns, never change the overall state or the line, so a unit rendered before the lane or export exists keeps its old result. `render.py` adds the flags to `records-health.service` when `ANALYSIS_ROOT` / `CONSOLE_EXPORT_DIR` are rendered. |
| `disk_low` | warn | The `disk` check: free space (`os.statvfs` `f_bavail * f_frsize`) of the volume holding `--runtime-dir` or `--root` is below `--disk-warn-gib` (default 100). Each volume (by device) is read once; the report carries `free_gib` and `path_role` (`runtime` or `records_root`), never a path. Free space before the next 20 GB backup, then the run. |
| `disk_critical` | stop | Free space is below `--disk-stop-gib` (default 30; must be lower than warn, both 1 to 10000, else exit 2 before anything is read). `disk_ok` is ok. Nothing is deleted or cleaned up. |
| `disk_unreadable` | unknown | A volume could not be read (`path_role` names which; `free_gib` is null). It never hides a known low volume on the other root, and never clears an open alert. |
| `outputs_degraded` | warn | The `outputs` check: the newest `--outputs-streak` (default 3, whole number 2 to 10, else exit 2 before anything is read) valid, non-future run reports in `reports/` all carry one `OUTPUTS_*` code. A report carries a code as the `outputs` stage's `error_code` or as a `needs_g` item whose `stage` is `outputs`; other stages and non-`OUTPUTS_` codes never count, and a report without the code ends the streak, whatever its overall status. A damaged or future file is neither a run nor a break, and `run-report.json` is not counted twice. The check carries `code` (the lexically first code common to every report in the window), `streak` (the window size) and `since` (when the oldest report finished); the line reads `outputs_degraded (CODE, N runs)`, also beside a stop. Check the named outputs sub-step in the run log. Nothing is retried or cleared. |
| `outputs_history_short` | unknown | Fewer than `--outputs-streak` valid reports exist, so repeated outputs failures cannot be ruled out; never ok. `outputs_ok` (ok): some run in the window lacks any common code. The console oversight Stuck list shows the check whenever it is not ok. |

The `outputs_degraded` alert file (`health-outputs-outputs_degraded.json`) adds only `code` and `streak` to the usual keys. `count` is the number of passes that saw the problem; `streak` is the window of runs that share the code, so they differ. Unknown history leaves the file open; a known break (`outputs_ok`) renames it to `.cleared.json`.

Historical reports in `reports/` that finished after the assessment clock are ignored by the failure-streak and notify checks and by the oversight run table, so a future-dated success cannot reset a failure streak or suppress a notify alert; they count with the skipped reports. Limits are in `pipeline_health.LIMITS`. A machine-valid report is review-required, not semantic acceptance of the run.

## Request playbook and banned-phrase lint

`campaign_tool/_resources/playbooks/records-alpr-v1.json` is the campaign-agnostic request playbook (jurisdiction-tagged; agencies, dates and policy
sections are `[placeholders]`). It holds the three tiers (1 audit records and search/use logs, 2 policy, retention, access and
sharing, 3 contracts and vendor terms) with their keywords, the first-request item order (exit ramp, then the lead items: native log
export for a short named window with a pre-offered plate/case-number redaction, completed audits under the agency's own policy
section, sharing lists and MOUs; then policy, retention, users and training; then contracts), the 8 follow-up patterns (extension,
partial production, blanket denial, fee, no records, records contradict policy, silence, vague answer; each with when / goal /
questions / cite / attach / do-not), the wording rules, a citation registry (`verified-in-package` or `unverified`; the law package
stays the source of truth) and the banned-phrase list. `campaign_tool.records.playbook` loads and validates it (`load`, `pattern`,
`tier_for`, `lint`). `records playbook check [--playbook FILE]` validates a playbook (exit 0, or 2 with a fixed refusal code);
`records playbook lint FILE|-` prints each hit and `pass` (exit 0) or `needs edit` (exit 1). The lint is strict and cannot tell a
quoted agency phrase from our own wording. Nothing here sends, posts or publishes, and a pass is not legal or semantic review.

## First-request drafter

`records first-request --agency SLUG --agency-name NAME --policies agency-policies.csv --window-start YYYY-MM-DD --window-end YYYY-MM-DD --basis TEXT [--requester TEXT] [--all-items] [--queue PROJECT --request-id ID]`
builds one DRAFT letter from the playbook and the agency policy register: the exit ramp first, then the lead items in tier order (a native log
export for the named window, which must be at most 92 days, with its fields and the pre-offered plate/case-number redaction; completed audits
under the agency's own policy section, quoted from the register; sharing lists and MOUs), and with `--all-items` the rest. Only
`verified-in-package` citations reach the body. The draft prints on standard output; exit 0 = ready for approval, 1 = needs edit (banned
phrase, no audit policy row for the agency, or an unfilled `[EDIT ME: ...]` placeholder), 2 = refused (bad window, agency or text). `--queue`
appends it as a pending `first-request` draft to the private approval journal (repeat runs add no second row). The letter is signed with
`--requester` when given, otherwise with the campaign sign-off: with `--queue`, that project's `campaign.json` `signoff` (else its
`display_name`; an invalid `campaign.json` refuses with exit 2), without it the neutral default. It never sends, and approval
still needs G's SSH signature.

`records items [--json] [--playbook FILE] RESPONSE-ITEMS.json` (`campaign_tool.records.item_tiers`) reads the REC-AUTO-8 `response-items.json`, adds the playbook tier and a state word (produced, withheld, exemption cited, no records stated, not addressed, unclear, not rated) to each asked item, orders tier 1 (audit and search/use logs) first, and prints a per-request logs-and-audits line. Read-only, private, review required; it writes nothing and sends nothing.
