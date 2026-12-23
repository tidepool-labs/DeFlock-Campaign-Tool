# Architecture and delivery boundaries

## Boundaries today

Campaign directories are external to the source repository. JSON configuration, the private
SQLite ledger and private SHA-256 objects are separate from anything public.

The records gate (`campaign_tool/records/gates/validate_findings.py`) checks the structure
of review receipts, and with `--check-files` the bytes of the originals. It does not
authenticate reviewers, certify law, or authorize publishing. Do not use user-supplied
receipts as authorization.

## Target architecture

Static hosting for public pages; originals and campaign state stay in the private
campaign directory; a separate allowlisted sanitized-public artifact store. Durable
jobs need idempotency, retry budgets, and explicit external-action receipts.

Keep parsing untrusted PDFs, spreadsheets, mail, and archives in an isolated
resource-limited process. Website availability must not depend on it.
Disable document macros, remote resources, arbitrary fetches, and instruction execution.
Use explicit network allowlists and never bypass a denied access path.

Subscriber consent and suppression remain with the campaign's mail provider.

## Portable records model

Campaign, jurisdiction, agency, governing body, request/scope version, correspondence,
deadline basis, original object, receipt occurrence, extraction, digest, rule/policy
version, comparison, finding, review receipt, publication artifact, correction,
meeting, job, and incident must have durable identities and export contracts.

Original bytes and derivative text are different objects. Byte deduplication does
not erase separate agency productions. Event-date law is distinct from current law.
Downloaded, extracted, digested, reviewed, and published are separate coverage stages.

## Security and ownership

Do not trust visitor identity headers. Validate Access JWT signature, issuer,
audience, and expiry with rotating keys in any protected backend. Public static
routing must never fall through to private files. Deploy only public outputs,
never the campaign directory. Do not place subscribers or case evidence in GitHub.

## Licensing and origin

This foundation is newly authored, not an export of the production SLO application.
No SLO code, live credentials, original records, or private infrastructure settings
are included. Before later reuse, inventory exact source/version, author/rights,
dependency licenses, privacy class, and proposed destination for each component.
