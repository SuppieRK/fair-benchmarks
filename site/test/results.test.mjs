import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { collectReleases, fetchCatalog } from "../scripts/fetch-results.mjs";
import {
  adaptersFor, complete, format, keyFor, mib, percentage, rankings, readSnapshots, scenarios,
  scoreFor, startupFor, validateSnapshot,
} from "../src/lib/results.mjs";

const digest = "f".repeat(64);
const ids = Object.keys(scenarios);
const revision = "a".repeat(40);

function snapshot() {
  return {
    schema: 1, run_id: 128, attempt: 2, revision, started_at: "2026-12-05T10:00:00Z",
    conclusion: "success",
    scoring: {
      version: "v1", revision, precision: 1, startup_minimum: 5,
      goodput: Object.fromEntries(ids.map((id) => [id, 100])),
      startup: { readiness_elapsed_ns: 150_000_000, cpu_seconds: 0.1, peak_memory_bytes: 4096 },
    },
    scenarios: Object.fromEntries(ids.map((id) => [id, {
      load_profile: { seconds: 2, warmup_seconds: 3, concurrency: 32 },
      adapters: Object.fromEntries(["java/javalin", "python/aiohttp"].map((adapter) => [adapter, {
        status: "measured", rank_eligible: true, exit_code: 0, median_goodput: 100,
        asset: `${id}--${adapter.replace("/", "--")}.tar.gz`, sha256: digest,
        startup: [{
          attempt: 1, status: "ready", readiness_elapsed_ns: 150_000_000,
          cpu_seconds: 0.1, peak_memory_bytes: 4096, peak_rss_kib: 3072,
        }],
        target: {
          architecture: "aarch64", cpu_models: { 0: { "model name": "Fixture CPU" } },
          cpu_capacity: 2, machine_memory_bytes: 4 * 2 ** 30, memory_limit_bytes: 4 * 2 ** 30,
        },
        runtime: { version: "Fixture runtime" }, generator: "Fixture generator",
        windows: [
          { verdict: "pass", issued: 202, correct: 200, goodput: 100, p95_ms: 2, correct_completion_share: 0.99 },
          { verdict: "pass", issued: 205, correct: 200, goodput: 100, p95_ms: 3, correct_completion_share: 0.97 },
        ],
      }])),
    }])),
  };
}

test("scores a complete eligible cohort with frozen references and displayed ties", () => {
  const run = snapshot();
  assert(complete(run));
  assert.equal(scoreFor(run, "java/javalin").displayed, 50.5);
  assert.deepEqual(rankings(run).map(({ rank }) => rank), [1, 1]);
  run.scenarios.json.adapters["java/javalin"].median_goodput = 200;
  assert.deepEqual(rankings(run).map(({ rank }) => rank), [1, 2]);
  assert.equal(startupFor(run.scenarios.health.adapters["java/javalin"]).status, "ready");
  assert.equal(format(undefined), "—");
  assert.equal(percentage(0.5), "50%");
  assert.equal(mib(2 ** 20), "1");
});

test("keeps unavailable workloads and unqualified inputs out of the leaderboard", () => {
  const run = snapshot();
  const adapter = "java/javalin";
  run.scenarios.catalog = null;
  assert(!complete(run));
  assert.deepEqual(adaptersFor(run), [adapter, "python/aiohttp"]);
  assert.equal(scoreFor(run, adapter), null);
  run.scenarios.catalog = snapshot().scenarios.catalog;
  run.scenarios.health.adapters[adapter].rank_eligible = false;
  assert.equal(scoreFor(run, adapter), null);
  run.scenarios.health.adapters[adapter].rank_eligible = true;
  run.scoring.startup_minimum = 8;
  assert.equal(scoreFor(run, adapter), null);
  run.scoring.startup_minimum = 1;
  delete run.scoring.startup.peak_memory_bytes;
  assert.equal(scoreFor(run, adapter), null);
  run.scoring.startup.peak_memory_bytes = 40;
  run.scoring.precision = 9;
  assert.equal(scoreFor(run, adapter), null);
  run.scoring.version = "v2";
  assert.equal(scoreFor(run, adapter), null);
  run.scoring = null;
  assert.equal(scoreFor(run, adapter), null);
});

test("validates source identities and evidence paths", () => {
  const run = snapshot();
  assert.equal(validateSnapshot(run), run);
  assert.throws(() => validateSnapshot({ ...run, revision: "elsewhere" }), /Unrecognized/);
  const health = run.scenarios.health.adapters;
  health["java/../"] = {};
  assert.throws(() => validateSnapshot(run), /Invalid benchmark adapter/);
  delete health["java/../"];
  health["java/javalin"].asset = "/wrong.tar.gz";
  assert.throws(() => validateSnapshot(run), /Invalid evidence reference/);
});

test("reads only published benchmark releases and verifies every referenced digest", async () => {
  const run = snapshot();
  const content = JSON.stringify(run);
  const checksum = createHash("sha256").update(content).digest("hex");
  const assets = Object.values(run.scenarios).flatMap((scenario) => Object.values(scenario.adapters)
    .map((result) => ({ name: result.asset, digest: `sha256:${result.sha256}` })));
  const release = {
    tag_name: "benchmark-128-2", draft: false,
    assets: [{ id: 1, name: "snapshot.json", digest: `sha256:${checksum}` }, ...assets],
  };
  assert.deepEqual(await collectReleases(
    [{ ...release, draft: true }, { ...release, tag_name: "v1" }, release],
    (id) => { assert.equal(id, 1); return content; }, release.tag_name,
  ), [run]);
  await assert.rejects(collectReleases([release], () => content, "benchmark-128-7"), /missing from the catalog/);
  await assert.rejects(collectReleases([{ ...release, assets: [] }], () => content), /Invalid snapshot/);
  await assert.rejects(collectReleases([release], () => "bad"), /Snapshot checksum mismatch/);
  await assert.rejects(collectReleases([{ ...release, tag_name: "benchmark-128-3" }], () => content), /identity/);
  await assert.rejects(collectReleases([{ ...release, assets: release.assets.slice(0, -1) }], () => content), /Missing or changed/);

  const visited = [];
  const request = async (url, { headers }) => {
    const path = new URL(url);
    visited.push(path.searchParams.get("page") ?? path.pathname);
    assert.equal(headers.Authorization, "Bearer fixture");
    if (path.pathname.endsWith("/assets/1")) {
      assert.equal(headers.Accept, "application/octet-stream");
      return new Response(content);
    }
    return Response.json(path.searchParams.get("page") === "1"
      ? Array.from({ length: 100 }, () => ({ tag_name: "unrelated" }))
      : [release]);
  };
  assert.deepEqual(await fetchCatalog("org/repo", "fixture", release.tag_name, request), [run]);
  assert.deepEqual(visited, ["1", "2", "/repos/org/repo/releases/assets/1"]);
  await assert.rejects(fetchCatalog("org/repo", "", "", () => new Response(null, { status: 403 })), /HTTP 403/);
});

test("builds empty Pages and populated, revision-linked comparison and detail routes", () => {
  const site = fileURLToPath(new URL("../", import.meta.url));
  const testResults = join(site, "test-results");
  mkdirSync(testResults, { recursive: true });
  const work = mkdtempSync(join(testResults, "render-"));
  const input = join(work, "snapshot.json");
  const out = join(work, "dist");
  const build = (snapshotFile) => execFileSync(
    process.execPath, ["node_modules/astro/bin/astro.mjs", "build", "--outDir", out],
    { cwd: site, env: { ...process.env, BENCHMARK_SNAPSHOTS: snapshotFile, ASTRO_TELEMETRY_DISABLED: "1", NODE_V8_COVERAGE: "" } },
  );
  const html = (...path) => readFileSync(join(out, ...path, "index.html"), "utf8");
  try {
    build("");
    assert.match(html(), /Results are pending/);
    assert.match(html("methodology"), /whole machine/i);
    const run = snapshot();
    const later = { ...snapshot(), run_id: 129, conclusion: "failure" };
    later.scenarios.json = null;
    writeFileSync(input, JSON.stringify([run, later]));
    assert.equal(keyFor(readSnapshots(input)[0]), "129-2");
    build(input);
    assert.match(html(), /href="\/fair-benchmarks\/runs\/128-2\/compare\/"/);
    assert.match(html(), /Run 129-2/);
    assert.match(html("runs", "128-2", "compare"), /Startup peak RSS/);
    assert.match(html("runs", "128-2", "java", "javalin"), /benchmark-128-2\/health--java--javalin\.tar\.gz/);
    assert.match(html("runs", "129-2", "java", "javalin"), /no published evidence/);
    assert.match(html("runs", "128-2"), /blob|commit\/a{40}/);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});
