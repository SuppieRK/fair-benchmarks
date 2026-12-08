import { mkdtemp, readdir, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL } from "node:url";

async function retryArtifactVisibility(read, attempt = 0) {
  try {
    return await read();
  } catch (error) {
    if (error.name !== "ArtifactNotFoundError" || attempt >= 4) throw error;
    await delay(500 * 2 ** attempt);
    return retryArtifactVisibility(read, attempt + 1);
  }
}

export async function retainManifest(client, name, root) {
  const members = ["cohort.json", "generator-host.json"];
  try {
    await client.uploadArtifact(name, members.map((file) => join(root, file)), root, { retentionDays: 30 });
  } catch (error) {
    // The service may have finalized the upload before the acknowledgment was lost.
    const { artifact: existing } = await retryArtifactVisibility(() => client.getArtifact(name));
    const path = await mkdtemp(join(tmpdir(), "benchmark-manifest-"));
    try {
      await retryArtifactVisibility(() => client.downloadArtifact(existing.id, { path }));
      if ((await readdir(path)).sort().join() !== members.join()) throw error;
      await Promise.all(members.map(async (file) => {
        if (!(await readFile(join(root, file))).equals(await readFile(join(path, file)))) throw error;
      }));
    } finally {
      await rm(path, { recursive: true, force: true });
    }
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const { default: artifact } = await import("@actions/artifact");
  await retainManifest(artifact, `benchmark-cycle-${process.env.GITHUB_RUN_ATTEMPT}-manifest`,
    join(process.env.RUNNER_TEMP, "benchmark-evidence", "cycle"));
}
