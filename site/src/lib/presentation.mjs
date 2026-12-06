import { adaptersFor, format, mib, percentage, rankings, scaled, scenarios, scoreFor, startupFor } from "./results.mjs";

const startupMetrics = {
  readiness_elapsed_ns: { name: "Time to ready", unit: "ms", show: (value) => scaled(value, 1e6) },
  cpu_seconds: { name: "Startup CPU time", unit: "s", show: format },
  peak_rss_kib: { name: "Startup peak RSS", unit: "MiB", show: (value) => scaled(value, 1024) },
  peak_memory_bytes: { name: "Startup accounted memory", unit: "MiB", show: mib },
};

export const intervalText = (bounds) => bounds ? `${format(bounds[0])}–${format(bounds[1])}` : "—";
export const excludedFromScoring = (run, workload, id) => run.scoring?.exclusions?.[workload]?.includes(id) ?? false;

export function concurrencySummary(assessment) {
  if (!assessment) return null;
  if (assessment.verdict === "incomplete_evidence") return "Incomplete paired measurements.";
  if (assessment.verdict === "insufficient_launches") {
    return `Measured ${assessment.launch_count} fresh launches. At least six are needed for a 95% interval.`;
  }
  const descriptions = {
    within_band: "The interval lies inside the 90–110% band.",
    overlaps_band: "The interval overlaps the 90–110% band.",
    target_not_saturated: "The scored concurrency left throughput headroom.",
    throughput_regressed: "Throughput regressed at double concurrency.",
  };
  const { interval, median_ratio: ratio } = assessment;
  return `${descriptions[assessment.verdict]} Double concurrency reached ${percentage(ratio)} of the scored rate (95% interval ${percentage(interval.low)}–${percentage(interval.high)}, ${assessment.launch_count} launches).`;
}

export function workloadStatus(run, workload, id, result) {
  if (excludedFromScoring(run, workload, id)) return "Excluded";
  if (!result || result.status === "missing") return "Missing";
  return {
    measured: result.eligible_windows === true ? "Measured" : "Unqualified",
    incomplete_launches: Number.isFinite(result.median_goodput) ? "Incomplete" : "Failed",
  }[result.status] ?? result.status.replaceAll("_", " ");
}

export function workloadRanking(run, workload) {
  const entries = adaptersFor(run).map((id) => {
    const result = run.scenarios[workload]?.adapters[id];
    const value = Number.isFinite(result?.median_goodput) ? result.median_goodput : null;
    const status = workloadStatus(run, workload, id, result);
    return { id, result, value, ranked: value !== null && status === "Measured", status };
  });
  entries.sort((a, b) => Number(b.ranked) - Number(a.ranked) || (b.value ?? -1) - (a.value ?? -1));
  const best = entries.find((entry) => entry.ranked)?.value;
  let rank = 0;
  return entries.map((entry, index) => {
    if (entry.ranked && entry.value !== entries[index - 1]?.value) rank = index + 1;
    return {
      ...entry,
      rank: entry.ranked ? rank : null,
      share: entry.ranked && best > 0 ? entry.value / best : null,
    };
  });
}

export function frameworkProfile(run, id) {
  const [language, name] = id.split("/");
  const profiles = Object.values(run.scenarios).map((scenario) => scenario?.adapters[id]?.runtime);
  return {
    language,
    name,
    frameworkVersion: run.server?.id === id ? run.server.version
      : profiles.find((runtime) => runtime?.framework_version)?.framework_version,
    runtimeVersion: profiles.find((runtime) => runtime?.version)?.version.split("\n")[0],
  };
}

function scoreMaximum(policy) {
  const { floor, span } = policy?.formula ?? {};
  return Number.isFinite(floor) && Number.isFinite(span) ? floor + span : null;
}

function scorePart(policy, group, id, part) {
  const ceiling = scoreMaximum(policy);
  const weight = policy?.shares?.[group] * policy?.[group]?.[id];
  return {
    points: part?.contribution,
    maximum: ceiling !== null && Number.isFinite(weight) ? ceiling * weight : null,
    bounds: part?.bounds,
  };
}

function startupValue(run, id, metric) {
  const part = scoreFor(run, id)?.startup.find((entry) => entry.id === metric);
  return part?.measurement ?? startupFor(run.scenarios.health?.adapters[id])[metric];
}

export function scoreBreakdown(run, id) {
  const score = scoreFor(run, id);
  const policy = run.scoring;
  const workload = Object.entries(scenarios).map(([key, info]) => {
    const entry = workloadRanking(run, key).find((row) => row.id === id);
    const part = score?.workload.find((value) => value.id === key);
    const value = part?.measurement ?? entry?.value;
    return {
      label: info.name,
      unit: info.unit,
      result: Number.isFinite(value) ? format(value) : null,
      status: entry?.status,
      share: entry?.share,
      ...scorePart(policy, "workloads", key, part),
    };
  });
  const legacy = Object.hasOwn(policy?.startup ?? {}, "peak_memory_bytes");
  const startup = Object.entries(startupMetrics).filter(([key]) =>
    key !== (legacy ? "peak_rss_kib" : "peak_memory_bytes"),
  ).map(([key, metric]) => {
    const value = startupValue(run, id, key);
    const best = Math.min(...adaptersFor(run).map((other) => startupValue(run, other, key)).filter(Number.isFinite));
    let share = null;
    if (Number.isFinite(value)) share = value === best ? 1 : best / value;
    return {
      label: metric.name,
      unit: metric.unit,
      result: Number.isFinite(value) ? metric.show(value) : null,
      share,
      ...scorePart(policy, "startup", key, score?.startup.find((part) => part.id === key)),
    };
  });
  return { score, maximum: scoreMaximum(policy), workload, startup };
}

export function leaderboard(run) {
  const overall = rankings(run);
  const workloads = Object.fromEntries(Object.keys(scenarios).map((id) => [id, workloadRanking(run, id)]));
  const defaultMetric = overall.some((entry) => entry.score) ? "overall"
    : Object.keys(scenarios).find((id) => workloads[id].some((entry) => entry.value !== null)) ?? "overall";
  return { overall, workloads, defaultMetric };
}
