# Shared contracts

These interfaces are shared across the engine's commands, pipelines and data files.
Change them in their own PR with tests in every consumer. Every identifier is
stable text; every timestamp is ISO-8601 UTC; every hash is lowercase hex SHA-256.

## Layout

| Path | Owner | Purpose |
| --- | --- | --- |
| `campaign_tool/` | Python engine | CLI, records pipeline, outbox |
| `jurisdictions/<country>-<state>/package.json` | Law packages | Reviewed rules as data (`schemas/law-package.schema.json`) |
| `data/agencies/<country>-<state>.json` | Agency seeds | Discovery seed per state (`schemas/agency-seed.schema.json`) |
| `schemas/*.schema.json` | Everyone | JSON Schema for every cross-boundary document |

## Identities

- `agency_id`: `<state>-<slug>` from the seed (`ca-san-luis-obispo-county-sheriff`).
- `object_sha256`: the original bytes' hash; `receipt_id`: sha256 of `[source_id, object_sha256]`.
- `finding_id`: any id of 1 to 64 letters, digits, `_` or `-` is accepted.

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
A package with `status: draft` can be previewed; it is not a reviewed one.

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

Python: `campaign_tool.discovery.load_seed(...)` reads and checks the list.

## Independent review (records pipeline)

An independent review is a `reviews[]` entry on the stage receipt whose `reviewer_id` is never the author. The daily run makes
none: it extracts, and leaves `catalog`, `detect`, `review`, `compare` and `privacy` pending.

The owner's approval is the final gate before anything leaves the pipeline, and it binds to the exact public bytes.
