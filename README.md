# Reliable Benchmarks

Reliable Benchmarks compares HTTP frameworks on a small Linux host under the same workload, runtime profile, and correctness checks. The benchmark suite covers a healthcheck, typed JSON ingestion, multipart upload, native file download, a paginated catalog, mixed signed webhooks, and WebSocket room fan-out. Generated input sizes and contents vary while the offered workload stays comparable across frameworks.

The planned leaderboard combines all seven workloads with startup readiness time, CPU use, and peak memory. Readers will be able to filter entries by submission metadata, compare individual measurements, and inspect the machine profile and run evidence behind each score.

## Project status

The [Docker contribution checks](CONTRIBUTING.md#verifying-locally) cover dependency validation, compilation, health and typed JSON readiness, health routing, and upload persistence across a restart. The local pilot measured an unranked loopback `GET /health` workload with zrk and produced an evidence bundle for Shoostr and Jooby. The measurement command currently needs fixtures prepared separately. The seven-scenario expansion, remote host qualification, and GitHub publication are paused.

## Check dependencies locally

Use Linux or WSL2 with Bash, Maven, jq, GNU coreutils, and Temurin HotSpot 27.0.1.1+4 for your machine architecture. The dependency command resolves and checks the runtime classpath without building or launching the adapter. [Temurin release](https://github.com/adoptium/temurin27-binaries/releases/tag/jdk-27.0.1.1%2B4)

```bash
export PILOT_JAVA_HOME=/path/to/jdk-27.0.1.1+4
bash bench dependencies --language java --adapter shoostr
bash bench dependencies --language java --adapter jooby
```

The pilot measurement entry point is `bash bench run --language java --adapter shoostr --scenario health`. It also uses curl, ShellSpec 0.28.1, and zrk 3.0.5. Set `PILOT_SHELLSPEC` and `PILOT_ZRK` to executable paths if they are outside `PATH`. The wrapper writes to `benchmark-results/` by default. Use `--out DIRECTORY` to choose a different location. [ShellSpec release](https://github.com/shellspec/shellspec/releases/tag/0.28.1) · [zrk release](https://github.com/zoxy-io/zrk/releases/tag/v3.0.5)

## Run evidence

A completed pilot measurement writes `evidence.tar.gz` and its SHA-256 checksum. The bundle includes the manifest, conformance output, resolved dependencies and JAR hashes, startup measurements, sampled CPU and RAM, load-generator results, and a latency histogram. Verify a saved bundle from its run directory.

```bash
sha256sum -c evidence.tar.gz.sha256
tar -xzf evidence.tar.gz
(cd evidence && sha256sum -c SHA256SUMS)
jq '.window' evidence/manifest.json
```

## Repository layout

- [`bench`](bench) selects the adapter and runs the shared checks and measurements.
- [`harness/`](harness/) holds lifecycle and fixture helpers, ShellSpec conformance checks, and workload scripts.
- [`java/`](java/) holds the Java runtime profile, Maven dependency policy, shared workload code, and framework adapters.

See [CONTRIBUTING.md](CONTRIBUTING.md) for submission and review rules.
