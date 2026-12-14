import { env } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { runScheduled } from "../src/cron.ts";
import type { Env } from "../src/env.ts";
import { handleInboundMail, messageId } from "../src/mail.ts";
import { seedCampaign } from "./helpers.ts";

function mail(id: string, subject: string) {
  const raw = `Message-ID: <${id}>\r\nFrom: records@example.invalid\r\nTo: requests@campaign.example.invalid\r\nSubject: ${subject}\r\nDate: Wed, 30 Sep 2026 10:00:00 +0000\r\n\r\nSynthetic body ${id}\r\n`;
  return { from: "records@example.invalid", to: "requests@campaign.example.invalid", headers: new Headers({ "message-id": `<${id}>`, subject, date: "Wed, 30 Sep 2026 10:00:00 +0000" }), raw: new TextEncoder().encode(raw) };
}

describe("inbound mail", () => {
  it("stores raw MIME by hash, creates one correspondence row per Message-ID and one classify job", async () => {
    const repo = await seedCampaign();
    const first = await handleInboundMail(mail("abc@example.invalid", "Acknowledgement"), env as Env);
    expect(first.deduplicated).toBe(false);
    expect(first.job_id).toMatch(/^job_/);
    expect(await env.ORIGINALS.head("mail/" + first.raw_sha256)).not.toBeNull();
    const again = await handleInboundMail(mail("abc@example.invalid", "Acknowledgement"), env as Env);
    expect(again.deduplicated).toBe(true);
    expect(again.correspondence_id).toBe(first.correspondence_id);
    expect(again.job_id).toBeNull();
    // same Message-ID but different bytes (re-delivery with altered headers) still dedupes
    const altered = mail("abc@example.invalid", "Acknowledgement (resent)");
    const third = await handleInboundMail(altered, env as Env);
    expect(third.deduplicated).toBe(true);
    expect((await repo.inbox()).length).toBe(1);
    expect((await repo.jobs()).filter((j) => j.kind === "classify_mail").length).toBe(1);
    const row = await repo.correspondence(first.correspondence_id);
    expect(row?.received_at).toBe("2026-09-30T10:00:00.000Z");
    expect(row?.provider_message_id).toBe("abc@example.invalid");
  });

  // The dedupe key is read in one pass. Main's pattern /<([^>]+)>/ restarted at every "<" and re-read the rest
  // of the header each time: in this runtime 0.13 s for 128 KiB of "<" and 7.9 s for 1 MiB (a message may be 25 MiB).
  it("reads a Message-ID that is one long run of '<' in one pass and keeps it as the dedupe key", async () => {
    const long = new Headers({ "message-id": "<".repeat(1024 * 1024) });
    const started = performance.now();
    const id = messageId(long);
    const elapsed = performance.now() - started;
    expect(id?.length).toBe(1024 * 1024);
    expect(elapsed, `1 MiB of "<" took ${elapsed.toFixed(0)} ms`).toBeLessThan(500);
    // Through the handler: the whole value is the key, a second delivery dedupes on it, and an id that closes
    // after the run of "<" is still read from the first "<" to that ">".
    const repo = await seedCampaign();
    const hostile = "<".repeat(128 * 1024);
    const withId = (value: string, body: string) => ({ ...mail("unused@example.invalid", body), headers: new Headers({ "message-id": value }) });
    const first = await handleInboundMail(withId(hostile, "one"), env as Env);
    expect((await repo.correspondence(first.correspondence_id))?.provider_message_id).toBe(hostile);
    expect((await handleInboundMail(withId(hostile, "two"), env as Env)).deduplicated).toBe(true);
    const real = await handleInboundMail(withId(hostile + "tail@example.invalid>", "three"), env as Env);
    expect(real.deduplicated).toBe(false);
    expect((await repo.correspondence(real.correspondence_id))?.provider_message_id).toBe("<".repeat(128 * 1024 - 1) + "tail@example.invalid");
  });

  it("gives the same Message-ID as the pattern it replaces, for every header built from six pieces", () => {
    // main's function, word for word
    const before = (headers: Headers) => {
      const raw = headers.get("message-id");
      if (!raw) return null;
      const m = /<([^>]+)>/.exec(raw);
      return (m ? m[1] : raw).trim() || null;
    };
    const pieces = ["<", ">", "a", "@", " ", "\t"];
    let checked = 0;
    const walk = (value: string, depth: number) => {
      const headers = new Headers({ "message-id": value });
      expect(messageId(headers), JSON.stringify(value)).toBe(before(headers));
      checked++;
      if (depth < 6) for (const piece of pieces) walk(value + piece, depth + 1);
    };
    walk("", 0);
    expect(checked).toBe(55987);
    expect(messageId(new Headers())).toBeNull();
    expect(messageId(new Headers({ "message-id": " <> < a@b > <c@d>" }))).toBe("a@b");
  });
});

describe("cron", () => {
  it("creates a run receipt with intake/digest jobs, idempotent per slot, draft_followup for overdue requests", async () => {
    const repo = await seedCampaign();
    const t = Date.parse("2026-09-30T13:00:00Z");
    const a = await runScheduled(env as Env, t);
    expect(a.jobs_created).toBe(3); // intake, digest and the month's newsletter_draft
    const kinds = (await repo.jobs()).filter((j) => a.job_ids.includes(j.job_id)).map((j) => j.kind).sort();
    expect(kinds).toEqual(["digest", "intake", "newsletter_draft"]);
    const draft = (await repo.jobsByKind("newsletter_draft"))[0];
    expect(JSON.parse(draft.inputs_json)).toMatchObject({ trigger: "monthly", month: "2026-09" });
    expect(JSON.parse(draft.inputs_json).manifest.campaign.name).toBe("Example County ALPR Records");
    const b = await runScheduled(env as Env, t);
    expect(b.jobs_created).toBe(0);
    expect((await repo.runs()).length).toBeGreaterThanOrEqual(2);
    await repo.createRequest({
      agency_id: "ca-example-police", scope_id: "combined", scope_version: 1, subject: "s", body_md: "b", channel: "email", fee_cap_cents: 5000,
      state: "sent", sent_at: "2026-09-01T00:00:00Z", determination_due: "2026-09-11", extension_claimed_until: null, last_activity_at: null, next_action: null, external_ref: null,
    });
    const c = await runScheduled(env as Env, t + 60_000);
    expect(c.jobs_created).toBe(3); // new slot: intake, digest, draft_followup (same month: no second newsletter draft)
    expect((await repo.jobs()).filter((j) => j.kind === "draft_followup").length).toBe(1);
    const d = await runScheduled(env as Env, t + 120_000);
    expect(d.jobs_created).toBe(2); // follow-up for the same request/day is not duplicated
    const nextMonth = await runScheduled(env as Env, Date.parse("2026-10-01T07:00:00Z"));
    expect((await repo.jobs()).filter((j) => j.kind === "newsletter_draft").length).toBe(2);
    expect(nextMonth.jobs_created).toBe(4); // intake, digest, newsletter_draft, draft_followup (new day)
  });
});
