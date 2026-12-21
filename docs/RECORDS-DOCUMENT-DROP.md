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
python3 -m campaign_tool.records.container_host document-manifest --documents /private/drop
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

The host profile uses exactly one input selector. Legacy mailbox profiles stay
unchanged. Document profiles replace mail_config with input_mode "documents",
documents (the exact container path), and document_manifest_sha256. They require
network mode none and an exact read-only input mount, not an arbitrary read-only
ancestor. Deepest effective coverage, worker ownership, stable source identity
and competing source aliases remain fail-closed. No mailbox configuration or
secret mount is required by document mode. Existing release, job, cancellation,
CID and private receipt guards are unchanged.

The fixed inner command is:

~~~sh
python3 -m campaign_tool.records run --root /private/records --documents /private/drop --document-manifest-sha256 MANIFEST --unattended --max-originals-per-run 200 --ocr --json
~~~

The CLI requires the document path and manifest together and rejects combining
them with inbox or mailbox intake. No record content selects arguments, adapters,
or callbacks. A writable input, mutated bytes, wrong owner, symlink, hardlink,
missing file, over-limit input or inconsistent manifest is rejected.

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

Per-run intake attempt and time budgets include failures and replays. Durable
progress is bound to the unchanged manifest, account and exact input root. A
capped run resumes at the next verified entry rather than charging the first
sorted replay forever. A changed manifest starts a new sweep. Failed attempts
do not advance progress or clear existing safety holds. Malformed formats
retain their exact CAS bytes but do not receive successful canonical
preservation. Extraction dispatch processes PDF pages, XLSX sheets and CSV records.
Image-only PDF pages need the already configured local OCR runtime; missing OCR
or partial coverage remains a gap. This does not resolve standalone image
support or establish whole-format-corpus acceptance.

Substantive independent source review remains queued. Deterministic extraction
and detectors are not a full review, human approval or legal certification.
Document mode does not configure models, providers, spending or credentials.

## Evidence boundary

The new tests use generated documents, fake read-only mount observations and a
captured worker exec command. They exercise genuine CLI intake and canonical
registration, not a prepopulated ledger. Passing synthetic tests do not prove
actual host mount ownership, installed OCR availability, real document
provenance, image readiness or integrated scheduled-job operation. No live
document processing or host launch is authorized by this source change.
