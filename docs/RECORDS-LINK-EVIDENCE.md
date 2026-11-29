# Evidence for message-to-request ties (`records link-evidence`)

Some received messages cannot be tied to a request automatically. Each one becomes a "Tie this message to a request"
decision in the console. This command helps the person deciding: it lists, per untied message, which requests the
message could answer and why. It is read-only. It links nothing, queues nothing, approves nothing and sends nothing.

```
records link-evidence --project PROJECT --run-id RUN --out NEW_FILE.json [--own-domain campaign.example]
```

It reads `run-outputs/RUN/outcomes/unmatched-messages.json` and a read-only snapshot of the ledger, and writes one new
owner-only (0600) JSON file. An existing `--out` file is refused (`out_exists`) and left as it is. A busy ledger, a
missing or foreign report, or an unsafe path is refused with exit 2 and nothing is written.

## Signals per message

| Signal | Meaning |
|---|---|
| `sender_kind` | `agency_portal`: the sender is under one agency's records-portal host. `records_portal`: the sender shares only the portal platform (for example one shared portal domain for many agencies), so it cannot tell agencies apart. `own_mailbox` (a `--own-domain`), `other`, or `unknown` (no sender domain). |
| `reference` | The request's own reference appears in the message's verified Subject, as a whole word, or (for a numbered reference of 5+ letters/digits) once punctuation is ignored. The Subject text itself is never copied into the report. |
| dates | A request submitted after the message date is never a candidate (`later_requests_excluded` counts them). |

## Verdict

`ONE_MATCH`, `SEVERAL` or `NONE`, with its `basis`: `reference` when a Subject reference decides it (only those
requests are listed), otherwise the sender kind. `not_a_response_candidate` marks messages from `other` or
`own_mailbox` senders with no candidate. The report is machine-made and review-required: the person still chooses and
signs each tie in the console, exactly as before.
