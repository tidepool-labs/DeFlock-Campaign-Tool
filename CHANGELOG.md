# Changelog

## Unreleased

- `social-instagram` cards have one look, the DeFlock SLO website's: dark ground, IBM Plex Sans (bundled), logo, name and
  web address. The input needs `site`, and a `stat` draft needs `label` and `lead`; older inputs are refused.
  A number Story is drawn only when the draft's `url` is the address on the card, and a brand the font cannot draw is
  refused.
- `upgrade.py` switches from an engine that still shows row 8 on `/golive`: the row is checked against that page's count and
  left out of the before-and-after comparison. Before, the switch to six stages was refused (`COMMAND_REFUSED`).
- After you approve a newer version of a letter whose older version already went out from your own mail, Approve says that it was
  sent, as the letter's page and Draft history do.
- The console has a button "Send this letter", which sends an approved letter 30 minutes after the tap, with Cancel until then.
  It is switched off: without the file `SEND-ON` no page shows it and no tap is taken. Changed for everybody: after
  "Turn down" the letter's page says so and offers no approval; the sentences that said the console never sends anything are gone.
- The older programs that saved mail leave: `python -m campaign_tool.records.runner` and
  `python -m campaign_tool.records.intake.mail_delta` end. `records adopt-mail` saves an export, one receipt or many;
  `campaign_tool.records.run_orchestrator`, started by `run-records.sh`, does the daily run. Saved mail stays as it is.
  A `runner.sqlite` that the first one left is read by nothing.
- Mail and dropped documents are saved by one step (`records.original_store.Store`). New mail gets no rows in
  `intake/intake.sqlite`, which keeps the quarantine list, and the folders `native-items` and `native-streams` are not
  made any more. Rows, ids, receipts and stored files in the ledger and in `intake/blobs/` are the same as before.
  A dropped document on the quarantine list is refused before anything is written.
- The console's Next steps page lists the agency letters that are ready on `/approve`, one link per letter. A letter on
  hold or decided is not listed, and the page says so when the letters cannot be checked.
- A mailbox check that ends while the console export is being built no longer puts every draft on hold
  as "incomplete or out of date".
- The console's System health and Oversight pages judge the update schedule from the same host
  snapshot and timer calendar as the health check. They no longer report a planned update as not
  started when it ran. The console unit carries the calendar; render and install it again.
- The console finds each page in one table, `campaign_tool/records/console_pages.py`; no page, address or answer changes.
  The anonymous sweep `console_edge_smoke` now asks for every address of the console, not only for some of them.
- Every reader of a run report (console, health check, message, go-live rows, tools) also takes one with six stages: sync,
  adoption, portal, extract, outputs, notify. Any other list is refused as before.
- The daily run has six stages now: `delta` (a dry run of adoption) and `digest_gates` (a count of rows that no longer
  move) are gone. The others keep their exit codes: 10 sync, 12 adoption, 13 portal, 14 extract, 16 outputs; 11 and 15 are
  not used again. **Before the switch** take both entries out of the stage plan (`host/LIVE.json.in`): the new engine refuses a
  plan that has them, the old one a plan without. Order and way back: `deploy/records-runtime/README.md`. Reports with
  eight stages read as before. The rehearsal `rehearse_digest_gates` ends, and so does row 8, "Digest gates", on `/golive`
  and `/stages`: all steps live is now 21 of 21, not 22 of 22. Evidence recorded for row 8 stays where it is and still
  loads. Saved mail that cannot be read ended the run in `delta` (11); now `adoption` fails (12, `ADOPTION_REFUSED`), and
  the later stages still run where the plan says `"on_fail": "continue"` for adoption. A ledger change that a stopped
  writer left open (WAL) no longer ends the run: adoption makes its backup and settles it.
- The daily run makes no catalog cards any more; cards, receipts and rows that exist stay and are backed up. `--catalog-new-adoptions`
  is still accepted on `extract` and does nothing. The commands `campaign_tool.records.catalog` and `campaign_tool.records.catalog_links`
  end. `records.agency_reconciliation` stays and reads snapshots made before.
- Remove the digest library `campaign_tool.digest` (redaction with placeholders, five text detectors, the optional
  model and its two privacy tiers): no command used it any more. The gap proposals keep the words they looked for.
- A new Flock report no longer calls the text of a record OCR text when the file carried its own text
  (`own_text: true`); it says that the text came from the file itself and is not checked yet. In a finished review
  only the stage `report` runs again.
- Remove 44 go-live tools that nothing starts: rehearsals, evidence adapters and gate
  helpers of the go-live in autumn 2026. The tag `archive-golive-tools-1222` keeps the last
  version with all of them. `records rehearse` and `records golive-next` offer what is left.
- Take out 16 offline tools that nobody ran: the `records.understanding` commands (document,
  correspondence, policy, reconcile), three detector helpers, `records collect-reviews`,
  `records batch-report` and five scripts that tried the engine on a test copy. Both records
  commands now end as unknown. The last version with all of them is the tag
  `archive-offline-tools-1222`.
- Remove the offline starter kit: 73 commands of `python3 -m campaign_tool` end, and with them
  `campaign_tool.law impact`, `campaign_tool.law check` and `campaign_tool.newsletter`; `init` and `social-instagram`
  stay. The last version with the removed commands is the tag `archive-starter-1221`.
- Add the offline `campaign_tool.records.preswitch` command: inventory-fingerprinted
  missing-dependency checks, plan stage `--help` flag checks, and executed synthetic
  form-classifier probes. No stage registry, runtime stage or workflow changes.
