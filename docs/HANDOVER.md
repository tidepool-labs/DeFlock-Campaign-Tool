# Hand over a campaign

For the outgoing and the incoming organizer, working through it together, in order. This checklist sends, publishes and deletes nothing. Stop if either organizer cannot account for a private file.

Names used below, all synthetic: `D` is the existing external campaign directory on the outgoing machine (for example `"/home/outgoing/campaigns/demo-handover"`); `ARCHIVE` is a new archive file outside `D`; `NEW_EMPTY_DIR` is an empty destination on the incoming machine; `DIGEST` is the `manifest_sha256` that the outgoing organizer keeps separately from the archive; `DRAFT` is a finding draft path or id. Replace them with your own values. Every command is offline.

## 1. What the campaign directory holds, and what never leaves the machine

| Part of `D` | What it holds | Custody |
| --- | --- | --- |
| `campaign.json` | the campaign's configuration | private; part of a backup |
| `content/` | approved public inputs the build reads | not a privacy bypass: it is only public once built and published |
| `kit/` | drafts, request history, sent and response records, private notes | private; part of a backup |
| `private/` | originals, the receipt ledger, finding drafts, review receipts, the reviewer roster, review assignments | private; only part of it is in a backup (task 3) |
| `public/` | rebuildable site output | not a backup: rebuild it, do not carry it |

"Never leaves the machine" means never public, never in source control and never in outreach. A custody transfer is a separate, intentional step: it goes only to the incoming organizer, over a channel both organizers have agreed, and the archive is encrypted. It is not permission to email an unencrypted archive or to send private notes. This guide has no bulk-copy, git-add, upload or hosted-export step, on purpose.

Read first: [keep the campaign directory outside the repository](FORK-AND-RUN.md#2-keep-the-campaign-directory-outside-the-repository), [never commit these](FORK-AND-RUN.md#6-never-commit-these) and [data handling](DATA-HANDLING.md).

Next: task 2.

## 2. Pause edits and make a fresh backup

Agree, by word, that neither organizer edits `D` until the handover is signed off. No command locks the directory. Review the private inventory together (task 9 prints it), then on the outgoing machine:

```sh
python3 -m campaign_tool backup --directory D --out ARCHIVE --encrypt-to KEY.pub --private-work
```

`--encrypt-to` is required here: it writes an archive encrypted for a public key that the incoming organizer made, and no key material belongs in `D`. `--private-work` also carries the finding drafts, review receipts, review assignments, the reviewer roster, the record of when each agency was asked and the campaign's receipt-binding id (task 3 says exactly what); it is refused without `--encrypt-to`. Do not copy or transfer an unencrypted archive. If the output does not name the key's fingerprint, or says unencrypted, do not transfer the file; make it again with `--encrypt-to`. The output prints `manifest_sha256`: copy it as `DIGEST` into a place that is not the archive (a password manager, a private note on another device).

After the encrypted archive is copied over the approved channel, check it with the digest:

```sh
python3 -m campaign_tool verify --file ARCHIVE --expect-manifest-sha256 DIGEST
```

A bare `verify` is only an integrity check: whoever can rewrite a member can rewrite the manifest in the same archive. Only the separately kept digest is tamper evidence. A matching digest proves the contents, but it does not show that the file you received is encrypted: a decrypted copy of the same archive passes the same check. Check that the `verify` report says `"encrypted": true`; if it does not, do not keep or pass on that file and ask for the encrypted one. Details: [commands](BACKUP.md#commands), [limits and cautions](BACKUP.md#limits-and-cautions), [encrypted archives](BACKUP.md#encrypted-archives).

Both organizers run the campaign tool from the same code, or the incoming one from newer code. A copy that does not know a file the archive carries refuses the whole archive with `invalid_manifest: unsupported_member_path`: update the incoming copy and run `verify` again; never edit or unpack the archive by hand to get past it.

Stop here if `verify` fails or the digest differs; make a new archive. Next: task 3.

## 3. A passing backup-drill does not prove the whole campaign was transferred

**A passing backup-drill does not prove the whole campaign was transferred.** Every archive holds `campaign.json`, `content/`, `kit/`, the receipt ledger and the stored originals. With `--private-work` (task 2) it also holds the files directly in `private/drafts/`, `private/reviews/` and `private/review-assignments/`, `private/reviewers.json`, `private/reply-asks.json` and `private/campaign-id.json` (finding drafts, review receipts, review assignments, the reviewer roster, the record of when each agency was asked and the receipt-binding id the carried receipts need), by exact name, each hash-checked; the backup refuses the whole archive if a link, a subfolder or an unexpected name sits there, so sort that out together and never delete a file to get past it. No archive holds this machine's campaign register, `public/` or any other file in `private/` (for example withdrawn findings and the publication log).

Before sign-off, list what is in `D/private/` and compare it with what the archive restored on the incoming machine. Agree how each file still missing reaches the incoming organizer through a separately controlled private transfer, and who confirms it arrived intact. There is no flag that makes a complete archive, and no step here claims one.

Until that is done, write this in your sign-off notes: `Handover incomplete: private files outside the backup still need a verified custody transfer.`

Next: task 4.

## 4. Check the archive and restore it on the incoming machine

On the incoming machine, with the archive and `DIGEST` in hand:

```sh
python3 -m campaign_tool backup-drill --file ARCHIVE --expect-manifest-sha256 DIGEST --receipt OUT.json
python3 -m campaign_tool restore --file ARCHIVE --directory NEW_EMPTY_DIR
```

`backup-drill` verifies the archive, restores it into a temporary copy, runs the store check and `doctor` on that copy, prints a receipt and removes the copy. `--receipt OUT.json` is optional and must name a new private file. The drill is not the permanent restore; `restore` is, and it needs an empty `NEW_EMPTY_DIR` that is not a symlink. A failed drill or verify, or a non-empty or symlinked target, stops this task: never overwrite or delete to get past it. An encrypted archive needs the private key arranged outside the campaign and outside this guide; see [restore drill](BACKUP.md#restore-drill) and [commands](BACKUP.md#commands).

Next: task 5.

## 5. Reconcile excluded files, then register the campaign on this machine

Bring over the files that task 3 listed and check review state before relying on any restored output. Then give the incoming machine its own register entry:

```sh
python3 -m campaign_tool campaigns list
python3 -m campaign_tool campaigns add demo-handover --directory NEW_EMPTY_DIR
```

The register is per machine and holds only a name and a path. A name that already exists is not permission to remove someone else's entry; pick another agreed name. Neither a backup nor a register entry proves account access, identity, review validity or that the handover is complete. See [the register](MULTI-CAMPAIGN.md#the-register) and [`--campaign NAME`](MULTI-CAMPAIGN.md#--campaign-name). Later tasks use `--directory`; with a registered name you may use `--campaign NAME` instead.

Next: task 6.

## 6. Open records requests

On the incoming machine, against the restored campaign `NEW_EMPTY_DIR` (not `D`, which is the outgoing machine's directory):

```sh
python3 -m campaign_tool kit-status --directory NEW_EMPTY_DIR
python3 -m campaign_tool kit-due --directory NEW_EMPTY_DIR
```

`kit-status` lists each request and its recorded state; `kit-due` lists the ones whose reminder date has passed and exits 3 when work is past due. Compare request names, recorded responses and who takes the next step, by role. A provisional date is a reminder, not a finding that any law was broken. Do not mark anything sent or answered, and do not regenerate kits, to make this list look clean. See [recording a hand-sent request](AGENCY-DISCOVERY.md#recording-a-hand-sent-request) and [several requests to one agency](AGENCY-DISCOVERY.md#several-requests-to-one-agency).

Next: task 7.

## 7. Staged meetings and written-comment deadlines

```sh
python3 -m campaign_tool today --directory NEW_EMPTY_DIR
python3 -m campaign_tool meetings-status --directory NEW_EMPTY_DIR
python3 -m campaign_tool meetings-status --directory NEW_EMPTY_DIR --json
```

`today` is a triage view; `meetings-status` is the full private meeting inventory: one line per staged file under `NEW_EMPTY_DIR/content/meetings/` (upcoming first, then past), its status, whether participation was verified, whether its comment kit is current or stale, whether a comment you submitted is recorded, whether a speaker plan, outcome, minutes and votes are recorded, and the command for the first missing step; then the scan and hand-entered meetings not yet staged. It exits 1 and prints an `unreadable` line for any file it cannot read; nothing is hidden. Print it only on a private screen. It is not proof that a comment was submitted or that anything was published, and it never names who verified or what was written. Before acting on a line, read that meeting's source, its UTC offset and any cancellation yourself. No command guesses a deadline or submits a comment. See [the meeting inventory](MEETINGS-GUIDE.md#meeting-inventory-meetings-status), [participation (organizer-verified)](MEETINGS.md#participation-organizer-verified) and [recording a comment you submitted](MEETINGS.md#recording-a-comment-you-submitted).

Next: task 8.

## 8. Findings in review, their assignments and the reviewer roster

```sh
python3 -m campaign_tool finding status --directory NEW_EMPTY_DIR
python3 -m campaign_tool finding review-status DRAFT --directory NEW_EMPTY_DIR
python3 -m campaign_tool finding reviewers list --directory NEW_EMPTY_DIR
```

These run on the incoming machine against `NEW_EMPTY_DIR`. Run `review-status` once for each outstanding draft, and print the roster only on a private screen. An assignment is a request to review, not a receipt, and a roster name or role is not authentication. Do not reassign, re-sign or publish as a handover shortcut. Compare the assignments, receipts and roster on the incoming machine with the outgoing machine's own files in `D`, not with a passing backup (task 3). See [offline review receipts](PUBLICATION.md#offline-review-receipts-cli), [the reviewer roster](PUBLICATION.md#reviewer-roster-role-assignment-not-authentication) and [what is not done](PUBLICATION.md#not-done).

Next: task 9.

## 9. The personal-data register

```sh
python3 -m campaign_tool personal-data --directory NEW_EMPTY_DIR
python3 -m campaign_tool personal-data --directory NEW_EMPTY_DIR --json
```

Run one of the two lines on the incoming machine; the outgoing organizer may run the same on `D` to compare. It lists the private files that can hold a person's name, email, phone or postal address, by kind, purpose and date, without printing any value. Discuss each kind, and each unknown kind, and why it is kept, together and privately. Never paste the output into an issue or a public document. It is not a retention or deletion policy and not an inventory of the whole host or of the backups; unknown files need an organizer's review and are never deleted automatically. See [the private personal-data register](DATA-HANDLING.md#private-personal-data-register).

When a person asks what the campaign holds about them, or a volunteer leaves, search their name or contact privately on the incoming machine (`SYNTHETIC` stands for at least 3 characters of it):

```sh
python3 -m campaign_tool personal-data --directory NEW_EMPTY_DIR --find SYNTHETIC
python3 -m campaign_tool personal-data --directory NEW_EMPTY_DIR --find SYNTHETIC --json
```

It prints only the kind, the catalog path, the file and record position and the field of each match, never a value, and lists every file it did not search. It searches only names, request owners, speaker labels and the requester contact lines: free-text notes, originals, drafts, the ledger, unknown files and backups are not searched, so no match is not proof that nothing is held. The search text stays in your shell history; keep the output and the history private. Its `--find` section in the same document lists the exact fields.

Next: task 10.

## 10. Accounts, by role, and sign-off

Name the person for each role below. Write only the role and a person, never a login, credential, key, account id, subscriber export, approval signature or recovery code, in this guide or anywhere in `D`. Confirm access out of band, in person or by a call, and not by message.

| Role | Person (fill in) | Access confirmed out of band |
| --- | --- | --- |
| Domain and DNS owner | | |
| Hosting owner | | |
| Mailbox owner | | |
| Newsletter owner | | |
| Backup custodian | | |
| Review coordinator | | |

See [accounts and costs](../README.md#accounts-and-costs) and [STATUS.md](STATUS.md). This guide provisions nothing, runs no worker or runner, and gives no standing permission to send.

Check the restored campaign on the incoming machine (`NEW_EMPTY_DIR`), then fill in the sign-off by hand:

```sh
python3 -m campaign_tool doctor --directory NEW_EMPTY_DIR --checklist
```

- [ ] Custody reconciled, including the files outside the backup (task 3)
- [ ] Open requests, meetings and reviews are assigned by role (tasks 6 to 8)
- [ ] The sensitive-file inventory was reviewed (task 9)
- [ ] The incoming machine passes the doctor checklist
- [ ] Account access is confirmed out of band
