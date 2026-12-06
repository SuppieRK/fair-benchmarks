import artifact from "@actions/artifact";

const [name, root, ...files] = process.argv.slice(2);
const retentionDays = process.env.BENCHMARK_ARTIFACT_SELFTEST === "1" ? 1 : 30;
await artifact.uploadArtifact(name, files, root, { compressionLevel: 0, retentionDays });
