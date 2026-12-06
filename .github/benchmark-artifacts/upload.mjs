import { appendFileSync } from "node:fs";
import { setTimeout as delay } from "node:timers/promises";
import artifact from "@actions/artifact";

// The download action resolves IDs through the service's run listing, which can
// lag behind upload finalization.
async function waitUntilListed(id, deadline) {
  const { artifacts } = await artifact.listArtifacts();
  if (artifacts.some((item) => item.id === id)) return;
  if (Date.now() >= deadline) throw new Error(`Checkpoint artifact ${id} is absent from the run listing`);
  await delay(1000);
  return waitUntilListed(id, deadline);
}

const [name, root, ...files] = process.argv.slice(2);
const retentionDays = process.env.BENCHMARK_ARTIFACT_SELFTEST === "1" ? 1 : 30;
const { id } = await artifact.uploadArtifact(name, files, root, { compressionLevel: 0, retentionDays });
if (process.env.BENCHMARK_ARTIFACT_SELFTEST === "1") {
  if (!Number.isSafeInteger(id) || id < 1) throw new Error("Missing checkpoint artifact ID");
  await waitUntilListed(id, Date.now() + 30_000);
  appendFileSync(process.env.GITHUB_OUTPUT, `artifact-id=${id}\n`);
}
