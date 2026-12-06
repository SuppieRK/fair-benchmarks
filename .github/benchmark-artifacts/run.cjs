const { spawn } = require("node:child_process");
const { isAbsolute, join } = require("node:path");

function command() {
  if (process.env.BENCHMARK_RETAIN_MANIFEST === "1") {
    return [process.execPath, [join(__dirname, "manifest.mjs")]];
  }
  if (process.env.BENCHMARK_ARTIFACT_SELFTEST === "1") {
    const root = join(process.env.RUNNER_TEMP, "checkpoint-source");
    return [
      process.execPath,
      [
        join(__dirname, "upload.mjs"),
        `checkpoint-selftest-${process.env.GITHUB_RUN_ATTEMPT}`,
        root,
        join(root, "probe.bin"),
      ],
    ];
  }
  const python = process.env.BENCHMARK_PYTHON;
  if (!python || !isAbsolute(python)) throw new Error("Missing the pinned Python executable");
  return [python, ["-B", "-m", "harness.benchmark_hosting", "measure"]];
}

const [executable, args] = command();
const controller = spawn(executable, args, { stdio: "inherit" });
controller.on("error", (error) => {
  console.error(error.message);
  process.exitCode = 1;
});
controller.on("exit", (code) => {
  process.exitCode = code ?? 1;
});
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => controller.kill(signal));
}
