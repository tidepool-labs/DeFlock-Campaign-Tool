import { bytesToHex } from "@deflock/shared/ids";

const MAX_ORIGINAL = 128 * 1024 * 1024; // runner/handlers/classify_mail.py
const PART = 8 * 1024 * 1024; // R2 requires uniform parts of at least 5 MiB except the last.
const tooLarge = { status: 413, error: "original too large" } as const;
const invalidLength = { status: 400, error: "invalid original length" } as const;
type Result = { size: number } | typeof tooLarge | typeof invalidLength
  | { status: 400, error: "hash mismatch"; expected: string; actual: string };

// Keep one part in memory. A multipart upload becomes an object only after validation.
// An existing object is never rewritten on replay, but its request must still match.
export async function storeOriginal(request: Request, bucket: R2Bucket, key: string, sha: string, contentType: string): Promise<Result> {
  const header = request.headers.get("content-length");
  if (header !== null && !/^[0-9]+$/.test(header)) return invalidLength;
  const length = header === null ? null : Number(header);
  if (length !== null && length > MAX_ORIGINAL) return tooLarge;

  const exists = await bucket.head(key);
  const buffer = new Uint8Array(exists ? 0 : Math.min(length ?? PART, PART));
  const options = { httpMetadata: { contentType } };
  const parts: R2UploadedPart[] = [];
  let upload: R2MultipartUpload | undefined;
  let size = 0;
  let used = 0;
  const reader = request.body?.getReader();
  const digest = new crypto.DigestStream("SHA-256");
  const hash = digest.getWriter();
  try {
    while (reader) {
      const chunk = await reader.read().catch(() => null);
      if (!chunk) return invalidLength;
      if (chunk.done) break;
      const bytes = chunk.value;
      size += bytes.byteLength;
      if (size > MAX_ORIGINAL) return tooLarge;
      if (length !== null && size > length) return invalidLength;
      await hash.write(bytes);
      if (exists) continue;
      for (let offset = 0; offset < bytes.byteLength;) {
        if (used === PART) {
          upload ??= await bucket.createMultipartUpload(key, options);
          parts.push(await upload.uploadPart(parts.length + 1, buffer));
          used = 0;
        }
        const count = Math.min(bytes.byteLength - offset, PART - used);
        buffer.set(bytes.subarray(offset, offset + count), used);
        used += count;
        offset += count;
      }
    }
    if (length !== null && size !== length) return invalidLength;
    await hash.close();
    hash.releaseLock();
    const actual = bytesToHex(new Uint8Array(await digest.digest));
    if (actual !== sha) return { status: 400, error: "hash mismatch", expected: sha, actual };
    const last = buffer.subarray(0, used);
    if (upload) {
      parts.push(await upload.uploadPart(parts.length + 1, last));
      await upload.complete(parts);
      upload = undefined;
    } else if (!exists) {
      await bucket.put(key, last, { ...options, sha256: sha });
    }
    return { size };
  } finally {
    // Cleanup starts even if a disconnected reader cannot be canceled.
    const done = Promise.allSettled([reader?.cancel(), digest.locked ? hash.close() : undefined]);
    try {
      if (upload) await upload.abort();
    } finally {
      await done;
      reader?.releaseLock();
      if (digest.locked) hash.releaseLock();
    }
  }
}
