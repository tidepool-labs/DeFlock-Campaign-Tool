# Checking the arrival and monitoring rehearsals after an interruption

Use this **read-only** check from the reviewed tools checkout. It does not install, authorize, undo, record, or check a live service.

1. In the approved session, note the start of the **attempt** as UTC `YYYY-MM-DDTHH:MM:SSZ`. Use the independently pinned engine SHA (40 hex), not a value learned from the rehearsal. Run the arrival (3) and monitoring (18) drivers on that clean engine into a new sandbox.
2. Record the two actual QUALIFIED receipt files with the normal `golive_record rehearsal` workflow. Keep their paths. Don't add rows just to make the status display look right.
3. Run `python -B -m campaign_tool.records.unit_rehearsal_readback --since UTC --engine SHA --evidence EVD --arrival RECEIPT3 --monitoring RECEIPT18`. Exit 0 and `REHEARSALS_MATCH 3 18` mean the two current receipts match the latest recorded rehearsals. A missing row, new failure, wrong receipt or clock mismatch stops clearance. Keep the evidence; never erase an existing gate or live row.
4. The separately approved same-session stage-15 gate, units gate and new post-install unit capture still decide what may be recorded. On a new admitted attempt after interruption, repeat steps 1–3 with fresh receipts. An existing units gate makes the dashboard say GATED; that is neither a reason to repeat installation nor permission to skip either gate. Never record stage 18 from a partial installation.

The input receipts are unsigned. Use only the private evidence directory and receipt paths produced by the approved process. The check compares validated receipt bytes and recorded hashes; it does not authenticate a person or reopen any rehearsal output, key or live unit.
