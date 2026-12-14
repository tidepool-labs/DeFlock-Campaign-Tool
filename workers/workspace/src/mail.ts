// Inbound mail: raw MIME is preserved in R2 as mail/<sha256>, a correspondence row is
// created (deduplicated on Message-ID) and a classify_mail job is enqueued. Nothing here
// replies, forwards or classifies; the runner proposes classifications for review.
import { nowIso, sha256Hex } from "@deflock/shared/ids";
import { Repo } from "./db.ts";
import type { Env } from "./env.ts";

export interface InboundMail {
  from: string;
  to: string;
  headers: Headers;
  raw: Uint8Array;
}

export interface InboundResult {
  correspondence_id: string;
  raw_sha256: string;
  deduplicated: boolean;
  job_id: string | null;
}

/**
 * The dedupe key for an inbound message: the text between the first "<" that is followed, after at
 * least one other character, by ">" and that ">"; else the whole header value, trimmed. Read with
 * indexOf, one pass: a pattern search restarted at every "<" and re-read the rest of the value each
 * time (quadratic: 7.9 s for 1 MiB of "<" in workerd; a message may be 25 MiB).
 */
export function messageId(headers: Headers): string | null {
  const raw = headers.get("message-id");
  if (!raw) return null;
  return (bracketed(raw) ?? raw).trim() || null;
}

function bracketed(raw: string): string | null {
  for (let open = raw.indexOf("<"); open !== -1; open = raw.indexOf("<", open + 1)) {
    const close = raw.indexOf(">", open + 1);
    if (close === -1) return null;
    if (close > open + 1) return raw.slice(open + 1, close);
  }
  return null;
}

export async function handleInboundMail(mail: InboundMail, env: Env): Promise<InboundResult> {
  const repo = new Repo(env.DB, env.CAMPAIGN_ID);
  const sha = await sha256Hex(mail.raw);
  const key = "mail/" + sha;
  if (!(await env.ORIGINALS.head(key))) {
    await env.ORIGINALS.put(key, mail.raw, { httpMetadata: { contentType: "message/rfc822" } });
  }
  await repo.putOriginal({ sha256: sha, byte_count: mail.raw.byteLength, media_type: "message/rfc822", r2_key: key, stored_at: nowIso() });
  const mid = messageId(mail.headers) ?? "sha256:" + sha;
  const dateHeader = mail.headers.get("date");
  const received = dateHeader && !Number.isNaN(Date.parse(dateHeader)) ? new Date(dateHeader).toISOString() : nowIso();
  const { row, inserted } = await repo.createCorrespondence({
    request_id: null,
    direction: "inbound",
    channel: "email",
    provider_message_id: mid,
    from_addr: mail.from,
    to_addr: mail.to,
    subject: mail.headers.get("subject"),
    received_at: received,
    raw_sha256: sha,
    classification: "unclassified",
    classification_confidence: null,
    summary: null,
  });
  let jobId: string | null = null;
  if (inserted) {
    const key = await sha256Hex("classify_mail" + sha);
    const job = await repo.enqueueJob("classify_mail", key, { correspondence_id: row.correspondence_id, raw_sha256: sha });
    jobId = job.row.job_id;
  }
  return { correspondence_id: row.correspondence_id, raw_sha256: sha, deduplicated: !inserted, job_id: jobId };
}

/** Largest inbound message the Worker will store; larger ones are rejected before any write. */
export const MAX_INBOUND_BYTES = 25 * 1024 * 1024;

async function readAll(stream: ReadableStream<Uint8Array>, size?: number): Promise<Uint8Array> {
  // `size` (the message's advertised rawSize) is a hint only: the buffer is sized from the
  // bytes actually read, so a wrong hint can neither zero-pad the stored MIME (which would
  // break the provenance hash) nor overflow the copy. Reading stops at MAX_INBOUND_BYTES.
  if (size !== undefined && size > MAX_INBOUND_BYTES) throw new Error(`inbound message exceeds ${MAX_INBOUND_BYTES} bytes`);
  const chunks: Uint8Array[] = [];
  const reader = stream.getReader();
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > MAX_INBOUND_BYTES) {
      await reader.cancel();
      throw new Error(`inbound message exceeds ${MAX_INBOUND_BYTES} bytes`);
    }
    chunks.push(value);
  }
  const out = new Uint8Array(total);
  let off = 0;
  for (const c of chunks) {
    out.set(c, off);
    off += c.byteLength;
  }
  return out;
}

/** Adapter for the Worker `email()` handler. */
export async function emailHandler(message: ForwardableEmailMessage, env: Env): Promise<void> {
  const raw = await readAll(message.raw, message.rawSize);
  await handleInboundMail({ from: message.from, to: message.to, headers: message.headers, raw }, env);
}
