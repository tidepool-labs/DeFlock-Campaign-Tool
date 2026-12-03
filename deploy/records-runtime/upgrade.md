# Upgrade an existing leased runtime

Use this procedure for a paired, six-file reader/engine upgrade, **not** to bootstrap a deployment or create a writer lease. It installs the candidate renderer's actual wrapper bytes; substituting a new commit in the old wrapper is not equivalent.

The release operator first confirms the exact merged payload, successful required CI, independent acceptance of the installer, intended release pins, and that the preceding scheduled report and alerts permit the attended window. A successful service exit is not a clean report. Do not use an unreviewed checkout or derive the expected digests from the files under test. Merging the installer does not itself approve a payload, attest attendance, or run the switch.

Keep two files outside Git:

* A release manifest with `old` and `candidate` (full Git commits), and `six_files`. The latter maps each of `run-records.sh`, `LIVE.json`, `records-health.service`, `records-backup-check.service`, `records-console-check.service` and `records-console.service` to `old` and `candidate` SHA-256 values and an octal `mode` string. Use a native render for the target, not a rewrite of serving files. Other deployment files are out of scope.
* A local profile identifying that manifest (`pins`, `pins_sha256`), `old`, `candidate`, `runtime`, `units`, `lease`, `fence` (existing installer convention's `INSTALL.lock`), `backups` (existing private parent), `render` (flat directory of the six candidate files), `export` (console export root), and `checkouts` (locked `main-<first-seven>` checkouts). Set the existing `container_user`, `container_python` and loopback console `port` (integer). Use absolute paths. Review the profile against the actual installed service and supply its SHA-256 independently. No credentials, record content or rendered files belong in the repo.

From the reviewed installer checkout with the provisioned Python:

```
python -I -B deploy/records-runtime/upgrade.py --profile PROFILE --profile-sha256 DIGEST check
python -I -B deploy/records-runtime/upgrade.py --profile PROFILE --profile-sha256 DIGEST install --attended SESSION --rehearsal DRILL
python -I -B deploy/records-runtime/upgrade.py --profile PROFILE --profile-sha256 DIGEST undo BACKUP_NAME MANIFEST_SHA256
```

`check` does not take the install fence, replace files or restart services. Both selected engine images, on both sides of the switch, must agree with their Git trees; extra files, even caches, refuse the switch. Do not delete unclassified entries or relax this check to make a release fit. Report the first differing scope to the release owner. The container's ordinary service user must see the same writer lease and pass its native plan inventory. An inactive scheduler alone is not writer exclusion.

For `install`, `DRILL` is the fresh original stage 15 `rehearse_engine_switch` receipt for the payload. `SESSION` is the actual release operator's private mode-0600 JSON record with `schema: deflock-attended-session-v1`, `role: release-operator`, timezone-aware ISO `at`, full `from` and `to` revisions and `console_invocation`. It must be less than ten minutes old. The operator attends and confirms its provenance; a file is not authentication. Admission checks S5 from those inputs and current disk/pair measurements, not from a previous GO. It writes no production gate evidence. Never schedule this tool.

The installer holds the install fence and exclusive, nonblocking locks on the **existing** run lock, writer lease and decision lock through verification or verified restore. It saves the dated private backup, prints its name and manifest digest before replacement, and restarts only the console. Keep the backup and that receipt. For later `undo`, the six configs must still be the exact candidate; the backed-up files, lease, journal metadata, export seal, console tables and timer deadlines must still match. A changed history is a refusal, not permission to rewind the journal.

A partial write or failed readback attempts recovery while still locked: install recovers to the saved old files, and undo recovers to the exact candidate captured before undo (no render tree needed). `UNDO_FAILED_CANDIDATE_VERIFIED` means undo failed but the candidate and its console readback were verified. Failed or interrupted recovery retains the install fence. Kernel locks are released on process exit, including hard termination: the directory is **not** a scheduler fence. If it remains, do not remove it or retry blindly. Inspect the installed pins and saved preimages privately and use the attended recovery procedure.

Pre-write admission still requires a quiet arrival path. Console readback while holding the writer lease permits the normal arrival oneshot to be starting and queuing; it still refuses a failed or overridden arrival service and any other records job. On a safe exit after taking the writer lease (including pre-write refusal or verified recovery), the installer releases all locks, then waits briefly for the arrival service to settle and the path unit to return to waiting. This lets a service that lost the lease finish queuing before the normal pending-work check and wake. A trigger timeout or wake error is reported separately; pending work is not discarded. If the install fence is retained, no wake is emitted: resolve the fence with the attended recovery procedure before using the normal writer-lease wake for pending arrivals. The installer never directly launches a records run, confirms a pipeline stage or approves a draft.
