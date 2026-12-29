# Instagram review cards (offline)

This command posts nothing. A draft is not approval to use it.

Run `python3 -m campaign_tool social-instagram --directory CAMPAIGN --input REVIEWED.json --batch first-review`.
Open `kit/instagram/first-review/index.html` under the campaign directory to review the
1080 × 1350 feed and 1080 × 1920 Story SVGs alongside their plain-text captions. This command
reads only the supplied local input; it does not monitor sources, access the records store, connect
an account, or upload anything. Re-run with a new batch name to keep edits. If a write fails, do not
use the incomplete folder (no `index.html`); keep it and use a new batch name.

Every card has one look, taken from the DeFlock SLO website: dark green ground, IBM Plex Sans (bundled, SIL Open Font
License in `campaign_tool/assets/`), the logo, the brand name and the web address at the foot.

Input is one JSON object with `brand` (the name on the card, up to 20 characters), `site` (the web address on the
card, such as `example.org/proof`, up to 30) and `drafts` (1–20
objects). Each draft has a unique lowercase `id`, a `kind`, and `public_reviewed: true`.
Set that flag only after checking the exact words against the public source and removing plates,
personal data and private/request-status details. It is an editor's attestation, not platform approval.

| `kind` | Other required fields |
| --- | --- |
| `stat` | `label` (who or what rule, e.g. `California law`), `lead` (one sentence above the number), `value` (one aggregate, e.g. `42%`, `30 days` or `82 of 94`), `context` (the sentence under it: what was counted and where), `source`, `source_date`, `url`; optional `note` and `credit` (caption only, e.g. a data licence) |
| `news` | `items`: 1–3 objects, each with `summary` (one neutral sentence), `source`, `source_date`, `url` |
| `council` | `meeting`, `status` (`scheduled`), `item`, `starts_at`, `how_to_comment`, `comment_deadline`, `source`, `source_date`, `url` (official agenda) |

`lead` and `context` may mark bold words as `**why**`. A number card carries no source line: the caption names the
source and links it. A Story has no caption, so a number Story is drawn only when `url` is the address on the card
(`site`, with or without a plain `#part` anchor, and no `?` query or `#/` route); that page must name the source and
any licence credit. Otherwise only the feed image is drawn and the preview says so. News and council cards name a source under each item.
Text that would not fit on a card, or uses characters the bundled font lacks, is refused: shorten or reword it.
The Morro Bay vendor and legal-claim checks read the whole caption, including `note`, `credit` and hashtags.

Use source names, ISO dates (`YYYY-MM-DD`), and stable public HTTPS links. Only a numeric `DocumentId`
or `ItemId` query, or an eScribe `Meeting.aspx?Id=…` agenda link, is accepted; do not use signed, private or expiring links.
Use ISO timestamps with explicit offsets for meetings and comment deadlines; cards show them in Pacific time. Do not guess a deadline;
leave out the alert until a source confirms it. A dated source does not certify
freshness: before any use, recheck that news is recent, the agenda is current, and statistics describe
the period and population in the source rather than implying misconduct or a current count.
Keep the review batch private. The preview page says the cards are not posted.

Add `--png` to also draw each card as a PNG (1080 × 1350 feed, 1080 × 1920 Story)
for a person to post by hand after approving that exact card and caption. It needs Google Chrome or
Chromium installed locally; if a card cannot be drawn at the right size, no batch is written. Each draft also
has `ID.txt` (caption with source links) and `ID-alt.txt` (alt text). An optional top-level `hashtags` list
(up to 10, such as `#ALPR`) is added to every caption. The command still posts nothing.
