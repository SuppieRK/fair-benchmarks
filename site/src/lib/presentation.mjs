import { adaptersFor, format, mib, rankings, scaled, scenarios, scoreFor, startupFor } from "./results.mjs";

const startupMetrics = {
  readiness_elapsed_ns: { name: "Time to ready", unit: "ms", show: (value) => scaled(value, 1e6) },
  cpu_seconds: { name: "Startup CPU time", unit: "s", show: format },
  peak_rss_kib: { name: "Startup peak RSS", unit: "MiB", show: (value) => scaled(value, 1024) },
  peak_memory_bytes: { name: "Startup accounted memory", unit: "MiB", show: mib },
};

export const warmupText = (profile) => profile.later_warmup_seconds == null ? `${profile.warmup_seconds} s`
  : `${profile.warmup_seconds} s first workload, ${profile.later_warmup_seconds} s thereafter`;
export const intervalText = (bounds) => bounds ? `${format(bounds[0])}–${format(bounds[1])}` : "—";
export const excludedFromScoring = (run, workload, id) => run.scoring?.exclusions?.[workload]?.includes(id) ?? false;

function describeLaunchFailure(number, failure) {
  const name = number === 0 ? "Control" : `Launch ${number}`;
  if (["TimeoutError", "TimeoutExpired"].includes(failure.type)) {
    return `${name} timed out${failure.stage ? ` during ${failure.stage}` : ""}.`;
  }
  return `${name} failed${failure.stage ? ` during ${failure.stage}` : ""} (${failure.type}).`;
}

export function launchFailureMessages(run, adapter) {
  const messages = new Set();
  for (const row of run.cycle?.schedule ?? []) {
    if (row.failure?.type) messages.add(describeLaunchFailure(row.launch, row.failure));
  }
  for (const scenario of Object.values(run.scenarios)) {
    for (const [id, result] of Object.entries(scenario?.adapters ?? {})) {
      if (adapter && id !== adapter) continue;
      for (const row of result.launches ?? []) {
        if (row.failure?.type) messages.add(describeLaunchFailure(row.launch, row.failure));
      }
    }
  }
  return [...messages];
}

export function webhookLatencyScope(workload, windows) {
  if (workload !== "webhook") return null;
  const measured = windows.filter((window) => Number.isFinite(window?.p95_ms));
  if (!measured.length) return null;
  return measured.every((window) => window.latency_scope === "pooled_credited_webhooks")
    ? "Pooled credited responses" : "Worst signature-class p95";
}

export function workloadStatus(run, workload, id, result) {
  if (excludedFromScoring(run, workload, id)) return "Excluded";
  if (!result || result.status === "missing") return "Missing";
  return {
    measured: result.eligible_windows === true && (run.methodology_version !== 7 || run.comparison_id) ? "Measured" : "Unqualified",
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
  const eligible = entries.filter((entry) => entry.ranked);
  const best = eligible.length > 1 ? eligible[0].value : null;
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

export function scoreMaximum(policy) {
  const { floor, span } = policy?.formula ?? {};
  return Number.isFinite(floor) && Number.isFinite(span) ? floor + span : null;
}

function scorePart(policy, group, id, part, show = format) {
  const ceiling = scoreMaximum(policy);
  const weight = policy?.shares?.[group] * policy?.[group]?.[id];
  return {
    points: part?.contribution,
    maximum: ceiling !== null && Number.isFinite(weight) ? ceiling * weight : null,
    bounds: part?.bounds,
    inputs: part?.scored_inputs?.map(({ launch, measurement, points }) =>
      ({ launch, measurement: show(measurement), points: format(points) })),
  };
}

function startupValue(run, id, metric) {
  const part = scoreFor(run, id)?.startup.find((entry) => entry.id === metric);
  return part?.measurement ?? startupFor(run.scenarios.health?.adapters[id])[metric];
}

export function scoreBreakdown(run, id, comparison = run) {
  const score = scoreFor(run, id);
  const policy = run.scoring;
  const workload = Object.entries(scenarios).map(([key, info]) => {
    const result = run.scenarios[key]?.adapters[id];
    const ranking = workloadRanking(comparison, key);
    const entry = ranking.find((row) => row.id === id);
    const part = score?.workload.find((value) => value.id === key);
    const value = result?.median_goodput ?? part?.measurement;
    return {
      label: info.name,
      unit: info.unit,
      result: Number.isFinite(value) ? format(value) : null,
      status: workloadStatus(run, key, id, result),
      share: entry?.share ?? null,
      ...scorePart(policy, "workloads", key, part),
    };
  });
  const legacy = Object.hasOwn(policy?.startup ?? {}, "peak_memory_bytes");
  const startup = Object.entries(startupMetrics).filter(([key]) =>
    key !== (legacy ? "peak_rss_kib" : "peak_memory_bytes"),
  ).map(([key, metric]) => {
    const value = startupValue(run, id, key);
    const cohort = workloadRanking(comparison, "health").filter((row) => row.ranked);
    const peers = cohort.filter((row) => row.id !== id).map((row) => startupValue(comparison, row.id, key)).filter(Number.isFinite);
    const best = Math.min(value, ...peers);
    let share = null;
    if (peers.length && cohort.some((row) => row.id === id) && Number.isFinite(value)) share = value === best ? 1 : best / value;
    return {
      label: metric.name,
      unit: metric.unit,
      result: Number.isFinite(value) ? metric.show(value) : null,
      share,
      ...scorePart(policy, "startup", key, score?.startup.find((part) => part.id === key), metric.show),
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
