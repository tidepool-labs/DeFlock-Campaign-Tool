// deploy_site: flips the `site_version` setting that the public-site Worker serves. The
// proposal identifies a finished build or the exact staged file digest.
import { nowIso } from "@deflock/shared/ids";
import { sealSite } from "../site_artifacts.ts";
import { ExecutorFailure, type ActionExecutor } from "./types.ts";

export const SITE_VERSION = /^[a-z0-9._-]{1,64}$/;

export const deploySiteExecutor: ActionExecutor = {
  kind: "deploy_site",
  async execute(action, proposal, ctx) {
    const version = proposal.site_version;
    if (typeof version !== "string" || !SITE_VERSION.test(version)) throw new ExecutorFailure("invalid_proposal", "proposal.site_version invalid");
    // The finding ids this version carries, from the build job's manifest; null when the
    // card names no build job (a manual version), in which case nothing is stamped.
    let deployed: Set<string> | null = null;
    let digest = proposal.manifest_sha256;
    if (proposal.build_job_id !== undefined) {
      if (typeof proposal.build_job_id !== "string") throw new ExecutorFailure("invalid_proposal", "build_job_id invalid");
      const job = await ctx.repo.job(proposal.build_job_id);
      if (!job || job.kind !== "build_site" || job.state !== "done") throw new ExecutorFailure("build_not_done", "a completed build_site job is required");
      const inputs = JSON.parse(job.inputs_json) as {
        site_version?: string; manifest?: { manifest_sha256?: string; findings?: { id?: unknown }[] };
      };
      const result = JSON.parse(job.outputs_json ?? "null");
      if (inputs.site_version !== version || result?.version !== version || result.build_job_id !== job.job_id ||
          result.input_manifest_sha256 !== inputs.manifest?.manifest_sha256 ||
          (digest !== undefined && digest !== result.manifest_sha256)) {
        throw new ExecutorFailure("build_mismatch", "the selected build does not match this version");
      }
      digest = result.manifest_sha256;
      deployed = new Set((inputs.manifest?.findings ?? []).map((f) => (typeof f.id === "string" ? f.id : "")).filter(Boolean));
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
