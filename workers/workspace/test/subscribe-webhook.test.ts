/// <reference types="vite/client" />
import { env } from "cloudflare:test";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { approveAction, executeAction } from "../src/approvals.ts";
import type { AccessIdentity } from "../src/auth.ts";
import { EXPORT_TABLES } from "../src/db.ts";
import { exportResponse } from "../src/export.ts";
import type { Env } from "../src/env.ts";
import { defaultExecutors } from "../src/executors/index.ts";
import { MAX_BODY_BYTES, SIGNATURE_HEADER, signatureHeaders, TIMESTAMP_HEADER, WINDOW_SECONDS } from "../src/routes/subscribe_webhook.ts";
import * as V from "../src/views/screens.ts";
import routeSource from "../src/routes/subscribe_webhook.ts?raw";
import areaSource from "../src/subscribers.ts?raw";
import { ensureSubscriberArea } from "../src/subscribers.ts";
import { call, runnerHeaders, seedCampaign } from "./helpers.ts";

const SECRET = "test-subscribe-webhook-secret-0123456789"; // pragma: allowlist secret -- synthetic test secret only
const URL_ = "https://workspace.example.invalid/api/webhooks/subscribe";
const ORG: AccessIdentity = { email: "organizer@example.invalid", sub: "o", issued_at: 0, expires_at: 0 };
const ADDR = "reader.one@example.invalid";
const ADDR2 = "reader.two@example.invalid";
let seq = 0;
let logged: string[] = [];

function event(kind: string, email: string, extra: Record<string, unknown> = {}): Record<string, unknown> {
  seq += 1;
  return { id: "evt-" + seq + "-" + crypto.randomUUID(), event: kind, email, ...extra };
}

async function deliver(payload: unknown, opts: { secret?: string; ts?: number; headers?: Record<string, string>; env?: Partial<Env> } = {}): Promise<Response> {
  const body = typeof payload === "string" ? payload : JSON.stringify(payload);
  const headers = opts.headers ?? (await signatureHeaders(opts.secret ?? SECRET, body, opts.ts));
  return call(new Request(URL_, { method: "POST", body, headers }), { SUBSCRIBE_WEBHOOK_SECRET: SECRET, ...opts.env });
}

async function latestCount(): Promise<number | null> {
  const row = await env.DB.prepare("SELECT payload_json FROM subscriber_event WHERE kind = 'list_count' ORDER BY occurred_at DESC LIMIT 1").first<{ payload_json: string }>();
  return row ? (JSON.parse(row.payload_json) as { count: number }).count : null;
}

async function incident(reason: string): Promise<{ count: number; message: string } | null> {
  return env.DB.prepare("SELECT count, message FROM incident WHERE campaign_id = ? AND fingerprint = ?")
    .bind(env.CAMPAIGN_ID, "subscribe_webhook:" + reason).first();
}

/** Every D1 table except the subscriber area, as text. */
async function everythingOutsideSubscriberArea(): Promise<string> {
  const tables = (await env.DB.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%' AND name <> 'd1_migrations'").all<{ name: string }>()).results;
  let out = "";
  for (const t of tables) if (t.name !== "subscriber") out += JSON.stringify((await env.DB.prepare(`SELECT * FROM "${t.name}"`).all()).results);
  return out.toLowerCase();
}

beforeEach(async () => {
  await seedCampaign();
  await ensureSubscriberArea(env.DB);
  await env.DB.prepare("DELETE FROM subscriber").run();
  await env.DB.prepare("DELETE FROM subscriber_event").run();
  await env.DB.prepare("DELETE FROM incident WHERE fingerprint LIKE 'subscribe_webhook:%'").run();
  logged = [];
  for (const m of ["log", "info", "warn", "error", "debug"] as const) {
    vi.spyOn(console, m).mockImplementation((...args: unknown[]) => { logged.push(args.map(String).join(" ")); });
  }
});
afterEach(() => vi.restoreAllMocks());

describe("double opt-in and list_count", () => {
  it("subscribed then confirmed raises list_count from 0 to 1", async () => {
    expect((await deliver(event("subscribed", ADDR))).status).toBe(200);
    expect(await latestCount()).toBe(0);
    const res = await deliver(event("confirmed", ADDR, { scope: "newsletter" }));
    expect(res.status).toBe(200);
    expect(await latestCount()).toBe(1);
    const row = await env.DB.prepare("SELECT state, scope, confirmed_at FROM subscriber WHERE address = ?").bind(ADDR).first<{ state: string; scope: string; confirmed_at: string }>();
    expect(row?.state).toBe("confirmed");
    expect(row?.scope).toBe("newsletter");
    expect(row?.confirmed_at).toBeTruthy();
  });

  it("unsubscribed returns it to 0 immediately", async () => {
    await deliver(event("subscribed", ADDR));
    await deliver(event("confirmed", ADDR));
    expect(await latestCount()).toBe(1);
    expect((await deliver(event("unsubscribed", ADDR))).status).toBe(200);
    expect(await latestCount()).toBe(0);
  });

  it("subscribed alone never counts", async () => {
    await deliver(event("subscribed", ADDR));
    await deliver(event("subscribed", ADDR2));
    expect(await latestCount()).toBe(0);
  });

  it("confirmed without a pending subscribe is refused and does not count", async () => {
    const res = await deliver(event("confirmed", ADDR));
    expect(res.status).toBe(409);
    expect(await res.json()).toEqual({ error: "not_pending" });
    expect(await latestCount()).toBeNull();
  });

  for (const removal of ["bounced", "complained", "hard_bounce", "spam"]) {
    it(`${removal} removes the address; a later subscribed without a fresh confirmed does not restore it`, async () => {
      await deliver(event("subscribed", ADDR));
      await deliver(event("confirmed", ADDR));
      expect(await latestCount()).toBe(1);
      expect((await deliver(event(removal, ADDR))).status).toBe(200);
      expect(await latestCount()).toBe(0);
      await deliver(event("subscribed", ADDR));
      expect(await latestCount()).toBe(0);
      await deliver(event("confirmed", ADDR));
      expect(await latestCount()).toBe(1);
    });
  }

  it("removed address cannot be restored by a confirmed without a new subscribe", async () => {
    await deliver(event("subscribed", ADDR));
    await deliver(event("confirmed", ADDR));
    await deliver(event("unsubscribed", ADDR));
    expect((await deliver(event("confirmed", ADDR))).status).toBe(409);
    expect(await latestCount()).toBe(0);
  });

  it("duplicate confirmed counts once; two addresses count 2", async () => {
    await deliver(event("subscribed", ADDR));
    await deliver(event("confirmed", ADDR));
    await deliver(event("confirmed", ADDR));
    expect(await latestCount()).toBe(1);
    await deliver(event("subscribed", ADDR2));
    await deliver(event("confirmed", ADDR2));
    expect(await latestCount()).toBe(2);
  });

  it("list_count is computed from our confirmed rows, not a provider figure", async () => {
    await deliver(event("subscribed", ADDR, { list_count: 999, count: 999 }));
    await deliver(event("confirmed", ADDR, { list_count: 999, count: 999, totalSubscribers: 999 }));
    expect(await latestCount()).toBe(1);
    const payload = JSON.parse((await env.DB.prepare("SELECT payload_json FROM subscriber_event WHERE kind = 'list_count' ORDER BY occurred_at DESC LIMIT 1").first<{ payload_json: string }>())!.payload_json);
    expect(payload.source).toBe("confirmed_rows");
    expect(payload.as_of).toMatch(/^\d{4}-\d\d-\d\dT/);
  });

  it("the Subscribers screen's existing reader renders the count unchanged", async () => {
    await deliver(event("subscribed", ADDR));
    await deliver(event("confirmed", ADDR));
    const repo = await seedCampaign();
    const page = V.subscribers(await repo.subscriberEvents(), [], [], null, null).toString();
    expect(page).toContain("<strong>1</strong>");
    expect(page.toLowerCase()).not.toContain(ADDR);
  });
});

describe("delivery verification", () => {
  let sampleTime = Date.now();
  beforeEach(() => {
    // No test relies on the previous sample window of this shared Worker isolate.
    sampleTime += 120_000;
    vi.spyOn(Date, "now").mockReturnValue(sampleTime);
  });

  it("records a bounded first incident and reports the next window without a verified delivery", async () => {
    const missing = { headers: { "content-type": "application/json" } };
    const { Repo } = await import("../src/db.ts");
    const writes = vi.spyOn(Repo.prototype, "raiseIncident");
    const results = await Promise.all(Array.from({ length: 12 }, () => deliver({}, missing)));
    expect(results.every(r => r.status === 401)).toBe(true);
    expect(writes).toHaveBeenCalledTimes(1);
    expect(await incident("missing_signature")).toEqual({
      count: 1, message: "subscribe webhook delivery rejected: missing_signature",
    });
    vi.mocked(Date.now).mockReturnValue(sampleTime + 59_999);
    await deliver({}, missing);
    expect(writes).toHaveBeenCalledTimes(1);
    vi.mocked(Date.now).mockReturnValue(sampleTime + 60_000);
    await deliver({}, missing);
    expect(writes).toHaveBeenCalledTimes(2);
    expect((await incident("missing_signature"))?.count).toBe(14);
    expect(await latestCount()).toBeNull();
  });

  it("retries a failed first incident on a later rejection even without a valid event", async () => {
    const missing = { headers: { "content-type": "application/json" } };
    const { Repo } = await import("../src/db.ts");
    const writes = vi.spyOn(Repo.prototype, "raiseIncident").mockRejectedValueOnce(new Error("temporary"));
    expect((await deliver({}, missing)).status).toBe(401);
    expect((await deliver({}, missing)).status).toBe(401);
    expect(writes).toHaveBeenCalledTimes(1);
    expect(await incident("missing_signature")).toBeNull();
    vi.mocked(Date.now).mockReturnValue(sampleTime + 60_000);
    expect((await deliver({}, missing)).status).toBe(401);
    expect((await incident("missing_signature"))?.count).toBe(3);
    expect(writes).toHaveBeenCalledTimes(2);
  });

  it("persists the first refusal and flushes repeats on a verified delivery only once", async () => {
    const payload = event("subscribed", ADDR);
    const res = await deliver(payload, { secret: "wrong-secret-0123456789" }); // pragma: allowlist secret -- synthetic wrong secret only
    expect(res.status).toBe(401);
    const text = await res.text();
    expect(JSON.parse(text)).toEqual({ error: "bad_signature" });
    expect(text).not.toContain(ADDR);
    expect((await incident("bad_signature"))?.count).toBe(1);
    await deliver(event("subscribed", ADDR), { secret: "wrong-secret-0123456789" }); // pragma: allowlist secret -- synthetic wrong secret only
    expect((await incident("bad_signature"))?.count).toBe(1);
    expect(await latestCount()).toBeNull();
    expect((await deliver(payload)).status).toBe(200);
    expect((await incident("bad_signature"))?.count).toBe(2);
    await deliver(event("confirmed", ADDR));
    expect((await incident("bad_signature"))?.count).toBe(2);
    expect((await env.DB.prepare("SELECT COUNT(*) n FROM incident WHERE fingerprint = 'subscribe_webhook:bad_signature'").first<{ n: number }>())?.n).toBe(1);
    expect(logged.join("\n").toLowerCase()).not.toContain(ADDR);
    expect(await everythingOutsideSubscriberArea()).not.toContain(ADDR);
  });

  it("a delivery with no signature headers is rejected", async () => {
    const res = await deliver(event("subscribed", ADDR), { headers: { "content-type": "application/json" } });
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ error: "missing_signature" });
    expect((await incident("missing_signature"))?.count).toBe(1);
    await deliver(event("subscribed", ADDR));
    expect((await incident("missing_signature"))?.count).toBe(1);
  });

  it("keeps campaign counts separate and retries a failed batch without losing a valid event", async () => {
    const missing = { headers: { "content-type": "application/json" } };
    await deliver({}, { ...missing, env: { CAMPAIGN_ID: "another-campaign" } });
    await deliver({}, { ...missing, env: { CAMPAIGN_ID: "another-campaign" } });
    await deliver({}, missing);
    await deliver({}, missing);
    const { Repo } = await import("../src/db.ts");
    const writes = vi.spyOn(Repo.prototype, "raiseIncident").mockRejectedValueOnce(new Error("temporary"));
    expect((await deliver(event("subscribed", ADDR))).status).toBe(200);
    expect(writes).toHaveBeenCalledTimes(1);
    expect((await incident("missing_signature"))?.count).toBe(1);
    expect((await deliver(event("confirmed", ADDR))).status).toBe(200);
    expect((await incident("missing_signature"))?.count).toBe(2);
    await deliver({}, missing);
    await deliver({}, missing);
    expect((await incident("missing_signature"))?.count).toBe(2);
    await deliver(event("unsubscribed", ADDR));
    expect((await incident("missing_signature"))?.count).toBe(4);
  });

  it("does not double-count a batch when two verified deliveries overlap", async () => {
    const missing = { headers: { "content-type": "application/json" } };
    await deliver({}, missing);
    await deliver({}, missing);
    const results = await Promise.all([deliver({}), deliver({})]);
    expect(results.map(r => r.status)).toEqual([400, 400]);
    expect((await incident("missing_signature"))?.count).toBe(2);
    expect((await incident("missing_event_id"))?.count).toBe(2);
  });

  it("caps active campaign windows and reclaims expired slots", async () => {
    const { Repo } = await import("../src/db.ts");
    const writes = vi.spyOn(Repo.prototype, "raiseIncident").mockResolvedValue(undefined);
    const refuse = (id: number) => deliver({}, {
      headers: { "content-type": "application/json" }, env: { CAMPAIGN_ID: "fixture-" + id },
    });
    for (let i = 0; i < 34; i++) expect((await refuse(i)).status).toBe(401);
    expect(writes).toHaveBeenCalledTimes(32);
    // An over-capacity entry must not evict a still-active throttle.
    await refuse(0);
    expect(writes).toHaveBeenCalledTimes(32);
    vi.mocked(Date.now).mockReturnValue(sampleTime + 60_000);
    await refuse(33);
    expect(writes).toHaveBeenCalledTimes(33);
  });

  it("refuses invalid incident increments without changing the stored count", async () => {
    const repo = await seedCampaign();
    const fingerprint = "subscribe_webhook:missing_signature";
    for (const n of [0, -1, 0.5, Number.MAX_SAFE_INTEGER + 1]) {
      await expect(repo.raiseIncident(fingerprint, "warning", "synthetic", n)).rejects.toThrow(RangeError);
    }
    expect(await incident("missing_signature")).toBeNull();
  });

  it("a body changed after signing is rejected", async () => {
    const body = JSON.stringify(event("subscribed", ADDR));
    const headers = await signatureHeaders(SECRET, body);
    const res = await deliver(body.replace("subscribed", "confirmed"), { headers });
    expect(res.status).toBe(401);
    expect(await latestCount()).toBeNull();
  });

  it("a replayed verified event id is rejected and the count is unchanged", async () => {
    await deliver(event("subscribed", ADDR));
    const confirm = event("confirmed", ADDR);
    expect((await deliver(confirm)).status).toBe(200);
    await deliver(event("unsubscribed", ADDR));
    expect(await latestCount()).toBe(0);
    const res = await deliver(confirm);
    expect(res.status).toBe(409);
    expect(await res.json()).toEqual({ error: "replay" });
    expect(await latestCount()).toBe(0);
    const inc = await incident("replay");
    expect(inc?.count).toBe(1);
    expect(inc?.message).toMatch(/^subscribe webhook delivery rejected: replay \(event [0-9a-f]{16}\)$/);
  });

  it("an out-of-window delivery (stale or future) is rejected", async () => {
    const now = Math.floor(Date.now() / 1000);
    for (const ts of [now - WINDOW_SECONDS - 5, now + WINDOW_SECONDS + 5]) {
      const res = await deliver(event("subscribed", ADDR), { ts });
      expect(res.status).toBe(401);
      expect(await res.json()).toEqual({ error: "stale_timestamp" });
    }
    expect(await latestCount()).toBeNull();
    expect((await incident("stale_timestamp"))?.count).toBe(1);
    await deliver(event("subscribed", ADDR));
    expect((await incident("stale_timestamp"))?.count).toBe(2);
  });

  it("without the webhook secret every delivery is refused not_configured", async () => {
    const res = await deliver(event("subscribed", ADDR), { env: { SUBSCRIBE_WEBHOOK_SECRET: undefined } });
    expect(res.status).toBe(503);
    expect(await res.json()).toEqual({ error: "not_configured" });
    expect(await incident("not_configured")).toEqual({
      count: 1, message: "subscribe webhook delivery rejected: not_configured",
    });
    await deliver({}, { env: { SUBSCRIBE_WEBHOOK_SECRET: undefined } });
    expect((await incident("not_configured"))?.count).toBe(1);
    vi.mocked(Date.now).mockReturnValue(sampleTime + 60_000);
    await deliver({}, { env: { SUBSCRIBE_WEBHOOK_SECRET: undefined } });
    expect((await incident("not_configured"))?.count).toBe(3);
    expect(await latestCount()).toBeNull();
  });

  it("malformed JSON, unknown events, missing ids and oversize bodies are refused by name", async () => {
    const cases: [unknown, string][] = [
      ["{not json " + ADDR, "malformed_body"],
      [[event("subscribed", ADDR)], "malformed_body"],
      [event("opened", ADDR), "unknown_event"],
      [{ event: "subscribed", email: ADDR }, "missing_event_id"],
      [event("subscribed", ADDR, { pad: "x".repeat(20_000) }), "too_large"],
    ];
    for (const [payload, reason] of cases) {
      const res = await deliver(payload);
      expect(await incident(reason)).not.toBeNull();
      const text = await res.text();
      expect(JSON.parse(text)).toEqual({ error: reason });
      expect(text).not.toContain(ADDR);
    }
    expect(logged.join("\n").toLowerCase()).not.toContain(ADDR);
    expect(await everythingOutsideSubscriberArea()).not.toContain(ADDR);
  });

  // A body sent without Content-Length (chunked) carries no declared size, and the route reads it
  // before it can check the signature, so the read itself must stop at the cap.
  function streamed(text: string, repeat = 1): { stream: ReadableStream<Uint8Array>; pulled: () => number } {
    const piece = new TextEncoder().encode(text);
    let sent = 0, pulls = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (pulls === repeat) { controller.close(); return; }
        pulls += 1; sent += piece.byteLength; controller.enqueue(piece);
      },
    });
    return { stream, pulled: () => sent };
  }

  it("an unsigned oversize body without a length is cut off at the cap, not read whole", async () => {
    const big = streamed("x".repeat(4096), 1024); // 4 MiB offered
    const headers = { [TIMESTAMP_HEADER]: String(Math.floor(Date.now() / 1000)), [SIGNATURE_HEADER]: "0".repeat(64), "content-type": "application/json" };
    const request = new Request(URL_, { method: "POST", body: big.stream, headers, duplex: "half" } as RequestInit);
    expect(request.headers.get("content-length")).toBeNull();
    const res = await call(request, { SUBSCRIBE_WEBHOOK_SECRET: SECRET });
    expect(res.status).toBe(413);
    expect(await res.json()).toEqual({ error: "too_large" });
    expect(big.pulled()).toBeGreaterThan(MAX_BODY_BYTES);
    expect(big.pulled()).toBeLessThanOrEqual(128 * 1024);
    expect(await incident("too_large")).not.toBeNull();
  });

  it("a chunked body of exactly the cap is read and judged; one byte more is too_large", async () => {
    const headers = () => ({ [TIMESTAMP_HEADER]: String(Math.floor(Date.now() / 1000)), [SIGNATURE_HEADER]: "0".repeat(64), "content-type": "application/json" });
    const send = (n: number) => call(new Request(URL_, { method: "POST", body: streamed("x".repeat(n)).stream, headers: headers(), duplex: "half" } as RequestInit), { SUBSCRIBE_WEBHOOK_SECRET: SECRET });
    const atCap = await send(MAX_BODY_BYTES);
    expect(atCap.status).toBe(401);
    expect(await atCap.json()).toEqual({ error: "bad_signature" });
    const over = await send(MAX_BODY_BYTES + 1);
    expect(over.status).toBe(413);
    expect(await over.json()).toEqual({ error: "too_large" });
  });

  it("a signed delivery sent without a length is still verified and recorded", async () => {
    const body = JSON.stringify(event("subscribed", ADDR));
    const half = body.length >> 1;
    const parts = [body.slice(0, half), body.slice(half)].map((p) => new TextEncoder().encode(p));
    const stream = new ReadableStream<Uint8Array>({ pull(controller) { const next = parts.shift(); if (next) controller.enqueue(next); else controller.close(); } });
    const request = new Request(URL_, { method: "POST", body: stream, headers: await signatureHeaders(SECRET, body), duplex: "half" } as RequestInit);
    expect(request.headers.get("content-length")).toBeNull();
    expect((await call(request, { SUBSCRIBE_WEBHOOK_SECRET: SECRET })).status).toBe(200);
    expect((await deliver(event("confirmed", ADDR))).status).toBe(200);
    expect(await latestCount()).toBe(1);
  });

  it("with BREVO_API_KEY absent the route still records and send_newsletter still fails brevo_not_configured", async () => {
    const noKey = { ...env, SUBSCRIBE_WEBHOOK_SECRET: SECRET, BREVO_API_KEY: undefined } as Env;
    await deliver(event("subscribed", ADDR), { env: { BREVO_API_KEY: undefined } });
    expect((await deliver(event("confirmed", ADDR), { env: { BREVO_API_KEY: undefined } })).status).toBe(200);
    expect(await latestCount()).toBe(1);
    const repo = await seedCampaign();
    const html = "<p>Update</p><p><a href=\"{{ unsubscribe }}\">Unsubscribe</a></p>";
    const { row } = await repo.propose("send_newsletter", null, { subject: "x", html, text: "" }, "subscribe-webhook-nl-" + crypto.randomUUID(), ORG.email);
    await approveAction(repo, row.action_id, ORG);
    const done = await executeAction(repo, noKey, row.action_id, ORG, defaultExecutors(noKey));
    expect(done.error).toMatch(/^brevo_not_configured: BREVO_API_KEY/);
  });
});

describe("addresses", () => {
  it("handles +, long local parts, IDN domains and malformed addresses by name, never echoing them", async () => {
    expect((await deliver(event("subscribed", "reader+alpr@example.invalid"))).status).toBe(200);
    expect((await deliver(event("subscribed", "Reader@bücher.example.invalid"))).status).toBe(200);
    const stored = (await env.DB.prepare("SELECT address FROM subscriber ORDER BY address").all<{ address: string }>()).results.map((r) => r.address);
    expect(stored).toEqual(["reader+alpr@example.invalid", "reader@xn--bcher-kva.example.invalid"]);
    const long = "a".repeat(65) + "@example.invalid";
    const bad: [string, string][] = [[long, "address_too_long"], ["not-an-address", "malformed_address"], ["a@b@example.invalid", "malformed_address"],
      ["reader@example.invalid/x", "malformed_address"], [".dot@example.invalid", "malformed_address"], ["reader@localhost", "malformed_address"]];
    for (const [addr, reason] of bad) {
      const res = await deliver(event("subscribed", addr));
      expect(res.status).toBe(400);
      const text = await res.text();
      expect(JSON.parse(text)).toEqual({ error: reason });
      expect(text).not.toContain(addr);
    }
    expect(await latestCount()).toBe(0);
  });
});

describe("cold start", () => {
  it("retains the first incident across isolates without a valid delivery", async () => {
    const bindings = { DB: env.DB, CAMPAIGN_ID: env.CAMPAIGN_ID };
    for (const count of [1, 2]) {
      vi.resetModules();
      const { subscribeWebhook } = await import("../src/routes/subscribe_webhook.ts");
      for (let i = 0; i < 3; i++) {
        const res = await subscribeWebhook.request("/", { method: "POST" }, bindings);
        expect(res.status).toBe(503);
      }
      expect(await incident("not_configured")).toEqual({
        count, message: "subscribe webhook delivery rejected: not_configured",
      });
    }
    expect(await latestCount()).toBeNull();
  });
});

describe("the address stays in the subscriber area", () => {
  it("persists the event kind without a subscriber identifier and still rejects duplicates", async () => {
    const delivery = event("subscribed", ADDR);
    expect((await deliver(delivery)).status).toBe(200);
    const row = await env.DB.prepare("SELECT payload_json FROM subscriber_event WHERE kind = 'webhook'").first<{ payload_json: string }>();
    expect(JSON.parse(row!.payload_json)).toEqual({ event: "subscribed" });
    expect((await deliver(delivery)).status).toBe(409);
  });

  it("projects legacy webhook payloads for backup without rewriting the audit log", async () => {
    const repo = await seedCampaign();
    const legacy = JSON.stringify({ event: "confirmed", address_hash: "old-address", event_id_hash: "old-event", extra: "other" });
    const receipt = await repo.createSubscriberEvent({
      provider: "brevo", kind: "webhook", payload_json: legacy, occurred_at: "2026-01-01T00:00:00Z",
    });
    const counts = JSON.stringify({ count: 8, source: "confirmed_rows" });
    await repo.createSubscriberEvent({
      provider: "brevo", kind: "list_count", payload_json: counts, occurred_at: "2026-01-01T00:00:01Z",
    });
    const backup = await exportResponse(repo, env.CAMPAIGN_ID).json<{
      rows: { subscriber_event: { event_id: string; kind: string; payload_json: string }[] };
    }>();
    const rows = backup.rows.subscriber_event;
    expect(rows).toHaveLength(2);
    const eventRow = rows.find((row) => row.kind === "webhook")!;
    expect(eventRow.event_id).toBe(receipt.event_id);
    expect(JSON.parse(eventRow.payload_json)).toEqual({ event: "confirmed" });
    expect(rows.find((row) => row.kind === "list_count")?.payload_json).toBe(counts);
    expect((await repo.latestSubscriberEvent("webhook"))?.payload_json).toBe(legacy);
  });

  it("does not export unexpected or unreadable webhook content", async () => {
    const repo = await seedCampaign();
    const payloads = ["incomplete", "null", '{"event":"private-example"}', '{"event":{"id":4}}'];
    for (const payload_json of payloads) {
      await repo.createSubscriberEvent({
        provider: "brevo", kind: "webhook", payload_json, occurred_at: "2026-01-01T00:00:00Z",
      });
    }
    const backup = await exportResponse(repo, env.CAMPAIGN_ID).json<{
      rows: { subscriber_event: { payload_json: string }[] };
    }>();
    expect(backup.rows.subscriber_event.map((r) => r.payload_json)).toEqual(payloads.map(() => "{}"));
  });

  it("after a full run the synthetic address appears only in the subscriber table", async () => {
    await deliver(event("subscribed", ADDR));
    await deliver(event("confirmed", ADDR));
    await deliver(event("subscribed", ADDR2));
    await deliver(event("bounced", ADDR2));
    await deliver(event("confirmed", ADDR)); // duplicate
    await deliver(event("subscribed", ADDR), { secret: "wrong-secret-0123456789" }); // pragma: allowlist secret -- synthetic wrong secret only
    const confirm = event("confirmed", ADDR2);
    await deliver(confirm);
    await deliver(confirm); // replay
    const area = (await env.DB.prepare("SELECT address FROM subscriber").all<{ address: string }>()).results.map((r) => r.address).sort();
    expect(area).toEqual([ADDR, ADDR2]);
    const outside = await everythingOutsideSubscriberArea();
    expect(outside).not.toContain(ADDR);
    expect(outside).not.toContain(ADDR2);
    expect(outside).toContain("list_count");
    expect(logged.join("\n").toLowerCase()).not.toContain("@example.invalid");
    // The D1 export (backups) never carries the subscriber area.
    expect(EXPORT_TABLES as readonly string[]).not.toContain("subscriber");
    const exported = await (await call(new Request("https://workspace.example.invalid/api/runner/export.json", { headers: runnerHeaders() }))).text();
    expect(exported).not.toContain(ADDR);
    expect(exported).not.toContain(ADDR2);
    expect(exported).not.toContain("address_hash");
    expect(exported).not.toContain("event_id_hash");
    const repo = await seedCampaign();
    const page = V.subscribers(await repo.subscriberEvents(), [], [], null, null).toString().toLowerCase();
    expect(page).not.toContain(ADDR);
    const dash = V.dashboard(await repo.campaign(), await repo.counts(), await repo.incidents(), await repo.runs(), []).toString().toLowerCase();
    expect(dash).not.toContain(ADDR);
  }, 30_000);

  it("static: no send, mail client, export, CSV writer or log call in the subscribe code", () => {
    for (const src of [routeSource, areaSource]) {
      const code = src.split("\n").filter((l) => !l.trim().startsWith("//")).join("\n");
      expect(code).not.toMatch(/\bfetch\s*\(|\.send\s*\(|sendEmail|FetchBrevo|Brevo\w*Client|executeAction|mailExecutor/);
      expect(code).not.toMatch(/console\.|text\/csv|\.csv\b|EXPORT_TABLES|PUBLIC_BUCKET|ORIGINALS/);
    }
  });
});
