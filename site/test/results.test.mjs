import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { collectReleases, fetchCatalog, snapshotWriter } from "../scripts/fetch-results.mjs";
import { frameworkProfile, leaderboard, scoreBreakdown, workloadRanking } from "../src/lib/presentation.mjs";
import {
  adaptersFor, complete, format, keyFor, latestServerRuns, mib, percentage, qualifiedBoards, rankings, readSnapshots, scenarios,
  passingStats, scoreFor, startupFor, validateSnapshot,
} from "../src/lib/results.mjs";

const digest = "f".repeat(64);
const ids = Object.keys(scenarios);
const revision = "a".repeat(40);

function snapshot() {
  return {
    schema: 1, run_id: 128, attempt: 2, revision, started_at: "2026-12-05T10:00:00Z",
    conclusion: "success",
    scoring: {
      version: "fixture-v1", precision: 1,
      formula: { floor: 1, span: 99 },
      shares: { workloads: 0.9, startup: 0.1 },
      workloads: { health: 0.05, json: 0.2 },
      startup: { readiness_elapsed_ns: 0.5, cpu_seconds: 0.25, peak_memory_bytes: 0.25 },
    },
    scores: Object.fromEntries(["java/javalin", "python/aiohttp"].map((id) => [id, {
      displayed: 50.5, precision: 1, bounds: [49, 52],
      workload: [{ id: "json", measurement: 100, contribution: 9.09, bounds: [8.8, 9.4] }],
      startup: [{ id: "readiness_elapsed_ns", measurement: 150_000_000, contribution: 2.525 }],
    }])),
    scenarios: Object.fromEntries(ids.map((id) => [id, {
      load_profile: { seconds: 2, warmup_seconds: 3, concurrency: 32 },
      adapters: Object.fromEntries(["java/javalin", "python/aiohttp"].map((adapter) => [adapter, {
        status: "measured", eligible_windows: true, exit_code: 0, median_goodput: 100,
        asset: `${id}--${adapter.replace("/", "--")}.tar.gz`, sha256: digest,
        startup: [{
          attempt: 1, status: "ready", readiness_elapsed_ns: 150_000_000,
          cpu_seconds: 0.1, peak_memory_bytes: 4096, peak_rss_kib: 3072,
        }],
        target: {
          architecture: "aarch64", cpu_models: { 0: { "model name": "Fixture CPU" } },
          cpu_capacity: 2, machine_memory_bytes: 4 * 2 ** 30, memory_limit_bytes: 4 * 2 ** 30,
        },
        runtime: { version: "Fixture runtime\nBuild 2", framework_version: "1.2.3" }, generator: "Fixture generator",
        windows: [
          { verdict: "pass", issued: 202, correct: 160, goodput: 80, p95_ms: 2, correct_completion_share: 0.79 },
          { verdict: "pass", issued: 245, correct: 240, goodput: 120, p95_ms: 3, correct_completion_share: 0.98 },
        ],
      }])),
    }])),
  };
}

function serverSnapshot(id, version, sequence, comparison = digest, harness = digest) {
  const run = snapshot();
  for (const scenario of Object.values(run.scenarios)) {
    scenario.adapters = { [id]: scenario.adapters[id] };
  }
  return {
    ...run, schema: 2, run_id: 128 + sequence, main_sequence: sequence, harness_revision: harness,
    server: { id, version, build_sha256: digest, dependencies_sha256: digest },
    server_roster: ["java/javalin", "python/aiohttp"],
    comparison_id: comparison, scores: { [id]: run.scores[id] },
  };
}

test("ranks the first qualified server and keeps separate ranks for each harness", () => {
  const javalin = serverSnapshot("java/javalin", "7.0.0", 3);
  const aiohttp = serverSnapshot("python/aiohttp", "4.0", 4);
  const outdatedRerun = { ...serverSnapshot("java/javalin", "6.0.0", 2), run_id: 999 };
  const partial = { ...serverSnapshot("java/javalin", "8.0.0", 5), conclusion: "cancelled" };
  const newer = serverSnapshot("java/javalin", "8.0.0", 6, "a".repeat(64), "b".repeat(64));
  assert.deepEqual(rankings(qualifiedBoards([javalin])[0].run).map(({ rank }) => rank), [1]);
  const boards = qualifiedBoards([javalin, aiohttp, outdatedRerun, partial, newer]);
  assert.equal(boards.length, 2);
  assert.equal(boards[0].origins.get("java/javalin").server.version, "8.0.0");
  assert.deepEqual([...boards[0].origins.keys()], ["java/javalin"]);
  assert.equal(boards[1].origins.get("java/javalin").server.version, "7.0.0");
  assert.equal(boards[1].origins.get("python/aiohttp"), aiohttp);
  const unscored = { ...serverSnapshot("java/javalin", "8.0.0", 8), scores: {} };
  assert.equal(qualifiedBoards([javalin, aiohttp, unscored])[0]
    .origins.get("java/javalin"), javalin);

  const newcomer = serverSnapshot("python/aiohttp", "4.0", 5);
  const oldRoster = { ...javalin, server_roster: ["java/javalin"] };
  assert.deepEqual([...qualifiedBoards([oldRoster, newcomer])[0].origins.keys()],
    ["python/aiohttp", "java/javalin"]);

});

test("scores a complete eligible cohort with frozen references and displayed ties", () => {
  const run = snapshot();
  assert(complete(run));
  assert.equal(scoreFor(run, "java/javalin").displayed, 50.5);
  assert.deepEqual(rankings(run).map(({ rank }) => rank), [1, 1]);
  run.scenarios.json.adapters["java/javalin"].median_goodput = 200;
  assert.equal(scoreFor(run, "java/javalin").displayed, 50.5);
  run.scores["java/javalin"] = { displayed: 53.1, bounds: [50, 56] };
  assert.deepEqual(rankings(run).map(({ rank }) => rank), [1, 1]);
  run.scores["java/javalin"].bounds = [53, 56];
  assert.deepEqual(rankings(run).map(({ rank }) => rank), [1, 2]);
  assert.equal(startupFor(run.scenarios.health.adapters["java/javalin"]).cpu_seconds, 0.1);
  assert.equal(passingStats(run.scenarios.health.adapters["java/javalin"]).min, 80);
  assert.equal(passingStats(run.scenarios.health.adapters["java/javalin"]).max, 120);
  assert.equal(format(undefined), "—");
  assert.equal(percentage(0.5), "50%");
  assert.equal(mib(2 ** 20), "1");
});

test("keeps unavailable workloads and unqualified inputs out of the leaderboard", () => {
  const run = snapshot();
  const adapter = "java/javalin";
  run.scenarios.catalog = null;
  run.scores = {};
  assert(!complete(run));
  assert.deepEqual(adaptersFor(run), [adapter, "python/aiohttp"]);
  assert.equal(scoreFor(run, adapter), null);
  assert.equal(passingStats(run.scenarios.catalog).goodput, null);
});

test("uses each run's points policy and ranks workloads against eligible results in the whole run", () => {
  const run = snapshot();
  const id = "java/javalin";
  assert.equal(leaderboard(run).defaultMetric, "overall");
  assert.equal(frameworkProfile(run, id).runtimeVersion, "Fixture runtime");
  const json = (snapshot) => scoreBreakdown(snapshot, id).workload.find((part) => part.label === "JSON ingestion");
  assert.equal(json(run).points, 9.09);
  assert.equal(format(json(run).maximum, 2), "18");
  assert.deepEqual(json(run).bounds, [8.8, 9.4]);
  const next = structuredClone(run);
  next.scoring.workloads.json = 0.1;
  assert.equal(format(json(next).maximum, 2), "9");
  assert.equal(format(json(run).maximum, 2), "18");
  next.scores = {};
  next.scenarios.health.adapters[id].median_goodput = 50;
  assert.equal(leaderboard(next).defaultMetric, "health");
  assert.deepEqual(workloadRanking(next, "health").map(({ rank, share }) => [rank, share]), [[1, 1], [2, 0.5]]);
  next.scenarios.health.adapters["python/aiohttp"].eligible_windows = false;
  assert.deepEqual(workloadRanking(next, "health").map(({ rank, share, status }) => [rank, share, status]), [[1, null, "Measured"], [null, null, "Unqualified"]]);
  next.scoring.exclusions = { health: ["python/aiohttp"] };
  assert.deepEqual(workloadRanking(next, "health").map(({ rank, share, status }) => [rank, share, status]), [[1, null, "Measured"], [null, null, "Excluded"]]);
  next.scenarios.health.adapters[id].status = "incomplete_launches";
  assert.equal(workloadRanking(next, "health").find((entry) => entry.id === id).status, "Incomplete");
});

test("validates source identities and evidence paths", () => {
  const run = snapshot();
  assert.equal(validateSnapshot(run), run);
  assert.throws(() => validateSnapshot({ ...run, revision: "elsewhere" }), /Unrecognized/);
  const { health: unused, ...others } = run.scenarios;
  assert.throws(() => validateSnapshot({ ...run, scenarios: { ...others, other: null } }), /Unrecognized/);
  const health = run.scenarios.health.adapters;
  health["java/../"] = {};
  assert.throws(() => validateSnapshot(run), /Invalid benchmark adapter/);
  delete health["java/../"];
  health["java/javalin"].median_goodput = "12";
  assert.throws(() => validateSnapshot(run), /Invalid median goodput/);
  health["java/javalin"].median_goodput = 100;
  health["java/javalin"].asset = "/wrong.tar.gz";
  assert.throws(() => validateSnapshot(run), /Invalid evidence reference/);
});

test("reads only published benchmark releases and verifies every referenced digest", async () => {
  const run = snapshot();
  const control = { status: "failed", asset: "anchor-before--health.tar.gz", sha256: digest };
  run.scenarios.health.anchor = { before: control };
  const content = Buffer.from(`\uFEFF${JSON.stringify(run)}`);
  const checksum = createHash("sha256").update(content).digest("hex");
  const assets = Object.values(run.scenarios).flatMap((scenario) => Object.values(scenario.adapters)
    .map((result) => ({ name: result.asset, digest: `sha256:${result.sha256}` })));
  assets.push({ name: control.asset, digest: `sha256:${control.sha256}` });
  const release = {
    tag_name: "benchmark-128-2", draft: false, immutable: true,
    assets: [{ id: 1, name: "snapshot.json", digest: `sha256:${checksum}` }, ...assets],
  };
  assert.deepEqual(await collectReleases(
    [{ ...release, draft: true }, { ...release, tag_name: "v1" }, release],
    (id) => { assert.equal(id, 1); return content; }, release.tag_name,
  ), [run]);
  await assert.rejects(collectReleases([release], () => content, "benchmark-128-7"), /missing from the catalog/);
  const index = { tag: release.tag_name, revision, digest: `sha256:${checksum}` };
  await assert.rejects(collectReleases([release], () => content, null, [{ ...index, tag: "benchmark-100-1" }]), /archived release/);
  await assert.rejects(collectReleases([release], () => content, null, [{ ...index, revision: "b".repeat(40) }]), /committed index/);
  await assert.rejects(collectReleases([release], () => content, null, []), /absent from the committed index/);
  await assert.rejects(collectReleases([{ ...release, immutable: false }], () => content), /mutable/);
  await assert.rejects(collectReleases([{ ...release, assets: [] }], () => content), /Invalid snapshot/);
  await assert.rejects(collectReleases([release], () => "bad"), /Snapshot checksum mismatch/);
  await assert.rejects(collectReleases([{ ...release, tag_name: "benchmark-128-3" }], () => content), /identity/);
  await assert.rejects(collectReleases([{ ...release, assets: release.assets.slice(0, -1) }], () => content), /Missing or changed/);

  const visited = [];
  const request = async (url, { headers }) => {
    const path = new URL(url);
    visited.push(path.searchParams.get("page") ?? path.pathname);
    assert.equal(headers.Authorization, path.hostname === "github.com" ? undefined : "Bearer fixture");
    if (path.pathname.endsWith("/contents/benchmark-releases.json")) return Response.json([index]);
    if (path.pathname.endsWith("/snapshot.json")) {
      assert.equal(headers.Accept, "application/octet-stream");
      return new Response(content);
    }
    return Response.json(path.searchParams.get("page") === "1"
      ? Array.from({ length: 100 }, () => ({ tag_name: "unrelated" }))
      : [release]);
  };
  assert.deepEqual(await fetchCatalog("org/repo", "fixture", release.tag_name, request), [run]);
  assert.deepEqual(visited, ["/repos/org/repo/contents/benchmark-releases.json", "1", "2", "/org/repo/releases/download/benchmark-128-2/snapshot.json"]);
  await assert.rejects(fetchCatalog("org/repo", "", "", () => new Response(null, { status: 403 })), /HTTP 403/);
});

test("starts with an empty release catalog and detects a missing index after publication", async () => {
  function request(releases) {
    return (url) => new URL(url).pathname.includes("/contents/")
      ? new Response(null, { status: 404 }) : Response.json(releases);
  }
  assert.deepEqual(await fetchCatalog("org/repo", "", "", request([])), []);
  await assert.rejects(fetchCatalog("org/repo", "", "benchmark-128-2", request([])), /index/);
  await assert.rejects(fetchCatalog("org/repo", "", "", request([
    { tag_name: "benchmark-128-2", draft: false },
  ])), /index/);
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
    const methodology = html("methodology");
    assert.match(methodology, /whole machine/i);
    assert.match(methodology, /Start six fresh candidate processes/);
    assert.match(methodology, /Clients keep offering work throughout the window/);
    assert.doesNotMatch(methodology, /doubl(?:ed|e)[ -](?:load|concurrency)/i);
    assert.match(methodology, /lowest and highest give the 95% interval/);
    assert.match(html("methodology"), /id="workloads"/);
    assert.match(html("methodology"), /verified subscriber deliveries per second/);
    const run = snapshot();
    run.scenarios.health.adapters["java/javalin"].launches = [
      { launch: 2, window_failure: { window: "probe-1", reason: "request_framing_missing" } },
    ];
    run.scenarios.health.anchor = { after: {status: "failed", asset: "anchor-after--health.tar.gz", sha256: digest} };
    const external = process.env.BENCHMARK_SCHEMA_FIXTURE;
    if (external) {
      const fixture = readSnapshots(external).find(({ schema, cycle }) => schema === 2 && !cycle);
      assert.equal(fixture.server.version, "7.0.0");
      assert.deepEqual(latestServerRuns([fixture]), []);
    }
    const later = external
      ? { ...readSnapshots(external)[0], run_id: 129 }
      : { ...snapshot(), run_id: 129, conclusion: "failure" };
    later.scenarios.json = null;
    later.scores = {};
    const cycle = external && readSnapshots(external).find(({methodology_version}) => methodology_version === 7);
    writeFileSync(input, JSON.stringify([run, later]));
    assert.equal(keyFor(readSnapshots(input)[0]), "129-2");
    build(input);
    assert.match(html(), /href="\/fair-benchmarks\/runs\/128-2\/compare\/"/);
    assert.match(html(), /href="\/fair-benchmarks\/runs\/128-2\/#run-details"/);
    assert.match(html(), /href="\/fair-benchmarks\/methodology\/#workloads"/);
    assert.doesNotMatch(html(), /For benchmark developers|What the workloads measure/);
    assert.match(html(), /Run 129-2/);
    assert.match(html(), /<details open[^>]+data-score-details/);
    assert.match(html(), /9\.09<small> of 18<\/small>/);
    assert.match(html("runs", "128-2", "compare"), /startup peak RSS/);
    assert.match(html("runs", "128-2", "compare"), /Passing windows \(median\)/);
    assert.match(html("runs", "128-2", "compare"), /80–120/);
    const detail = html("runs", "128-2", "java", "javalin");
    assert.match(detail, /benchmark-128-2\/anchor-after--health\.tar\.gz/);
    assert.match(detail, /benchmark-128-2\/health--java--javalin\.tar\.gz/);
    assert.match(detail, /9\.09<small> of 18<\/small>/);
    assert.match(detail, /8\.8–9\.4/);
    assert.match(detail, /<details id="health" open/);
    assert.match(detail, /Launch 2 double-load probe failed — HTTP request bytes below minimum/);
    assert.match(html("runs", "129-2", "java", "javalin"), /no published evidence/);
    const runDetail = html("runs", "128-2");
    assert.match(runDetail, /id="run-details"/);
    assert.match(runDetail, /id="run-load"/);
    assert.match(runDetail, /id="run-machines"/);
    assert.match(runDetail, /benchmark-128-2\/snapshot\.json/);
    assert.match(runDetail, /blob\/a{40}\/site\/METHODOLOGY\.md/);
    if (cycle) {
      writeFileSync(input, JSON.stringify([{...cycle, run_id: 127}]));
      build(input);
      const cyclePage = html("runs","127-2","java","javalin");
      assert.match(cyclePage, /Not run/);
      assert.match(cyclePage, /Double-concurrency probe ratio/);
      assert.equal(cycle.cycle.target_contract_version, 6);
      assert.match(cyclePage, /Load driver activity/);
      assert.equal(cycle.scores["java/javalin"].displayed, 50.5);
      assert.match(cyclePage, /Six-launch median/);
      assert.match(cyclePage, /Launch 3 ·/);
      assert.match(cyclePage, /Launch 4 ·/);
      assert.match(html(), /<span class="sr-only">Rank <\/span>1/);
      const continuous = readSnapshots(external).filter(({methodology_version}) => methodology_version >= 8);
      writeFileSync(input, JSON.stringify(continuous));
      build(input);
      for (const id of ["130-2", "131-2", "132-2"]) {
        const page = html("runs",id,"java","javalin");
        assert.match(page, /Launches with target pressure/);
        assert.doesNotMatch(page, /Double-concurrency probe ratio|Round-trip ceiling/);
      }
    }
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});


test("renders frozen releases from each historical snapshot schema and methodology", () => {
  const site = fileURLToPath(new URL("../", import.meta.url));
  const testResults = join(site, "test-results");
  mkdirSync(testResults, { recursive: true });
  const work = mkdtempSync(join(testResults, "history-"));
  const out = join(work, "dist");
  const input = join(work, "catalog.json");
  const formats = [
    [1, 1, "Fixture CPU"],
    [2, 1, "7.0.0"],
    [2, 2, "wrong anchor"],
    [2, 3, "network limited"],
    [2, 4, "share of reference throughput (estimated)"],
    [2, 5, "Required target CPU share"],
    [2, 6, "Goodput at double concurrency"],
    [2, 7, "Double-concurrency probe ratio"],
  ];
  try {
    const runs = formats.map(([schema, method]) => {
      const file = join(site, "test", "fixtures", `schema-${schema}-methodology-${method}.json`);
      const run = JSON.parse(readFileSync(file, "utf8"));
      assert.deepEqual([run.schema, run.methodology_version], [schema, method]);
      return run;
    });
    const qualified = JSON.parse(readFileSync(join(site, "test/fixtures/qualified-schema-2-methodology-2.json"), "utf8"));
    writeFileSync(input, JSON.stringify([...runs, qualified]));
    execFileSync(process.execPath, ["node_modules/astro/bin/astro.mjs", "build", "--outDir", out], {
      cwd: site, env: { ...process.env, BENCHMARK_SNAPSHOTS: input, ASTRO_TELEMETRY_DISABLED: "1", NODE_V8_COVERAGE: "" },
    });
    for (const [index, run] of runs.entries()) {
      const directory = join(out, "runs", keyFor(run));
      const overview = readFileSync(join(directory, "index.html"), "utf8");
      assert.ok(overview.includes(`Methodology v${run.methodology_version} at this revision`));
      const detail = readFileSync(join(directory, "java/javalin/index.html"), "utf8");
      assert.ok(detail.includes(`/releases/download/benchmark-${keyFor(run)}/`));
      assert.ok(detail.includes(formats[index][2]), `Missing historical evidence for run ${keyFor(run)}`);
    }
    const board = readFileSync(join(out, "leaderboards", qualified.comparison_id, "index.html"), "utf8");
    assert.match(board, /href="\/fair-benchmarks\/runs\/208-2\/java\/javalin\/"/);
    assert.match(board, /Rank <\/span>1<\/span>/);
    assert.match(board, /Overall score <\/span><strong>50\.50<\/strong>/);
    assert.match(board, /95% CI 50\.5–50\.5/);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});

test("renders the first server publication and picks up a second release on rebuild", () => {
  const site = fileURLToPath(new URL("../", import.meta.url));
  const testResults = join(site, "test-results");
  mkdirSync(testResults, { recursive: true });
  const work = mkdtempSync(join(testResults, "publication-"));
  const input = join(work, "snapshot.json");
  const out = join(work, "dist");
  function build(runs) {
    writeFileSync(input, JSON.stringify(runs));
    execFileSync(process.execPath, ["node_modules/astro/bin/astro.mjs", "build", "--outDir", out], {
      cwd: site,
      env: { ...process.env, BENCHMARK_SNAPSHOTS: input, ASTRO_TELEMETRY_DISABLED: "1", NODE_V8_COVERAGE: "" },
    });
    return readFileSync(join(out, "index.html"), "utf8");
  }
  try {
    const first = serverSnapshot("java/javalin", "7.0.0", 3);
    const second = serverSnapshot("python/aiohttp", "4.0", 4);
    Object.assign(first, {
      methodology_version: 7, conclusion: "failure", cycle: { target_contract_version: 3, jdk_build: "27+1" },
      outcomes: { measurement: "success", cleanup: "failure" },
      bundles: {
        candidate: { asset: "candidate.tar.gz", sha256: digest, bytes: 42, server: first.server.id, version: "7.0.0" },
        control: { asset: "control.tar.gz", sha256: digest, bytes: 55, server: "python/aiohttp-control", version: "3.14.0", wheelhouse_sha256: digest },
      },
    });
    for (const run of [first, second]) run.scoring.formula.span = 199;
    first.scenarios.health.anchor = { before: { status: "measured", goodput: 100 } };
    first.scenarios.health.adapters["java/javalin"].qualification = {
      probe_ratio: 1.15, flags: ["target_not_saturated"],
      median_network_share: {upload: 0.1, download: 0.2},
      median_rtt_share: 0.02, median_target_steal_share: 0,
      median_target_steal_bounds: {lower: 0.02, upper: 0.06}, median_generator_share: 0.5,
    };
    first.scenarios.health.adapters[first.server.id].median_goodput = 50;
    let page = build([first]);
    const evidence = readFileSync(join(out, "runs","131-2","java","javalin","index.html"), "utf8");
    const setup = readFileSync(join(out, "runs","131-2","index.html"), "utf8");
    for (const asset of ["candidate.tar.gz", "control.tar.gz"]) {
      assert.ok(setup.includes(`/releases/download/benchmark-131-2/${asset}"`));
    }
    assert.match(setup, /<dt>Target cleanup<\/dt><dd>failure<\/dd>/);
    assert.match(setup, /href="https:\/\/api.github.com\/repos\/SuppieRK\/fair-benchmarks\/actions\/runs\/131\/attempts\/2\/jobs"/);
    assert.doesNotMatch(evidence, /Share of best measured result/);
    assert.match(evidence, /Worst signature-class p95/);
    assert.match(evidence, /Not run/);
    assert.match(evidence, /Median vCPU steal range<\/dt><dd>2%–6%/);
    assert.match(page, /max="200"/);
    assert.match(evidence, /\/ 200<\/small>/);
    assert.match(evidence, /Double-concurrency probe ratio/);
    assert.match(evidence, /target not saturated/i);
    assert.match(page, /java · 7\.0\.0/);
    assert.match(page, /<span class="sr-only">Rank <\/span>1/);
    assert.doesNotMatch(page, /python · 4\.0/);
    page = build([first, second]);
    const compared = readFileSync(join(out, "runs", "131-2", "java", "javalin", "index.html"), "utf8");
    assert.match(compared, /<small>50%<\/small>/);
    assert.match(page, /<small>50%<\/small>/);
    assert.match(page, /java · 7\.0\.0/);
    assert.match(page, /python · 4\.0/);
    assert.match(page, /href="\/fair-benchmarks\/runs\/132-2\/python\/aiohttp\/"/);
    const failed = { ...second, conclusion: "success", scores: {},
      scenarios: { ...second.scenarios, health: null },
      cycle: { ...second.cycle, schedule: [{launch: 4, exit_code: 1, failure: {type: "TimeoutError", stage: "session"}}] },
    };
    page = build([snapshot(), failed]);
    assert.match(page, /data-rankings/);
    assert.match(page, /Published attempts/);
    assert.match(page, /Run 132-2 · Incomplete/);
    const reason = /Launch 4 timed out during session/;
    assert.match(page, reason);
    assert.match(readFileSync(join(out, "runs", "132-2", "index.html"), "utf8"), reason);
    assert.match(readFileSync(join(out, "runs", "132-2", "python", "aiohttp", "index.html"), "utf8"), reason);
    assert.doesNotMatch(page, /Complete measurements are pending/);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});

test("ranks a complete measurement independently of target cleanup", () => {
  const run = serverSnapshot("java/javalin", "7.0.0", 5);
  Object.assign(run, {
    methodology_version: 7, conclusion: "failure", cycle: { target_contract_version: 3 },
    outcomes: { measurement: "success", cleanup: "failure" },
  });
  assert.equal(qualifiedBoards([run])[0]?.origins.get(run.server.id), run);
  for (const cleanup of ["cancelled", "timed_out"]) {
    run.conclusion = cleanup;
    run.outcomes.cleanup = cleanup;
    assert.equal(qualifiedBoards([run])[0]?.origins.get(run.server.id), run);
  }
  run.outcomes.measurement = "failure";
  assert.deepEqual(qualifiedBoards([run]), []);
  delete run.outcomes;
  assert.equal(complete(run), false);
});

test("a measured bundled release requires both named archives with immutable digests", async () => {
  const run = serverSnapshot("java/javalin", "7.0.0", 5);
  Object.assign(run, {
    methodology_version: 7, cycle: { target_contract_version: 3, jdk_build: "27+1" },
    outcomes: { measurement: "success", cleanup: "success" },
  });
  assert.throws(() => validateSnapshot(run), /bundle/);
  run.bundles = {
    candidate: { asset: "candidate.tar.gz", sha256: digest, bytes: 42, server: run.server.id, version: "7.0.0" },
    control: { asset: "control.tar.gz", sha256: digest, bytes: 55, server: "python/aiohttp-control", version: "3.14.0", wheelhouse_sha256: digest },
  };
  assert.equal(validateSnapshot(run), run);
  const bytes = Buffer.from(JSON.stringify(run));
  const assets = Object.values(run.scenarios).flatMap((scenario) => Object.values(scenario.adapters)
    .map((result) => ({ name: result.asset, digest: `sha256:${result.sha256}` })));
  const release = {
    tag_name: `benchmark-${keyFor(run)}`, draft: false, immutable: true,
    assets: [
      { id: 1, name: "snapshot.json", digest: "sha256:" + createHash("sha256").update(bytes).digest("hex") },
      ...assets, { name: "candidate.tar.gz", digest: `sha256:${digest}`, size: 42 },
      { name: "control.tar.gz", digest: `sha256:${"0".repeat(64)}`, size: 55 },
    ],
  };
  await assert.rejects(collectReleases([release], () => bytes), /changed.*control.tar.gz/);
  run.bundles.candidate.asset = "../candidate.tar.gz";
  assert.throws(() => validateSnapshot(run), /bundle/);
});

test("downloads the publisher's compact snapshot for a 1,536-CPU target", {
  skip: !process.env.BENCHMARK_SCHEMA_FIXTURE,
}, async (t) => {
  const runs = JSON.parse(readFileSync(process.env.BENCHMARK_SCHEMA_FIXTURE, "utf8"));
  const run = runs.find((entry) => entry.cycle?.host_inventories);
  const server = run.server.id;
  const host = run.cycle.host_inventories[run.scenarios.health.adapters[server].target];
  const cpus = Array.from({ length: 1536 }, (_, id) => id);
  host.cpu_ids = cpus;
  host.cpu_capacity = cpus.length;
  host.cpu_models = Object.fromEntries(cpus.map((cpu) => [cpu, { "model name": "Fixture CPU" }]));
  for (const phase of Object.values(run.cycle.reference_path)) {
    phase.target_cpu = Object.fromEntries(cpus.map((cpu) => [cpu, [20, 19, 20, 21, 20]]));
  }
  const content = Buffer.from(JSON.stringify(run, null, 2));
  const digest = "sha256:" + createHash("sha256").update(content).digest("hex");
  const tag = `benchmark-${keyFor(run)}`;
  const files = Object.values(run.scenarios).flatMap(({ adapters, anchor }) =>
    [...Object.values(adapters), ...Object.values(anchor)]);
  const release = {
    tag_name: tag, immutable: true, draft: false,
    assets: [
      { id: 1, name: "snapshot.json", digest, size: content.length },
      ...[...files, ...Object.values(run.bundles)].map((file) => ({
        name: file.asset, digest: `sha256:${file.sha256}`, size: file.bytes,
      })),
    ],
  };
  const index = [{ tag, digest, revision: run.revision }];
  const folder = mkdtempSync(join(process.cwd(), ".catalog-test-"));
  t.after(() => rmSync(folder, { recursive: true, force: true }));
  const path = join(folder, "catalog.json");
  index[0].withdrawal = { date: "2026-12-06", reason: "Recheck the target" };
  const records = await collectReleases([release], () => content, tag, index, snapshotWriter(path));
  assert.deepEqual(records, index);
  assert.ok(JSON.stringify({ records: Array(150).fill(records[0]) }).length < 100_000);
  writeFileSync(path, JSON.stringify({records}));
  assert.deepEqual(readFileSync(path + ".records/" + digest.slice(7)), content);
  const [downloaded] = readSnapshots(path);
  assert.deepEqual(downloaded.withdrawal, index[0].withdrawal);
  for (const scenario of Object.values(downloaded.scenarios)) {
    const adapter = scenario.adapters[server];
    assert.deepEqual(adapter.target.cpu_ids, cpus);
    assert.equal(adapter.launches.at(-1).target, adapter.target);
    assert.deepEqual(scenario.reference_path.after.target_cpu[1535], [20, 19, 20, 21, 20]);
  }
});

test("links score intervals across the whole board before assigning competition ranks", () => {
  const run = snapshot();
  const values = [[95, [90, 100]], [80, [75, 85]], [70, [60, 92]], [40, [38, 42]]];
  run.scenarios = { health: { adapters: {} } };
  run.scores = {};
  for (const [displayed, bounds] of values) {
    const id = "adapter-" + displayed;
    run.scenarios.health.adapters[id] = {};
    run.scores[id] = { displayed, bounds };
  }
  assert.deepEqual(rankings(run).map(({ rank }) => rank), [1, 1, 1, 4]);
});

test("uses the board for relative performance and the snapshot for points", () => {
  const first = serverSnapshot("java/javalin", "7", 1);
  first.scenarios.health.adapters[first.server.id].median_goodput = 50;
  const second = serverSnapshot("python/aiohttp", "4", 2);
  second.scores[second.server.id].startup[0].measurement = 75_000_000;
  const own = scoreBreakdown(first, first.server.id);
  assert.equal(own.workload[0].share, null);
  assert.equal(own.startup[0].share, null);
  const [board] = qualifiedBoards([first, second]);
  const detail = scoreBreakdown(first, first.server.id, board.run);
  assert.equal(detail.workload[0].share, 0.5);
  assert.equal(detail.startup[0].share, 0.5);
  assert.equal(detail.startup[0].result, "150");
  assert.deepEqual(detail.score, own.score);
});


test("displays the two recorded score inputs and counts flagged generator windows once", () => {
  const run = snapshot();
  const id = "java/javalin";
  const part = run.scores[id].workload.find(item => item.id === "json");
  part.scored_inputs = [
    {launch: 3, measurement: 25, points: 2},
    {launch: 4, measurement: 400, points: 8},
  ];
  const json = scoreBreakdown(run, id).workload.find(row => row.label === "JSON ingestion");
  assert.deepEqual(json.inputs, [
    {launch: 3, measurement: "25", points: "2"},
    {launch: 4, measurement: "400", points: "8"},
  ]);
  assert.equal(passingStats({windows: [
    {verdict: "pass", capacity_flags: ["generator_limited"]},
    {verdict: "generator_limited", capacity_flags: ["generator_limited"]},
    {verdict: "pass"},
  ]}).generator_limited, 2);
});
