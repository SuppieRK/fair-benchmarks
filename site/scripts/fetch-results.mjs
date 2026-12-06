import { createHash } from "node:crypto";
import { writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { keyFor, validateSnapshot } from "../src/lib/results.mjs";

const releaseTag = /^benchmark-[1-9]\d*-[1-9]\d*$/;

export async function collectReleases(releases, download, requiredTag, index = null) {
  const published = releases.filter((release) => !release.draft && releaseTag.test(release.tag_name));
  if (requiredTag && !published.some((release) => release.tag_name === requiredTag)) {
    throw new Error(`The published release ${requiredTag} is missing from the catalog`);
  }
  const expected = new Map(index?.map((record) => [record.tag, record]));
  for (const tag of expected.keys()) {
    if (!published.some((release) => release.tag_name === tag)) throw new Error(`The archived release ${tag} is missing`);
  }
  if (index && requiredTag && !expected.has(requiredTag)) throw new Error(`The release ${requiredTag} is absent from the committed index`);
  const selected = index ? published.filter((release) => expected.has(release.tag_name)) : published;
  return Promise.all(selected.map(async (release) => {
    if (release.immutable !== true) throw new Error(`The release ${release.tag_name} is mutable`);
    const manifest = release.assets.find((asset) => asset.name === "snapshot.json");
    if (!manifest || manifest.size > 10 * 1024 ** 2) throw new Error(`Invalid snapshot asset on ${release.tag_name}`);
    const contents = await download(manifest.id);
    const hash = createHash("sha256").update(contents).digest("hex");
    if (manifest.digest !== `sha256:${hash}`) throw new Error(`Snapshot checksum mismatch on ${release.tag_name}`);
    const run = validateSnapshot(JSON.parse(new TextDecoder().decode(Buffer.from(contents))));
    if (release.tag_name !== `benchmark-${keyFor(run)}`) throw new Error("Run identity does not match release");
    const record = expected.get(release.tag_name);
    if (record && (record.revision !== run.revision || record.digest !== manifest.digest)) {
      throw new Error(`The release ${release.tag_name} differs from the committed index`);
    }
    const assets = new Map(release.assets.map(({ name, digest }) => [name, digest]));
    for (const scenario of Object.values(run.scenarios)) {
      const evidence = [...Object.values(scenario?.adapters ?? {}), ...Object.values(scenario?.anchor ?? {})];
      for (const result of evidence) {
        if (result.asset && assets.get(result.asset) !== `sha256:${result.sha256}`) {
          throw new Error(`Missing or changed evidence asset ${result.asset} on ${release.tag_name}`);
        }
      }
    }
    return run;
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
  const index = await get(
    `${root}/contents/benchmark-releases.json?ref=benchmark-release-index`,
    "application/vnd.github.raw+json", true,
  );
  const expectedTags = index ? await index.json() : [];
  if (!Array.isArray(expectedTags) || expectedTags.some((record) => (
    !releaseTag.test(record?.tag) || !/^[0-9a-f]{40}$/.test(record?.revision) ||
    !/^sha256:[0-9a-f]{64}$/.test(record?.digest)
  ))) {
    throw new Error("The published release index contains invalid tags");
  }
  const releases = [];
  for (let page = 1; ; page++) {
    const response = await get(`${endpoint}?per_page=100&page=${page}`, "application/vnd.github+json");
    const items = await response.json();
    releases.push(...items);
    if (items.length < 100) break;
  }
  if (!index && (requiredTag || releases.some((release) => !release.draft && releaseTag.test(release.tag_name)))) {
    throw new Error("The published benchmark release index is missing");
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
