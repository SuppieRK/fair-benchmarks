# Fair Benchmarks

Fair Benchmarks compares how HTTP frameworks handle the same work on a small Linux host. Each adapter uses its framework's usual APIs and runs with a pinned language runtime and dependency policy. The harness supplies the inputs, checks the results, and records enough evidence to inspect or replay a run.

## Project status

All six adapters implement the seven workloads below. Spring Web MVC and Spring WebFlux are separate entries with separate dependency profiles. The current runner measures one workload at a time on a local Linux host. These runs are unranked. Remote host qualification and results publication are on hold.

| Adapter ID | Framework profile |
| --- | --- |
| [`shoostr`](java/shoostr/) | Shoostr 2026.11.27.1 ([local build](CONTRIBUTING.md#local-shoostr-build)) |
| [`jooby`](java/jooby/) | Jooby 4.6.0 on Jetty |
| [`spring-web`](java/spring-web/) | Spring Boot 4.2.0 Web MVC on Jetty |
| [`spring-webflux`](java/spring-webflux/) | Spring Boot 4.2.0 WebFlux on Jetty |
| [`javalin`](java/javalin/) | Javalin 7.3.0 on Jetty |
| [`aiohttp`](python/aiohttp/) | aiohttp 3.13.5 on CPython 3.12.3 |

The planned leaderboard will rank frameworks on a 1–100 scale. The seven workloads account for 90% of the score and startup accounts for 10%. Startup uses readiness time, CPU-seconds, and peak RAM. Readers will be able to filter submissions, compare individual workloads, and inspect the machine and evidence behind each score.

## Workloads

| Scenario | Offered load | What the adapter does |
| --- | --- | --- |
| `health` | 100 requests/s with zrk | Route `GET /health` and return the fixed text response. |
| `json` | 100 requests/s with zrk | Decode a complete typed batch of eight events, validate it, and return the computed receipt. |
| `upload` | 20 requests/s with zrk | Parse a multipart request, write and hash the whole file, and return its ID, byte count, and SHA-256. |
| `download` | 20 requests/s with zrk | Serve the current fixture through the native file API. The harness warms the filesystem cache before each load phase and verifies every response byte. |
| `catalog` | 100 requests/s with zrk | Look up a category in a 16,389-row catalog indexed at startup, then select and serialize the requested page. |
| `webhook` | 100 requests/s with Gatling | Verify HMAC-SHA-256 over the raw body. Decode and acknowledge valid events, and reject invalid signatures. The mix is 80% valid and 20% invalid. |
| `websocket` | 20 publishes/s with Gatling | Publish through a room membership map. The five-connection test expects 240 deliveries from 160 publishes across two subscribed rooms and an empty room. |

JSON and multipart inputs use unique sizes across four bands. In the measured window, JSON request bodies average 5,490 bytes and multipart bodies average 87,895 bytes, including 87,552 file bytes on average. Download responses average 87,552 bytes. WebSocket payload strings span four size bands and average 1,696 bytes. Separate warmup inputs keep those checks from consuming the measured fixtures.

## Check dependencies locally

Use the Linux Docker images to verify a contribution on Windows, macOS, or Linux. The [contribution guide](CONTRIBUTING.md#verifying-locally) shows how to check all seven scenarios. Those checks cover dependency resolution, building the adapter, and ShellSpec conformance.

Run the Bash harness directly on Linux or WSL2 with Bash, curl, jq, GNU coreutils, and the tools below. For a dependency-only check, use `bench dependencies`. It checks the resolved runtime dependencies without building or launching the adapter.

Java requires Maven and Temurin HotSpot 27.0.1.1+4 for your architecture. Python requires CPython 3.12.3 with `venv`. Set `PILOT_PYTHON` to the interpreter path when it is outside `PATH`. [Temurin release](https://github.com/adoptium/temurin27-binaries/releases/tag/jdk-27.0.1.1%2B4)

```bash
export PILOT_JAVA_HOME=/path/to/jdk-27.0.1.1+4
bash bench dependencies --language java --adapter shoostr
bash bench dependencies --language java --adapter jooby
bash bench dependencies --language python --adapter aiohttp
```

## Run a measurement

Pass one scenario from the table to `bench run`. `--language` defaults to `java`. Results go to `benchmark-results/` unless you set `--out DIRECTORY`.

```bash
bash bench run --adapter shoostr --scenario catalog
bash bench run --language python --adapter aiohttp --scenario json
```

- Use ShellSpec 0.28.1 for all scenarios and zrk 3.0.5 for the first five. If either is outside `PATH`, set `PILOT_SHELLSPEC` or `PILOT_ZRK` to its executable path. [ShellSpec release](https://github.com/shellspec/shellspec/releases/tag/0.28.1) · [zrk release](https://github.com/zoxy-io/zrk/releases/tag/v3.0.5)
- The harness builds Gatling 3.16.1 for webhooks and WebSockets using Maven and the pinned `PILOT_JAVA_HOME`, including for aiohttp runs. Install Python 3 for the WebSocket subscription in each named non-health scenario’s complete-application check. WebSocket conformance also uses websocat 1.14.1. Set `PILOT_WEBSOCAT` if websocat is outside `PATH`. [websocat release](https://github.com/vi/websocat/releases/tag/v1.14.1)
- Install `iconv` for encoding checks and timed catalog verification, OpenSSL for fixture generation and signing, and `gzip` for webhook conformance. Install `strace` or set `PILOT_DOWNLOAD_TRACE` to capture download file access during conformance. The verifier images include `strace`. Timed downloads run without tracing.

For a matched comparison, use the same seed across adapters for each workload. Set `PILOT_JSON_SEED`, `PILOT_UPLOAD_SEED`, `PILOT_DOWNLOAD_SEED`, `PILOT_CATALOG_SEED`, `PILOT_WEBHOOK_SEED`, or `PILOT_WEBSOCKET_SEED` to 32 lowercase hexadecimal digits. The runner generates a seed when you omit it. Keep the seeds private until the comparison is complete. The webhook seed derives a benchmark-only signing key.

## Run evidence

A successful measurement writes `evidence.tar.gz` and its SHA-256 checksum. The bundle records the CPU, memory, kernel, and architecture of the Linux host, the resolved runtime and artifact hashes, the source hashes, and the ShellSpec results. It also records startup readiness time and process resource use, sampled CPU and RAM during the run, and the generator results and latency histogram.

The workload evidence shows what was checked. JSON includes the generated requests and expected receipts. For uploads, ShellSpec checks that the exact bytes survive an application restart, and the timed verifier checks the size and SHA-256 of every acknowledged file on disk. Downloads record the corpus and verified byte counts. Catalog runs keep query sequences and expected and actual pages. Webhooks keep signed inputs, responses, and per-class latencies. WebSocket runs reconcile the acknowledgments and exact messages on each socket, including a final drain for late duplicates and cross-room delivery.

Verify a saved bundle from its run directory.

```bash
sha256sum -c evidence.tar.gz.sha256
tar -xzf evidence.tar.gz
(cd evidence && sha256sum -c SHA256SUMS)
jq '.window' evidence/manifest.json
```

## Repository layout

- [`bench`](bench) selects the adapter and runs the shared checks and measurements.
- [`harness/`](harness/) holds lifecycle and fixture helpers, ShellSpec checks, and load scripts.
- [`java/`](java/) holds the Java runtime profile, Maven dependency policy, shared workload code, and five Java adapters.
- [`python/`](python/) holds the Python runtime profile and aiohttp adapter.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workload contract, submission rules, and CI checks. The [ShellSpec suites](harness/conformance/) exercise the exact request and response cases.
