# Reliable Benchmarks

Reliable Benchmarks compares HTTP frameworks on a small Linux host under shared workloads and correctness checks, with a pinned runtime profile for each language. The benchmark suite covers a healthcheck, typed JSON ingestion, multipart upload, native file download, a paginated catalog, mixed signed webhooks, and WebSocket room fan-out. Generated input sizes and contents vary while the offered workload stays comparable across frameworks.

The planned leaderboard combines all seven workloads with startup readiness time, CPU use, and peak memory. Readers will be able to filter entries by submission metadata, compare individual measurements, and inspect the machine profile and run evidence behind each score.

## Project status

The [Docker contribution checks](CONTRIBUTING.md#verifying-locally) cover dependency validation, source preparation, and conformance. The local pilot uses zrk for healthchecks, typed JSON ingestion, multipart uploads, native file downloads, and paginated catalog reads, and Gatling for mixed signed webhooks and WebSocket room fan-out. Upload verification compares files on disk before and after an application restart. Download verification checks current file bytes and provides an untimed Linux file-access trace. Remote host qualification and GitHub publication are paused.

| Adapter ID | Framework profile | Local verification |
| --- | --- | --- |
| [`shoostr`](java/shoostr/) | Shoostr 2026.11.27.1 ([local build](CONTRIBUTING.md#local-shoostr-build)) | Healthcheck, typed JSON, multipart upload, native download, catalog, signed webhooks, WebSocket room fan-out |
| [`jooby`](java/jooby/) | Jooby 4.6.0 on Jetty | Healthcheck, typed JSON, multipart upload, native download, catalog, signed webhooks, WebSocket room fan-out |
| [`spring-web`](java/spring-web/) | Spring Boot 4.2.0 Web MVC on Jetty | Healthcheck, typed JSON, catalog, signed webhooks, WebSocket room fan-out |
| [`spring-webflux`](java/spring-webflux/) | Spring Boot 4.2.0 WebFlux on Jetty | Healthcheck, typed JSON, catalog, signed webhooks, WebSocket room fan-out |
| [`javalin`](java/javalin/) | Javalin 7.3.0 on Jetty | Healthcheck, typed JSON, catalog, signed webhooks, WebSocket room fan-out |
| [`aiohttp`](python/aiohttp/) | aiohttp 3.13.5 on CPython 3.12.3 | Healthcheck, typed JSON, catalog, signed webhooks, WebSocket room fan-out |

## Check dependencies locally

Use Linux or WSL2 with Bash, Maven, jq, GNU coreutils, and Temurin HotSpot 27.0.1.1+4 for your machine architecture. The dependency command resolves and checks the runtime classpath without building or launching the adapter. [Temurin release](https://github.com/adoptium/temurin27-binaries/releases/tag/jdk-27.0.1.1%2B4)

```bash
export PILOT_JAVA_HOME=/path/to/jdk-27.0.1.1+4
bash bench dependencies --language java --adapter shoostr
bash bench dependencies --language java --adapter jooby
```

The Python profile uses CPython 3.12.3 with `venv` and creates an isolated environment in each run's build directory. Set `PILOT_PYTHON` if your pinned interpreter is outside `PATH`.

```bash
bash bench dependencies --language python --adapter aiohttp
bash bench verify --language python --adapter aiohttp
bash bench run --language python --adapter aiohttp --scenario json
```

Use `--scenario health` or `--scenario json` to measure a workload for either language. Measurement also uses curl, ShellSpec 0.28.1, and zrk 3.0.5. JSON conformance and timed catalog verification use `iconv`. Set `PILOT_SHELLSPEC` and `PILOT_ZRK` to executable paths if they are outside `PATH`. The wrapper writes to `benchmark-results/` by default. Use `--out DIRECTORY` to choose a different location. [ShellSpec release](https://github.com/shellspec/shellspec/releases/tag/0.28.1) · [zrk release](https://github.com/zoxy-io/zrk/releases/tag/v3.0.5)

JSON and upload use OpenSSL to generate fresh content and unique request sizes in four bands, with disjoint fixtures for warmup and measurement. The measured mean is 5,490 bytes for JSON and 87,895 bytes for multipart, including an average of 87,552 file bytes. Each evidence manifest reports the observed size range and mean. JSON evidence also includes the exact request bodies and expected responses.

Use `bash bench run --adapter shoostr --scenario upload` or select `jooby` for the upload pilot. zrk offers 20 requests per second. The bundle includes the raw multipart bodies, receipts, and a size and SHA-256 inventory of the acknowledged files on disk. To replay a seed or use the same inputs across adapters, set `PILOT_JSON_SEED` or `PILOT_UPLOAD_SEED` to the same 32 lowercase hexadecimal digits for that workload. Keep the seed private until all compared runs finish.

Use `bash bench run --adapter shoostr --scenario download` or select `jooby` for the native file pilot. zrk verifies each complete binary response at 20 requests per second. The harness reads the served corpus into the filesystem cache before each load phase. The measured responses average 87,552 bytes, and the bundle records the corpus, verified bytes, and byte rate. Set `PILOT_DOWNLOAD_SEED` to the same private 32-digit lowercase hexadecimal seed across compared runs.

The Java Docker verifier includes `strace`. On Linux or WSL2, install it on `PATH` or set `PILOT_DOWNLOAD_TRACE` to its executable path. The wrapper traces file-access checks during conformance and launches the measured adapter without tracing.

Use `bash bench run --adapter shoostr --scenario catalog` for paginated catalog reads with any Java adapter, or `bash bench run --language python --adapter aiohttp --scenario catalog` for Python. The pilot loads a 16,389-row catalog and offers 100 requests per second across first, middle, last, out-of-range, and missing-category pages. The verifier checks every page against an independent oracle and stores the catalog, query sequence, expected pages, and actual response bytes. Reuse the same private 32-digit lowercase hexadecimal `PILOT_CATALOG_SEED` across compared runs.

Use `--scenario webhook` for mixed signed webhooks. `verify` runs the shared ShellSpec suite. `run` uses Gatling 3.16.1 to send a seeded 80% valid and 20% invalid mix at 100 requests per second. The runner uses the pinned `PILOT_JAVA_HOME` and Maven even when the adapter is Python. It verifies the status and exact JSON result per request and reports each class's latency separately using Gatling's millisecond response times. The bundle includes the raw Gatling log, exact requests and responses, and replay seed. Reuse the same private 32-digit lowercase hexadecimal `PILOT_WEBHOOK_SEED` for compared runs and keep it private until they finish. The seed derives a benchmark-only signing key.

Use `--scenario websocket` with `verify` or `run` for WebSocket room fan-out on any adapter. ShellSpec uses websocat 1.14.1 and Python 3 for the frame and backpressure checks. The Docker verifiers include both. For a local installation, set `PILOT_WEBSOCAT` if the executable is outside `PATH`. Gatling uses five connections and paces one publisher at 20 messages per second. The measured window expects 240 deliveries from 160 publications across two subscribed rooms and an empty room. The payload strings vary across four size bands and average 1,696 bytes. The bundle records exact acknowledgments and receipts, including a final drain to detect late duplicates and leakage. Reuse the same private 32-digit lowercase hexadecimal `PILOT_WEBSOCKET_SEED` across compared runs. [websocat release](https://github.com/vi/websocat/releases/tag/v1.14.1)

## Run evidence

A completed pilot measurement writes `evidence.tar.gz` and its SHA-256 checksum. The bundle includes the manifest, conformance output, resolved dependencies and artifact hashes, startup measurements, sampled CPU and RAM, load-generator results, and a latency histogram. Verify a saved bundle from its run directory.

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
- [`python/`](python/) holds the Python runtime profile and aiohttp adapter.

See [CONTRIBUTING.md](CONTRIBUTING.md) for submission and review rules.
