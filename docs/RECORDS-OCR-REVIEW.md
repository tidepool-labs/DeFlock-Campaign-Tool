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
`AGE-2698`: 15 pages of the two SLO County ENC20250333 permit PDFs; scope
`AGE-2698-PASO`: the 73 Paso Robles PD 26-310 pages, G 12-10: "Yes: the same
model check for the 73 Paso Robles pages too"; scope `AGE-893-SCANS`: 347
scanned pages of five released documents, G 12-21: "SCANS YES", check only, no
model correction; scope `AGE-893-PAGES`: 222 held pages of released documents
from four agencies, G 12-26: "Yes, check the pages", with model correction of
the doubtful ones; pages pinned for correction are listed first so the console
list's cap never hides them) may be model-checked; any other
OCR queue needs G's separate OK and its own pin.
`python3 -m campaign_tool.records.ocr_model_check prepare` renders each waiting
page (`pdftoppm`, 150 dpi) and writes its exported OCR text and `checks.json`
with image and text hashes (a pinned page already decided, or not yet in the
export's capped list, is listed as skipped). A vision model compares image and
text in both directions and records `MATCH` only when (1) every legible word
and number on the page appears in the text, so no legible line, word or number
is left out, and (2) every word and number in the text agrees with the image
letter for letter and digit for digit (coordinates, case numbers, dates,
statute citations and addresses exact). Only whitespace, line breaks, the
order of running headers and footers, punctuation or quote style, lettering
inside logos, maps or graphics, and stray marks from table or drawing lines
may differ. A blank or photo page needs empty or noise-only text. OCR that
leaves out a legible word, number or line is `DOUBT` even when everything it
does contain agrees; anything else is `DOUBT` too, with a one-line reason,
and G gets that page's image and text side by side.
`record --apply` journals `ocr_confirm` for MATCH pages only, as actor
`model:<model>/<scope>` (refused if the page, its text, the text file or
image the model was shown changed; malformed checks are refused whole before
any journal line);
`decisions-apply` marks them `confirmed` with the label `model-checked-g1210`,
never a person's label, and refuses a model reject or any page outside the pin.

**Model-corrected pages (AGE-2758, G 12-10: "Let the model correct the scanned
text from the page image; a second model double-checks; recorded as
model-corrected with your OK").** Same pinned pages, same 150 dpi images. For
each `DOUBT` page, model A writes `<stem>.corrected.txt` next to its image: every
legible word and number on the page, tables as rows, nothing added.
`ocr_model_check correct --checks DIR/checks.json --model A --session S1` binds
those files into `DIR/corrections.json`. A different model in a different session
compares each corrected text with the image under the MATCH rule above, and
`verify --corrections DIR/corrections.json --verdicts V.json --model B
--session S2` binds its verdicts. A verifier with the corrector's model or
session is refused here, again at `record-corrections`, and at apply.
`record-corrections` (a dry run unless `--apply`) journals `ocr_correct` only
for verified `MATCH` pages, as actor `model:<A>/<scope>`. It refuses a page whose
image, OCR text, text file or corrected file changed. A `DOUBT` after correction
is listed with its image and corrected file, for G to see alone.
`decisions-apply` writes one line to `ocr-review-v1/corrections.jsonl`, its own
hash-chained file, bound to the page like a review. The OCR text, the ledger
and `reviews.jsonl` are never changed. The page then counts as usable
(`model_corrected`), and the analysis export reads the corrected text for that
page instead of its OCR. The console page shows "Model-corrected (G-authorized
12-10)", the corrected text, both models, and the original OCR text, kept
unchanged. A damaged corrections file fails closed like a broken review chain.
The cited-page view (`/page`) and the document page show the same page as
model-corrected, with the corrected text and hash the analysis reads. A
correction that no longer binds (the page's confidence or derivative changed)
counts as a decision: the page reverts to its OCR text and state, and the
analysis export refuses the record (`TEXT_NOT_READY`) even when an older manifest
says `text_reviewed`, and even when the new confidence is 80 or more (it never
falls back to the new OCR text with a flag).
An engine without this code ignores the file, so the page stays held.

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
does not make the text confirmed. A PDF page with its own text carries the same mark and
waits here too. A waiting record of which OCR read no page keeps the state name
`ocr_unreviewed` (saved reports know seven names), but `text-state.json` gives it
`own_text: true` and the words "Text came from the file itself ...", which /documents,
/document and a new Flock report follow.
Under-80 or confidence-less text is still gated only
by this queue and the existing `needs_visual_review` flag. This unit does not enable
vision, perform OCR, choose human samples, authorize live runs, or send/publish
anything. Development and acceptance use synthetic ledgers only; existing
live-run, acquisition, canonical-store, queue and publication holds remain.

**Console page (OCR-REVIEW-ROUTE-1).** The admin console's `/ocr-review` lists the pages awaiting a person (source item, confidence, OCR text from `console-model/ocr-pages.json`) and confirms or rejects ONE page; the decision is journaled like the console's other decisions (refused without a pinned export and journal) and `records decisions-apply` hands it to `mark` with the fixed label `console-reviewer`: it publishes and sends nothing, and only G or a person G names may use it.

**Cited-by order (DF2307-06).** On that page each row and the page view show `cited by N`: the statements in the same run's `agency-factsheets.json` plus the document proposals in its `outcomes/gap-proposals.json` that cite that page (a proposal is counted once; ledger-only proposals cite no page). Pending pages are listed most-cited first, then lower OCR confidence (not recorded last), then hash and page. Counts are read once per request, read-only, from the pinned export; if any source cannot be read and checked (missing, unreadable, oversize, symlinked, malformed, other run or unresolved), every row shows `cited by: unknown` and the list keeps the old hash-and-page order. Unknown is never zero. This only orders the list; Confirm, Reject and their journal entries are unchanged.
