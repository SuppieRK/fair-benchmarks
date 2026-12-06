import { createHash } from "node:crypto";
import { writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { keyFor, validateSnapshot } from "../src/lib/results.mjs";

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

function readSnapshot(contents, tag) {
  try {
    const run = validateSnapshot(JSON.parse(new TextDecoder().decode(Buffer.from(contents))));
    // A withdrawal is a later index decision. Only the protected index can declare one.
    delete run.withdrawal;
    return run;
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

export async function collectReleases(releases, download, requiredTag, index) {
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
  return Promise.all(published.map(async (release) => {
    if (release.immutable !== true) throw new Error(`The release ${release.tag_name} is mutable`);
    const manifest = release.assets.find((asset) => asset.name === "snapshot.json");
    if (!manifest || manifest.size > 10 * 1024 ** 2) throw new Error(`Invalid snapshot asset on ${release.tag_name}`);
    const contents = await download(manifest.id);
    const hash = createHash("sha256").update(contents).digest("hex");
    if (manifest.digest !== `sha256:${hash}`) throw new Error(`Snapshot checksum mismatch on ${release.tag_name}`);
    const run = readSnapshot(contents, release.tag_name);
    if (release.tag_name !== `benchmark-${keyFor(run)}`) throw new Error("Run identity does not match release");
    const record = expected.get(release.tag_name);
    if (record && (record.revision !== run.revision || record.digest !== manifest.digest)) {
      throw new Error(`The release ${release.tag_name} differs from the committed index`);
    }
    verifyAssets(release, run);
    return record?.withdrawal ? { ...run, withdrawal: record.withdrawal } : run;
  }));
}

export async function fetchCatalog(repository, token, requiredTag, request = fetch) {
  const root = `https://api.github.com/repos/${repository}`;
  const endpoint = `${root}/releases`;
  async function get(url, accept, allowMissing = false) {
    const headers = { Accept: accept };
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await request(url, { headers });
    if (allowMissing && response.status === 404) return null;
    if (!response.ok) throw new Error(`GitHub Releases returned HTTP ${response.status}`);
    return response;
  }
  try {
    return await readCatalog(root, endpoint, get, requiredTag);
  } catch (error) {
    if (!(error instanceof MembershipError)) throw error;
    // Publication may have advanced the index while the release list was being fetched.
    return readCatalog(root, endpoint, get, requiredTag);
  }
}

async function readCatalog(root, endpoint, get, requiredTag) {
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
  return collectReleases(releases, async (id) => {
    const response = await get(`${endpoint}/assets/${id}`, "application/octet-stream");
    return Buffer.from(await response.arrayBuffer());
  }, requiredTag, expectedTags);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const { GITHUB_REPOSITORY, BENCHMARK_SNAPSHOTS, BENCHMARK_RELEASE_TAG, GH_TOKEN } = process.env;
  const results = await fetchCatalog(GITHUB_REPOSITORY, GH_TOKEN, BENCHMARK_RELEASE_TAG);
  writeFileSync(BENCHMARK_SNAPSHOTS, JSON.stringify(results));
}
