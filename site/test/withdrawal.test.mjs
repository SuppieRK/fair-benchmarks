import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { scenarios } from "../src/lib/results.mjs";

const site = fileURLToPath(new URL("../", import.meta.url));
const digest = "d".repeat(64);
const adapter = "java/javalin";
const withdrawal = { reason: "Wrong target machine", date: "2026-12-06" };

function snapshot(sequence, schema = 2) {
  return {
    schema, run_id: sequence, attempt: 1, revision: "a".repeat(40),
    started_at: "2026-12-05T10:00:00Z", conclusion: "success",
    ...(schema === 2 && {
      methodology_version: 1, cycle: {}, main_sequence: sequence, comparison_id: digest, harness_revision: digest,
      server: { id: adapter, version: `1.${sequence}`, build_sha256: digest, dependencies_sha256: digest },
      server_roster: [adapter],
    }),
    scenarios: Object.fromEntries(Object.keys(scenarios).map((id) => [id, {
      adapters: { [adapter]: {
        status: "measured", eligible_windows: true, median_goodput: 200,
        asset: `${id}--java--javalin.tar.gz`, sha256: digest,
      } },
      load_profile: { seconds: 10, warmup_seconds: 10, concurrency: 32, demand_policy: "continuous-v1" },
    }])),
    scores: { [adapter]: { displayed: 85.6, precision: 1, bounds: [84, 87], workload: [], startup: [] } },
  };
}

function build(t, runs) {
  const parent = join(site, "test-results");
  mkdirSync(parent, { recursive: true });
  const dir = mkdtempSync(join(parent, "withdrawal-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const input = join(dir, "snapshot.json");
  const out = join(dir, "dist");
  writeFileSync(input, JSON.stringify(runs));
  execFileSync(process.execPath, ["node_modules/astro/bin/astro.mjs", "build", "--outDir", out], {
    cwd: site, env: { ...process.env, BENCHMARK_SNAPSHOTS: input, ASTRO_TELEMETRY_DISABLED: "1", NODE_V8_COVERAGE: "" },
  });
  return (path = "") => readFileSync(join(out, path, "index.html"), "utf8");
}

test("current rankings and comparisons fall back to the last qualifying server version", (t) => {
  const page = build(t, [snapshot(1), { ...snapshot(2), withdrawal }]);
  for (const path of ["", `leaderboards/${digest}`, `leaderboards/${digest}/compare`]) {
    const html = page(path);
    assert.ok(html.includes("/runs/1-1/java/javalin/"), `previous version missing on /${path}`);
    assert.ok(!html.includes("/runs/2-1/java/javalin/"), `withdrawn version shown on /${path}`);
    assert.ok(html.includes("/runs/2-1/") && html.includes(withdrawal.reason), `missing withdrawal history on /${path}`);
  }
  assert.ok(page("runs/1-1/java/javalin").includes("Rank 1"));
  assert.match(page(), /Run 2-1/);
  assert.match(page(), /Withdrawn/);
});

test("retired snapshot formats stay off the version one site", (t) => {
  const page = build(t, [snapshot(1, 1), { ...snapshot(2), methodology_version: 10, withdrawal }]);
  assert.match(page(), /Results are pending/);
  assert.doesNotMatch(page(), /\/runs\/[12]-1/);
});

test("comparison group URLs retain the withdrawal record when every result is withdrawn", (t) => {
  const page = build(t, [{ ...snapshot(2), withdrawal }]);
  assert.ok(page().includes("No current results"));
  for (const suffix of ["", "/compare"]) {
    const html = page(`leaderboards/${digest}${suffix}`);
    for (const text of ["Withdrawn", withdrawal.date, withdrawal.reason, "/runs/2-1/"]) {
      assert.ok(html.includes(text), `missing "${text}" on group page ${suffix}`);
    }
    assert.ok(!html.includes("85.6"));
  }
});

test("latest measured versions use the previous unscored release after a withdrawal", (t) => {
  const page = build(t, [
    { ...snapshot(1), comparison_id: null, scores: {} },
    { ...snapshot(2), comparison_id: null, scores: {}, withdrawal },
  ]);
  assert.ok(page().includes("Latest measured versions"));
  assert.ok(page().includes("/runs/1-1/java/javalin/"));
  assert.ok(!page().includes("/runs/2-1/java/javalin/"));
  assert.ok(page().includes("/runs/2-1/"));
});
