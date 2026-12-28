# Genuine standalone document drop

The local intake route accepts PDF, XLSX and CSV. It does not wrap
standalone documents in email or infer agency, request, acquisition date, or
portal provenance from filenames.

## Fixed contract

Create an owner-only flat document directory: directory mode 0700, regular
single-link files mode 0600, owned by the worker. The bytes must match the
selected format. A drop can contain up to 200 files and 256 MiB in total.
PDF and XLSX files can be up to 64 MiB each. The originals are never modified.

CSV input is limited to 2 MiB of UTF-8 with optional BOM, no NULs, a header
of 2–128 distinct nonblank names (up to 1,024 characters each, compared
without surrounding whitespace or case), and 1–50,000 equal-width data
rows. Allow up to 250,000 data cells of at most 65,536 characters each.
The reader handles quoted commas and newlines. It never runs a formula.
Treat the preserved bytes as untrusted, including in a spreadsheet viewer.

Generate the bounded hash manifest with:

~~~sh
python3 -m campaign_tool.records document-manifest --documents /private/drop
~~~

To attribute a release to another requester, put an optional `public-releases.json`
in the drop **before** generating the manifest. Use mode 0600 and map exact
document filenames to their verified public release details, for example:

```json
{"sample.pdf":{"agency_id":"example-police","source_url":"https://records.example.org/releases/42","released_on":"2026-10-13"}}
```

Use the campaign's agency ID, a stable public source URL (not a signed download
link), and the release date as `YYYY-MM-DD`. Each declaration is hashed as part
of its document's manifest entry and retained in private acquisition evidence.
The tool neither fetches nor publishes the URL. It never infers a request from
the declaration; typed joins and approved message links retain their attribution.

### One reviewed group from outside the campaign

Use a fresh drop for each group. Prepare one private manifest of sorted
`name`, `bytes`, `sha256`, `public_release` entries. For each document,
put its declaration in `public-releases.json` under its exact filename.

```json
{"one.csv":{"agency_id":"north-office","source_url":"https://records.example.org/42","released_on":"2026-10-13","external":{"requester_ref":"reader-7","reading_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}}}
```

The reviewer checks each responding office against the source catalog,
the public HTTPS request address, the actual release date and the private
requester reference. Keep the identity evidence and checked reading in
private storage. Bind the reading to the exact original, agency and request.
Hold missing or disputed evidence. Use the SHA-256 of the reading as
`reading_sha256`. The engine verifies a pinned group and its files. It
cannot infer the correct office or verify the content of a reading from
its digest. Use only the independently reviewed manifest digest for import.

Every file in this group needs an external declaration. The importer refuses
conflicting owners of one request, campaign agency IDs, repeated bytes in
the group and any already registered original before starting the group.
After a partial result, reconcile every receipt before planning a fresh group.
Keep a verified, quiescent preimage for recovery under the writer lease.

The records run preserves and extracts the files as usual. Read back
`external_releases` in the received inventory and in the retained private
`analysis-ready.json`, joining the original, office, manifest and reading
digests. Check the text state separately. The reading references stay out
of local requests, letter proposals, local counts and the model input
queue. Repeating those bytes in an ordinary drop, with or without another
declaration, preserves the source history without adding a campaign item.
A reading reference grants no OCR, finding or publication approval.
The Documents page groups these releases by office. A later mail attachment
with the same bytes still goes through normal mail review.

Then import the drop. It must be mounted read-only:

~~~sh
python3 -m campaign_tool.records document-import --root PROJECT/processing-v1 --documents /private/drop --document-manifest-sha256 MANIFEST --json
~~~

No record content selects arguments, adapters, or callbacks. A writable input, mutated bytes, wrong owner, symlink, hardlink,
missing file, over-limit input or inconsistent manifest is rejected. The import stops at the first fault and starts no other
stage; the daily run extracts what was saved.

A document on the quarantine list, by its hash or by its exact path in the drop, is refused before anything is written, also
one that was saved earlier. `cursor_next` in the report is its place in the list, counted from 0. Take it out of the drop and make a new manifest.

## Preservation and limits

Actual standalone bytes are sealed into the shared content-addressed store.
A captured local acquisition receipt binds source path, manifest, file identity,
hash, byte count and verified format. The canonical occurrence kind is local;
no mail message or fabricated parent is registered. The trusted preservation
adapter verifies every mail, attachment and local occurrence, including
shared-byte originals acquired through more than one route.

A legacy import may have declared the same bytes without keeping a copy (role and
scope `unresolved`, no storage path, no accepted stage). A drop of exactly those
bytes adds one receipt-bound `original_resolutions` row; the imported original
and its declared occurrences stay unchanged. Any other mismatch in size, scope
or storage path still refuses with `canonical_original_binding_conflict`.

Progress is bound to the unchanged manifest, account and exact input root. A
changed manifest starts a new sweep. Failed attempts do not advance progress. Malformed formats
retain their exact CAS bytes but do not receive successful canonical
preservation. Extraction dispatch processes PDF pages, XLSX sheets and CSV records.
Image-only PDF pages need the already configured local OCR runtime; missing OCR
or partial coverage remains a gap. This does not resolve standalone image
support or establish whole-format-corpus acceptance.

Substantive independent source review remains queued. Deterministic extraction
and detectors are not a full review, human approval or legal certification.
Document mode does not configure models, providers, spending or credentials.

## Evidence boundary

The tests use generated documents and fake read-only mount observations. They
exercise genuine CLI intake and canonical registration, not a prepopulated
ledger. Passing synthetic tests do not prove
actual host mount ownership, installed OCR availability, real document
provenance or integrated scheduled-job operation.
