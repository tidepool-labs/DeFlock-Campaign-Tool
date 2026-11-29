# Evidence for message-to-request ties (`records link-evidence`)

Some received messages cannot be tied to a request automatically. Each one becomes a "Tie this message to a request"
decision in the console. This command helps the person deciding: it lists, per PENDING tie decision, which requests the
message could answer and why. It is read-only. It links nothing, queues nothing, approves nothing and sends nothing.

```
records link-evidence --project PROJECT --out NEW_FILE.json [--own-domain campaign.example]
```

It reads the approval queue (read-only) and takes every pending tie decision, whatever run queued it. A tie that was
already approved or rejected is never listed. It also reads a read-only snapshot of the ledger; the message date is the
ledger's receipt time, in the same order as the received-items register (earliest valid incoming mail time, else a
unique parent message's mail time, else the earliest occurrence time; UTC day). Run reports are not read, so a re-tie
queued by a later run keeps its date. It writes one new owner-only (0600) JSON file.
An existing `--out` file is refused (`out_exists`) and left as it is. A busy ledger or queue is refused with exit 2 and
nothing is written. If the ledger has no valid time for a message, its date is unknown and no request is left out by
date.

## Signals per message

| Signal | Meaning |
|---|---|
| `sender_kind` | `agency_portal`: the sender is under a records-portal host that only one agency uses. `records_portal`: the sender is under a portal host several agencies share, or on a known portal platform (the same vendor list the release-link register uses) that those agencies' hosts are on, so it cannot tell agencies apart. `own_mailbox` (a `--own-domain`), `other`, or `unknown` (no sender domain). Domains are never grouped by guessing from the number of labels. |
| `reference` | The request's own reference appears in the message's verified Subject as complete words (split on spaces; only opening `#([{<"'` and closing `.,;:!?)]}>"'` punctuation is stripped from a word's ends), so `R24-0117` is not found inside `R24-0117-02`, `R24-0117+02` or `R24-0117é`; or, for a numbered reference of 5+ letters/digits, as one plain-ASCII Subject word equal to it once punctuation is ignored. The Subject text itself is never copied into the report. |
| dates | A request submitted after the message date is never a candidate (`later_requests_excluded` counts them). |

## Verdict

- `ONE_MATCH`: exactly one request is named by a Subject reference (only those requests are listed).
- `ONE_CANDIDATE`: exactly one request, by the sender alone. It is one candidate, not a confirmed tie.
- `SEVERAL` or `NONE`.

`basis` is `reference` when a Subject reference decides it, otherwise the sender kind. `not_a_response_candidate`
marks messages from `other` or `own_mailbox` senders with no candidate. Each row also names its `decision_id`, the
`source_run_id` that queued it, and `decision` (`tie`, or `re-tie` for a "this tie is wrong" decision; a re-tie never
offers the request it replaces). No verdict is a tie: the report is machine-made and review-required, and the person
still chooses and signs each tie in the console, exactly as before.
