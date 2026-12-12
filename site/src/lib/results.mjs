import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

export const scenarios = {
  health: { name: "Health check", unit: "responses/s" },
  json: { name: "JSON ingestion", unit: "batches/s" },
  catalog: { name: "Catalog pagination", unit: "pages/s" },
  upload: { name: "Multipart upload", unit: "files/s" },
  download: { name: "File download", unit: "files/s" },
  webhook: { name: "Signed webhooks", unit: "webhooks/s" },
  websocket: { name: "WebSocket rooms", unit: "deliveries/s" },
};

const repositoryName = "SuppieRK/fair-benchmarks";
export const repository = `https://github.com/${repositoryName}`;
export const base = (import.meta.env?.BASE_URL ?? "/fair-benchmarks/").replace(/\/$/, "");
export const route = (path = "") => `${base}/${path}`;
export const keyFor = (run) => `${run.run_id}-${run.attempt}`;
export const runPath = (run) => `runs/${keyFor(run)}/`;
export const runURL = (run) => `${repository}/actions/runs/${run.run_id}/attempts/${run.attempt}`;
export const jobTimingsURL = (run) => `https://api.github.com/repos/${repositoryName}/actions/runs/${run.run_id}/attempts/${run.attempt}/jobs`;
export const releaseURL = (run) => `${repository}/releases/tag/benchmark-${keyFor(run)}`;
export const assetURL = (run, asset) => `${repository}/releases/download/benchmark-${keyFor(run)}/${asset}`;
export const methodologyURL = (run) => `${repository}/blob/${run.revision}/site/METHODOLOGY.md`;
export const websocketMetrics = "A completed publish includes its acknowledgement and every expected subscriber delivery. Goodput and p95 measure subscriber deliveries.";

const slug = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const number = new Intl.NumberFormat("en", { maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 2 });
const date = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" });
const nonnegative = (value) => Number.isFinite(value) && value >= 0;
const object = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

export const format = (value) => Number.isFinite(value) ? number.format(value) : "—";
export const percentage = (value) => Number.isFinite(value) ? percent.format(value) : "—";
export const formatDate = (value) => date.format(new Date(value));
export const scaled = (value, units) => Number.isFinite(value) ? format(value / units) : "—";
export const mib = (bytes) => scaled(bytes, 2 ** 20);
export const duration = (run) => {
  const minutes = Math.round((Date.parse(run.finished_at) - Date.parse(run.started_at)) / 60000);
  return nonnegative(minutes) ? `${format(minutes)} min` : "Unavailable";
};

export function isActiveSnapshot(run) {
  return run?.schema === 2 && run.methodology_version === 1 && !!run.cycle &&
    Object.values(run.scenarios ?? {}).some((scenario) => scenario?.load_profile?.demand_policy === "continuous-v1");
}

export function readSnapshots(path = process.env.BENCHMARK_SNAPSHOTS) {
  const catalog = path ? JSON.parse(readFileSync(path, "utf8")) : [];
  const runs = Array.isArray(catalog) ? catalog.filter(isActiveSnapshot).map(validateSnapshot) : catalog.records.flatMap((record) => {
    if (!/^sha256:[a-f0-9]{64}$/.test(record.digest)) throw new Error("Invalid snapshot digest");
    const bytes = readFileSync(path + ".records/" + record.digest.slice(7));
    if ("sha256:" + createHash("sha256").update(bytes).digest("hex") !== record.digest) {
      throw new Error("Snapshot checksum mismatch in local catalog");
    }
    const raw = JSON.parse(bytes.toString("utf8").replace(/^\uFEFF/, ""));
    if (!isActiveSnapshot(raw)) return [];
    delete raw.withdrawal;
    if (record.withdrawal) raw.withdrawal = record.withdrawal;
    return [validateSnapshot(raw)];
  });
  return runs.toSorted((a, b) => b.run_id - a.run_id || b.attempt - a.attempt);
}

function validateEvidence(record, filename) {
  if (record.asset !== undefined && (record.asset !== filename || !/^[0-9a-f]{64}$/.test(record.sha256))) {
    throw new Error(`Invalid evidence reference for ${filename}`);
  }
}

function validateAdapter(id, adapter, result) {
  const parts = adapter.split("/");
  if (parts.length !== 2 || parts.some((part) => !slug.test(part))) {
    throw new Error(`Invalid benchmark adapter ${adapter}`);
  }
  if (!object(result) || typeof result.status !== "string") {
    throw new Error(`Invalid adapter result for ${id}/${adapter}`);
  }
  validateEvidence(result, `${id}--${parts.join("--")}.tar.gz`);
  if (result.median_goodput != null && !nonnegative(result.median_goodput)) {
    throw new Error(`Invalid median goodput for ${id}/${adapter}`);
  }
  if (result.observed_goodput != null && !nonnegative(result.observed_goodput)) {
    throw new Error(`Invalid observed goodput for ${id}/${adapter}`);
  }
  if (result.windows !== undefined && (!Array.isArray(result.windows) ||
    result.windows.some((window) => !object(window) ||
      (window.goodput != null && !nonnegative(window.goodput))))) {
    throw new Error(`Invalid window goodput for ${id}/${adapter}`);
  }
}

function validateScores(run) {
  if (run.scores !== undefined && !object(run.scores)) throw new Error("Invalid frozen scores");
  for (const [adapter, score] of Object.entries(run.scores ?? {})) {
    if (
      !object(score) || !nonnegative(score.displayed) ||
      !Number.isInteger(score.precision) || score.precision < 0 || score.precision > 4 ||
      !Array.isArray(score.bounds) || score.bounds.length !== 2 ||
      !score.bounds.every(nonnegative) || score.bounds[0] > score.bounds[1] ||
      !Array.isArray(score.workload) || !Array.isArray(score.startup) ||
      !Object.values(run.scenarios).every((scenario) => scenario?.adapters[adapter]?.eligible_windows === true)
    ) throw new Error(`Invalid frozen score for ${adapter}`);
  }
}

function validateScenario(id, scenario) {
  if (!object(scenario?.adapters)) throw new Error(`Invalid scenario ${id}`);
  for (const [phase, control] of Object.entries(scenario.anchor ?? {})) {
    if (!["before", "after"].includes(phase) || !object(control)) throw new Error("Invalid control evidence");
    validateEvidence(control, `anchor-${phase}--${id}.tar.gz`);
  }
  for (const [adapter, result] of Object.entries(scenario.adapters)) validateAdapter(id, adapter, result);
}

function validateBundles(run) {
  const digest = /^[a-f0-9]{64}$/;
  if (!object(run.bundles)) throw new Error("Missing bundle evidence");
  const measured = Object.values(run.scenarios).some((scenario) => [
    ...Object.values(scenario?.adapters ?? {}), ...Object.values(scenario?.anchor ?? {}),
  ].some((result) => result.status === "measured" || result.launches?.some((launch) => launch.status === "measured")));
  if (measured && (!run.bundles.candidate || !run.bundles.control)) throw new Error("Missing measured bundle");
  for (const [role, bundle] of Object.entries(run.bundles)) {
    const server = role === "candidate" ? run.server.id : "python/aiohttp-control";
    if (!["candidate", "control"].includes(role) || !object(bundle) || bundle.asset !== `${role}.tar.gz` ||
      bundle.server !== server || typeof bundle.version !== "string" || !bundle.version ||
      !Number.isSafeInteger(bundle.bytes) || bundle.bytes <= 0 || !digest.test(bundle.sha256) ||
      (server.startsWith("python/") && !digest.test(bundle.wheelhouse_sha256))) {
      throw new Error("Invalid benchmark bundle");
    }
  }
}

function expandCycleTelemetry(run) {
  const hosts = run.cycle?.host_inventories;
  if (hosts === undefined) return;
  if (!Array.isArray(hosts) || !hosts.every(object) || !object(run.cycle.reference_path)) {
    throw new Error("Invalid shared cycle telemetry");
  }
  function restore(record) {
    for (const key of ["target", "generator_host"]) {
      if (!Object.hasOwn(record, key)) continue;
      const index = record[key];
      if (!Number.isSafeInteger(index) || index < 0 || index >= hosts.length) {
        throw new Error("Invalid cycle host reference");
      }
      record[key] = hosts[index];
    }
  }
  for (const scenario of Object.values(run.scenarios)) {
    if (!object(scenario) || !object(scenario.adapters)) throw new Error("Invalid cycle workload");
    scenario.reference_path = run.cycle.reference_path;
    restore(scenario);
    for (const adapter of Object.values(scenario.adapters)) {
      restore(adapter);
      for (const launch of adapter.launches ?? []) restore(launch);
    }
  }
  delete run.cycle.host_inventories;
  delete run.cycle.reference_path;
}

export function validateSnapshot(run) {
  const ids = Object.keys(scenarios);
  if (
    !object(run) || ![1, 2].includes(run.schema) || !Number.isSafeInteger(run.run_id) || run.run_id < 1 ||
    !Number.isSafeInteger(run.attempt) || run.attempt < 1 ||
    !/^[0-9a-f]{40}$/.test(run.revision) || !Number.isFinite(Date.parse(run.started_at)) ||
    !object(run.scenarios) || Object.keys(run.scenarios).length !== ids.length ||
    ids.some((id) => !Object.hasOwn(run.scenarios, id))
  ) throw new Error("Unrecognized benchmark snapshot");
  expandCycleTelemetry(run);
  for (const [id, scenario] of Object.entries(run.scenarios)) {
    if (scenario === null) continue;
    validateScenario(id, scenario);
  }
  if (run.schema === 2) {
    const digest = /^[a-f0-9]{64}$/;
    const server = run.server;
    const unknownBuild = server?.version === null && server.build_sha256 === null &&
      server.dependencies_sha256 === null && !Object.keys(run.scores ?? {}).length &&
      Object.values(run.scenarios).every((scenario) => Object.values(scenario?.adapters ?? {}).every(
        (result) => result.status !== "measured" && !result.launches?.some((launch) => launch.status === "measured"),
      ));
    if (
      !Number.isSafeInteger(run.main_sequence) || run.main_sequence < 1 ||
      !digest.test(run.harness_revision) ||
      (run.comparison_id !== null && !digest.test(run.comparison_id)) ||
      !object(server) || (!unknownBuild && (typeof server.version !== "string" || !server.version.trim() ||
      !digest.test(server.build_sha256) || !digest.test(server.dependencies_sha256))) ||
      !Array.isArray(run.server_roster) || !run.server_roster.includes(server.id) ||
      new Set(run.server_roster).size !== run.server_roster.length ||
      adaptersFor(run).length !== 1 || adaptersFor(run)[0] !== server.id
    ) throw new Error("Invalid benchmark server release identity");
  }
  if ([3, 4, 5, 6].includes(run.cycle?.target_contract_version)) validateBundles(run);
  validateScores(run);
  return run;
}

export function adaptersFor(run) {
  return [...new Set(Object.values(run.scenarios).flatMap(
    (scenario) => Object.keys(scenario?.adapters ?? {}),
  ))].sort((a, b) => a.localeCompare(b, "en"));
}

export const completionLabel = (run) => complete(run) ? "Complete" : "Incomplete";

export function complete(run) {
  const succeeded = [3, 4, 5, 6].includes(run.cycle?.target_contract_version)
    ? run.outcomes?.measurement === "success"
    : run.conclusion === "success";
  return succeeded && adaptersFor(run).every(
    (adapter) => Object.keys(scenarios).every(
      (scenario) => run.scenarios[scenario]?.adapters[adapter]?.status === "measured",
    ),
  ) && adaptersFor(run).length > 0;
}

function latestByServer(runs) {
  const versions = runs.filter((run) => run.schema === 2 && !run.withdrawal).toSorted(
    (a, b) => b.main_sequence - a.main_sequence || b.run_id - a.run_id || b.attempt - a.attempt,
  );
  const latest = new Map();
  for (const run of versions) {
    if (!latest.has(run.server.id)) latest.set(run.server.id, run);
  }
  return [...latest.values()];
}

export function latestServerRuns(runs) {
  return latestByServer(runs.filter(complete));
}

export function latestObservedServerRuns(runs) {
  return latestByServer(runs.filter((run) => Object.values(run.scenarios).some((scenario) => {
    const result = scenario?.adapters[run.server?.id];
    return Number.isFinite(result?.observed_goodput ?? result?.median_goodput);
  })));
}

function qualifiedBoard(id, group) {
  const candidates = latestServerRuns(group);
  const first = candidates[0];
  if (!first) return null;
  const versions = candidates.filter((run) =>
    run.harness_revision === first.harness_revision && first.server_roster.includes(run.server.id),
  );
  const origins = new Map(versions.map((run) => [run.server.id, run]));
  const allScenarios = Object.fromEntries(Object.keys(scenarios).map((scenario) => [
    scenario,
    { adapters: Object.fromEntries(versions.map((run) => [
      run.server.id, run.scenarios[scenario].adapters[run.server.id],
    ])) },
  ]));
  const scores = Object.assign({}, ...versions.map((run) => run.scores));
  return { id, origins, run: { ...first, scenarios: allScenarios, scores } };
}

export function comparisonGroups(runs) {
  const groups = Map.groupBy(
    runs.filter((run) => run.schema === 2 && run.comparison_id &&
      complete(run) && scoreFor(run, run.server.id)),
    (run) => run.comparison_id,
  );
  return Array.from(groups, ([id, group]) => ({
    id, board: qualifiedBoard(id, group), withdrawn: group.filter((run) => run.withdrawal),
  }));
}

export function qualifiedBoards(runs) {
  return comparisonGroups(runs).map((group) => group.board).filter(Boolean)
    .sort((a, b) => b.run.main_sequence - a.run.main_sequence || b.run.run_id - a.run.run_id);
}

export function startupFor(result) {
  const ready = (result?.startup ?? []).filter((attempt) => attempt.status === "ready" && attempt.attempt === 1);
  return Object.fromEntries(["readiness_elapsed_ns", "cpu_seconds", "peak_rss_kib", "peak_memory_bytes"]
    .map((key) => [key, median(ready.map((attempt) => attempt[key]).filter(nonnegative))]));
}

function median(values) {
  if (!values.length) return null;
  const sorted = values.toSorted((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

export function passingStats(result) {
  const windows = result?.windows ?? [];
  const passing = windows.filter((window) => window.verdict === "pass");
  const rates = passing.map((window) => window.goodput).filter(nonnegative);
  return {
    goodput: result?.median_goodput ?? null,
    min: rates.length ? Math.min(...rates) : null,
    max: rates.length ? Math.max(...rates) : null,
    correct_completion_share: median(passing.map((window) => window.correct_completion_share).filter(nonnegative)),
    p95_ms: median(passing.map((window) => window.p95_ms).filter(nonnegative)),
    verdict: result?.status ?? "missing",
    generator_limited: windows.filter((window) => window.verdict === "generator_limited" || window.capacity_flags?.includes("generator_limited")).length,
    rtt_limited: windows.filter((window) => window.capacity_flags?.includes("rtt_limited")).length,
    target_not_saturated: windows.filter((window) => window.capacity_flags?.includes("target_not_saturated")).length,
    low_target_cpu: windows.filter((window) => window.target_busy != null && window.target_busy < 0.5).length,
  };
}

export const scoreFor = (run, adapter) => run.scores?.[adapter] ?? null;

export function rankings(run) {
  const scored = adaptersFor(run).map((id) => ({ id, score: scoreFor(run, id) }));
  scored.sort((a, b) => (b.score?.displayed ?? -1) - (a.score?.displayed ?? -1));
  // Scan by upper bound so a wide interval can connect otherwise separate scores.
  const groups = Map.groupBy(scored.filter((entry) => entry.score), (entry) => entry.score.displayed);
  const intervals = [...groups.values()].map((members) => ({
    members,
    low: Math.min(...members.map(({ score }) => score.bounds[0])),
    high: Math.max(...members.map(({ score }) => score.bounds[1])),
  })).sort((a, b) => b.high - a.high);
  let count = 0;
  let rank = 0;
  let floor = Infinity;
  for (const { members, low, high } of intervals) {
    if (high < floor) {
      rank = count + 1;
      floor = low;
    } else {
      floor = Math.min(floor, low);
    }
    for (const entry of members) entry.rank = rank;
    count += members.length;
  }
  return scored.map(({ id, score, rank = null }) => ({ id, score, rank }));
}
