// GET /api/export.json: the campaign's exportable tables as one JSON document, streamed
// table by table so a large campaign does not buffer in memory. Originals are not
// included (they live in R2 and are fetched by hash); campaign_tool.backup.export_hosted
// combines both into the tar format documented in docs/BACKUP.md.
import { nowIso } from "@deflock/shared/ids";
import { EXPORT_TABLES, type Repo } from "./db.ts";
import { SUBSCRIBER_EVENTS } from "./subscribers.ts";

export const EXPORT_SCHEMA_VERSION = 1;

// Older webhook receipts also stored subscriber and provider-event hashes.
// Preserve the row and replay key, projecting only the known lifecycle event.
// No malformed or unfamiliar payload should fall back to the original bytes.
function exportSubscriberEvent(row: Record<string, unknown>): Record<string, unknown> {
  if (row.kind !== "webhook") return row;
  let name: unknown;
  if (typeof row.payload_json === "string") {
    try {
      name = JSON.parse(row.payload_json)?.event;
    } catch {
      // An unreadable payload has no exportable event name.
    }
  }
  const event = SUBSCRIBER_EVENTS.find((kind) => kind === name);
  return { ...row, payload_json: JSON.stringify(event ? { event } : {}) };
}

export function exportStream(repo: Repo, campaignId: string): ReadableStream<Uint8Array> {
  const enc = new TextEncoder();
  const tables = [...EXPORT_TABLES];
  let index = 0;
  return new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(enc.encode(JSON.stringify({ schema_version: EXPORT_SCHEMA_VERSION, campaign_id: campaignId, exported_at: nowIso(), tables: tables }).slice(0, -1) + ',"rows":{'));
    },
    async pull(controller) {
      if (index >= tables.length) {
        controller.enqueue(enc.encode("}}\n"));
        controller.close();
        return;
      }
      const table = tables[index];
      const rows = await repo.exportTable(table);
      const output = table === "subscriber_event" ? rows.map(exportSubscriberEvent) : rows;
      controller.enqueue(enc.encode((index ? "," : "") + JSON.stringify(table) + ":" + JSON.stringify(output)));
      index += 1;
    },
  });
}

export function exportResponse(repo: Repo, campaignId: string): Response {
  return new Response(exportStream(repo, campaignId), {
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "private, no-store",
      "content-disposition": `attachment; filename="d1-export-${campaignId}.json"`,
    },
  });
}
