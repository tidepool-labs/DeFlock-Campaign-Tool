# Start a second California county

Two steps, run from the engine checkout on the Linux machine that will run the engine
([what it needs](RECORDS-RUNTIME.md)). Keep both folders outside the engine and outside any
repository. Nothing here sends, publishes or deploys.

## 1. The campaign folder

```sh
python3 -m campaign_tool init --directory ../humboldt-demo --name "Synthetic Humboldt" --county Humboldt --state CA
```

`init` writes `campaign.json` and an empty private folder. It refuses to replace an existing campaign.

Then write `../humboldt-demo/content/agencies.json`, a JSON list: copy your agencies' rows from
`data/agencies/us-ca.json` as they stand; `e2e-proof` in step 2 reads the list.
A row is an unverified suggestion, not proof that an agency uses plate readers
([before you send](AGENCY-DISCOVERY.md#what-organizers-must-verify-before-sending)).

## 2. The records project

The records pipeline needs its own private project beside the campaign. Keep it
outside both the engine and the campaign directory, never in a repository:

```sh
python3 -m campaign_tool.records project-init --project ../humboldt-records --campaign-root ../humboldt-demo
```

`project-init` refuses an existing non-empty folder and never replaces a project.
It also writes disabled starters, only into the new project (all files 0600, folders 0700, never replacing anything):
`followup-settings.json` (`records-followup-settings-v1`, default autonomy `off`, no agency overrides, no signature,
so every reminder and formal notice is signed with the `campaign.json` `signoff`, else its `display_name`), `agency-retention.csv` (header only), and `agency-asks/` and
`followup-coverage/` holding only a `README.md`. Every current and future agency stays off until a person edits the
settings; nothing is sent or enabled. Check progress with
`python3 -m campaign_tool.records campaign-readiness --project ../humboldt-records [--json]`: the four starters show
`present` while per-agency signature, asks, coverage and retention rows still show `missing`. Initialization has no
rollback: if it fails part-way (`project_starter_unavailable`) a private partial project may remain, and a rerun
refuses it as non-empty.
See `docs/RECORDS-PIPELINE.md` for the stages that run against it.

Before connecting any mailbox, rehearse one synthetic message offline. The
rehearsal builds its own throwaway sandbox under `--out`; it never reads or writes
the project above:

```sh
python3 -m campaign_tool.records e2e-proof --campaign-root ../humboldt-demo --out ../humboldt-proof --seed SEED.json --message SYNTHETIC.eml
```

`SEED.json` (`records-e2e-seed-v1`, see `docs/RECORDS-E2E-PROOF.md`) names one
agency id from the campaign's `content/agencies.json` and a fictional request id. FAIL with
`OUTPUTS_NEXT_STEPS_UNAVAILABLE` means that a row of that file was refused.
An agency id that is not in the campaign content gets a follow-up draft but no
social post or site update. The seed is a synthetic-sandbox tool only: a real
project gets its agencies, requests and joins from the pipeline, never a seed.

These stay G's: mailbox credentials, the portal approval file, review of the law
package, every send, every publication and every site deploy. A rehearsal PASS
approves none of them.

## Proof

```sh
python3 -B -m unittest tests.records.test_new_county_records
```

This records test inits fictional Cedar County, copies the example content, runs
`records project-init` and checks its layout, then replays a synthetic message
with a seed for one Cedar agency. It requires a strict PASS with no manual step,
received items tied to that agency and request, a queued follow-up draft, and no
`deflockslo` or `San Luis Obispo` text in the sandbox or project. It needs
`pypdf` and `openpyxl` (`requirements-records-test.txt`) and skips without them.
