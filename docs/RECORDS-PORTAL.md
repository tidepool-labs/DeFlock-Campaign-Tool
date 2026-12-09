# WP3 portal retrieval and WP1 enrollment candidate

This component has a durable queue, an optional stdlib HTTPS transport, and an
explicit canonical-ledger adapter. Tests use synthetic bytes and socket/DNS
fixtures. Live retrieval, activation and independent acceptance remain pending.
The canonical WP1 implementation is imported as a dependency, never copied here.

## Commands and opt-in

```sh
python3 -B -m campaign_tool.records.portal --root /private/portal inventory --input /private/notices.json
python3 -B -m campaign_tool.records.portal --root /private/portal status
python3 -B -m campaign_tool.records.portal --root /private/portal requeue --item <item-id> --generation <current>
python3 -B -m campaign_tool.records.portal --root /private/portal fetch
```

`requeue` re-arms ONE `blocked` item for the link it already stores, for example
after an engine fix changed how that link is fetched. It needs the item's current
generation (from status): the item gets a new generation, `pending`, tries 0 and an
`explicit_requeue` row in `portal_link_revisions`. Notices, attempts and versions are
unchanged; every approval, egress, redirect and content check runs again at the next
fetch. Any other state, a stale generation or an unknown item is refused unchanged.

Fetch defaults to inventory-only. A trusted runner can inject transport, egress
and ledger into `main()` or `fetch_queue()`. The standalone CLI can explicitly
select the prepared HTTPS transport:

```sh
python3 -B -m campaign_tool.records.portal --root /private/portal fetch \
  --apply --https-transport --approval-file /private/admin/approval.json \
  --egress-file /private/admin/egress.json
```

This is an integration command, not an instruction to activate or extend access.
The standalone CLI has no canonical ledger destination argument: the runner
constructs the explicit adapter. Without it, preserved bytes remain in the
sidecar's pending outbox. Top-level `records portal` dispatch remains an owning
integration change; no WP2 files are modified by this branch.

Inventory input is a private array of `host`, `request_id`, `item_id`, `url`,
`source_sha256` objects. The caller binds source hashes to preserved notices.
`inventory_notice()` recognizes `/documents/<item>` links in bounded plain/HTML
bodies with an explicitly supplied request ID and known hosts. Recognition grants
no download permission. Missing request identity must remain a caller gap.
Other portal URL schemes need separately tested provider adapters.

## Queue, attempts and versions

The stable identity is `(host, request_id, item_id)`. A changed signed URL updates
`last_url_private` and increments the generation of that same item. Duplicate
notices preserve hash relationships. Signed URLs, query strings, arbitrary
exception text and response Location values never enter status or attempt reports.

An owner-only directory contains SQLite, a nonblocking writer lock and SHA-256
originals. Attempts commit before transport begins. Evidence records host-only
redirect sequence, HTTP status, MIME type and observed byte count. Originals are
fsynced, linked without overwrite and verified before a version receipt commits.
Changed bytes link to the previous hash. Repeated current bytes create no new
version. Final objects are mode 0400; temporary files are removed on failure.
Schema version 1 is an unreleased candidate; existing production schemas are not
silently upgraded. Direct database writes are outside the supported API.

A crash after bytes but before a receipt retries against the same object and
checks its hash. A crash after canonical ledger commit but before outbox
acknowledgement repeats the same receipt. Interrupted exhausted attempts become
visible `retry_exhausted` blocks. Failed items do not halt unrelated retrievals.
Permanent failures need a refreshed link or an audited operator requeue of the
stored link (`requeue --item <id> --generation <current>`, below).

Default limits: 25 MiB body, 25 seconds total fetch budget, 3 redirects, 3 attempts,
30-second exponential retry backoff and 60 items per call. Settings have hard caps.
HTML MIME types and sniffed HTML/form/input/script content, expired/denied links,
invalid lengths, encoded bodies, unexpected PDF signature, unsafe URLs and
unapproved redirects fail visibly without a document receipt. Conservative HTML
sniffing may block legitimate files containing code; a reviewed format-specific
adapter is needed to resolve those cases.

ZIP handoff inspects metadata without extracting. Limits cover 1,000 members,
100 MiB declared expansion, 100:1 compression ratio, traversal, symlinks and
encryption. The extraction sandbox must independently enforce streamed expansion,
nesting, CRC and time/memory limits; preserving a ZIP is not extraction completion.

## Separate approval and egress policies

Both policy readers require bounded JSON, root ownership, regular non-symlink
files, no group/world write, and an admin-owned non-writable immediate parent.
Opening uses nonblocking mode so a misconfigured FIFO cannot stall the reader.
Policies have version 1, `enabled: true`, and a future timezone-aware
`expires_utc`. Files are checked for change during reading.

Retrieval approval uses purpose `portal-document-retrieval`, `portal_hosts`,
`redirect_hosts` and `path_prefixes` for every allowed host. Prefixes end in `/`.
Egress approval uses a distinct purpose `independent-portal-egress` and an explicit
`hosts` list. Existing deployment-specific policy formats are not rewritten by
this code. Any conversion/provisioning needs a separate reviewed admin change.
An egress file records a grant; it cannot override a browser/tool denial or a
network restriction. Activation still requires an independently permitted path.

The one deployed format the engine reads as is: the root-owned allowlist of the
existing NextRequest coordinator (purpose `flock-nextrequest-portal-intake`,
`portal_hosts`, `redirect_hosts`, optional identical `approved_*` mirrors and
`expires_at`; no `version`, no `path_prefixes`). It is mapped read-only to the
same hosts with the coordinator's own path scopes made explicit: `/documents/`
on each portal host and `/<portal slug>/` (first host label) on each redirect
host. Unknown keys, disagreeing mirrors, duplicate hosts or a host in both lists
are refused (`approval_invalid`); ownership, expiry and change checks are the
same as for version 1. The file is never edited and no host is added.

Every request and redirect rechecks both gates. The engine also accepts an
independent `egress(url)` checker. Fixture callbacks returning True are used only
in synthetic tests. No raw record can select a policy, callable or transport.

## Prepared production HTTPS transport

`StdlibHTTPS` is disabled unless `apply=True`; the CLI additionally requires
`--https-transport`. It ignores ambient proxy settings and credentials. HTTPS and
port 443 only; user information, fragments and control characters are refused.

DNS runs in a killable child process with a deadline. The complete response must
contain only approved public-address classes; any private, loopback, link-local,
reserved, multicast, mapped or transition/NAT64 address rejects the response.
The TCP connection uses an already validated numeric IP, checks the connected
peer, and verifies TLS using the original hostname and the standard trust store.
There is no second hostname lookup at connect time. Each redirected hostname goes
through the same process; no HTTP library follows redirects automatically.

The original total deadline bounds DNS, connection, TLS, headers and body. A
socket reader reapplies the remaining deadline on every receive, including slow
header/body reads. HTTP body bytes are streamed in bounded chunks with size caps;
ambiguous Content-Length/Transfer-Encoding and duplicate sensitive headers fail.
The resolver's terminated child has a bounded cleanup allowance of one second.
Tests substitute resolver, connector and socket fixtures, and forbid real socket
creation and DNS calls. These tests do not establish live certificate, network,
DNS-provider or service availability. Independent security review and controlled
permitted retrieval are required before operational claims.

## Explicit WP1 outbox adapter

`WP1LedgerAdapter(queue=..., database=..., cas_root=...)` imports the installed
`campaign_tool.records.ledger.store` and uses its checked database context/schema.
The source overlay environment variable exists only in integration tests. This
branch contains no WP1 migration or store copy.

Before enrollment it verifies the original's CAS path, bytes, size and SHA-256;
receipt ID; portal identity; generation; source-notice hash references; and exact
successful attempt evidence. It copies bytes into the configured canonical CAS
with no overwrite and checks that copy. In one transaction it enrolls the
canonical original, portal occurrence, portal item, delivery run and all seven
pending stage slots. The first run summary and occurrence retain frozen receipt
provenance. Replays reject changed run/occurrence/portal bindings and corrupt CAS.
Changed content creates a versioned original/occurrence; older receipt replay
cannot roll back the current portal item. Same bytes for two requests retain
separate occurrences and one original. History examination is capped at 10,000
versions per item. Unsupported/conflicting existing storage bindings are explicit
errors; immutable prior originals are never silently patched. One exception adds
no binding: a resolved original of the same length whose own stored copy (another
route, e.g. a retained legacy capture) verifies to the same SHA-256 gets only the
portal occurrence and portal item; its row, copy and stage owners stay unchanged,
and the portal preserver does not claim it.

`pending_card_inputs()` exposes enrolled originals awaiting catalog. It does not
claim to have generated catalog summaries or board cards. `preserve`, `extract`,
`catalog`, `detect`, `review`, `compare` and `privacy` all remain pending for a new
original. `validate_and_promote()` refuses until a separate trusted portal stage
adapter is configured. No existing completed stage is reopened or overwritten.
Notice hashes are retained references; a mail occurrence ID is left null until a
trusted source relationship is available. Agency and title remain unknown.

## WP2 runner boundary

`PortalRunnerBridge.run(apply=...)` delegates retrieval and canonical enrollment,
then returns pending card inputs and explicit zero stage promotions. It conforms
to the separation in WP2's runner contract: byte enrollment is distinct from
`LedgerBackend.validate_and_promote(StageReceipt, run_identity)`. It does not
impersonate a mail UID checkpoint or claim canonical stage acceptance.
`canonical_integration_verified=false` and `pipeline_complete=false` remain until
the owning runner integrates the trusted stage registry, run/runtime identity,
leases and actual acceptance checks. Queue and runner locks must have a consistent
acquisition order; the sidecar adapter is called while the queue writer lock is
held. New originals and pending work can be resumed after interruption.

## Tests and remaining handoff

```sh
python3 -B -m unittest tests.test_records_portal tests.test_records_portal_https -v
RECORDS_WP1_SOURCE_ROOT=/trusted/engine-candidate python3 -B -m unittest tests.test_records_portal_wp1 -v
```

The optional overlay exercises the actual WP1 candidate on temporary synthetic
ledgers. On a checkout without WP1, these tests explicitly skip; they must pass
with the intended integrated version before merge/deployment. The parent should
review this branch and the exact WP1 dependency hashes in the private test receipt.

Remaining: independent review, canonical trusted preservation-stage adapter,
source-notice binding, WP2 scheduling/lease/runtime wiring, provider-specific
notice discovery, exact admin policy compatibility and controlled authorized
network acceptance. No real portal requests, host permission changes, package
installs, schedules, commits, pushes or deployments were performed for this work.

## Queue/notice review repairs

Notice replay is idempotent even after a newer notice supplied another signed URL.
An already seen source hash cannot reset the current URL, generation, retry budget
or current document merely by being ingested again. A trusted caller can explicitly
refresh with `queue.inventory(..., refresh=True, expected_generation=<current>)`.
Missing/stale generations fail. Notice JSON cannot opt into this authority.
A new source hash may activate only a previously unknown URL by default. Forwarding
a known noncurrent URL in a new message preserves that notice and URL-hash relation
without reactivating it. Reactivation requires explicit refresh plus the current
generation. Unknown new URLs remain retrieval observations, not proof of agency
event order, response date or authoritative revision age.
`current_sha256` means most recently retrieved bytes, not newest agency-authored text.

Private `portal_notice_links` retains source-to-URL-hash observations, including
nonactivated alternatives. `portal_link_revisions` retains each activated generation,
its source hash, old/new URL hashes and initial/new-notice/explicit-refresh/explicit-requeue reason.
Existing candidate rows lacking this added history are not backfilled with invented
provenance. Old receipts remain unchanged; notice hashes remain references pending
trusted mail-source binding. Root schema remains unreleased candidate version 1;
these additive sidecar tables do not imply production migration approval.

Notice parsing combines decoded anchor attributes and visible text nodes, with
URL deduplication. Source-hash and request validation happens before parsing.
Malformed URL data is skipped; queue contention, storage and identity failures are
not silently converted to an empty successful result. Callers must not checkpoint a
notice whose inventory operation failed; safe replay preserves earlier successes.

Outbox delivery returns attempted/delivered/failed counts, bounded receipt-specific
failures and a configured flag. Each failed or successful attempt is durable in
`portal_delivery_attempts`; generic exception text and signed URLs are never saved.
Unattempted entries precede retries, then retries rotate oldest-first. A poison item
cannot starve unrelated items even with a batch limit of one. Failed entries stay
pending, and active failures appear in private status. Successful retry clears the
active gap without deleting its history. Failure to persist sidecar evidence raises
an operational error rather than claiming a recorded failure. Fetch and the local
runner bridge use actual delivery counts and leave every newly enrolled stage pending.

## Offline pointer reconciliation report

Both inputs and the output must have no symlink in any path component,
including ancestor directories. Absolute paths are walked from `/`; relative
paths are walked from the process cwd (trusted as resolved by the kernel).
`..` components and empty final names are refused, not normalized or resolved.
Unsafe inputs return `input_unreadable`; unsafe outputs return `output_not_created`.
These are the existing fixed codes; refusal never chooses a fallback path.
The output parent must already exist and is synced using the walked descriptor.

`tools/portal_reconcile.py` is a read-only, counts-only report. It compares a
mail-derived pointer set (`portal-pointer-observations/v1`: host class, URL
SHA-256, optional host, request id, item id or path) with a queue export
(`portal-queue-export/v1`: host, request id, item id, state, optional
`has_version` and reason code):

```sh
python3 -B tools/portal_reconcile.py --observations /private/run/pointers.json \
  --queue-export /private/run/queue-export.json --output /private/run/portal-reconcile.json
```

Each unique URL is assigned exactly one class: `fetched` (a version receipt exists),
`queued`, `failed` (blocked; reason codes counted from a fixed vocabulary of engine
codes, anything else as `unrecognized_reason`), `unproven` (host policy unknown, no
item id, not in queue, or ambiguous queue identity), `held_policy` (host class
outside the allowlist or `allowlisted: false`), `held_redirect` or
`missing_request_identity`. Held classes are decided before any queue lookup, so
they are never reported as fetched. Items are parsed
with the same `/documents/<item>` pattern as `inventory_notice()`. Malformed rows
(including wrong JSON types) and conflicting duplicates are counted by fixed reason
codes and never abort the report.

Producer obligation: each observation's `allowlisted` value must come from a
custodian-supplied, offline classification of that row's host against the
root-owned portal allowlist. The tool never reads or changes the allowlist. A
missing or null `allowlisted` means host policy is unknown: the URL is counted as
`unproven` (`host_policy_unknown`) and is never reported as fetched, queued or
failed. A NextRequest host class or a matching queue row is not allowlist proof.

The output never
includes URLs, paths, hosts, identifiers, filenames, subjects or addresses, and
identical inputs give byte-identical output. Errors, including argument errors,
are a single fixed JSON code on stderr (`usage_invalid`, `input_*`,
`output_not_created`, `internal_error`) and never echo arguments or input text. The report opens no queue store,
allowlist, ledger, mailbox or network connection. The counts it produces still
need review and are not acceptance.

## Malformed and over-nested policy or notice JSON

Input nested so deeply that the standard JSON decoder is exhausted is treated as
malformed input, using the existing refusal codes: `approval_invalid` for the
approval policy, `egress_policy_missing_or_invalid` for the egress policy, and the
usual `portal_operation_failed` JSON with exit 2 for `inventory` and `intake`
input. Nothing is authorized or fetched because of a parse error. The byte-size
caps are not a complete memory or time sandbox.
