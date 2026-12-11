import { env } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { approveAction, executeAction, ApprovalError } from "../src/approvals.ts";
import type { AccessIdentity } from "../src/auth.ts";
import type { Env } from "../src/env.ts";
import { sha256Hex } from "@deflock/shared/ids";
import { sealSite, stagedDigest, stageFile } from "../src/site_artifacts.ts";
import { call, makeSigner, organizerRequest, runnerHeaders, seedCampaign, stageIndex } from "./helpers.ts";

const ORG: AccessIdentity = { email: "organizer@example.invalid", sub: "s", issued_at: 0, expires_at: 0 };

describe("approval cards", () => {
  it("approval requires an identity and a proposed card", async () => {
    const repo = await seedCampaign();
    const { row } = await repo.propose("deploy_site", null, { site_version: "v1" }, "d1", "job_1");
    await expect(approveAction(repo, row.action_id, { email: "" } as AccessIdentity)).rejects.toThrow(ApprovalError);
    await expect(approveAction(repo, row.action_id, undefined as unknown as AccessIdentity)).rejects.toThrow(/identity/);
    const approved = await approveAction(repo, row.action_id, ORG);
    expect(approved.state).toBe("approved");
    expect(approved.approved_by).toBe("organizer@example.invalid");
    await expect(approveAction(repo, row.action_id, ORG)).rejects.toThrow(/not proposed/);
  });

  it("execute refuses non-approved cards; send_request without a sender fails with sender_not_configured", async () => {
    const repo = await seedCampaign();
    const { row } = await repo.propose("send_request", null, { channel: "email", to: "records@example.invalid", subject: "Request", body_md: "Body" }, "s1", "job_2");
    await expect(executeAction(repo, env as Env, row.action_id, ORG)).rejects.toThrow(/only approved/);
    await approveAction(repo, row.action_id, ORG);
    const done = await executeAction(repo, env as Env, row.action_id, ORG);
    expect(done.state).toBe("failed");
    expect(done.error).toMatch(/^sender_not_configured: /);
    // a card with no executor at all stays approved
    await approveAction(repo, (await repo.propose("send_request", null, { channel: "email", subject: "x", body_md: "y" }, "s1b", "job_2b")).row.action_id, ORG);
    const empty = new Map();
    const stuck = (await repo.actions("approved"))[0];
    await expect(executeAction(repo, env as Env, stuck.action_id, ORG, empty)).rejects.toThrow(/no executor registered/);
    expect((await repo.action(stuck.action_id))!.state).toBe("approved");
  });

  it("deploy_site executes once, flips site_version and records a receipt", async () => {
    const repo = await seedCampaign();
    await repo.putSetting("site_version", "v0");
    const digest = await stageIndex(repo, "v1");
    const { row } = await repo.propose("deploy_site", null, { site_version: "v1", manifest_sha256: digest }, "d2", "job_3");
    await approveAction(repo, row.action_id, ORG);
    const done = await executeAction(repo, env as Env, row.action_id, ORG);
    expect(done.state).toBe("executed");
    expect(done.provider_receipt).toContain('"previous":"v0"');
    expect(JSON.parse(done.provider_receipt!).manifest_sha256).toBe(digest);
    expect(await repo.setting("site_version")).toBe("v1");
    expect(await env.CACHE.get("site_version")).toBe("v1");
    // idempotent: a second execute is a no-op returning the same receipt
    const again = await executeAction(repo, env as Env, row.action_id, ORG);
    expect(again.state).toBe("executed");
    expect(again.provider_receipt).toBe(done.provider_receipt);
    expect(again.executed_at).toBe(done.executed_at);
    // Retire the version from both settings. The seal must still stop additions.
    await repo.putSetting("site_version", "v3");
    await repo.putSetting("site_version_previous", "v2");
    async function upload(path: string, body: string) {
      const headers = runnerHeaders({ "content-type": "text/html", "x-object-sha256": await sha256Hex(body) });
      return call(new Request("https://workspace.example.invalid/api/runner/site/v1/" + path, { method: "PUT", headers, body }));
    }
    expect((await upload("index.html", "fixture")).status).toBe(201);
    expect((await upload("index.html", "different")).status).toBe(409);
    expect((await upload("extra.html", "extra")).status).toBe(409);
    expect(await env.PUBLIC_BUCKET.head("sites/v1/extra.html")).toBeNull();
  });

  it("an incomplete or different artifact set cannot change the selected version", async () => {
    const repo = await seedCampaign();
    await repo.putSetting("site_version", "previous");
    await env.CACHE.put("site_version", "previous");
    const version = "candidate";
    const digest = await stageIndex(repo, version);
    const bytes = new TextEncoder().encode("about");
    expect(await stageFile(env.PUBLIC_BUCKET, repo, version, "about.html", bytes, await sha256Hex(bytes), "text/html")).toBe(true);
    const proposal = { site_version: version, manifest_sha256: digest };
    const { row } = await repo.propose("deploy_site", null, proposal, "different", ORG.email);
    await approveAction(repo, row.action_id, ORG);
    const done = await executeAction(repo, env as Env, row.action_id, ORG);
    expect(done.state).toBe("failed");
    expect(done.error).toMatch(/^site_mismatch:/);
    expect(await repo.setting("site_version")).toBe("previous");
    expect(await env.CACHE.get("site_version")).toBe("previous");
    const full = await stagedDigest(env.PUBLIC_BUCKET, version);
    await env.PUBLIC_BUCKET.delete("sites/candidate/about.html"); // simulate an interrupted upload in the test bucket
    expect(await sealSite(env.PUBLIC_BUCKET, version, full)).toBe(false);
    expect(await stageFile(env.PUBLIC_BUCKET, repo, version, "about.html", bytes, await sha256Hex(bytes), "text/html")).toBe(true);
    expect(await sealSite(env.PUBLIC_BUCKET, version, full)).toBe(true);
    expect(await sealSite(env.PUBLIC_BUCKET, version, full)).toBe(true);
  });

  it("an upload concurrent with the last listing prevents sealing the old snapshot", async () => {
    const repo = await seedCampaign();
    const digest = await stageIndex(repo, "race");
    const bucket = env.PUBLIC_BUCKET;
    const interleaved = {
      get: bucket.get.bind(bucket), put: bucket.put.bind(bucket),
      async list(options: R2ListOptions) {
        const page = await bucket.list(options);
        const bytes = new TextEncoder().encode("footer");
        expect(await stageFile(bucket, repo, "race", "footer.html", bytes, await sha256Hex(bytes), "text/html")).toBe(true);
        return page;
      },
    } as R2Bucket;
    expect(await sealSite(interleaved, "race", digest)).toBe(false);
    expect(await sealSite(bucket, "race", await stagedDigest(bucket, "race"))).toBe(true);
  });

  it("refuses another build's receipt and an old card with no reviewed file digest", async () => {
    const repo = await seedCampaign();
    await repo.putSetting("site_version", "current");
    await env.CACHE.put("site_version", "current");
    const version = "bound";
    const digest = await stageIndex(repo, version);
    const { row: build } = await repo.enqueueJob("build_site", "bind", { site_version: version, manifest: { manifest_sha256: "a".repeat(64) } });
    await repo.db.prepare("UPDATE job SET state = 'done', outputs_json = ? WHERE job_id = ?")
      .bind(JSON.stringify({ version, manifest_sha256: digest, build_job_id: build.job_id, input_manifest_sha256: "b".repeat(64) }), build.job_id).run();
    for (const [name, fields] of Object.entries({ mismatched: { build_job_id: build.job_id }, missing: {} })) {
      const { row } = await repo.propose("deploy_site", null, { site_version: version, ...fields }, name, ORG.email);
      await approveAction(repo, row.action_id, ORG);
      const done = await executeAction(repo, env as Env, row.action_id, ORG);
      expect(done.state).toBe("failed");
      expect(done.error?.split(":")[0]).toBe(name === "missing" ? "site_mismatch" : "build_mismatch");
    }
    expect(await repo.setting("site_version")).toBe("current");
    expect(await env.CACHE.get("site_version")).toBe("current");
  });

  it("HTTP: approve uses the Access identity, POST /api/deploy-site executes", async () => {
    const repo = await seedCampaign();
    const signer = await makeSigner();
    const digest = await stageIndex(repo, "2026-09-30a");
    let r = await organizerRequest(signer, "lead@example.invalid", "/publish/propose", {
      method: "POST", headers: { "content-type": "application/json", accept: "application/json" },
      body: JSON.stringify({ site_version: "2026-09-30a" }),
    });
    const created = await call(r.request, r.overrides);
    expect(created.status).toBe(201);
    const row = await created.json<{ action_id: string; proposal_json: string }>();
    expect(JSON.parse(row.proposal_json).manifest_sha256).toBe(digest);
    r = await organizerRequest(signer, "lead@example.invalid", `/approvals/${row.action_id}/approve`, { method: "POST", headers: { accept: "application/json" } });
    let res = await call(r.request, r.overrides);
    expect(res.status).toBe(200);
    expect(((await res.json()) as { approved_by: string }).approved_by).toBe("lead@example.invalid");
    r = await organizerRequest(signer, "lead@example.invalid", "/api/deploy-site", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ action_id: row.action_id }) });
    res = await call(r.request, r.overrides);
    expect(res.status).toBe(200);
    expect(((await res.json()) as { site_version: string }).site_version).toBe("2026-09-30a");
    // unauthenticated approve is refused before touching the card
    const { row: other } = await repo.propose("deploy_site", null, { site_version: "x" }, "d4", "job_5");
    res = await call(new Request(`https://workspace.example.invalid/approvals/${other.action_id}/approve`, { method: "POST" }), r.overrides);
    expect(res.status).toBe(401);
    expect((await repo.action(other.action_id))!.state).toBe("proposed");
  });

  it("the approvals screen renders cards", async () => {
    const repo = await seedCampaign();
    await repo.propose("send_newsletter", null, { subject: "Update" }, "n1", "job_6");
    const signer = await makeSigner();
    const r = await organizerRequest(signer, "lead@example.invalid", "/approvals");
    const res = await call(r.request, r.overrides);
    expect(res.status).toBe(200);
    const text = await res.text();
    expect(text).toContain("send_newsletter");
    expect(text).toContain("Signed in as lead@example.invalid");
  });
});
