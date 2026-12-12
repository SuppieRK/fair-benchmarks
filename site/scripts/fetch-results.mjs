import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { isActiveSnapshot, keyFor, validateSnapshot } from "../src/lib/results.mjs";

const releaseTag = /^benchmark-[1-9]\d*-[1-9]\d*$/;
const indexFields = { tag: releaseTag, revision: /^[0-9a-f]{40}$/, digest: /^sha256:[0-9a-f]{64}$/ };

class MembershipError extends Error {}

function validWithdrawal(value) {
  if (!value || Object.keys(value).length !== 2) return false;
  const { date, reason } = value;
  if (typeof date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(date) || date.startsWith("0000")) return false;
  const instant = Date.parse(date);
  return Number.isFinite(instant) && new Date(instant).toISOString().slice(0, 10) === date &&
    typeof reason === "string" && reason.length > 0 && [...reason].length <= 500 &&
    reason === reason.trim() && !/[\p{Cc}\p{Zl}\p{Zp}]/u.test(reason);
}

function releaseIndex(index) {
  if (!Array.isArray(index)) throw new Error("Expected a published release index array");
  const expected = new Map();
  for (const record of index) {
    if (!Object.entries(indexFields).every(([key, pattern]) => typeof record?.[key] === "string" && pattern.test(record[key]))) {
      throw new Error("The published release index contains invalid tags or digests");
    }
    if (expected.has(record.tag)) throw new Error(`Duplicate release index entry for ${record.tag}`);
    if (Object.hasOwn(record, "withdrawal") && !validWithdrawal(record.withdrawal)) {
      throw new Error(`Invalid withdrawal for ${record.tag}`);
    }
    expected.set(record.tag, record);
  }
  return expected;
}

function readSnapshot(contents, tag, { activeOnly = false } = {}) {
  try {
    const raw = JSON.parse(new TextDecoder().decode(Buffer.from(contents)));
    // A withdrawal is a later index decision. Only the protected index can declare one.
    if (raw && typeof raw === "object") delete raw.withdrawal;
    return activeOnly && !isActiveSnapshot(raw) ? null : validateSnapshot(raw);
  } catch (error) {
    throw new Error(`Cannot read ${tag}: ${error.message}`, { cause: error });
  }
}

function verifyAssets(release, run) {
  const assets = new Map(release.assets.map(({ name, digest }) => [name, digest]));
  for (const scenario of Object.values(run.scenarios)) {
    const evidence = [...Object.values(scenario?.adapters ?? {}), ...Object.values(scenario?.anchor ?? {})];
    for (const result of evidence) {
      if (result.asset && assets.get(result.asset) !== `sha256:${result.sha256}`) {
        throw new Error(`Missing or changed evidence asset ${result.asset} on ${release.tag_name}`);
      }
    }
  }
  for (const bundle of Object.values(run.bundles ?? {})) {
    const file = release.assets.find((asset) => asset.name === bundle.asset);
    if (file?.digest !== `sha256:${bundle.sha256}` || file.size !== bundle.bytes) {
      throw new Error(`Missing or changed bundle ${bundle.asset} on ${release.tag_name}`);
    }
  }
}

async function downloadSnapshots(releases, load) {
  const results = [];
  let next = 0;
  async function worker() {
    if (next >= releases.length) return;
    const index = next++;
    try {
      results[index] = await load(releases[index]);
    } catch (error) {
      next = releases.length;
      throw error;
    }
    return worker();
  }
  await Promise.all(Array.from({ length: Math.min(4, releases.length) }, worker));
  return results;
}

export async function collectReleases(releases, download, requiredTag, index, retain) {
  const published = releases.filter((release) => !release.draft && releaseTag.test(release.tag_name));
  if (requiredTag && !published.some((release) => release.tag_name === requiredTag)) {
    throw new MembershipError(`The published release ${requiredTag} is missing from the catalog`);
  }
  const expected = releaseIndex(index === undefined ? [] : index);
  for (const tag of expected.keys()) {
    if (!published.some((release) => release.tag_name === tag)) throw new MembershipError(`The archived release ${tag} is missing`);
  }
  const unindexed = index && published.find((release) => !expected.has(release.tag_name));
  if (unindexed) throw new MembershipError(`The release ${unindexed.tag_name} is absent from the committed index`);
  const snapshots = await downloadSnapshots(published, async (release) => {
    if (release.immutable !== true) throw new Error(`The release ${release.tag_name} is mutable`);
    const manifest = release.assets.find((asset) => asset.name === "snapshot.json");
    if (!manifest || manifest.size > 10 * 1024 ** 2) throw new Error(`Invalid snapshot asset on ${release.tag_name}`);
    if (!indexFields.digest.test(manifest.digest)) throw new Error(`Invalid snapshot digest on ${release.tag_name}`);
    const contents = await download(manifest.id, release.tag_name, manifest.digest);
    if (contents.length > 10 * 1024 ** 2 || digestOf(contents) !== manifest.digest) throw new Error(`Snapshot checksum mismatch on ${release.tag_name}`);
    const record = expected.get(release.tag_name);
    if (record && record.digest !== manifest.digest) {
      throw new Error(`The release ${release.tag_name} differs from the committed index`);
    }
    const run = readSnapshot(contents, release.tag_name, { activeOnly: !!retain });
    if (!run) return null;
    if (release.tag_name !== `benchmark-${keyFor(run)}`) throw new Error("Run identity does not match release");
    if (record && record.revision !== run.revision) {
      throw new Error(`The release ${release.tag_name} differs from the committed index`);
    }
    verifyAssets(release, run);
    if (retain) return retain(contents, record);
    return record?.withdrawal ? { ...run, withdrawal: record.withdrawal } : run;
  });
  return snapshots.filter(Boolean);
}

async function rateLimitDelay(response, attempt) {
  if (![403, 429].includes(response.status)) return null;
  const retry = response.headers.get("retry-after");
  if (retry !== null && /^\d+$/.test(retry)) return Number(retry) * 1000;
  const reset = response.headers.get("x-ratelimit-reset");
  if (response.headers.get("x-ratelimit-remaining") === "0" && reset && /^\d+$/.test(reset)) {
    return Math.max(0, Number(reset) * 1000 - Date.now());
  }
  const limited = response.status === 429 || /rate limit/i.test(await response.text());
  return limited ? 60_000 * 2 ** attempt : null;
}

function githubReader(token, request) {
  // A rate limit affects all workers sharing this token.
  let resumeAt = 0;
  async function waitForQuota() {
    const delay = resumeAt - Date.now();
    if (delay <= 0) return;
    await new Promise((resolve) => setTimeout(resolve, delay));
    // Another worker may have received a later reset while we waited.
    return waitForQuota();
  }

  return async function get(url, accept, allowMissing = false, attempt = 0) {
    await waitForQuota();
    const headers = { Accept: accept };
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await request(url, { headers });
    if (allowMissing && response.status === 404) return null;
    if (response.ok) return response;
    const delay = await rateLimitDelay(response, attempt);
    if (delay === null || attempt >= 3) {
      throw new Error(`GitHub Releases returned HTTP ${response.status}`);
    }
    resumeAt = Math.max(resumeAt, Date.now() + delay);
    return get(url, accept, allowMissing, attempt + 1);
  };
}

function digestOf(bytes) {
  return `sha256:${createHash("sha256").update(bytes).digest("hex")}`;
}

function snapshotReader(repository, request, cacheDirectory) {
  const get = githubReader(null, request);
  return async (_id, tag, digest) => {
    const path = cacheDirectory && join(cacheDirectory, digest.slice(7));
    if (path) {
      try {
        const bytes = await readFile(path);
        if (digestOf(bytes) === digest) return bytes;
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
      }
    }
    const url = `https://github.com/${repository}/releases/download/${tag}/snapshot.json`;
    const response = await get(url, "application/octet-stream");
    const bytes = Buffer.from(await response.arrayBuffer());
    if (bytes.length > 10 * 1024 ** 2 || digestOf(bytes) !== digest) throw new Error(`Snapshot checksum mismatch on ${tag}`);
    if (path) {
      await mkdir(cacheDirectory, { recursive: true });
      const temporary = `${path}.${randomUUID()}`;
      await writeFile(temporary, bytes, { flag: "wx" });
      await rename(temporary, path);
    }
    return bytes;
  };
}

export async function fetchCatalog(repository, token, requiredTag, request = fetch, cacheDirectory = null, retain = null) {
  const root = `https://api.github.com/repos/${repository}`;
  const endpoint = `${root}/releases`;
  const get = githubReader(token, request);
  const download = snapshotReader(repository, request, cacheDirectory);
  try {
    return await readCatalog(root, endpoint, get, requiredTag, download, retain);
  } catch (error) {
    if (!(error instanceof MembershipError)) throw error;
    // Publication may have advanced the index while the release list was being fetched.
    return readCatalog(root, endpoint, get, requiredTag, download, retain);
  }
}

async function readCatalog(root, endpoint, get, requiredTag, download, retain) {
  const index = await get(
    `${root}/contents/benchmark-releases.json?ref=benchmark-release-index`,
    "application/vnd.github.raw+json", true,
  );
  const expectedTags = index ? await index.json() : [];
  const releases = [];
  for (let page = 1; ; page++) {
    const response = await get(`${endpoint}?per_page=100&page=${page}`, "application/vnd.github+json");
    const items = await response.json();
    releases.push(...items);
    if (items.length < 100) break;
  }
  if (!index && (requiredTag || releases.some((release) => !release.draft && releaseTag.test(release.tag_name)))) {
    throw new MembershipError("The published benchmark release index is missing");
  }
  return collectReleases(releases, download, requiredTag, expectedTags, retain);
}

export function snapshotWriter(catalogPath) {
  const directory = catalogPath + ".records";
  return async (bytes, record) => {
    await mkdir(directory, { recursive: true });
    const path = join(directory, record.digest.slice(7));
    const temporary = path + "." + randomUUID();
    await writeFile(temporary, bytes, { flag: "wx" });
    await rename(temporary, path);
    return record;
  };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const { GITHUB_REPOSITORY, BENCHMARK_SNAPSHOTS, BENCHMARK_RELEASE_TAG, GH_TOKEN } = process.env;
  const results = await fetchCatalog(GITHUB_REPOSITORY, GH_TOKEN, BENCHMARK_RELEASE_TAG, fetch, process.env.BENCHMARK_SNAPSHOT_CACHE, snapshotWriter(BENCHMARK_SNAPSHOTS));
  writeFileSync(BENCHMARK_SNAPSHOTS, JSON.stringify({ records: results }));
}
