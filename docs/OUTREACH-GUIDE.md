# Instagram review cards (offline)

This command posts nothing. A draft is not approval to use it.

Run `python3 -m campaign_tool social-instagram --directory CAMPAIGN --input REVIEWED.json --batch first-review`.
Open `kit/instagram/first-review/index.html` under the campaign directory to review the
1080 × 1350 feed and 1080 × 1920 Story SVGs alongside their plain-text captions. This command
reads only the supplied local input; it does not monitor sources, access the records store, connect
an account, or upload anything. Re-run with a new batch name to keep edits. If a write fails, do not
use the incomplete folder (no `index.html`); keep it and use a new batch name.

Input is one JSON object with `brand` (the campaign name on the card) and `drafts` (1–20
objects). Each draft has a unique lowercase `id`, a `kind`, and `public_reviewed: true`.
Set that flag only after checking the exact words against the public source and removing plates,
personal data and private/request-status details. It is an editor's attestation, not platform approval.

| `kind` | Other required fields |
| --- | --- |
| `stat` | `value` (one formatted aggregate, e.g. `42%` or `30 days`), `context` (what was counted, with geography/period/limits), `source`, `source_date`, `url` |
| `news` | `items`: 1–3 objects, each with `summary` (one neutral sentence), `source`, `source_date`, `url` |
| `council` | `meeting`, `status` (`scheduled`), `item`, `starts_at`, `how_to_comment`, `comment_deadline`, `source`, `source_date`, `url` (official agenda) |

Use source names, ISO dates (`YYYY-MM-DD`), and stable public HTTPS links. Only a numeric `DocumentId`
or `ItemId` query, or an eScribe `Meeting.aspx?Id=…` agenda link, is accepted; do not use signed, private or expiring links.
Use ISO timestamps with explicit offsets for meetings and comment deadlines; cards show them in Pacific time. Do not guess a deadline;
leave out the alert until a source confirms it. The card dates the source but does not certify
freshness: before any use, recheck that news is recent, the agenda is current, and statistics describe
the period and population in the source rather than implying misconduct or a current count.
Keep the review batch private. The SVGs are marked as drafts and are review images only.

Add `--png` to also draw each card as a 1080 × 1350 feed PNG and a 1080 × 1920 Story PNG, without the draft
mark, for a person to post by hand after approving that exact card and caption. It needs Google Chrome or
Chromium installed locally; if a card cannot be drawn at the right size, no batch is written. Each draft also
has `ID.txt` (caption with source links) and `ID-alt.txt` (alt text). An optional top-level `hashtags` list
(up to 10, such as `#ALPR`) is added to every caption. The command still posts nothing.
