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

Run the harness on Linux or WSL2 with CPython 3.15.2 and install the pinned test dependencies with `python -m pip install -r requirements-test.txt`. For Java adapters and Gatling, install Maven 3.9 or newer and set `JAVA_HOME` to Temurin HotSpot 27.0.1.1+4. [Temurin release](https://github.com/adoptium/temurin27-binaries/releases/tag/jdk-27.0.1.1%2B4)

Use the submission's language and adapter directory names and one of the workload IDs above. For example

```text
python -m harness dependencies --language java --adapter javalin
python -m harness run --language java --adapter javalin --scenario health
```

The dependency check resolves the runtime graph without building or launching the adapter. A measurement writes to `benchmark-results/` unless you pass `--out DIRECTORY`.

- Put zrk 3.0.5 on `PATH` for measurements other than webhooks and WebSockets. [zrk release](https://github.com/zoxy-io/zrk/releases/tag/v3.0.5)
- Webhook and WebSocket measurements use Gatling 3.16.1. Install Maven and set `JAVA_HOME` to the pinned JDK for these measurements in every language.
- Install OpenSSL for seeded fixture generation and jq for timed WebSocket evidence. The Docker verifier images include `strace` for local download auditing.

For a matched comparison, use the same seed across adapters for each workload. Set `BENCH_JSON_SEED`, `BENCH_UPLOAD_SEED`, `BENCH_DOWNLOAD_SEED`, `BENCH_CATALOG_SEED`, `BENCH_WEBHOOK_SEED`, or `BENCH_WEBSOCKET_SEED` to 32 lowercase hexadecimal digits. The runner generates a seed when you omit it. Keep the seeds private until the comparison is complete. The webhook seed derives a benchmark-only signing key.

### Find the local peak load

The `peak` command runs a series of short, fixed offered-rate windows on Linux or WSL2. It currently supports health and typed JSON. Pick CPU IDs on distinct cores from `lscpu -p=CPU,CORE,SOCKET` and keep the target and generator sets separate. Use an output directory on the Linux filesystem.

```sh
python -m harness peak --language python --adapter aiohttp --scenario health \
  --target-cpus 6 --load-cpus 8,10,12,14 --connections 16 \
  --rates 10000,12000,12800,13600 --out "$HOME/fair-benchmarks-peak"
```

The default window is four seconds, with a 10 ms p95 limit and a 99.9% correct-completion floor. Work still outstanding at the window cutoff counts toward the shortfall. The runner tries each rate three times. It confirms a passing rate with two passes and confirms an overloaded rate with two misses attributable to the target. An ambiguous step yields an inconclusive result, and reaching the top of the grid records the tested ceiling. The file `evidence/boundary.json` reports the result. The bundle preserves every window, including misses, for local analysis.

For health, divide connections evenly across generator CPUs. For typed JSON, use `--seconds 12` for the local rehearsal. zrk uses one worker per connection, with fresh bodies drawn from the same size distribution and replies verified in connection order. Typed JSON warms up for 12 seconds. Set `BENCH_JSON_SEED` to reuse the same inputs with a matched profile.

### Shoostr dependency

Fair Benchmarks maintainer `SuppieRK` also maintains Shoostr. The adapter uses the published `shoostr-core:2026.11.29.0` release from Maven Central. Its upload handler reads the file part's `Content-Type` through Shoostr's public upload API. [Shoostr release](https://github.com/SuppieRK/Shoostr/releases/tag/2026.11.29.0-core) · [Dependency pin](java/shoostr/pom.xml)

## Run evidence

A successful measurement writes `evidence.tar.gz` and its SHA-256 checksum. The bundle records the CPU, memory, kernel, and architecture of the Linux host, the resolved runtime and artifact hashes, the source hashes, and the pytest results. It also records startup readiness time and process resource use, sampled CPU and RAM during the run, and the generator results and latency histogram.

The workload evidence shows what was checked. JSON includes the generated requests and expected receipts. For uploads, pytest checks that the exact bytes survive an application restart, and the timed verifier checks the size and SHA-256 of every acknowledged file on disk. Downloads record the corpus and verified byte counts. Catalog runs keep query sequences and expected and actual pages. Webhooks keep signed inputs, responses, and per-class latencies. WebSocket runs reconcile the acknowledgments and exact messages on each socket, including a final drain for late duplicates and cross-room delivery.

Verify the archive from its run directory.

```text
sha256sum -c evidence.tar.gz.sha256
tar -xzf evidence.tar.gz
```

In the extracted `evidence` directory, run `sha256sum -c SHA256SUMS` to verify its contents. Read `manifest.json` for the measurement and tool versions.

## Repository layout

- [`python -m harness`](harness/__main__.py) selects the adapter and runs the shared checks and measurements.
- [`harness/`](harness/) holds lifecycle and fixture helpers, pytest checks, and load scripts.
- [`java/`](java/) holds the Java runtime profile, Maven dependency policy, shared workload code, and submissions.
- [`python/`](python/) holds the Python runtime profile and submissions.

See the [contribution guide](CONTRIBUTING.md) for the workload contract, submission rules, and CI checks. The [review guide](REVIEW.md) explains how maintainers check submissions. The [pytest suites](harness/conformance/) exercise the exact request and response cases.
