# Security

For adversaries, limitations and trust priorities, see [the threat model](docs/THREAT-MODEL.md).

This is an unvalidated development alpha, not a supported production security boundary.
Do not expose the local evidence ledger or create a public admin service from it.

Do not report vulnerabilities with credentials, private records or live exploit data
in a public issue. If GitHub private vulnerability reporting is available, use the
repository Security tab. Otherwise open a minimal issue asking for a private contact
without disclosing the vulnerability details.

Authentication of review issuers, encrypted backups and isolated
document execution are planned, not provided.

Backups of the Flock store are integrity-checked by `tools/flock_backup.py verify`; tamper detection
needs the `manifest_sha256` printed by `create`, kept apart from the archive.
