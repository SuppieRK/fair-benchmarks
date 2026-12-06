# Fair Benchmarks

Fair Benchmarks compares how HTTP frameworks handle the same work on a small Linux host. Each adapter uses its framework's usual APIs and runs with a pinned language runtime and dependency policy. The harness supplies the inputs, checks the results, and records enough evidence to inspect or replay a run.

## Quick start

Start Docker with Linux containers and run this from the checkout root in PowerShell, macOS, or Linux:

```sh
docker compose run --build --rm java --adapter javalin --all
```

Docker supplies the pinned Python, Maven, JDK, and syscall tracer. The command builds the adapter from the checkout and runs the untimed startup, conformance, and download audit checks. It prints a path under `benchmark-results/` for the reports and diagnostics.

Use the adapter's directory name to test another framework. For Python, run `docker compose run --build --rm python --adapter aiohttp --all`. [Verification options](CONTRIBUTING.md#verifying-locally)

## Workloads

| Scenario | What the adapter does |
| --- | --- |
| `health` | Route `GET /health` and return the fixed text response. |
| `json` | Decode a complete batch of eight events into typed records, validate them, and return the computed receipt. |
| `upload` | Parse a multipart request, write and hash the whole file, and return its ID, byte count, and SHA-256. |
| `download` | Serve the current fixture through the native file API. The harness warms the filesystem cache before each warm-up and measurement pair and verifies every response byte. |
| `catalog` | Look up a category in a 16,389-row catalog indexed at startup, then select and serialize the requested page. |
| `webhook` | Verify HMAC-SHA-256 over the raw body. Decode and acknowledge valid events and reject invalid signatures. The mix is 80% valid and 20% invalid. |
| `websocket` | Publish through a room membership map. The five-connection test expects 240 deliveries from 160 publishes across two subscribed rooms and an empty room. |

JSON and multipart inputs use unique sizes across four bands. In the measured window, JSON request bodies average 5,490 bytes and multipart bodies average 87,895 bytes, including 87,552 file bytes on average. Download responses average 87,552 bytes. WebSocket payload strings span four size bands and average 1,696 bytes. Separate warmup inputs keep those checks from consuming the measured fixtures.

## Use the native harness

Run the harness on Linux or WSL2 with CPython 3.15.2 and install the pinned test dependencies with `python -m pip install -r requirements-test.txt`. For Java adapters and Gatling, install Maven 3.9 or newer and set `JAVA_HOME` to Temurin HotSpot 27.0.1.1+4. [Temurin release](https://github.com/adoptium/temurin27-binaries/releases/tag/jdk-27.0.1.1%2B4)

Use the submission's language and adapter directory names and one of the workload IDs above. For example

```text
python -m harness dependencies --language java --adapter javalin
python -m harness verify --language java --adapter javalin --scenario health
```

The dependency check resolves the runtime graph without building or launching the adapter. A measurement writes to `benchmark-results/` unless you pass `--out DIRECTORY`.

- Build the pinned instrumented zrk for the five HTTP measurements. GitHub Actions builds it from the checked-out revision. [Build instructions](#build-the-http-transport-accounting-tool)
- Webhook measurements use Gatling 3.16.1. WebSocket measurements use the JDK WebSocket client. Set `JAVA_HOME` to the pinned JDK and install Maven for both drivers.
- Install OpenSSL for seeded fixture generation. The Docker verifier images include `strace` for local download auditing.

For a matched comparison, use the same seed across adapters for each workload. Set `BENCH_JSON_SEED`, `BENCH_UPLOAD_SEED`, `BENCH_DOWNLOAD_SEED`, `BENCH_CATALOG_SEED`, `BENCH_WEBHOOK_SEED`, or `BENCH_WEBSOCKET_SEED` to 32 lowercase hexadecimal digits. The runner generates a seed when you omit it. Keep the seeds private until the comparison is complete. The webhook seed derives a benchmark-only signing key.

### Build the HTTP transport accounting tool

Build zrk from its pinned source with the [closed-window patch](harness/third_party/zrk/closed-window.patch). The build uses the checksum-verified Zig 0.17.1 compiler and records source, patch, dependency manifest, and executable hashes in `build.json`. The build strips debug paths so temporary checkout names do not affect the executable hash. Use a new directory on the Linux filesystem.

```sh
python -m harness.zrk_build --out /tmp/benchmark-zrk --test
export PILOT_ZRK=/tmp/benchmark-zrk/zrk
```

The optional tests exercise cutoff, drain, HTTP framing, and Lua request identity with in-memory and finite loopback fixtures. The instrumented binary's `--closed-window` option emits transport accounting for plaintext HTTP/1.1 closed-loop JSON reports. That report records logical admissions and observed transport outcomes. The runner reconciles each phase with workload verification and preserves the exact build manifest. The HTTP p95 uses verified responses observed during the measurement window, from request admission through final response parsing. Raw tool timing and responses during the one-second drain remain in the evidence. The runner samples process CPU at the measurement boundaries and records the busiest Lua worker’s callback time within the same window.

The harness tests can also replay all five workload scripts directly. Set `BENCHMARK_TEST_LUAJIT` to an installed LuaJIT executable when running `python -m pytest .github/tests/test_http_workload_lua.py`. These fixtures use no benchmark service.

### Find the local peak load

The `run` command measures verified throughput for all seven workloads on Linux or WSL2. Use the same concurrency, CPU allocations, scenario settings, and seed across frameworks for a comparison. Pick CPU IDs on distinct cores from `lscpu -p=CPU,CORE,SOCKET` and keep the target and generator sets separate. Use an output directory on the Linux filesystem. The `peak` alias accepts the same arguments.

```sh
python -m harness run --language python --adapter aiohttp --scenario health \
  --target-cpus 6 --load-cpus 8,10,12,14 \
  --concurrency 16 --warmup-seconds 3 --seconds 4 --out "$HOME/fair-benchmarks-peak"
```

The runner stages the input pair and warms up the target at the configured concurrency before each measurement. Clients issue new work as responses complete. The default window is four seconds. Use `--repeat N` to measure the same profile N times and report the median verified throughput of valid windows. Latency and errors stay in the evidence. WebSocket concurrency is the maximum number of publishes awaiting a valid acknowledgment on a single publisher.

Each run writes `evidence/profile.json`, `evidence/result.json`, and the warm-up and measurement evidence under `evidence/windows/`. Window evidence includes timestamps for input preparation, the phase, and the generator invocation. The full fixed measurement window supplies the goodput denominator. For HTTP, the runner verifies that the native monotonic cutoff matches that window. For workloads with unique payloads, `--fixture-rate` controls the supply of pregenerated inputs without pacing requests.

| Workload | Load and verification |
| --- | --- |
| Health | zrk verifies the status, headers, and body of each response. |
| Typed JSON | zrk verifies each reply against the fresh body issued on that connection and sequence. |
| Upload | zrk associates each receipt with the issued file. The target session checks the stored size and SHA-256. File counts, transport failures, and work outstanding at cutoff are reported by size band. |
| Download | zrk checks every returned byte against the shared, warm file set. File and byte rates use the full measurement window. |
| Catalog | zrk associates each page with its issued query and checks it against the generated catalog. |
| Signed webhook | Gatling keeps the configured number of virtual users busy and checks each signature class against the 80/20 input mix. |
| WebSocket | The JDK WebSocket client records acknowledgments and checks every delivery against room membership. The runner reports complete publishes and verified deliveries per second. |

zrk distributes connections over the allocated generator CPUs, up to 64 workers. Set the corresponding `BENCH_*_SEED` to reuse the same inputs with a matched profile. The WebSocket profile keeps one publisher, three subscribers, and one outside observer.

### Use an external benchmark target

For actual comparisons, run the load generator in GitHub Actions and give the framework the entire allocated Linux target machine. Install the pinned tools on the target and use a clean checkout of the reviewed revision. Configure an OpenSSH destination and verified host key on the generator side. Provision a benchmark traffic endpoint that forwards TCP to the selected loopback port on the target. Qualify that path and runner together before scoring.

Pass the same target profile for every framework under comparison. SSH carries target commands and evidence. The generator sends HTTP and WebSocket traffic to `benchmark_endpoint`.

```json
{
  "ssh_destination": "benchmark-target",
  "checkout": "/opt/fair-benchmarks",
  "python": "/opt/benchmark-venv/bin/python",
  "workspace_dir": "/var/tmp/fair-benchmarks",
  "revision": "<full reviewed Git commit ID>",
  "backend_port": 8080,
  "benchmark_endpoint": "http://benchmark.example:8080",
  "traffic_path": "qualified TCP forward to target loopback port 8080",
  "lease_seconds": 900
}
```

Optional `machine` fields identify the declared provider, plan, zone, or allocation label in evidence. Use `--target-profile` with the run command in place of `--target-cpus`. `--load-cpus` selects CPUs on the Actions runner only. Targets inherit the machine's full available CPU set. Run one comparison at a time per machine. Before scoring, verify that the effective CPU and memory limits are visible and qualify the routing and hosted runner headroom. When replacing the target, update its profile and repeat those checks. The target retains a checksummed archive under its `workspace_dir` and run ID for recovery after a failed transfer.

### Benchmark one server in GitHub Actions

After the maintainer has reviewed the Java code and authorized timed execution at the selected revision, dispatch the [Benchmark workflow](.github/workflows/benchmark.yml) from `main` and confirm the Java review input. Set the server input to its `language/adapter` identifier, such as `java/javalin`. The workflow runs all seven workloads for that server, one scenario at a time. Each job generates traffic from a GitHub-hosted runner and gives the server the target's entire allocation.

Dispatch [Publish benchmark results](.github/workflows/publish-benchmark.yml) from `develop` using the exact benchmark run ID and attempt. The protected environment holds the publication job for review. It saves the snapshot and filtered evidence in an immutable GitHub Release, then rebuilds the Astro results site. The [site guide](site/README.md) covers approval, credentials, reruns, and local preview.

Keep the workflow on the repository's default branch so GitHub registers manual dispatch. The reviewed revision and the workflow changes must also be on `main` for the benchmark to run. [GitHub manual dispatch requirements](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)

Set the repository variables under **Settings → Secrets and variables → Actions**. Store the connection secrets for a manually managed target in the `benchmark-handoff` GitHub environment, restricted to `main`.

| Setting | Value |
| --- | --- |
| `BENCHMARK_TARGET_PROFILE` variable | The JSON target profile above with `ssh_destination` and `benchmark_endpoint` omitted. Set `revision` to the full commit ID being dispatched. |
| `BENCHMARK_LOAD_PROFILES` variable | A JSON object keyed by `health`, `json`, `download`, `catalog`, `webhook`, `websocket`, and `upload`. Each entry specifies either `load_cores` as a count of distinct guest cores or `load_cpus` as an explicit list of logical CPU IDs. It also specifies integer `concurrency`, `seconds`, `warmup_seconds`, and `repeat`. `launches` defaults to nine fresh process launches, with `repeat` windows per launch. Use the optional `fixture_rate` to size the prepared corpus. Use at least 15 seconds of warm-up and 30 seconds per measured window. Each candidate repetition also runs a warmed probe at double concurrency. Size the fixture corpus and time budget for both arms. Methodology 7 evaluates probe goodput per workload across fresh launches. A pilot with fewer than six launches shows rates without a rankable probe interval. The old `minimum_target_busy` setting is ignored. |
| `BENCHMARK_SSH_DESTINATION` secret | The dedicated target's OpenSSH destination in `user@host` form. |
| `BENCHMARK_ENDPOINT` secret | The credential-free HTTP origin for benchmark traffic. Replay commands record an origin placeholder. Review tool logs and archives before public release. |
| `BENCHMARK_SSH_PRIVATE_KEY` secret | The dedicated SSH credential for the target account. |
| `BENCHMARK_SSH_HOST_KEYS` secret | The target's independently verified OpenSSH `known_hosts` entries. |

One exclusive target serves all seven workloads. Each workload job checks the traffic path before and after the launches and uploads an audited checkpoint after each launch. Completed checkpoints survive cancellation of a later launch. The workflow retains audited Actions artifacts for 30 days. With `load_cores`, the workflow resolves and records the logical CPU IDs on that runner and uses the same IDs for every launch in the workload. It fails preflight if the runner has fewer distinct guest cores than requested. The runner records `rank_eligible: false` for prequalification runs. Requalify the hardware and traffic route whenever the target configuration changes. Qualify the shared profiles, run-validity rules, sample sizes, and scoring references on the dedicated machine before publishing rankings.

#### Provision a disposable Scaleway target

Set the repository variables `BENCHMARK_SCALEWAY_PROJECT_ID`, `BENCHMARK_SCALEWAY_ZONE`, and optionally `BENCHMARK_SCALEWAY_INSTANCE_TYPE` (defaults to `STANDARD2-A2C-8G`). Use a dedicated project with no other billable resources in the benchmark zone. The workflow allocates an Ubuntu 24.04 instance with a 20 GB boot disk, a temporary routed IPv4, and a security group. It installs the pinned toolchain and checks out the dispatched commit.

Set the same `BENCHMARK_HANDOFF_KEY` secret in the `benchmark-lifecycle` and `benchmark-handoff` environments. Restrict both environments to `main`. Generate the shared value with `openssl rand -hex 32`. The allocator creates a fresh SSH key pair, verifies the host key against authenticated Scaleway metadata, and encrypts the connection for the scenario jobs. GitHub retains the encrypted connection for two days so later workload jobs can retrieve it after queue delays. The cleanup job releases the target when the run finishes.

Set `BENCHMARK_SCALEWAY_SECRET_KEY` in the `benchmark-lifecycle` environment. Grant the associated IAM application `InstancesFullAccess` and `BlockStorageFullAccess` on the dedicated benchmark project. Provisioning, per-workload firewall updates and cleanup on `main` use this key. Each fresh hosted runner discovers its public IPv4 over HTTPS and replaces the attempt’s inbound rules with its own /32 for SSH and workload traffic before starting the benchmark. The provider key is scoped to the firewall step and is absent from the load generator. Keep the two GitHub environments available to their automation without a manual approval step. [Scaleway permission sets](https://www.scaleway.com/en/docs/iam/policies-permissions/permission-sets/)

If you are upgrading an existing setup, delete the repository-level copies of the benchmark connection and handoff secrets after configuring the new environments. Retire the old `benchmark-cleanup` environment and its credential.

Cleanup uses the recorded project, zone, and attempt to delete the instance, boot disk, IPv4, and security group and verify their absence. Keep **Verify benchmark cleanup** on the default branch and on `main`. After a failed or cancelled benchmark, the default-branch listener uses GitHub's built-in token to dispatch the recovery job on `main`. The recovery job verifies the source attempt before deleting resources and receives the Scaleway key from `benchmark-lifecycle`. A failed cleanup run can be retried from its Actions page. Use **Re-run all jobs** to provision a new target for a complete new attempt. The workflow takes no snapshots. Compute stops billing on power-off. A volume or reserved IPv4 continues to bill until it is deleted. [GitHub workflow dispatch](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow) · [Scaleway billing](https://www.scaleway.com/en/docs/instances/reference-content/understanding-instance-pricing/)

If cleanup reports a missing receipt or an unrecognized disk, check the attempt's inventory in the Scaleway console, identify the resources owned by that attempt, and delete them. The next allocation requires the benchmark zone to have no existing VM, disk, or reserved IP in the project.

### Shoostr dependency

Fair Benchmarks maintainer `SuppieRK` also maintains Shoostr. The adapter uses the published `shoostr-core:2026.11.29.0` release from Maven Central. Its upload handler reads the file part's `Content-Type` through Shoostr's public upload API. [Shoostr release](https://github.com/SuppieRK/Shoostr/releases/tag/2026.11.29.0-core) · [Dependency pin](java/shoostr/pom.xml)

## Run evidence

A run writes `evidence.tar.gz` and its SHA-256 checksum. The bundle records separate target and generator host inventories along with resolved runtime and artifact hashes, source hashes, and conformance results. The inventories include CPU models and allocation, guest topology, Linux version, workspace filesystem capacity, visible network interfaces, and the inherited CPU and memory ceilings. A subtree with hidden cgroup ancestors records its visible limits and the missing scope. The normal target session records launch, the first correct health response, and the first correct typed-event receipt as separate monotonic timestamps. The startup journal retains the representative request and expected receipt, a prefix of each fully read representative response, the phase of any failure, and the process CPU and peak RSS read immediately after readiness. The bundle also includes separate target and generator resource timelines. Each generator invocation records its own exit status, CPU time, and peak RSS. Workload cutoffs remain in the native window evidence. The controller records target sample round trips so readers can see the uncertainty when aligning the two clocks.

For a local target, read `evidence/application-build.sha256` in the run archive. For an external target, read the same path inside the nested `evidence/remote-target.tar.gz`. The paths in the manifest are relative to the target’s build directory and identify the compiled Java classpath files or the staged Python entry point. Webhook and WebSocket runs also retain `evidence/gatling-build.sha256` in the outer archive. Its paths are relative to the generator’s `build/gatling` directory. Each manifest accompanies the corresponding dependency inventory.

The workload evidence shows what was checked. JSON retains the seed, shard sizes, and corpus digests needed to replay and verify the exact requests and expected receipts. For uploads, pytest checks that the exact bytes survive an application restart, and the timed verifier checks the size and SHA-256 of every acknowledged file on disk. Downloads record the corpus and verified byte counts. Catalog runs keep query sequences and expected and actual pages. Webhooks retain signed inputs, admissions, terminal responses, and latency by signature class. The webhook measurement clock starts when the first client enters the request loop. Each client admits one operation at a time until cutoff. Latency spans logical admission to receipt at the verifier. Native HTTP timing is in the Gatling log. WebSocket runs retain every publish admission, local send outcome, publisher acknowledgment, and subscriber receipt. An acknowledgment returns a slot only when it matches the pending publish and its expected recipient count. The one-second drain starts at cutoff. The report credits each verified subscriber delivery before cutoff and retains late, duplicate, cross-room, and missing receipts. Outstanding work describes receipts still unverified at cutoff. Local send failures are counted separately because the service may already have processed the publish.

Verify the archive from its run directory.

```text
sha256sum -c evidence.tar.gz.sha256
tar -xzf evidence.tar.gz
```

In the extracted `evidence` directory, run `sha256sum -c SHA256SUMS` to verify its contents. Read `profile.json` for the configured measurements and generator version and `result.json` for window outcomes.

### Reproduce scoring inputs

Use the archived `profile.json` (schema 1) to identify the adapter, scenario, shared settings, and generator. Compare profiles and both host inventories before combining results. For an Actions run, keep the cohort manifest with the framework archives. It identifies the revision, scenario profile, seed, and Actions run.

- Follow `result.json` to the measured `window.json` files. When a window has reconciled counts and boundaries, divide its `goodput_count` by `(window.cutoff_ns - window.start_ns) / 1e9` to reproduce `goodput` in the recorded `goodput_unit`. For WebSocket, the numerator counts verified subscriber deliveries. The `correct` field counts publishes whose acknowledgment and full fan-out were verified before cutoff. A window that failed before reconciliation can contain only its failure and verdict.
- Use only measured windows with verdict `pass` to reproduce `median_goodput`. Keep every other outcome in the evidence. A reported median also remains descriptive when the run failed or lacks qualification.
- Read `target/startup.ndjson` in the run evidence for a local target. For an external target, verify `remote-target.tar.gz` against its checksum and extract it in a separate directory. Read `evidence/target/startup.ndjson` there. For each schema 2 record with `status: ready` and `readiness_probe: events`, the startup inputs are `readiness_elapsed_ns / 1e9` in seconds, `resources.cpu_seconds` in CPU-seconds, and `resources.peak_rss_kib` in KiB. Retain the resource scope and attempt identifier with each sample. These records include upload preflight restarts. During qualification, agree which fresh launches are comparable, then set the startup procedure, repetitions, and repeatability checks.

After qualification, each workload score is `1 + 99 × g / (g + R)`, with qualified median goodput `g` and the frozen positive reference `R` in the same unit. The weights within the workload score are 5% health, 20% typed JSON, 20% catalog, 15% upload, 15% webhook, 15% WebSocket, and 10% download. Each startup metric uses `1 + 99 × R / (x + R)`, with qualified measurement `x` and its own positive reference `R`. Within startup, use 50% readiness time, 25% CPU time, and 25% peak memory. The overall score gives 90% to workloads and 10% to startup. A ranked submission needs valid results for all seven workloads and qualified startup evidence. Use the same scoring version, qualified profiles, and references across ranked submissions.

## Repository layout

- [`python -m harness`](harness/__main__.py) selects the adapter and runs the shared checks and measurements.
- [`harness/`](harness/) holds lifecycle and fixture helpers, pytest checks, and load scripts.
- [`java/`](java/) holds the Java runtime profile, Maven dependency policy, shared workload code, and submissions.
- [`python/`](python/) holds the Python runtime profile and submissions.

See the [contribution guide](CONTRIBUTING.md) for the workload contract, submission rules, and CI checks. The [review guide](REVIEW.md) explains how maintainers check submissions. The [pytest suites](harness/conformance/) exercise the exact request and response cases.
