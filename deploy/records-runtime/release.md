# Release the records engine

One command puts a commit from main on the host, or takes it back. The operator of the engine runs it, attended, as the service user. It never runs from a timer or from the merge driver. Until the step "First use" below is done, `upgrade.md` still describes the release.

```
T=~/agent-work/records-engine/current/deploy/records-runtime/release.py
python3 -I -B $T plan COMMIT                      # builds the two copies, prints what changes; switches nothing
python3 -I -B $T go COMMIT                        # when only the commit changes
python3 -I -B $T go COMMIT --approved DIGEST      # after one independent reviewer approved exactly that digest
python3 -I -B $T undo                             # the last switch, until a run or a decision followed it
```

`COMMIT` is the full id of a merge on main. If the serving copy of the tool is broken, use the same path under `source-<other commit>`, the other commit of the release.

## Review

`plan` prints a digest and four lines that are normally empty: `back` (commits taken back), `files` (name, mode and SHA-256, installed and new), `golive` (stage states) and `health` (checks that got worse). If one is filled, a reviewer reads them. For `files` the reviewer compares `plan/<digest>/`, beside the engines, with the installed files on the host. For `back` the question is: did one of these commits write data that the older engine cannot read? A changed timer or path unit is refused: installing one is a step by hand. So is a changed `mail-arrival-stamp.sh`, which a mail sync may call at any moment of a switch: install it before the release, and only if the serving engine also understands its call; if it does not, first release a commit that understands both. It never reports a failure itself, so `go` and `undo` first try the installed one with made-up mail: each engine has to take what it records itself and what the other one records. Only a serving engine that records nothing itself is left out, with a warning: it loses mail already, and the release ends that.

## How it ends

| Exit | Meaning | Next |
|---|---|---|
| 0 | done; `go` and `undo` print the backup name and the receipt | |
| 2 | refused, nothing changed; the output names the cause | clear it, run again |
| 3 | review needed | `go` with `--approved` |
| 4 | something failed; ended in one whole, verified state, which the output names | read the cause |
| 5 | not verified | clear what the output names, then `undo` |
| 75 | still busy after 20 minutes (a run, a mail sync, a timer due soon), or busy again at the last look; nothing changed | run again later |

* What a failed command said is in `host/last-error.txt`. It can hold private values; do not copy it into a ticket.
* `RUN_UNDO_FIRST`: a switch was cut off, or its end is not verified yet (5). `undo` ends it in one whole state.
* If a run or a decision may already have used the new state, it stays: a `go` or `undo` that fails then, and the `undo` of a cut-off switch, finish it, end with 4 and name the older commit (the same commit when only files changed: first put the earlier `host/` files back). If it can never be verified, because the new engine itself is broken, and the reviewer agrees: create an empty file `completed` in the newest `backups/upgrade-*`, then `plan OLDER` and `go OLDER --approved DIGEST`.
* `HISTORY_CHANGED`: run `plan OLDER`, get the digest approved, then `go OLDER --approved DIGEST`. Never put an older database back.
* `MAIL_STAMP`: with the installed `mail-arrival-stamp.sh` the engine you go to records nothing, or one engine cannot read what the other one records. If it was changed since the last `go`, put that one back. If the call or the record changed on main, first release a commit that understands both. As a warning it means that the serving engine records nothing: look for the cause also after the release.
* `ENGINE_DIFFERS`: a copy was changed, or its build was cut off. If it is not serving, make its folders writable (`chmod -R u+w`), remove it (host copy: `git worktree unlock` and `git worktree remove --force`), and run again.
* If the new engine does harm, first stop `records-run.timer`, `records-arrival.path` and the running job. `go` leaves stopped timers stopped.

## Private files, beside the engines and never in git

* `host/` (0700): `host.json` and `LIVE.json.in` (0600). `host.json` has `values` (what `render.py --values` takes, with `console_check_port` and `console_export_root`), `analysis_root` (or null), `analysis_findings_only`, `units` (the systemd user folder), `clone`, `mail_stamp` (installed path of `mail-arrival-stamp.sh`; every host has one), `operator` (a command, as a list, that prints the live lane's name) and `operators` (the allowed names). `LIVE.json.in` is the stage plan.
* `backups/upgrade-*/switch.json`: old and new content of every switched entry. By hand: write the `before` entries back, files first, `engine-current` next, `current` last; then `systemctl --user daemon-reload` and `systemctl --user restart records-console.service`.

## First use

1. Fill `host/` with the literal paths of the serving release and run `plan <serving commit>` from its own copy. `files` must be empty.
2. Create both links for the serving commit: `current -> source-<commit>` beside the engines and `engine-current -> engine-<commit>` in the shared folder. Install the console unit whose `WorkingDirectory` is `current`, and write `current` for `source-<commit>` in the installed `mail-arrival-stamp.sh`.
3. Name the links in `host/`, take `RELEASE_COMMIT` out of `values`, and `go` to the commit whose wrappers resolve the links. Do not use `go` before that commit: older wrappers do not check that both links agree.
