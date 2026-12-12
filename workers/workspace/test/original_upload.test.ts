import { env } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { bytesToHex, sha256Hex } from "@deflock/shared/ids";
import { call, runnerHeaders, seedCampaign } from "./helpers.ts";

const url = "https://workspace.example.invalid/api/runner/originals/";
const encode = (s: string) => new TextEncoder().encode(s);

function request(sha: string, length: number | string | null, ...parts: string[]) {
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      const next = parts.shift();
      if (next === undefined) controller.close();
      else controller.enqueue(encode(next));
    },
  });
  const req = new Request(url + sha, { method: "PUT", headers: runnerHeaders({ "content-type": "text/plain" }), body });
  if (length !== null) req.headers.set("content-length", String(length));
  return req;
}

async function expectAbsent(sha: string) {
  expect(await env.ORIGINALS.head("originals/" + sha)).toBeNull();
  expect(await env.DB.prepare("SELECT byte_count FROM original WHERE sha256 = ?").bind(sha).first()).toBeNull();
}

describe("runner original uploads", () => {
  it("refuses an oversized declaration without consuming the body", async () => {
    await seedCampaign();
    const sha = await sha256Hex("small");
    const req = request(sha, 128 * 1024 * 1024 + 1, "small");
    expect((await call(req)).status).toBe(413);
    expect(req.bodyUsed).toBe(false);
    await expectAbsent(sha);
  });

  it("rejects both truncated and overlong bodies even if the supplied bytes match the digest", async () => {
    await seedCampaign();
    const sha = await sha256Hex("abcd");
    for (const length of [5, 2, 0, "4.0", -1]) {
      const response = await call(request(sha, length, "ab", "cd"));
      expect(response.status, String(length)).toBe(400);
      await expectAbsent(sha);
    }
    expect((await call(request(sha, 4, "abcd", "extra"))).status).toBe(400);
    await expectAbsent(sha);
  });

  it.each([128, 129])("enforces the 128 MiB limit on a lengthless %i MiB upload", async (mib) => {
    await seedCampaign();
    let sent = 0, aborts = 0, parts = 0, completed = 0;
    const part = new Uint8Array(1024 * 1024);
    // Hash the full fixture separately from the request without materialising it in memory.
    const expected = new crypto.DigestStream("SHA-256");
    const writer = expected.getWriter();
    for (let i = 0; i < mib; i++) await writer.write(part);
    await writer.close();
    writer.releaseLock();
    const sha = bytesToHex(new Uint8Array(await expected.digest));
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (sent === mib) controller.close();
        else { controller.enqueue(part); sent++; }
      },
    });
    const bucket = {
      head: async () => null,
      createMultipartUpload: async () => ({
        uploadPart: async (partNumber: number, data: Uint8Array) => {
          expect(partNumber).toBe(++parts);
          expect(data.byteLength).toBe(8 * 1024 * 1024);
          return { partNumber, etag: String(partNumber) };
        },
        complete: async (finished: R2UploadedPart[]) => { completed = finished.length; },
        abort: async () => { aborts++; },
      }),
    } as unknown as R2Bucket;
    const res = await call(new Request(url + sha, { method: "PUT", headers: runnerHeaders(), body }), { ORIGINALS: bucket });
    if (mib === 128) {
      expect(res.status).toBe(201);
      expect(await res.json()).toEqual({ sha256: sha, byte_count: 128 * part.length, created: true });
      expect([parts, aborts, completed]).toEqual([16, 0, 16]);
    } else {
      expect(res.status).toBe(413);
      expect([parts, aborts, completed]).toEqual([15, 1, 0]);
      await expectAbsent(sha);
    }
  });

  it("commits multipart bytes only after checking the exact digest and length", async () => {
    await seedCampaign();
    const bytes = new Uint8Array(8 * 1024 * 1024 + 2);
    bytes.set([1, 2, 3], bytes.length - 3);
    const sha = await sha256Hex(bytes);
    const wrong = await sha256Hex("not these bytes");
    function send(expected: string, length: number | null) {
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(bytes.subarray(0, bytes.length - 3));
          controller.enqueue(bytes.subarray(bytes.length - 3));
          controller.close();
        },
      });
      const req = new Request(url + expected, { method: "PUT", headers: runnerHeaders(), body });
      if (length !== null) req.headers.set("content-length", String(length));
      return call(req);
    }
    expect((await send(wrong, null)).status).toBe(400);
    await expectAbsent(wrong);
    expect((await send(sha, bytes.length + 1)).status).toBe(400);
    await expectAbsent(sha);
    const res = await send(sha, bytes.length);
    expect(res.status).toBe(201);
    expect(await res.json()).toEqual({ sha256: sha, byte_count: bytes.length, created: true });
    const saved = await env.ORIGINALS.get("originals/" + sha);
    expect(saved?.size).toBe(bytes.length);
    expect(await sha256Hex(await saved!.arrayBuffer())).toBe(sha);
    expect((await send(sha, null)).status).toBe(200);
  });

  it("aborts started parts if the caller disconnects or storage fails", async () => {
    await seedCampaign();
    const bytes = new Uint8Array(8 * 1024 * 1024 + 1);
    const sha = await sha256Hex(bytes);
    for (const fault of ["read", "upload", "complete", "abort"]) {
      let sent = false, aborted = 0;
      const body = new ReadableStream<Uint8Array>({
        pull(controller) {
          if (!sent) {
            controller.enqueue(bytes);
            sent = true;
          } else if (fault === "read") controller.error(new Error("synthetic disconnect"));
          else controller.close();
        },
      });
      const bucket = {
        head: async () => null,
        createMultipartUpload: async () => ({
          uploadPart: async (partNumber: number) => {
            if (fault === "upload") throw new Error("synthetic storage failure");
            return { partNumber, etag: String(partNumber) };
          },
          complete: async () => { throw new Error("synthetic completion failure"); },
          abort: async () => {
            aborted++;
            if (fault === "abort") throw new Error("synthetic cleanup failure");
          },
        }),
      } as unknown as R2Bucket;
      const req = new Request(url + sha, { method: "PUT", headers: runnerHeaders(), body });
      const res = await call(req, { ORIGINALS: bucket });
      expect(res.status, fault).toBe(fault === "read" ? 400 : 500);
      expect(aborted, fault).toBe(1);
      expect(req.body!.locked, fault).toBe(false);
      await expectAbsent(sha);
    }
  });

  it("checks the digest before storing a new upload and again on replay", async () => {
    await seedCampaign();
    const sha = await sha256Hex("hello");
    const mismatch = () => call(request(sha, 5, "he", "lp!"));
    const wrong = await mismatch();
    expect(wrong.status).toBe(400);
    expect(await wrong.json()).toMatchObject({ error: "hash mismatch", expected: sha, actual: await sha256Hex("help!") });
    await expectAbsent(sha);
    const stored = await call(request(sha, 5, "h", "ell", "o"));
    expect(stored.status).toBe(201);
    expect(await stored.json()).toEqual({ sha256: sha, byte_count: 5, created: true });
    expect((await mismatch()).status).toBe(400);
    expect((await call(request(sha, 5, "hello"))).status).toBe(200);
    const obj = await env.ORIGINALS.get("originals/" + sha);
    expect(obj?.httpMetadata?.contentType).toBe("text/plain");
    expect(await obj?.text()).toBe("hello");
  });

  it("recovers a missing database row after storage without rewriting the object", async () => {
    await seedCampaign();
    const text = "Café — original";
    const sha = await sha256Hex(text);
    const key = "originals/" + sha;
    const size = encode(text).byteLength;
    const stored = await env.ORIGINALS.put(key, text, { httpMetadata: { contentType: "text/plain" } });
    const read = () => call(new Request(url + sha, { headers: runnerHeaders() }));
    expect((await read()).status).toBe(404);

    // Model a retry after only the R2 write succeeded. No second write is available.
    const bucket = { head: (path: string) => env.ORIGINALS.head(path) } as unknown as R2Bucket;
    const retry = (value: string) => call(request(sha, null, value), { ORIGINALS: bucket });
    expect((await retry("wrong bytes")).status).toBe(400);
    expect((await read()).status).toBe(404);
    const repaired = await retry(text);
    expect(repaired.status).toBe(201);
    expect(await repaired.json()).toEqual({ sha256: sha, byte_count: size, created: true });
    expect((await retry(text)).status).toBe(200);
    const restored = await read();
    expect(restored.status).toBe(200);
    expect(restored.headers.get("content-length")).toBe(String(size));
    expect(await restored.text()).toBe(text);
    expect((await env.ORIGINALS.head(key))?.version).toBe(stored.version);
  });

  it("preserves empty and short lengthless originals", async () => {
    await seedCampaign();
    for (const [value, length] of [["", 0], ["no length", null], ["a", 1]] as const) {
      const sha = await sha256Hex(value);
      const res = await call(request(sha, length, value));
      expect(res.status, String(length)).toBe(201);
      expect(await res.json()).toEqual({ sha256: sha, byte_count: value.length, created: true });
      expect(await (await env.ORIGINALS.get("originals/" + sha))?.text()).toBe(value);
    }
  });
});
