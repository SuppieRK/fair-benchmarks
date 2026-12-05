const { spawn } = require("node:child_process");

const controller = spawn("python", ["-B", "-m", "harness.benchmark_actions", "run"], {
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
