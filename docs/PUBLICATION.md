# Publication: the gate, the lint, published records

## Publication gate (one check at every publishing path)

`campaign_tool/publication_gate.py` holds one check, `assert_publishable(artefact_id, content_hash, approvals)`,
and the one path that emits publishable content calls it before writing: `flock_publish.py stage`. It returns nothing or
raises `PublicationRefused` (a `ValueError`) naming the artefact id and one reason:

| Reason | Meaning |
| --- | --- |
| `no_approval` | no approval record was given |
| `approval_for_other_content` | approvals exist, none for this artefact id |
| `content_changed_after_approval` | the artefact's content hash differs from every approval's (one byte is enough) |
| `status_not_approved` | the matching approval's `status` is not `approved` |
| `approver_unnamed` | `approved_by` is empty, a placeholder (`-`, `n/a`, `tbd`, `auto`, `system`, `agent`) or a model or lane name |
| `approval_consumed` | the matching approval carries a truthy `consumed` |
| `redaction_unsigned` | the approval carries `redaction_signed` and it is not true |
| `approval_unbound` | (`stage`) the approved `PUBLISH.json` entry records no `review.content_hash` |

The gate reads those fields, never prose in the artefact or its file name. `redaction_signed` is set by no path
yet; it is reachable once a redaction sign-off exists. A legal-claim flag is recorded on a refusal and never causes
one. A refusal prints only the id and reasons, exits non-zero and writes nothing. No code writes an approval: the
gate has no writer, and `tests/test_publication_gate.py` fails if any other module writes an approval field outside
the existing human review surface (Python modules by syntax tree, other languages by a literal pattern).
For `stage` the approval is the `PUBLISH.json` review fields, bound to the content as it stood when the
person approved it (DF-APPROVAL-TIME-BIND): `review.content_hash` is the sha256 of the entry without `review`, which
the person records with the approval (`flock_review_queue.py show` prints it beside the text). The gate compares that
recorded hash with the entry the run re-derives now, and the filed entry must equal that re-derivation; a hash is
never recomputed from the file to stand in for the recorded one, so editing an approved entry together with the run
that derives it voids the approval. **Legacy approvals** (recorded before this field existed) carry no hash: they
stay in the file untouched, `--check` still accepts them, and the review queue lists them again with an
`approval-unbound` warning, but they approve nothing (`approval_unbound`) until a person re-reads the text and records
its hash. Nothing stamps them automatically. A clean gate does not prove an artefact is fit to publish: redaction
sign-off, the privacy lint and the legal-claim notes are separate conditions.

## Records published as received (`records public-packets propose-document`, DOC-PUBLISH-1)

A record an agency sent can reach the site only as a `document` update packet, and the only pipeline path that proposes
one is:

```
records public-packets propose-document --project P --sha256 S --redaction-record R [--store STORE] [--title T] [--use-restriction]
```

`S` is the original's SHA-256. `R` is the **redaction record id**: the SHA-256 of the record's `ELIGIBILITY.json` bytes,
made by the organizer with `tools/flock_redact.py` (see [REDACTION.md](REDACTION.md)). `STORE` is the redaction store the
record was made in, given as the same absolute path (default: the project). The command reads, in this order, and refuses
with one code (stderr; exit 1; never record text):

| Code | Refused when |
| --- | --- |
| `ORIGINAL_UNKNOWN` | `S` is not an admitted original in the live ledger (`processing-v1/ledger.sqlite`, read-only snapshot): unknown, excluded or not an agency original. |
| `NOT_PRESERVED` | its `preserve` stage is not `done`, or its stored bytes no longer hash to `S`. |
| `NOT_EXTRACTED` | its `extract` stage is not `done`, or the received item's extraction is not `current`. |
| `DATE_UNAVAILABLE` | the newest run's `outcomes/received-items.json` has no item for `S` or no real `received_at` day. |
| `AGENCY_UNATTRIBUTED` | that item names no single agency (the packet and the record path are keyed by it). |
| `REDACTION_MISMATCH <reason>` | no record at `STORE/agencies/<agency>/redaction/S/`, its `ELIGIBILITY.json` does not hash to `R`, or it is for another original. |
| `REDACTION_UNVERIFIED <reason>` | the record does not verify afresh: modes or schema (`proposal_mismatch`), `unsigned`, `signer_untrusted` (the same root-owned trust file as every approval), `derivative_missing`, `derivative_mismatch`, or `not_required` (a no-redaction proposal names no derivative, so there is nothing to publish). |
| `PRIVACY_LINT <where>` | the redacted derivative (`derivative: <categories>`) or the packet title/text still matches the shared email, phone or plate patterns: the record did not cover it. |
| `LEDGER_UNAVAILABLE` | the ledger cannot be read without touching it (busy, missing). |

When every check passes it calls `propose` once: the packet is `{"kind": "document", "documents": [{"sha256": S,
"date_received": <day>, "source_request": <request>, "redaction_ids": [R], "use_restriction": <flag>}], "title", "text",
"citations": []}` with source `received-S`, and it waits as **pending** in `/packets`. A second call answers
`PACKET_EXISTS` and writes nothing while that packet is open or approved (cancel or reject it to propose again). Nothing
else in the project changes: no record bytes are copied anywhere and the derivative text never enters the journal.
Approval stays G's signed `approve` in the console (scope `public-packet-v1`); the signed payload includes `R`, so the
signature binds the exact derivative bytes. `write_change` is unchanged and deploys nothing.

**Which bytes the site may publish.** For a written document change, the site side (S18 PUB-BRIDGE-1) resolves each
`documents[]` entry to `STORE/agencies/<agency_key>/redaction/<sha256>/ELIGIBILITY.json`, checks that file still hashes to
`redaction_ids[0]`, re-runs `campaign_tool.records.redaction_record.verified_derivative` (fresh signature and derivative
check) and publishes only the file at its `derivative_path` (the `<S>.redacted.txt` that `flock_redact.py apply` writes),
whose bytes must hash to `derivative_sha256`. The original is never published. Limits: the redaction tools redact UTF-8
text only, so a record whose original is a PDF or image cannot get a record whose `source_sha256` is `S` until a page or
visual redaction path exists; and the patterns have the blind spots listed in REDACTION.md, under G's review, not
instead of it.

## Publishing paths and the shared privacy lint (BF-df-pii-everywhere)

`campaign_tool/publish_paths.py` (`PUBLISH_PATHS`) names every path that emits, or feeds, something a member of the public could read:
the Instagram drafts and the Flock report, page, publish, stage and email tools. The email, phone and plate patterns have one home, `campaign_tool/privacy_patterns.py`
(`tools/flock_privacy.py` re-exports it); a lint refusal names the category and the place, never the matched text.
`tests/test_publish_path_coverage.py` holds three assertions that fail on their own: (a) every registered path is driven with a
synthetic email, phone and plate and refuses each; (b) no module and no Python function that writes a file
exists without a registry binding (`EMISSION_SITES`), so a second output added to a registered module fails too;
(c) no other module defines an email, phone or plate pattern. The one other pattern, the recipient address check of `tools/flock_email.py`, is the named `PATTERN_EXCEPTIONS` entry, pinned by that test.

What this does not prove: the patterns have blind spots (bare 10-digit runs and plain-word emails are not matched), so a path that passes
can still carry personal data. A clean lint is not a substitute for the human publish gate or for redaction sign-off; the legal-claim guard
stays alert-only and never refuses.
