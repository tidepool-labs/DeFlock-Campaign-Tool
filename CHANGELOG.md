# Changelog

## Unreleased

- Remove 44 go-live tools that nothing starts: rehearsals, evidence adapters and gate
  helpers of the go-live in autumn 2026. The tag `archive-golive-tools-1222` keeps the last
  version with all of them. `records rehearse` and `records golive-next` offer what is left.
- Remove the offline starter kit: 73 commands of `python3 -m campaign_tool` end, and with them
  `campaign_tool.law impact`, `campaign_tool.law check` and `campaign_tool.newsletter`; `init` and `social-instagram`
  stay. The last version with the removed commands is the tag `archive-starter-1221`.
- Add the offline `campaign_tool.records.preswitch` command: inventory-fingerprinted
  missing-dependency checks, plan stage `--help` flag checks, and executed synthetic
  form-classifier probes. No stage registry, runtime stage or workflow changes.
