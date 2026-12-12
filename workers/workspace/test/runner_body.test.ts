import { env } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { sha256Hex } from "@deflock/shared/ids";
import { call, leaseExactly, runnerHeaders, seedCampaign } from "./helpers.ts";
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
      ["/jobs/example/result", 6144], ["/proposals", 512], ["/correspondence", 512],
    ] as const) {
      const body = proposal("sample").padEnd(kib * 1024 + 1);
      expect((await post(path, body)).status, path).toBe(413);
      expect((await post(path, body, { "content-length": "1" })).status, path).toBe(413);
    }
    expect(await repo.actions()).toHaveLength(before);
  });

  it("persists a large digest, replays it exactly and leases its followup once", async () => {
    const repo = await seedCampaign();
    const { row } = await repo.enqueueJob("digest", crypto.randomUUID(), {});
    const claim_token = await leaseExactly(row.job_id);
    const hits = Array.from({ length: 10_000 }, (_, i) => ({ page: i + 1, statement: "Sample entry ".repeat(4) }));
    const outputs = {
      hit_count: hits.length, digest_row: { digest_json: { hits } },
      followups: [{ kind: "extract", inputs: { sha256: "a".repeat(64) } }],
    };
    const text = JSON.stringify({ claim_token, status: "done", outputs });
    expect(encode(text).length).toBeGreaterThan(512 * 1024);
    const path = "/jobs/" + row.job_id + "/result";
    const response = await post(path, text);
    expect(response.status).toBe(200);
    const saved = JSON.parse((await repo.job(row.job_id))!.outputs_json!);
    expect(saved.digest_row.digest_json.hits).toEqual(hits);
    const accepted = (await response.json()) as { followups: string[] };
    expect(accepted.followups).toHaveLength(1);
    expect(await (await post(path, text)).json()).toEqual(accepted);
    expect((await repo.leaseJob(60))?.job_id).toBe(accepted.followups[0]);
    expect(await repo.leaseJob(60)).toBeNull();
  });

  it("rejects all 201 followups before any effects and still accepts exactly 200 on the same lease", async () => {
    const repo = await seedCampaign();
    const { row } = await repo.enqueueJob("extract", crypto.randomUUID(), {});
    const claim_token = await leaseExactly(row.job_id);
    const path = "/jobs/" + row.job_id + "/result";
    const followups = Array.from({ length: 201 }, (_, i) => ({
      kind: "extract", inputs: { sha256: i.toString(16).padStart(64, "0") },
    }));
    const send = () => post(path, JSON.stringify({ claim_token, status: "done", outputs: { followups } }));
    expect((await send()).status).toBe(413);
    expect((await repo.job(row.job_id))?.state).toBe("leased");
    expect(await repo.leaseJob(60)).toBeNull();

    followups.pop();
    const response = await send();
    expect(response.status).toBe(200);
    const accepted = await response.json() as { followups: string[] };
    expect(new Set(accepted.followups).size).toBe(200);
    expect(await (await send()).json()).toEqual(accepted);
    // Verify the actual queue and leave no followups pending in the shared test database.
    const leased = new Set<string>();
    for (let i = 0; i < 200; i++) leased.add((await repo.leaseJob(3600))!.job_id);
    expect(leased).toEqual(new Set(accepted.followups));
    expect(await repo.leaseJob(60)).toBeNull();
  }, 30_000);

  it("keeps the bigger structure budget specific to results", () => {
    const many = Array(200_000).fill(1);
    expect(withinJsonLimits(many)).toBe(false);
    expect(withinJsonLimits(many, "result")).toBe(true);
    expect(withinJsonLimits([...many, 2], "result")).toBe(false);
    expect(withinJsonLimits("x".repeat(1_950_000), "result")).toBe(true);
    expect(withinJsonLimits("x".repeat(1_950_001), "result")).toBe(false);
  });

  it("rejects excess result storage before committing any effects", async () => {
    const repo = await seedCampaign();
    const { row } = await repo.enqueueJob("extract", crypto.randomUUID(), {});
    const claim_token = await leaseExactly(row.job_id);
    const path = "/jobs/" + row.job_id + "/result";
    const outputs = { note: "é".repeat(1_000_000), followups: [{ kind: "extract", inputs: {} }] };
    expect((await post(path, JSON.stringify({ claim_token, status: "done", outputs }))).status).toBe(413);
    expect((await repo.job(row.job_id))?.state).toBe("leased");
    expect(await repo.leaseJob(60)).toBeNull();
    expect((await post(path, JSON.stringify({ claim_token, status: "done", outputs: {} }))).status).toBe(200);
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
