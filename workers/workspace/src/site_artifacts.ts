// The manifest is outside sites/ and is never served. Reserve the name before
// creating the file. Sealing compares the manifest generation after listing
// the actual files, so an unfinished upload cannot become a late addition.
import { HEX64, sha256Hex } from "@deflock/shared/ids";
import type { Repo } from "./db.ts";

interface FileInfo { sha256: string; bytes: number; type: string }
interface Manifest { sealed: boolean; files: Record<string, FileInfo> }
const manifestKey = (version: string) => `site-manifests/${version}.json`;
const createOnly = { etagDoesNotMatch: "*" };

async function readManifest(PUBLIC_BUCKET: R2Bucket, version: string) {
  const object = await PUBLIC_BUCKET.get(manifestKey(version));
  const manifest: Manifest = object ? await object.json<Manifest>() : { sealed: false, files: {} };
  if (typeof manifest.sealed !== "boolean" || !manifest.files || Array.isArray(manifest.files) ||
      typeof manifest.files !== "object") throw new Error("invalid site manifest");
  return { manifest, etag: object?.etag };
}

function matches(file: FileInfo, object: R2Object | null): boolean {
  return object !== null && file.sha256 === object.customMetadata?.sha256 &&
    file.bytes === object.size && file.type === object.httpMetadata?.contentType;
}

export async function stageFile(PUBLIC_BUCKET: R2Bucket, repo: Repo, version: string, path: string,
                                data: Uint8Array, sha256: string, type: string): Promise<boolean> {
  const key = `sites/${version}/${path}`;
  const file = { sha256, bytes: data.byteLength, type };
  const existing = await PUBLIC_BUCKET.head(key);
  if (existing) return matches(file, existing);
  // Protect the live and rollback prefixes even when they predate manifests.
  if (await repo.setting("site_version") === version || await repo.setting("site_version_previous") === version) return false;
  for (let attempt = 0; attempt < 4; attempt++) {
    const { manifest, etag } = await readManifest(PUBLIC_BUCKET, version);
    const reserved = manifest.files[path];
    if (manifest.sealed) return !!reserved && matches(file, await PUBLIC_BUCKET.head(key));
    if (reserved) {
      if (reserved.sha256 !== sha256 || reserved.type !== type || reserved.bytes !== file.bytes) return false;
    } else {
      manifest.files[path] = file;
      const saved = await PUBLIC_BUCKET.put(manifestKey(version), JSON.stringify(manifest), {
        onlyIf: etag ? { etagMatches: etag } : createOnly,
      });
      if (!saved) continue;
    }
    const created = await PUBLIC_BUCKET.put(key, data, {
      onlyIf: createOnly, httpMetadata: { contentType: type }, customMetadata: { sha256 },
    });
    return !!created || matches(file, await PUBLIC_BUCKET.head(key));
  }
  return false;
}

// Match runner/handlers/build_site.py: sorted pathlib components, then
// Python json.dumps(sort_keys=True). The upload path alphabet is ASCII.
async function digest(files: Manifest["files"]): Promise<string> {
  const paths = Object.keys(files).sort((a, b) => {
    const left = a.replaceAll("/", "\0"), right = b.replaceAll("/", "\0");
    return left < right ? -1 : left > right ? 1 : 0;
  });
  const rows = paths.map((path) => {
    const { bytes, sha256 } = files[path]!;
    return `{"bytes": ${bytes}, "path": ${JSON.stringify(path)}, "sha256": "${sha256}"}`;
  });
  return sha256Hex("[" + rows.join(", ") + "]");
}

export async function stagedDigest(PUBLIC_BUCKET: R2Bucket, version: string): Promise<string | null> {
  const { manifest } = await readManifest(PUBLIC_BUCKET, version);
  return manifest.files["index.html"] ? digest(manifest.files) : null;
}

export function sealSite(bucket: R2Bucket, version: string, expected: unknown): Promise<boolean> {
  return checkSite(bucket, version, expected, true);
}

/** Read-only during approval. Only execution may seal the manifest generation. */
export function stagedSiteMatches(bucket: R2Bucket, version: string, expected: string): Promise<boolean> {
  return checkSite(bucket, version, expected, false);
}

async function checkSite(PUBLIC_BUCKET: R2Bucket, version: string, expected: unknown, seal: boolean): Promise<boolean> {
  if (typeof expected !== "string" || !HEX64.test(expected)) return false;
  const { manifest, etag } = await readManifest(PUBLIC_BUCKET, version);
  if (!etag || !manifest.files["index.html"] || await digest(manifest.files) !== expected) return false;
  const prefix = `sites/${version}/`;
  let cursor: string | undefined;
  const missing = new Set(Object.keys(manifest.files));
  do {
    const page = await PUBLIC_BUCKET.list({ prefix, cursor, include: ["httpMetadata", "customMetadata"] });
    for (const object of page.objects) {
      const path = object.key.slice(prefix.length);
      if (!missing.delete(path) || !matches(manifest.files[path]!, object)) return false;
    }
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor);
  if (missing.size) return false;
  if (!seal || manifest.sealed) return true;
  return !!await PUBLIC_BUCKET.put(manifestKey(version), JSON.stringify({ ...manifest, sealed: true }), {
    onlyIf: { etagMatches: etag },
  });
}
