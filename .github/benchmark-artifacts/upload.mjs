import { appendFileSync } from "node:fs";
import artifact from "@actions/artifact";

const [name, root, ...files] = process.argv.slice(2);
const retentionDays = process.env.BENCHMARK_ARTIFACT_SELFTEST === "1" ? 1 : 30;
const { id } = await artifact.uploadArtifact(name, files, root, { compressionLevel: 0, retentionDays });
if (process.env.BENCHMARK_ARTIFACT_SELFTEST === "1") {
  if (!Number.isSafeInteger(id) || id < 1) throw new Error("Missing checkpoint artifact ID");
  appendFileSync(process.env.GITHUB_OUTPUT, `artifact-id=${id}\n`);
}
