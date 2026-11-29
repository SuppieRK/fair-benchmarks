# Fair Benchmarks

Fair Benchmarks compares how HTTP frameworks handle the same work on a small Linux host. Each adapter uses its framework's usual APIs and runs with a pinned language runtime and dependency policy. The harness supplies the inputs, checks the results, and records enough evidence to inspect or replay a run.

## Workloads

| Scenario | What the adapter does |
| --- | --- |
| `health` | Route `GET /health` and return the fixed text response. |
| `json` | Decode a complete batch of eight events into typed records, validate them, and return the computed receipt. |
| `upload` | Parse a multipart request, write and hash the whole file, and return its ID, byte count, and SHA-256. |
| `download` | Serve the current fixture through the native file API. The harness warms the filesystem cache before each load phase and verifies every response byte. |
| `catalog` | Look up a category in a 16,389-row catalog indexed at startup, then select and serialize the requested page. |
| `webhook` | Verify HMAC-SHA-256 over the raw body. Decode and acknowledge valid events and reject invalid signatures. The mix is 80% valid and 20% invalid. |
| `websocket` | Publish through a room membership map. The five-connection test expects 240 deliveries from 160 publishes across two subscribed rooms and an empty room. |

JSON and multipart inputs use unique sizes across four bands. In the measured window, JSON request bodies average 5,490 bytes and multipart bodies average 87,895 bytes, including 87,552 file bytes on average. Download responses average 87,552 bytes. WebSocket payload strings span four size bands and average 1,696 bytes. Separate warmup inputs keep those checks from consuming the measured fixtures.

## Check dependencies locally

Use Docker Compose in Linux container mode to check startup and all seven scenarios on Windows, macOS, or Linux. [Verifying locally](CONTRIBUTING.md#verifying-locally)

```sh
docker compose run --build --rm java --adapter javalin --all
```

Run the Bash harness on Linux or WSL2 with Bash, Python 3, curl, jq, GNU coreutils, and the tools below. For Java, install Maven 3.9 or newer and set `JAVA_HOME` to Temurin HotSpot 27.0.1.1+4. For Python, put CPython 3.15.2 with `venv` on `PATH`. [Temurin release](https://github.com/adoptium/temurin27-binaries/releases/tag/jdk-27.0.1.1%2B4)

Set `language` to the submission's parent directory, `adapter` to the submission directory name, and `scenario` to one of the workload IDs above.

```bash
bash bench dependencies --language "$language" --adapter "$adapter"
bash bench run --language "$language" --adapter "$adapter" --scenario "$scenario"
```

The dependency check resolves the runtime graph without building or launching the adapter. A measurement writes to `benchmark-results/` unless you pass `--out DIRECTORY`.

- Put ShellSpec 0.28.1 on `PATH` for conformance and zrk 3.0.5 for measurements other than webhooks and WebSockets. [ShellSpec release](https://github.com/shellspec/shellspec/releases/tag/0.28.1) · [zrk release](https://github.com/zoxy-io/zrk/releases/tag/v3.0.5)
- Webhook and WebSocket measurements use Gatling 3.16.1. Install Maven and set `JAVA_HOME` to the pinned JDK for these measurements in every language. Put websocat 1.14.1 on `PATH` for WebSocket conformance. [websocat release](https://github.com/vi/websocat/releases/tag/v1.14.1)
- Install OpenSSL for fixture generation and signing, `iconv` for encoding checks and catalog verification, and `gzip` for webhook checks. Install `strace` for download conformance. The verifier images include it.

For a matched comparison, use the same seed across adapters for each workload. Set `BENCH_JSON_SEED`, `BENCH_UPLOAD_SEED`, `BENCH_DOWNLOAD_SEED`, `BENCH_CATALOG_SEED`, `BENCH_WEBHOOK_SEED`, or `BENCH_WEBSOCKET_SEED` to 32 lowercase hexadecimal digits. The runner generates a seed when you omit it. Keep the seeds private until the comparison is complete. The webhook seed derives a benchmark-only signing key.

### Shoostr dependency

Fair Benchmarks maintainer `SuppieRK` also maintains Shoostr. The adapter uses the published `shoostr-core:2026.11.29.0` release from Maven Central. Its upload handler reads the file part's `Content-Type` through Shoostr's public upload API. [Shoostr release](https://github.com/SuppieRK/Shoostr/releases/tag/2026.11.29.0-core) · [Dependency pin](java/shoostr/pom.xml)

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
- [`java/`](java/) holds the Java runtime profile, Maven dependency policy, shared workload code, and submissions.
- [`python/`](python/) holds the Python runtime profile and submissions.

See the [contribution guide](CONTRIBUTING.md) for the workload contract, submission rules, and CI checks. The [review guide](REVIEW.md) explains how maintainers check submissions. The [ShellSpec suites](harness/conformance/) exercise the exact request and response cases.
