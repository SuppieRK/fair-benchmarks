const { spawn } = require("node:child_process");
const { isAbsolute } = require("node:path");

const python = process.env.BENCHMARK_PYTHON;
if (!python || !isAbsolute(python)) throw new Error("Missing the pinned Python executable");

const controller = spawn(python, ["-B", "-m", "harness.benchmark_actions", "run"], {
  stdio: "inherit",
});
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
