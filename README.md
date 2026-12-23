# DeFlock Campaign Tool

Open-source tools to help local organizers investigate automated license plate reader (ALPR) use, preserve public records, publish carefully reviewed findings, and participate in local government.

This is the records engine and review console a local group runs on its own Linux machine to request, keep, check and publish public records about license plate readers. The earlier offline starter kit (website, map, flyers, newsletter drafts) ended in December 2026; it is kept, unmaintained, under the tag `archive-starter-1221`.

**Status: early development.** A person approves every send and every publication; nothing here decides that a law was broken.

## Start here

- A new group: [two steps](docs/NEW-COUNTY.md), a campaign folder and a records project.
- What the machine needs: [Records runtime](docs/RECORDS-RUNTIME.md). `python3 tools/records_host_check.py --target RUNTIME_DIR` names each requirement a machine fails ([host check](docs/RECORDS-RUNTIME.md#host-preflight)).
- How a record moves through the engine: [pipeline](docs/RECORDS-PIPELINE.md); the private console: [records panel](docs/RECORDS-ADMIN-PANEL.md) and [approvals](docs/RECORDS-CONSOLE-APPROVALS.md).
- What a California request asks for and what to check in the answer: [records primer](docs/RECORDS-PRIMER.md). It is orientation, not legal advice.
- Skills for reading and reviewing records: `skills/`.

## Tests

An offline test suite (synthetic fixtures only, no network) runs in GitHub Actions on every pull request and push to `main`. Run it locally with `python3 -B -m unittest discover -v`, then `python3 -B tools/check_public_tree.py` and `node scripts/scan-secrets.mjs` before pushing. A passing suite checks structure and safeguards; it is not independent legal, privacy, or capacity validation, and no production-readiness claim is made.

## Jurisdiction law packages

`jurisdictions/us-ca/package.json` encodes California's Public Records Act deadlines and the SB 34 ALPR statute (Civ. Code § 1798.90.5 et seq.) as data, with a primary source and effective date on every rule. It ships with `status: draft` until an independent reviewer marks it `reviewed`. Preview a package with `python3 -m campaign_tool.law show us-ca`. See [jurisdictions/README.md](jurisdictions/README.md) and [docs/LAW-PACKAGES.md](docs/LAW-PACKAGES.md).

## Digest and outbox (tested offline)

`campaign_tool/digest` does deterministic redaction with stable placeholders, versioned detectors with exact locators and an optional model over redacted text only (`strict_local` refuses non-local model hosts); no command calls the model part; every conclusion without a model is `needs_attorney_review`. `campaign_tool/outbox.py` is the only code that sends records requests: a journal with idempotent keys, approval and identity requirements, per-agency daily and fee caps, MuckRock 402 → blocked, and ambiguous failures that block resends until reconciled. See [docs/CONTRACTS.md](docs/CONTRACTS.md#privacy-tiers) and [docs/OUTBOX.md](docs/OUTBOX.md). No live send has been made.

## Run the records pipeline

The daily run works through a stage plan; [deploy/records-runtime](deploy/records-runtime/README.md) sets it up. It publishes
and sends nothing. Without that setup, a group takes records in by hand, on Linux:

```sh
python3 -m campaign_tool.records project-init --project PROJECT --campaign-root CAMPAIGN
python3 -m campaign_tool.records mail-poll --config MAIL.json --store STORE
python3 -m campaign_tool.records adopt-mail --root PROJECT/processing-v1 --mail-history STORE/mail-poll/mail --config ADOPT.json --apply
```

`mail-poll` downloads new mail and `adopt-mail` saves it into the project; repeat both for new mail. A mail that `mail-poll` cannot
take in stops it every time until you move that mail to another folder; `adopt-mail` still saves what came before it. The two files
are described in [IMAP-CONFIG.md](docs/IMAP-CONFIG.md) and [RECORDS-MAIL-ADOPTION.md](docs/RECORDS-MAIL-ADOPTION.md); standalone documents go in with
[`document-import`](docs/RECORDS-DOCUMENT-DROP.md). Mail that `mail-poll` holds in quarantine is not saved, and the daily run
reads `PROJECT/mail-history` only, not `STORE`.

`records publish --root R --proposal ID --staging DIR` copies only approved bytes to a staging directory with versioned
releases, and `--rollback` restores the previous release. There is no live target in the engine. Every writer holds the root's
`run.lock`, so a second one fails at once with `root_locked`.

### Seed request candidates from a reviewed tracker

With the records runner stopped, preview the rows to add to an existing private project:

```sh
python3 -m campaign_tool.records requests-import --project PROJECT --tracker MASTER-REQUEST-TRACKER.csv
```

Add `--apply` to insert missing agencies and requests. The CSV must have an `agency`
and `request_id` for each row, with unique request IDs; `submitted` (or `submitted_at`)
and `status` are optional. The request ID becomes the reference used to suggest matches
from mail subjects. Conflicting identities refuse the whole import, including a request ID
the ledger already holds under another agency or spelling
(`tracker_row_N:external_ref_conflict`; fix the tracker's agency name). Existing rows are
never updated; rerunning with the same tracker adds zero rows. The import does not link
mail, refresh pending decisions, or write approvals. The next outputs run can suggest
candidates; each link still needs review.

To seed a campaign that already has registry IDs, use a private reviewed tracker
copy with a `Canonical agency ID` column and pass `--canonical-agency-ids` for
both preview and apply. Every row needs an exact registry slug (lowercase letters,
digits and single hyphens between groups, at most 60 characters). A name and ID
must agree with each other throughout the file and with any existing ledger row;
the importer does not guess aliases or rename agencies. Preview first. The
ledger custodian should back up the stopped ledger before apply and restore that
backup if the readback fails, before resuming the runner.

Add `--portal-hosts` with a `Portal host` column (blank allowed) to record each new
agency's own records-portal host, for example its NextRequest subdomain. A portal
download from exactly that host then offers that agency's requests as link
candidates. The host is set only on agencies the import creates; one that differs
from an existing agency's host, or that another agency holds, refuses the file
(`tracker_row_N:portal_host_conflict`).

## Planned, not yet implemented

The current list of planned work, and of what is live or offline-only,
is in [docs/STATUS.md](docs/STATUS.md). The hosted version (setup wizard, organizer workspace and container runner on
Cloudflare) was never switched on and was removed on 2026-12-21; its last state is under the git tag
`archive-hosted-version-1221`.

See also the [roadmap](docs/ROADMAP.md), [architecture](docs/ARCHITECTURE.md), [data handling](docs/DATA-HANDLING.md), and [Cloudflare launch checklist](docs/CLOUDFLARE.md).

## Evidence before conclusions

Downloaded is not analyzed. Extracted is not reviewed. Missing text is not automatically proof of misconduct. Compare conduct with the rule and policy in force on the event date, consider exceptions and counterevidence, and retain exact source locators. AI assistance is not legal advice or a guarantee of accuracy. To read a proposed local surveillance or ALPR ordinance, see the [draft ordinance reading aid](docs/ORDINANCE-CHECKLIST.md): questions tied to enacted code sections, not advice and not an implemented product capability.

## Accounts and costs

The engine itself needs no subscriptions. A live campaign will normally need a mailbox, and a domain and hosting account for a website of its own. AI/OCR and records fees may add costs. Organizers own their accounts and data. Paid provisioning and external sends require explicit authorization.

## Independence and license

Inspired by practical lessons from DeFlock SLO. No private SLO records, subscribers, secrets or account settings are included. Campaign content and third-party assets remain separate. This is an independent project; no endorsement by the broader DeFlock project is implied. Explore the existing [DeFlock map ecosystem](https://github.com/FoggedLens/deflock) before duplicating map work.

New repository code and documentation are Apache-2.0 licensed. Third-party data, source documents, logos, and map databases retain their own rights.

## Optional records intake port

The filesystem intake v3.2 port and its synthetic tests are documented in
[Records intake](docs/RECORDS-INTAKE.md). PDF/workbook extraction requires the pinned parser environment. The port is
not an enabled mailbox service, OCR pipeline, or website publisher. Campaign
configuration and every original remain outside this public repository.

## Records pipeline M0a

The reusable records gates and synthetic regression suite are now in the engine.
See [records pipeline implementation status](docs/STATUS.md); the historical [M0a notes](docs/RECORDS-PIPELINE.md) keep commands,
import provenance, limitations, and the original M0b-M5 plan. Run the suite with
`python3 -B -m unittest discover -v`. This tested offline slice does not mean the
complete campaign platform, automatic intake, or a live deployment is ready.
