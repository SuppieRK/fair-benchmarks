import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { keyFor, validateSnapshot } from "../src/lib/results.mjs";

const releaseTag = /^benchmark-[1-9][0-9]*-[1-9][0-9]*$/;

export function collectReleases(releases, download) {
  return releases.filter((release) => !release.draft && releaseTag.test(release.tag_name)).map((release) => {
    const manifest = release.assets.find((asset) => asset.name === "snapshot.json");
    if (!manifest || manifest.size > 10 * 1024 ** 2) throw new Error(`Invalid snapshot asset on ${release.tag_name}`);
    const contents = download(manifest.id);
    const hash = createHash("sha256").update(contents).digest("hex");
    if (manifest.digest !== `sha256:${hash}`) throw new Error(`Snapshot checksum mismatch on ${release.tag_name}`);
    const run = validateSnapshot(JSON.parse(contents));
    if (release.tag_name !== `benchmark-${keyFor(run)}`) throw new Error("Run identity does not match release");
    const assets = new Map(release.assets.map(({ name, digest }) => [name, digest]));
    for (const scenario of Object.values(run.scenarios)) {
      for (const result of Object.values(scenario?.adapters ?? {})) {
        if (result.asset && assets.get(result.asset) !== `sha256:${result.sha256}`) {
          throw new Error(`Missing or changed evidence asset ${result.asset} on ${release.tag_name}`);
        }
      }
    }
    return run;
  });
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const { GITHUB_REPOSITORY, BENCHMARK_SNAPSHOTS } = process.env;
  const path = `repos/${GITHUB_REPOSITORY}/releases`;
  const gh = (...args) => execFileSync("gh", ["api", ...args], { encoding: "utf8", maxBuffer: 12 * 1024 ** 2 });
  const releases = gh(
    "--paginate", path, "--jq",
    '.[] | select(.tag_name | startswith("benchmark-")) | {tag_name, draft, assets} | @json',
  ).split("\n").filter(Boolean).map((line) => JSON.parse(line));
  const results = collectReleases(releases, (id) => gh(`${path}/assets/${id}`, "-H", "Accept: application/octet-stream"));
  writeFileSync(BENCHMARK_SNAPSHOTS, JSON.stringify(results));
}
