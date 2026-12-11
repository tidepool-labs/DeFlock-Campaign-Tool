// deploy_site: flips the `site_version` setting that the public-site Worker serves. The
// proposal identifies a finished build or the exact staged file digest.
import { HEX64, nowIso } from "@deflock/shared/ids";
import type { ExternalActionRow, Repo } from "../db.ts";
import { sealSite } from "../site_artifacts.ts";
import { ExecutorFailure, type ActionExecutor } from "./types.ts";

export const SITE_VERSION = /^[a-z0-9._-]{1,64}$/;

/** A build card refers to one job and one completed input/output pair. Never use the
 * job's current digest as a substitute for the digest the organizer approved. */
export function buildBacked(action: ExternalActionRow, proposal: Record<string, unknown>): boolean {
  return action.kind === "deploy_site" && (action.subject_id !== null || proposal.build_job_id !== undefined);
}

export async function completedBuild(repo: Repo, action: ExternalActionRow, proposal: Record<string, unknown>) {
  const id = proposal.build_job_id, version = proposal.site_version;
  if (typeof id !== "string" || (action.subject_id !== null && action.subject_id !== id) ||
      typeof version !== "string" || !SITE_VERSION.test(version)) return null;
  const job = await repo.job(id);
  if (!job || job.kind !== "build_site" || job.state !== "done") return null;
  try {
    const inputs = JSON.parse(job.inputs_json) as {
      site_version?: string; manifest?: { manifest_sha256?: string; findings?: { id?: unknown }[] };
    };
    const result = JSON.parse(job.outputs_json ?? "null");
    const input = inputs.manifest?.manifest_sha256, digest = result?.manifest_sha256;
    if (inputs.site_version !== version || result?.version !== version || result.build_job_id !== id ||
        typeof input !== "string" || !HEX64.test(input) || result.input_manifest_sha256 !== input ||
        typeof digest !== "string" || !HEX64.test(digest) ||
        (proposal.manifest_sha256 !== undefined && proposal.manifest_sha256 !== digest)) return null;
    const ids = (inputs.manifest?.findings ?? []).map(f => f.id).filter((id): id is string => typeof id === "string");
    return { version, digest, findings: new Set(ids), flags: result.review_flags };
  } catch {
    return null;
  }
}

export const deploySiteExecutor: ActionExecutor = {
  kind: "deploy_site",
  async execute(action, proposal, ctx) {
    const version = proposal.site_version;
    if (typeof version !== "string" || !SITE_VERSION.test(version)) throw new ExecutorFailure("invalid_proposal", "proposal.site_version invalid");
    // The finding ids this version carries, from the build job's manifest; null when the
    // card names no build job (a manual version), in which case nothing is stamped.
    let deployed: Set<string> | null = null;
    const digest = proposal.manifest_sha256;
    if (buildBacked(action, proposal)) {
      const build = await completedBuild(ctx.repo, action, proposal);
      if (!build || digest !== build.digest) {
        throw new ExecutorFailure("build_mismatch", "the selected build does not match the approved file set");
      }
      deployed = build.findings;
    }
    if (!await sealSite(ctx.env.PUBLIC_BUCKET, version, digest)) {
      throw new ExecutorFailure("site_mismatch", "stage the complete reviewed file set under a new version");
    }
    const previous = await ctx.repo.setting<string>("site_version");
    await ctx.repo.putSetting("site_version", version);
    await ctx.repo.putSetting("site_version_previous", previous ?? null);
    await ctx.env.CACHE.put("site_version", version);
    const receipt = JSON.stringify({ site_version: version, manifest_sha256: digest, previous, action_id: action.action_id, at: nowIso() });
    // Stamp only the publications this version actually carries: a stale deploy card
    // approved after later publications must not mark those as live.
    for (const pub of await ctx.repo.publications()) {
      if (pub.deploy_receipt) continue;
      if (!deployed || !pub.finding_id || !deployed.has(pub.finding_id)) continue;
      await ctx.repo.updatePublication(pub.publication_id, { deploy_receipt: receipt });
    }
    return { provider_receipt: receipt };
  },
};
