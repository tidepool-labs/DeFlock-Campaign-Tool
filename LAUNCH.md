# Launch guide

How to run the DeFlock Campaign Tool today, what each path delivers, and what has to be true
before the project calls itself launched. Status as of 2026-09-30 (historical; current status: docs/STATUS.md): everything below runs
offline with synthetic data and passing tests; no campaign built from this
engine has been deployed to a real account yet. The SLO pilot still runs its own private code.

## What exists

| Path | What an organizer gets | Verified by |
| --- | --- | --- |
| Offline CLI (`python3 -m campaign_tool`) | `init` → `kit` (county or city → selected agencies, one drafted CPRA request per law-enforcement agency, governing bodies, law summary) → `build --check` (multi-page site with agency cards, map, findings, sources, meetings, Atom feed, strict CSP) → `backup`/`verify`/`restore` | 411 unittest cases, 18 node tests, CI on Python 3.11–3.13 |
| California law package (`jurisdictions/us-ca`) | CPRA deadlines (10 days + 14-day extension), Civ. Code §§ 1798.90.5–.55, Veh. Code § 2413, SB 54, AG bulletin 2023-DLE-06; 8 rules verified against leginfo text, 1 marked likely, 10 marked needs_attorney_review (author labels, not a review; `python3 -m campaign_tool law review-packet` builds the reviewer packet); status `draft` until a second reviewer signs | `tests/test_law.py`, `tests/test_law_review_packet.py`, `docs/LAW-PACKAGES.md` |
| Agency seed (`data/agencies/us-ca.json`) | 58 counties, 1,043 agencies (sheriff, board, DA, CHP per county; 329 police departments; 482 city councils). Custodian emails, portals and transparency slugs are `null` until an organizer verifies them | `tests/test_discovery.py` |
| Outbox (`campaign_tool/outbox.py`) | The only code that sends records requests: journal with idempotency keys, organizer approval and identity required, per-agency daily cap, fee cap, MuckRock 402 → blocked, ambiguous failures block resends. Newsletters are drafts only | `tests/test_outbox.py` |

## Try it in ten minutes (no accounts)

Guided alternative after cloning: `python3 -m campaign_tool setup --directory ../my-campaign` runs init → offline kit → build → doctor and lists drafts for review; nothing is sent or published.

```sh
git clone https://github.com/Grahammmm/DeFlock-Campaign-Tool.git && cd DeFlock-Campaign-Tool
python3 -m campaign_tool init --directory ../my-campaign --county "San Luis Obispo" --state CA --name "My Campaign"
python3 -m campaign_tool kit --directory ../my-campaign        # agencies + drafted requests, nothing sent
python3 -m campaign_tool doctor --directory ../my-campaign
python3 -m campaign_tool build --directory ../my-campaign --check
python3 -m http.server 8080 --bind 127.0.0.1 --directory ../my-campaign/public
```

Edit `../my-campaign/kit/agencies.json` to untick agencies; re-run `kit` and your edits persist.
`doctor --directory ../my-campaign --stale-days 90` adds `stale_inputs`: the meetings scan, map snapshot, agency
seed and law package sources dated more than 90 days ago, each with its refresh command. Undated inputs are
`unknown` and missing ones `absent`, never assumed fresh. A date after today is `future` (whatever the number of
days): it shows a negative `age_days` and a refresh text that begins "Check the source date and local clock; then",
because a wrong clock or a mistyped date is the likely cause. The generic "Refresh stale inputs" action and the
readiness `stale_inputs` count include these date anomalies. A `future` row is not a legal conclusion. It only
reads; nothing is refreshed.
With `--stale-days`, `stale_inputs` also names each dated object in the public `content/agencies.json` (never the
private `kit/agencies.json`) as `content/agencies.json:<agency_id>.<field>`: `alpr_policy`, `contract`,
`policy_check`, `contract_check`, `pre_implementation_meeting`, `sharing`, each `funding[i]` and only the newest
`transparency[i]` snapshot (zero-based stored index). Stale means `checked_on` is strictly more than N days before
today (exactly N is fresh); a later date is `future`; a present object without a valid `checked_on` is `unknown`.
An unreadable or malformed file is one `unknown` entry named `content/agencies.json`. The refresh is always
"recheck the source and update checked_on", done by an organizer; nothing is fetched or changed. Readiness counts
these entries inside `stale_inputs` and still lists none of them.
Each `reports[i]` check in a profile is named the same way (`content/agencies.json:<agency_id>.reports[i]`, aged by
its `checked_on`, not by the period it covers or `published_on`). Three more public files are aged the same way when
they exist, each row by its own `checked_on` and named by stored zero-based position: every official in
`content/officials.json` as `content/officials.json:bodies[B].officials[I]` ("re-check the official's page and update
checked_on"; build refuses an official checked more than 365 days ago), every schedule in
`content/body-schedules.json` as `content/body-schedules.json:schedules[I]` ("re-check the body's calendar page and
update checked_on") and every `public_copy` check in `content/sources.json` as `content/sources.json:[I].public_copy`
("re-download the public copy and run sources verify-copy"). A missing file adds nothing; an unreadable or malformed
one is a single `unknown` entry named after the file. Historical records (agency actions, statements, coverage and
elsewhere decisions) are left out on purpose: they describe what happened on a date, not a present fact to re-check.
Add `content/` (see `docs/SITE-CONTENT.md` and `examples/fictional-campaign/content/`) to turn
the starter into a real site.
`python3 -m campaign_tool content init --directory ../my-campaign` writes a minimal valid `content/`
with `[EDIT ME: ...]` placeholders to start from (it refuses an existing `content/`).

**Daily use:** `python3 -m campaign_tool today --directory ../my-campaign [--as-of YYYY-MM-DD] [--json]` prints one
ranked to-do list: written-comment deadlines in the next 7 days, past-due and due-today hand-sent requests, findings
ready or blocked, stale comment kits and contacts checked over 180 days ago, each with the command to run. A broken
input file becomes its own "fix <file>" item. It only reads; nothing is sent, filed or published. For the whole records-request routine in order (choose agencies, send by hand, record responses, follow up), see the [records-request organizer guide](docs/REQUESTS-GUIDE.md).

## Private readiness snapshot

`python3 -m campaign_tool readiness --directory ../my-campaign --campaign-id CAMPAIGN_ID --out snapshot.json`
projects one `doctor` report into `schemas/readiness-snapshot-v1.json`; it does not post or contact anything.
`--campaign-id` overrides the campaign config's `campaign_id`; if neither is present the command
refuses with `readiness_campaign_id_absent` and writes nothing. No ID is derived.
Counts replace private lists (including doctor's truncated-list remainder counts).
Pass `--contact-max-age-days N` (at least 1) and `--stale-days N` (1–3650) to
check contact and input ages using the same thresholds as `doctor`. These checks
are opt-in, as in `doctor`; without the corresponding flag, that count is 0
because the age check was not requested, not a claim that the data is fresh.
Every next-action sentence is checked using `tools/flock_privacy.py`'s shared patterns.
An unsafe sentence refuses the whole snapshot with its index and category, never its text.
Nothing is filtered, redacted or reworded: emitted actions are exactly doctor's sentences.
Over 40 actions or an action over 240 characters also refuses, without truncation or output.
This is private organizer metadata, not publication or substantive/legal acceptance.

## Gates before "launched"

| Gate | Status | What closes it |
| --- | --- | --- |
| Kit demo for three CA counties | Passed offline (SLO, Monterey, Santa Barbara resolve and draft) | — |
| Fresh account live in under one hour | Not run | Publish a generated site by hand with a throwaway hosting account and domain ([checklist](docs/CLOUDFLARE.md)), record timing and cost in this file |
| SLO cut over to the engine | Not started | Export the pilot's originals and ledger and import them into the engine; point the records mailbox at it; retire the old exporter after one clean week |
| Second organizer live, owner's in-chat review passed | Not started | Recruit from the DeFlock victories list or Rural Privacy Coalition; product review is the owner's in-chat review, not an independent security review (ROADMAP item 15 still open). Records items get the automated challenge pass described in docs/CONTRACTS.md |
| Law package `reviewed` | `draft` | A second reader checks each rule against the cited primary text and signs `reviewed_by` |

## Known gaps (also listed in README "Planned")

- OCR: `records run --ocr` uses local tesseract/pdftoppm per page and records a visual-review
  hold; without the tools an image-only page is held with an alert, never faked.
- `locate --online` (Census geocoder) and `tools/refresh_agency_seed_online.py` have not been
  exercised against the live services.
- Windows is unsupported for intake (POSIX-only sandboxing).

## Decisions recorded 2026-09-30

Keep the name DeFlock Campaign Tool; newsletter provider is Brevo; privacy tier default `redacted_cloud`
(records stay local, only redacted text reaches a model; known names go in the denylist
because regex redaction cannot catch every bare name) with `strict_local` as a switch; SLO
cuts over at the phase 2 gate;
independent review of records items is the automated challenge pass in `records run`
(deterministic source check plus a second model or declared fresh-context run) recorded on
the stage receipt; the owner's `records approve` is the final gate (decision 2026-10-01,
see docs/CONTRACTS.md "Independent review"). No outside human reviewer is required.
