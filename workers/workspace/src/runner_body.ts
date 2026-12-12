// Limits for the small runner control messages and buffered site files.
export async function readBounded(request: Request, limit: number): Promise<Uint8Array | null> {
  if (Number(request.headers.get("content-length")) > limit) return null;
  const reader = request.body?.getReader();
  let bytes = new Uint8Array(0);
  if (!reader) return bytes;
  let used = 0;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return bytes.subarray(0, used);
      const end = used + value.byteLength;
      if (end > limit) {
        await reader.cancel().catch(() => {});
        return null;
      }
      // Grow from actual bytes. Never keep an array of individual stream fragments.
      if (end > bytes.length) {
        const next = new Uint8Array(Math.min(limit, Math.max(end, 4096, bytes.length * 2)));
        next.set(bytes);
        bytes = next;
      }
      bytes.set(value, used);
      used = end;
    }
  } finally {
    reader.releaseLock();
  }
}

// Reserve room for claim metadata and the reply in the 2,000,000-byte D1 row.
export const resultStorageBytes = 1_950_000;

// Visit at most 32 containers down any branch, with a single budget across the document.
export function withinJsonLimits(value: unknown, kind: "control" | "result" = "control"): boolean {
  const stringLimit = kind === "result" ? resultStorageBytes : 256 * 1024;
  let remaining = kind === "result" ? 200_000 : 8192;
  function visit(node: unknown, depth: number): boolean {
    if (typeof node === "string") return node.length <= stringLimit;
    if (node === null || typeof node !== "object") return true;
    if (depth >= 32) return false;
    if (Array.isArray(node)) {
      remaining -= node.length;
      return remaining >= 0 && node.every((item) => visit(item, depth + 1));
    }
    const obj = node as Record<string, unknown>;
    const keys = Object.keys(obj);
    remaining -= keys.length;
    return remaining >= 0 && keys.every((key) => key.length <= 256 && visit(obj[key], depth + 1));
  }
  return visit(value, 0);
}
