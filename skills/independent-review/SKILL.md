---
name: independent-review
description: Challenge an ALPR finding against original evidence, applicable rule versions and counterevidence before publication.
---

# Independent finding review

Work from originals and exact locators, not only the author's summary. Reproduce
material facts; seek plausible alternative explanations and contrary records.
Check event-date applicability, duty scope, exceptions and local policy provenance.
Review private data and the exact sanitized public artifact.

Write one receipt per role (`factual`, `legal`, `privacy`) with the fields the gate reads:
`finding_id`, `finding_digest` (printed by `python3 -m campaign_tool.records validate-findings FINDINGS`),
`reviewer_agent` (an ID without spaces), `role`, `verdict` (`pass`; anything else blocks), `rationale`,
`reviewed_at` (UTC, such as `2026-12-22T10:00:00Z`), `checked_locators` (a list) and `reviewed_primary`
(`true`); a privacy receipt also `checked_public_artifacts` (`path` and `sha256` of each).
At least two reviewers other than the author must cover the three roles.

A changed finding or artifact invalidates the corresponding approval. Do not erase
rejected versions or silently ignore an unresolved challenge. Resolve with a
superseding reviewed version and retained audit trail.

`validate-findings FINDINGS --reviews REVIEWS --check-files --require-ready` blocks a finding with
a stale receipt, an open challenge, a missing role or fewer than two reviewers. It authenticates
nobody and permits nothing: before a finding is staged, campaign_tool/publication_gate.py checks
the named approval of the exact text. Require trusted reviewer attribution, original byte
verification, human release approval and privacy review.
No review guarantees legal correctness. Escalate material unresolved legal questions
to qualified counsel rather than making an accusation stronger than its evidence.
