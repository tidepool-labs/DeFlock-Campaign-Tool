# Private OCR human-review queue (D-D)

Vision remains off. OCR confidence at least 80 permits **read-with-flag** and
places the page on a human spot-check queue. Below 80, or with no confidence,
the page is held until a human confirms it. Rejection disallows use at any
confidence. G chooses the reviewer and sample size; software does not.

Only **G or a person G names** may record a real review decision. No model,
builder or automated reviewer may mark real pages, except the pages G pinned
for a model check below. A role label is not proof of authorization, and
machine-valid output is not semantic acceptance.

**Model-checked pages (AGE-2698, G 12-10: "let a model check the pages; it
confirms only clear matches and sends me any doubtful page").** Only the pages
pinned in `ocr_review.MODEL_CHECK_SCOPES` by a reviewed change (scope
`AGE-2698`: 15 pages of the two SLO County ENC20250333 permit PDFs) may be
model-checked; any other OCR queue needs G's separate OK and its own pin.
`python3 -m campaign_tool.records.ocr_model_check prepare` renders each page
(`pdftoppm`, 150 dpi) and writes its exported OCR text and `checks.json` with
image and text hashes. A vision model compares image and text and records
`MATCH` only when every legible word and number in the text agrees with the
image (coordinates, case numbers and addresses exact; only whitespace,
punctuation style and stray marks from lines or graphics may differ) and a
blank or photo page has empty or noise-only text; anything else is `DOUBT`
with a one-line reason, and G gets that page's image and text side by side.
`record --apply` journals `ocr_confirm` for MATCH pages only, as actor
`model:<model>/AGE-2698` (refused if the page, its text or its image changed);
`decisions-apply` marks them `confirmed` with the label `model-checked-g1210`,
never a person's label, and refuses a model reject or any page outside the pin.

## Commands (authorized private project only)

```sh
python3 -m campaign_tool.records.ocr_review export --project /private/project --out /private/ocr-queue.json
python3 -m campaign_tool.records.ocr_review mark --project /private/project --original-sha256 SHA256 --page 3 --decision confirmed --reviewer-label human-reviewer
```

Replace `SHA256` with the original's full lowercase SHA-256. Decisions are
`confirmed` or `rejected`. Labels match `^[a-z][a-z0-9_-]{0,31}$`: use a role,
not a person's name. A mark must name an exact pending page. Repeating it is
refused without appending. A changed derivative hash or confidence invalidates
the earlier review and requeues the page.

Export creates a new file (0600); it refuses to overwrite any existing file or
write inside `processing-v1` or `ocr-review-v1`. Its `ocr-review-queue-v1` JSON
contains pending rows sorted by original hash and page number, each with only
`original_sha256`, `page_no` and `bucket` (`spot_check` or `hold`). Counts are
`pending_spot_check`, `pending_hold`, `reviewed_confirmed`, `reviewed_rejected`,
for current review-required page bindings. No text, filename, path or confidence
value appears in the export. Keep it private; this is not a publication command.

Marks append canonical JSON lines to `ocr-review-v1/reviews.jsonl` (0700 directory,
0600 file), locked across cooperating writers, with `O_APPEND` and fsync. Each
record binds original hash, page number, confidence and derivative hash, plus
schema, decision, reviewer role, UTC timestamp and previous-line SHA-256.
**The review file contains no OCR text, document text, paths or filenames.**
Do not include a name in a reviewer label. Existing nonprivate review directories
or unsafe review files are refused, not repaired.

Every read checks the canonical hash chain. Middle-line editing or deletion
refuses export, marking, use-policy checks and extraction counting with
`ocr_review_chain_broken`. This chain is not an authenticated signature or an
external audit anchor: it cannot detect a complete rewrite or suffix truncation.
Preserve private backups under the existing operational policy.

## Read-only boundary and limitations

All ledger reads use the existing read-only snapshot. Neither command writes
`processing-v1/*`, `page_state`, the canonical ledger, or OCR/vision receipts.
After extraction, `review_required` counts pending page bindings; busy or
unreadable snapshots leave that count absent without changing the extraction
outcome. A broken review chain instead refuses the count visibly.

`page_use_allowed` is the admitted page policy and the analysis lane now calls it
(DF2007-07): a confirmed page is used, a rejected page never, an unreviewed page at
confidence 80 or more is `read_with_flag`, and anything else (under 80, or no
confidence) waits for a person. A record whose OCR pages are all confirmed or
`read_with_flag`, with at least one of the latter, has text state `ocr_flagged`:
`analysis-export` exports it with `[[PAGE n FLAGGED]]` markers and a `page_flags`
column, so analysis may read it, but a finding that cites a flagged page stays held
(`EVIDENCE_PAGE_UNCONFIRMED`) until that page is confirmed here and the confirmation
travels in a later export and sync. A flag is not a review, publishes nothing and
does not make the text confirmed. Under-80 or confidence-less text is still gated only
by this queue and the existing `needs_visual_review` flag. This unit does not enable
vision, perform OCR, choose human samples, authorize live runs, or send/publish
anything. Development and acceptance use synthetic ledgers only; existing
live-run, acquisition, canonical-store, queue and publication holds remain.

**Console page (OCR-REVIEW-ROUTE-1).** The admin console's `/ocr-review` lists the pages awaiting a person (source item, confidence, OCR text from `console-model/ocr-pages.json`) and confirms or rejects ONE page; the decision is journaled like the console's other decisions (refused without a pinned export and journal) and `records decisions-apply` hands it to `mark` with the fixed label `console-reviewer`: it publishes and sends nothing, and only G or a person G names may use it.

**Cited-by order (DF2307-06).** On that page each row and the page view show `cited by N`: the statements in the same run's `agency-factsheets.json` plus the document proposals in its `outcomes/gap-proposals.json` that cite that page (a proposal is counted once; ledger-only proposals cite no page). Pending pages are listed most-cited first, then lower OCR confidence (not recorded last), then hash and page. Counts are read once per request, read-only, from the pinned export or the selected live run; if any source cannot be read and checked (missing, unreadable, oversize, symlinked, malformed, other run or unresolved), every row shows `cited by: unknown` and the list keeps the old hash-and-page order. Unknown is never zero. This only orders the list; Confirm, Reject and their journal entries are unchanged.
