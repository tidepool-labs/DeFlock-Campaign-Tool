import { env } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { sha256Hex } from "@deflock/shared/ids";
import { call, runnerHeaders, seedCampaign } from "./helpers.ts";
import { readBounded, withinJsonLimits } from "../src/runner_body.ts";

const base = "https://workspace.example.invalid/api/runner";
const proposal = (details: unknown) => JSON.stringify({
  kind: "send_request", idempotency_key: "sample", proposed_by: "sample", proposal: { details },
});
const encode = (text: string) => new TextEncoder().encode(text);

function chunks(...parts: Uint8Array[]) {
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      const next = parts.shift();
      if (next) controller.enqueue(next);
      else controller.close();
    },
  });
}

function post(path: string, text: string, headers: Record<string, string> = {}) {
  const bytes = encode(text);
  return call(new Request(base + path, {
    method: "POST", headers: runnerHeaders(headers), body: chunks(bytes.subarray(0, 2), bytes.subarray(2)),
  }));
}

describe("runner body budgets", () => {
  it("keeps the exact bytes with an inaccurate length and refuses a large declaration early", async () => {
    const body = () => chunks(encode("ab"), encode("cd"));
    const request = new Request(base, { method: "PUT", body: body() });
    request.headers.set("content-length", "1");
    expect(await readBounded(request, 4)).toEqual(encode("abcd"));
    const early = new Request(base, { method: "PUT", body: body() });
    early.headers.set("content-length", "5");
    expect(await readBounded(early, 4)).toBeNull();
    expect(early.bodyUsed).toBe(false);
  });

  it("includes the structure boundaries and shares the entry count across siblings", () => {
    let nested: unknown = "leaf";
    for (let i = 0; i < 32; i++) nested = [nested];
    expect(withinJsonLimits(nested)).toBe(true);
    expect(withinJsonLimits([nested])).toBe(false);
    const parts = { ["k".repeat(256)]: Array(4095).fill(1), other: Array(4095).fill(1) };
    expect(withinJsonLimits(parts)).toBe(true);
    parts.other.push(1);
    expect(withinJsonLimits(parts)).toBe(false);
  });

  it("counts actual bytes for every POST before running a handler", async () => {
    const repo = await seedCampaign();
    const before = (await repo.actions()).length;
    for (const [path, kib] of [
      ["/jobs/example/renew", 4], ["/readiness", 64], ["/receipts", 64],
      ["/jobs/example/result", 512], ["/proposals", 512], ["/correspondence", 512],
    ] as const) {
      const body = proposal("sample").padEnd(kib * 1024 + 1);
      expect((await post(path, body)).status, path).toBe(413);
      expect((await post(path, body, { "content-length": "1" })).status, path).toBe(413);
    }
    expect(await repo.actions()).toHaveLength(before);
  });

  it("accepts a valid proposal exactly at the byte and string limits", async () => {
    const repo = await seedCampaign();
    const before = (await repo.actions()).length;
    const body = proposal("x".repeat(256 * 1024)).padEnd(512 * 1024);
    expect((await post("/proposals", body)).status).toBe(201);
    expect(await repo.actions()).toHaveLength(before + 1);
  });

  it("checks structure before saving and keeps malformed JSON at 400", async () => {
    const repo = await seedCampaign();
    const before = (await repo.actions()).length;
    let nested: unknown = "leaf";
    for (let i = 0; i < 33; i++) nested = [nested];
    for (const value of [nested, Array(8193).fill(1), "a".repeat(256 * 1024 + 1), { ["k".repeat(257)]: 1 }]) {
      expect((await post("/proposals", proposal(value))).status).toBe(413);
    }
    expect((await post("/proposals", "{")).status).toBe(400);
    const malformed = new Request(base + "/proposals", { method: "POST", headers: runnerHeaders(),
      body: chunks(new Uint8Array([0xff])) });
    expect((await call(malformed)).status).toBe(400);
    expect(await repo.actions()).toHaveLength(before);
  });

  it("stops reading a site upload above the limit before staging it", async () => {
    await seedCampaign();
    const block = new Uint8Array(1024 * 1024);
    let reads = 0;
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (++reads <= 20) controller.enqueue(block);
        else controller.close();
      },
    });
    const headers = runnerHeaders({ "x-object-sha256": await sha256Hex(block) });
    const res = await call(new Request(base + "/site/demo/static.css", { method: "PUT", body, headers }));
    expect(res.status).toBe(413);
    expect(reads).toBeLessThan(20);
    expect(await env.PUBLIC_BUCKET.head("sites/demo/static.css")).toBeNull();
  });
});
