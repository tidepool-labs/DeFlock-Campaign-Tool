# Changelog

## Unreleased

- Remove the offline starter kit: 73 commands of `python3 -m campaign_tool` end, and with them
  `campaign_tool.law impact`, `campaign_tool.law check` and `campaign_tool.newsletter`; `init` and `social-instagram`
  stay. The last version with the removed commands is the tag `archive-starter-1221`.
- Add the offline `campaign_tool.records.preswitch` command: inventory-fingerprinted
  missing-dependency checks, plan stage `--help` flag checks, and executed synthetic
  form-classifier probes. No stage registry, runtime stage or workflow changes.
