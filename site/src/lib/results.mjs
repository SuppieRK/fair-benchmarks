import { readFileSync } from "node:fs";

export const scenarios = {
  health: { name: "Health check", unit: "responses/s", weight: 5 },
  json: { name: "JSON ingestion", unit: "batches/s", weight: 20 },
  catalog: { name: "Catalog pagination", unit: "pages/s", weight: 20 },
  upload: { name: "Multipart upload", unit: "files/s", weight: 15 },
  download: { name: "File download", unit: "files/s", weight: 10 },
  webhook: { name: "Signed webhooks", unit: "webhooks/s", weight: 15 },
  websocket: { name: "WebSocket rooms", unit: "deliveries/s", weight: 15 },
};

export const repository = "https://github.com/SuppieRK/fair-benchmarks";
export const base = (import.meta.env?.BASE_URL ?? "/fair-benchmarks/").replace(/\/$/, "");
export const route = (path = "") => `${base}/${path}`;
export const keyFor = (run) => `${run.run_id}-${run.attempt}`;
export const runPath = (run) => `runs/${keyFor(run)}/`;
export const runURL = (run) => `${repository}/actions/runs/${run.run_id}/attempts/${run.attempt}`;
export const releaseURL = (run) => `${repository}/releases/tag/benchmark-${keyFor(run)}`;
export const assetURL = (run, asset) => `${repository}/releases/download/benchmark-${keyFor(run)}/${asset}`;
export const websocketMetrics = "A completed publish includes its acknowledgement and every expected subscriber delivery. Goodput and p95 measure subscriber deliveries.";

const slug = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const number = new Intl.NumberFormat("en", { maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 2 });
const date = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeZone: "UTC" });

export const format = (value) => Number.isFinite(value) ? number.format(value) : "—";
export const percentage = (value) => Number.isFinite(value) ? percent.format(value) : "—";
export const formatDate = (value) => date.format(new Date(value));
export const scaled = (value, units) => Number.isFinite(value) ? format(value / units) : "—";
export const mib = (bytes) => scaled(bytes, 2 ** 20);

export function readSnapshots(path = process.env.BENCHMARK_SNAPSHOTS) {
  const runs = path ? JSON.parse(readFileSync(path, "utf8")) : [];
  return runs.map(validateSnapshot).toSorted((a, b) => b.run_id - a.run_id || b.attempt - a.attempt);
}

export function validateSnapshot(run) {
  if (
    run.schema !== 1 || !Number.isSafeInteger(run.run_id) || run.run_id < 1 ||
    !Number.isSafeInteger(run.attempt) || run.attempt < 1 ||
    !/^[0-9a-f]{40}$/.test(run.revision) || !Number.isFinite(Date.parse(run.started_at)) ||
    Object.keys(run.scenarios).length !== Object.keys(scenarios).length
  ) throw new Error("Unrecognized benchmark snapshot");
  for (const id of Object.keys(scenarios)) {
    const scenario = run.scenarios[id];
    if (scenario === null) continue;
    for (const [adapter, result] of Object.entries(scenario.adapters)) {
      const parts = adapter.split("/");
      if (parts.length !== 2 || parts.some((part) => !slug.test(part))) {
        throw new Error(`Invalid benchmark adapter ${adapter}`);
      }
      if (result.asset !== undefined && (
        result.asset !== `${id}--${parts.join("--")}.tar.gz` ||
        !/^[0-9a-f]{64}$/.test(result.sha256)
      )) throw new Error(`Invalid evidence reference for ${id}/${adapter}`);
    }
  }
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
  return result?.startup?.find((attempt) => attempt.status === "ready");
}

function median(values) {
  const sorted = values.toSorted((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

export function scoreFor(run, adapter) {
  const policy = run.scoring;
  if (policy?.version !== "v1" || policy.revision !== run.revision) return null;
  const entries = Object.entries(scenarios).map(([id, scenario]) => ({
    id, scenario, result: run.scenarios[id]?.adapters[adapter], reference: policy.goodput?.[id],
  }));
  if (entries.some(({result, reference}) => result?.rank_eligible !== true ||
    result.status !== "measured" || result.exit_code !== 0 ||
    !nonnegative(result.median_goodput) || !positive(reference))) return null;
  const startup = entries.flatMap(({result}) => result.startup ?? []).filter(
    (entry) => entry.status === "ready",
  );
  const metrics = [
    ["readiness_elapsed_ns", 0.5], ["cpu_seconds", 0.25], ["peak_memory_bytes", 0.25],
  ];
  if (!positive(policy.startup_minimum) || startup.length < policy.startup_minimum) return null;
  const startupScores = metrics.map(([key, weight]) => {
    const reference = policy.startup?.[key];
    if (!positive(reference) || startup.some((entry) => !nonnegative(entry[key]))) return null;
    const measurement = median(startup.map((entry) => entry[key]));
    return { key, reference, measurement, contribution: (1 + 99 * reference / (measurement + reference)) * weight * 0.1 };
  });
  if (startupScores.includes(null)) return null;
  const workload = entries.map(({id, scenario, result, reference}) => ({
    id, reference, goodput: result.median_goodput,
    contribution: (1 + 99 * result.median_goodput / (result.median_goodput + reference)) * scenario.weight * 0.009,
  }));
  const total = [...workload, ...startupScores].reduce((sum, item) => sum + item.contribution, 0);
  const precision = policy.precision;
  if (!Number.isInteger(precision) || precision < 0 || precision > 4) return null;
  return { total, displayed: Number(total.toFixed(precision)), precision, workload, startup: startupScores };
}

const nonnegative = (value) => Number.isFinite(value) && value >= 0;
const positive = (value) => Number.isFinite(value) && value > 0;

export function rankings(run) {
  const scored = adaptersFor(run).map((id) => ({ id, score: scoreFor(run, id) }));
  scored.sort((a, b) => (b.score?.displayed ?? -1) - (a.score?.displayed ?? -1));
  let rank = 0;
  return scored.map((entry, index) => {
    if (entry.score && entry.score.displayed !== scored[index - 1]?.score?.displayed) rank = index + 1;
    return { ...entry, rank: entry.score ? rank : null };
  });
}
