# One mail receipt and its message

`campaign_tool/records/intake/mail_delta.py` reads an exporter's receipt, compares it with the message it describes and copies
the files into the private store. It writes no row and has no command: `records adopt-mail` and `ingest_inbox` save with
`Store` (`campaign_tool/records/original_store.py`), and the dry run of adopt-mail asks the same questions without writing.
It never opens a mailbox. A refusal is a fixed code, without headers, message text or paths.

## The receipt

A complete JSON receipt has `account_id`, `folder`, `uidvalidity`, `uid`, `bytes`, `original_eml` and `attachments`. `original_eml` needs `path`, `bytes` and lowercase `sha256`; each attachment needs those and a unique `part`. The top-level `bytes` must equal `original_eml.bytes`. Headers and narrative in it are ignored.

- Paths: relative ones lie beneath the mail root, absolute ones must stay within it. `..`, symlinked components, nonregular files, files that change while read, and wrong sizes or hashes are rejected.
- `part`: a JSON integer is a zero-based index over the full `enumerate(msg.walk())` order, containers included; it is not a leaf ordinal. A string is the full MIME locator (`1.2`) or a direct child of the root (`2`). A hash match at the wrong index or locator is rejected.
- Every attachable MIME part must be listed, and a body text cannot be listed. Decoded bytes must match.
- `original_filename` must equal the part's `get_filename()` (null for an unnamed part), `filename` must equal `safe_filename(original_filename)`: the last piece after `/` or `\`, every character outside `[A-Za-z0-9._-]` as `_`, no leading or trailing `.`, at most 100 characters, `attachment.bin` if nothing is left. `content_type` may be absent; if given it must match.
- Unnamed inline structured text (`text/calendar`, `text/csv`) and a second unnamed inline text under `multipart/mixed` fail closed; alternatives under `multipart/alternative` are accepted.

Limits: 1 MiB receipt, 64 MiB message, 128 MiB per attachment, 512 MiB in total, 100 attachments, 1,000 MIME parts.

## The files

The store must exist and be owner-only. The quarantine list (`scope_exclusions` in `intake.sqlite`) is asked first, by hash and by path, also when list and receipt name the path in different forms. Each file is copied to `blobs/.pending-*`, hashed and then sealed under its SHA-256. If a file or the binding is refused, the files that this try made are removed again, never one that was there before. A refusal after that (the header block, or a row in the ledger that differs) and a crash can leave sealed files and the receipt copy without a row; a crash also a `.pending-*` copy. Nothing sweeps them.

Tests: `python3 -B -m unittest tests.records.test_mail_delta tests.records.test_mail_related -v`

## Bounded multipart/related body roots

Related body selection follows [RFC 2387 sections 3.1-3.2](https://www.rfc-editor.org/rfc/rfc2387):
an explicit start must match exactly one immediate child's Content-ID; with no
start, the first child is the root. IDs are case-sensitive, angle-bracketed,
and compared without URI decoding or descendant searches. Duplicate child IDs,
multiple Content-ID headers, malformed IDs/start values, defective related
containers and an unmatched start fail closed with fixed codes. This bounded
adapter accepts simple IDs without embedded whitespace; more complex RFC822
ID syntax needs separate review. A supplied type must match the selected
root's media type (case-insensitively). Omitted type remains tolerated for
compatibility with exporters, although RFC 2387 requires it.

Only the selected root can inherit body permission. That permission follows
the entire ancestry: alternatives may share it, mixed permits only its first
child, and related permits only its selected child. Wrapping a non-body text
part in another related/alternative container does not make it a body.
Unnamed inline text outside that path still fails closed, as does structured
inline text such as CSV/calendar. Named or explicitly attached text remains an
attachment, even at the selected root; related handling is not a blanket
Content-Disposition exemption.

Inline named images and every other attachable leaf must still appear in the
receipt and bind by exact walk index or MIME locator, decoded byte hash/size,
original/export filename and content type. Neither traversal order nor edge
and occurrence locator formats change. Missing attachments, wrong indices,
and same bytes at different locators retain the existing safeguards and replay
contract. The existing part budget also bounds pending children.

Nested unnamed message/rfc822 remains unsupported_rfc822_part in a
plain receipt. The extended receipts carry nested mail
([RECORDS-RFC822-INTEGRATION.md](RECORDS-RFC822-INTEGRATION.md)).

## Headers and containers

Before any MIME node supplies media-type classification or body permission,
its Content-Type must be absent or exactly one defect-free parsed header.
Duplicate headers (even equal values), invalid media types and defective
parameters reject with invalid_mime_content_type. The selected related root is
validated before comparing an explicit related type. An absent Content-Type
continues the existing MIME default (normally text/plain); absence is not
treated as a malformed supplied value.

A named or explicitly attached multipart entity rejects with
unsupported_attached_multipart_part before traversal. This applies to selected
roots, outer containers and non-root resources, including names from
Content-Type. The binding cannot name that container's exact original bytes
as an attachment, so it never silently descends and loses the original's
identity. Supporting such containers requires separately reviewed exact-byte
binding semantics, not a body exemption.

Multipart Content-Disposition must be absent or a single defect-free header
(invalid_multipart_disposition otherwise). An unnamed inline container remains
a valid body container. Declared multipart bodies with broken structure reject
with invalid_mime_container. Named/attached nonmultipart leaves retain exact
receipt binding. Ordinary related body controls, part limits and unsupported
nested message/rfc822 behavior remain in place.

## Leaf disposition

Every nonmultipart leaf must also have an absent or single defect-free
Content-Disposition header before payload/body/attachment classification.
Duplicate headers (including identical inline values) and malformed supplied
values reject with invalid_leaf_disposition, even when one interpretation would
be a selected body root. Multipart checks and their existing codes are unchanged.
Valid single inline bodies and explicit unnamed leaf attachments remain supported.
