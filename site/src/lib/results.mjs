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

export const repository = "https://github.com/SuppieRK/fair-benchmarks";
export const base = (import.meta.env?.BASE_URL ?? "/fair-benchmarks/").replace(/\/$/, "");
export const route = (path = "") => `${base}/${path}`;
export const keyFor = (run) => `${run.run_id}-${run.attempt}`;
export const runPath = (run) => `runs/${keyFor(run)}/`;
export const runURL = (run) => `${repository}/actions/runs/${run.run_id}/attempts/${run.attempt}`;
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

export function readSnapshots(path = process.env.BENCHMARK_SNAPSHOTS) {
  const runs = path ? JSON.parse(readFileSync(path, "utf8")) : [];
  return runs.map(validateSnapshot).toSorted((a, b) => b.run_id - a.run_id || b.attempt - a.attempt);
}

function validateAdapter(id, adapter, result) {
  const parts = adapter.split("/");
  if (parts.length !== 2 || parts.some((part) => !slug.test(part))) {
    throw new Error(`Invalid benchmark adapter ${adapter}`);
  }
  if (!object(result) || typeof result.status !== "string") {
    throw new Error(`Invalid adapter result for ${id}/${adapter}`);
  }
  if (result.asset !== undefined && (
    result.asset !== `${id}--${parts.join("--")}.tar.gz` ||
    !/^[0-9a-f]{64}$/.test(result.sha256)
  )) throw new Error(`Invalid evidence reference for ${id}/${adapter}`);
  if (result.median_goodput != null && !nonnegative(result.median_goodput)) {
    throw new Error(`Invalid median goodput for ${id}/${adapter}`);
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

export function validateSnapshot(run) {
  const ids = Object.keys(scenarios);
  if (
    !object(run) || run.schema !== 1 || !Number.isSafeInteger(run.run_id) || run.run_id < 1 ||
    !Number.isSafeInteger(run.attempt) || run.attempt < 1 ||
    !/^[0-9a-f]{40}$/.test(run.revision) || !Number.isFinite(Date.parse(run.started_at)) ||
    !object(run.scenarios) || Object.keys(run.scenarios).length !== ids.length ||
    ids.some((id) => !Object.hasOwn(run.scenarios, id))
  ) throw new Error("Unrecognized benchmark snapshot");
  for (const [id, scenario] of Object.entries(run.scenarios)) {
    if (scenario === null) continue;
    if (!object(scenario?.adapters)) throw new Error(`Invalid scenario ${id}`);
    for (const [adapter, result] of Object.entries(scenario.adapters)) validateAdapter(id, adapter, result);
  }
  validateScores(run);
  return run;
}

export function adaptersFor(run) {
  return [...new Set(Object.values(run.scenarios).flatMap(
    (scenario) => Object.keys(scenario?.adapters ?? {}),
  ))].sort((a, b) => a.localeCompare(b, "en"));
}

export function complete(run) {
  return run.conclusion === "success" && adaptersFor(run).every(
    (adapter) => Object.keys(scenarios).every(
      (scenario) => run.scenarios[scenario]?.adapters[adapter]?.status === "measured",
    ),
  ) && adaptersFor(run).length > 0;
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
    generator_limited: windows.filter((window) => window.verdict === "generator_limited").length,
    low_target_cpu: windows.filter((window) => window.target_busy != null && window.target_busy < 0.5).length,
  };
}

export const scoreFor = (run, adapter) => run.scores?.[adapter] ?? null;

export function rankings(run) {
  const scored = adaptersFor(run).map((id) => ({ id, score: scoreFor(run, id) }));
  scored.sort((a, b) => (b.score?.displayed ?? -1) - (a.score?.displayed ?? -1));
  let rank = 0;
  let floor = Infinity;
  return scored.map((entry, index) => {
    if (!entry.score) return { ...entry, rank: null };
    const [low, high] = entry.score.bounds;
    if (high < floor && entry.score.displayed !== scored[index - 1]?.score?.displayed) {
      rank = index + 1;
      floor = low;
    } else {
      floor = Math.min(floor, low);
    }
    return { ...entry, rank: entry.score ? rank : null };
  });
}
