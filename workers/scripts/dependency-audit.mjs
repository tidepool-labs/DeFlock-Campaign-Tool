#!/usr/bin/env node
// Fails a pull request that changes the Workers dependencies and adds a high or critical
// npm advisory the base branch does not already have. Existing advisories stay tracked
// outside this check, so a partial fix can still merge. Run from anywhere in the checkout:
// `node workers/scripts/dependency-audit.mjs [--base <rev>]` (default HEAD^1, the base side
// of the pull_request merge commit). Exit 0 pass or skip, 1 new advisory, 2 audit unavailable.
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";

const BLOCKING = new Set(["high", "critical"]);
const PATHS = ["workers/package.json", "workers/package-lock.json", ":(glob)workers/*/package.json"];

function run(cmd, args, cwd) {
  return spawnSync(cmd, args, { cwd, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 });
}

function fail(message) {
  console.log(`::error::Workers dependency audit unavailable, failing closed: ${message}`);
  process.exit(2);
}

// Each blocking advisory is identified by package name and advisory URL (or npm source id).
function blockingAdvisories(report, label) {
  if (!report || typeof report !== "object" || report.error || typeof report.vulnerabilities !== "object" || !report.vulnerabilities) {
    throw new Error(`${label} report has no vulnerabilities object${report && report.error ? ` (${report.error.code || "error"})` : ""}`);
  }
  const found = new Map();
  for (const entry of Object.values(report.vulnerabilities)) {
    for (const via of entry.via || []) {
      if (typeof via !== "object" || !BLOCKING.has(via.severity)) continue;
      const key = `${via.name || entry.name} ${via.url || via.source}`;
      found.set(key, `${via.severity} ${key} (${via.range || "?"}) ${via.title || ""}`.trim());
    }
  }
  return found;
}

function audit(cwd, label) {
  const res = run("npm", ["audit", "--package-lock-only", "--json"], cwd);
  if (res.error) fail(`${label}: ${res.error.code || res.error.message}`);
  let report;
  try {
    report = JSON.parse(res.stdout);
  } catch {
    fail(`${label}: npm audit exit ${res.status} without a JSON report`);
  }
  try {
    return blockingAdvisories(report, label);
  } catch (err) {
    return fail(err.message);
  }
}

function main() {
  const i = process.argv.indexOf("--base");
  const base = i > 0 ? process.argv[i + 1] : "HEAD^1";
  const top = run("git", ["rev-parse", "--show-toplevel"]);
  if (top.status !== 0) fail("not inside a git checkout");
  const repo = top.stdout.trim();
  const diff = run("git", ["diff", "--quiet", base, "HEAD", "--", ...PATHS], repo);
  if (diff.status === 0) {
    console.log(`No Workers dependency change against ${base}; dependency audit skipped.`);
    return;
  }
  if (diff.status !== 1) console.log(`::warning::git diff against ${base} failed; auditing anyway`);
  const baseDir = mkdtempSync(join(tmpdir(), "workers-audit-base-"));
  for (const name of ["package.json", "package-lock.json"]) {
    const show = run("git", ["show", `${base}:workers/${name}`], repo);
    if (show.status !== 0) fail(`cannot read ${base}:workers/${name}`);
    writeFileSync(join(baseDir, name), show.stdout);
  }
  const before = audit(baseDir, "base");
  const after = audit(join(repo, "workers"), "head");
  const added = [...after.keys()].filter((key) => !before.has(key)).sort();
  if (added.length) {
    for (const key of added) console.log(`::error::New ${after.get(key)}`);
    console.log(`${added.length} high/critical advisor${added.length === 1 ? "y" : "ies"} added by this change.`);
    process.exit(1);
  }
  const kept = [...after.keys()].filter((key) => before.has(key)).length;
  console.log(`Workers dependency audit: 0 new high/critical advisories (${kept} already on ${base}, ${before.size - kept} fixed).`);
}

main();
