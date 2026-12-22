# Shared contracts

These interfaces are shared across the engine's commands, pipelines and data files.
Change them in their own PR with tests in every consumer. Every identifier is
stable text; every timestamp is ISO-8601 UTC; every hash is lowercase hex SHA-256.

## Layout

| Path | Owner | Purpose |
| --- | --- | --- |
| `campaign_tool/` | Python engine | CLI, records pipeline, kit generation, site build, digest, outbox |
| `jurisdictions/<country>-<state>/package.json` | Law packages | Reviewed rules as data (`schemas/law-package.schema.json`) |
| `data/agencies/<country>-<state>.json` | Agency seeds | Discovery seed per state (`schemas/agency-seed.schema.json`) |
| `schemas/*.schema.json` | Everyone | JSON Schema for every cross-boundary document |

## Identities

- `campaign_id`: `cmp_` + 32 hex, minted once by `init` in `private/campaign-id.json`; it binds review receipts.
- `agency_id`: `<state>-<slug>` from the seed (`ca-san-luis-obispo-county-sheriff`).
- `object_sha256`: the original bytes' hash; `receipt_id`: sha256 of `[source_id, object_sha256]` (matches `cli.ingest`).
- `finding_id`: `fnd_` + 12 hex from `finding new`; any id of 1 to 64 letters, digits, `_` or `-` is accepted.

## Law package (`schemas/law-package.schema.json`)

```json
{
  "schema_version": 1,
  "jurisdiction": "us-ca",
  "status": "draft | reviewed",
  "reviewed_by": [], "reviewed_at": null,
  "records_law": {
    "name": "California Public Records Act",
    "citation": "Gov. Code § 7920.000 et seq.",
    "determination_days": 10, "determination_extension_days": 14,
    "day_type": "calendar", "fee_basis": "direct cost of duplication",
    "appeal": "...", "sources": [{"title": "...", "url": "https://leginfo...", "accessed": "2026-09-30"}]
  },
  "rules": [
    {
      "rule_id": "ca-civ-1798.90.51-usage-privacy-policy",
      "citation": "Civ. Code § 1798.90.51",
      "actor": "ALPR operator", "activity": "operate ALPR",
      "duty": "maintain and post a usage and privacy policy ...",
      "exceptions": [], "remedy": "civil action, § 1798.90.54",
      "effective_from": "2016-01-01", "effective_to": null,
      "sources": [{"title": "...", "url": "...", "accessed": "..."}],
      "review": "verified | likely | needs_attorney_review"
    }
  ],
  "request_scopes": [ {"scope_id": "agreements", "title": "...", "items": ["..."], "rule_ids": ["..."]} ]
}
```

Python: `campaign_tool.law.load_package(jurisdiction) -> dict` (validates, raises `ValueError`),
`campaign_tool.law.rules_in_force(package, event_date) -> list`,
`campaign_tool.law.deadline(package, sent_date, extension=False) -> date`.
A package with `status: draft` can preview but `doctor` reports `reviewed_law_package: false`.

## Agency seed (`schemas/agency-seed.schema.json`)

```json
{
  "schema_version": 1, "jurisdiction": "us-ca", "generated": "2026-09-30",
  "counties": [
    {"county_fips": "06079", "name": "San Luis Obispo", "seat": "San Luis Obispo",
     "agencies": [
       {"agency_id": "ca-san-luis-obispo-county-sheriff", "name": "San Luis Obispo County Sheriff's Office",
        "kind": "sheriff | police | chp | district_attorney | county_board | city_council | other",
        "jurisdiction_name": "San Luis Obispo County", "place_fips": null,
        "records_url": null, "records_email": null, "portal": {"vendor": "nextrequest | govqa | justfoia | none | unknown", "url": null},
        "flock_transparency_slug": null, "muckrock_agency_id": null,
        "verified": false, "sources": []}
     ]}
  ]
}
```

Python: `campaign_tool.discovery.locate(query) -> Location` (county_fips, county_name, state, place_fips, place_name; offline seed first, Census geocoder only with `--online`),
`campaign_tool.discovery.agencies_for(location, seed) -> list[Agency]`.
`campaign_tool kit --directory D [--online]` writes `kit/agencies.json`, `kit/requests/<agency_id>.md`, `kit/summary.json`, `kit/law.json` and never sends anything.

## Privacy tiers

`redacted_cloud` (default): records stay on the box; `campaign_tool/digest/redact.py` replaces plates, e-mail
addresses, phone numbers, street addresses, SSN-like numbers, dates of birth after a label,
names after a rank title or a name-like label (`Name:`, `Requester:`, `Sincerely,` ...) and
every `REDACTION_DENYLIST` phrase with stable placeholders before any text reaches the
model; attachment member names and sheet titles are never sent (the model sees unit numbers
and page numbers only). **A bare personal name in running text is not recognised by any
regex**, so every name the organizers know of (requesters, clerks, officers named in earlier
records) belongs in `REDACTION_DENYLIST`. Over-redaction is harmless; the digest records
counts, never the mapping. `strict_local`: text never leaves the box; a model, if any, must
be loopback or on the tailnet, and any other `MODEL_BASE_URL` is refused before a request is made.

Model calls require a direct response from the configured endpoint. With `redacted_cloud`,
remote endpoints require HTTPS. For development, HTTP is supported on a literal loopback
address or `localhost` using the direct local transport. The `strict_local` rules above
still apply to local and Tailscale connections. Neither transport follows redirects.

Digests follow `campaign_tool.digest`: redact every unit with one shared placeholder table,
run the versioned detectors against the rules in force on the event date, then, only if a
model is configured, ask for a narrative over the redacted text and validate the reply
against `digest/schema.py`. Without a model every conclusion is `needs_attorney_review`,
which blocks publication. Hits are not findings.

## Independent review (records pipeline)

Decision 2026-10-01: the independent review the records contract requires is satisfied by an
automated **challenge pass** inside `records run`, recorded on the stage receipt as a
`reviews[]` entry whose `reviewer_id` is never the author. The pass is
`campaign_tool.records.challenge`: a deterministic source check (every locator resolves, every
quoted statement is in the redacted sources, every legal conclusion cites a known `rule_id` and is
`needs_attorney_review`, no identifier survives redaction) plus an optional second model
(`CHALLENGE_MODEL_BASE_URL`) that must be a different model or an explicitly declared
fresh-context run (`CHALLENGE_FRESH_CONTEXT=1`). The challenger receives the redacted sources
*before* the digest and may only dispute. A dispute promotes the stage as `blocked` with the
disputes recorded; it never passes silently. The same pass covers the `compare` (legal role) and
`privacy` (factual + privacy roles) stages.

The owner's approval (`records approve`) remains the final gate before anything leaves the
pipeline, and it binds to the exact public bytes. No outside human reviewer is required for a
tier A documentary item; one may still be recorded as an additional `reviews[]` entry.

## Confidence labels

Every digest conclusion carries `confidence: verified | likely | needs_attorney_review` and at least one
`sources[]` entry with `sha256`, `locator` (page/sheet/cell) and, for law, a `rule_id`. `needs_attorney_review`
blocks publication.
