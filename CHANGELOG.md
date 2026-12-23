# Changelog

## Unreleased

- Remove 44 go-live tools that nothing starts: rehearsals, evidence adapters and gate
  helpers of the go-live in autumn 2026. The tag `archive-golive-tools-1222` keeps the last
  version with all of them. `records rehearse` and `records golive-next` offer what is left.

- Add the offline `campaign_tool.records.preswitch` command: inventory-fingerprinted
  missing-dependency checks, plan stage `--help` flag checks, and executed synthetic
  form-classifier probes. No stage registry, runtime stage or workflow changes.
