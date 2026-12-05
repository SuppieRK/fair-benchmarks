import artifact from "@actions/artifact";

const [name, root, ...files] = process.argv.slice(2);
await artifact.uploadArtifact(name, files, root, { compressionLevel: 0, retentionDays: 30 });
