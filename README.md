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

The JSON generator uses distinct byte lengths within each complete 256-request block across four size bands. Lengths can recur between blocks. Receipt identities stay distinct throughout a window. Multipart inputs also use four size bands. In the measured window, JSON request bodies average 5,490 bytes and multipart bodies average 87,895 bytes, including 87,552 file bytes on average. Download responses average 87,552 bytes. WebSocket payload strings span four size bands and average 1,696 bytes. Separate warmup inputs keep those checks from consuming the measured fixtures.

## Use the native harness

Run the harness on Linux or WSL2 with CPython 3.15.2 and install the pinned test dependencies with `python -m pip install -r requirements-test.txt`. For Java adapters and Gatling, install Maven 3.9 or newer and set `JAVA_HOME` to a GA build of Temurin HotSpot 27. [Temurin release](https://github.com/adoptium/temurin27-binaries/releases)

Use the submission's language and adapter directory names and one of the workload IDs above. For example

```text
python -m harness dependencies --language java --adapter javalin
python -m harness verify --language java --adapter javalin --scenario health
```

The dependency check resolves the runtime graph without building or launching the adapter. A measurement writes to `benchmark-results/` unless you pass `--out DIRECTORY`.

- Build the pinned instrumented zrk for the five HTTP measurements. GitHub Actions caches the verified build by its source inputs. [Build instructions](#build-the-http-transport-accounting-tool)
- Webhook measurements use Gatling 3.16.1. WebSocket measurements use the JDK WebSocket client. Set `JAVA_HOME` to Temurin 27 and install Maven for both drivers.
- Install OpenSSL for seeded fixture generation. The Docker verifier images include `strace` for local download auditing.

For a matched comparison, use the same seed across adapters for each workload. Set `BENCH_JSON_SEED`, `BENCH_UPLOAD_SEED`, `BENCH_DOWNLOAD_SEED`, `BENCH_CATALOG_SEED`, `BENCH_WEBHOOK_SEED`, or `BENCH_WEBSOCKET_SEED` to 32 lowercase hexadecimal digits. The runner generates a seed when you omit it. Qualification freezes a common seed set. The first published result makes its workload seeds and launch schedule available for replay. The webhook seed derives a benchmark-only signing key.

### Build the HTTP transport accounting tool

Build zrk from its pinned source with the [closed-window patch](harness/third_party/zrk/closed-window.patch). The build uses the checksum-verified Zig 0.17.1 compiler and records source, patch, dependency manifest, and executable hashes in `build.json`. The build strips debug paths so temporary checkout names do not affect the executable hash. Use a new directory on the Linux filesystem.

```sh
python -m harness.zrk_build --out /tmp/benchmark-zrk --test
export PILOT_ZRK=/tmp/benchmark-zrk/zrk
```

The optional tests exercise cutoff, drain, HTTP framing, and Lua request identity with in-memory and finite loopback fixtures. The instrumented binary's `--closed-window` option emits transport accounting for plaintext HTTP/1.1 closed-loop JSON reports. That report records logical admissions and observed transport outcomes. The runner reconciles each phase with workload verification and preserves the exact build manifest. The HTTP p95 uses verified responses observed during the measurement window, from request admission through final response parsing. Raw tool timing and responses during the one-second drain remain in the evidence. The runner samples process CPU at the measurement boundaries and records the busiest Lua worker’s callback time within the same window.

The harness tests can also replay all five workload scripts directly. Set `BENCHMARK_TEST_LUAJIT` to an installed LuaJIT executable when running `python -m pytest .github/tests/test_http_workload_lua.py`. These fixtures use no benchmark service.

### Find the local peak load

Use an x86-64 Linux Docker engine on Linux or WSL2. Put the server and generator on different physical cores. The target gets a fixed CPU set and memory ceiling, and the generator reaches it over private loopback. The local run builds the server and load drivers before starting either measurement container.

```sh
python -m harness.docker_target run --language java --adapter javalin \
  --target-cpus 2,4 --load-cpus 6,8,10,12,14 --memory 8g \
  --out "$HOME/fair-benchmarks-peak"
```

Substitute CPU IDs available to Docker. Use `--scenario` to select one workload and `--zrk` to reuse a locally built, checksum-verified binary. Otherwise the command runs all seven workloads and builds zrk when needed. It warms each fresh server process, then keeps clients issuing work continuously through a ten-second measured window. The default repeats the same workload three times. For local comparisons keep the CPU allocations, memory, load profile and seed the same. The direct `python -m harness run` interface also accepts one scenario for bare Linux or an SSH target.

Each Docker run writes a `generator/summary.json` with verified throughput and its range across fresh processes. Each launch keeps admissions, completions, failures, latency and resource data in a checksummed evidence archive. The target archives contain startup, machine and runtime evidence. A generator or transport limit leaves the measured count available with its limit recorded.

| Workload | Load and verification |
| --- | --- |
| Health | zrk verifies the status, headers, and body of each response. |
| Typed JSON | zrk verifies each reply against the fresh body issued on that connection and sequence. |
| Upload | zrk associates each receipt with the issued file. The target session checks the stored size and SHA-256. File counts, transport failures, and work outstanding at cutoff are reported by size band. |
| Download | zrk checks every returned byte against the shared, warm file set. File and byte rates use the full measurement window. |
| Catalog | zrk associates each page with its issued query and checks it against the generated catalog. |
| Signed webhook | Gatling keeps the configured number of virtual users busy and checks each signature class against the 80/20 input mix. |
| WebSocket | The JDK WebSocket client records acknowledgments and checks every delivery against room membership. The runner reports complete publishes and verified deliveries per second. |

zrk distributes connections over the allocated generator CPUs, up to 64 workers. Docker uses a shared default seed across frameworks. Override it with `--seed` and reuse that value for every framework in the comparison. The direct `run` command accepts the corresponding `BENCH_*_SEED` variables. The WebSocket profile gives each publisher three subscribers in its own rooms, with one outside observer for the workload. It divides the configured outstanding work among publishers, with at most eight unfinished publishes per socket.

### Use an external benchmark target

For actual comparisons, run the load generator in GitHub Actions and give the framework the entire allocated Linux target machine. Install the pinned tools on the target and use a clean checkout of the reviewed revision. Configure an OpenSSH destination and verified host key on the generator side. Provision a benchmark traffic endpoint that forwards TCP to the selected loopback port on the target. Qualify that path and runner together before scoring.

On a build machine with the target's Linux architecture and pinned CPython, assemble the candidate, control, offline conformance wheels, verified Temurin archive and release record together. Java submissions also require Maven. Copy the resulting directory to the load generator and pass it with the target profile.

```sh
python -m harness.bundle_transfer build --server java/javalin --out /tmp/javalin-target-bundles
python -m harness run --language java --adapter javalin --scenario health \
  --target-profile target.json --target-bundles /tmp/javalin-target-bundles \
  --load-cpus 0,2 --concurrency 16 --seconds 4
```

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

After the maintainer reviews the Java code at the selected revision, dispatch **Benchmark** from `main`, set `server` to a submission such as `java/javalin`, choose the target mode, and confirm the Java review input. A single GitHub-hosted runner generates all traffic for all seven workloads. Before that runner starts, Actions prepares the pinned native load generator in parallel with the server bundles. The measurement runner checks the downloaded generator and its build manifest before allocating a target. The controller has 40 minutes within the 45-minute Actions job. The operating target for a qualified persistent host is about 25 minutes, with a 30-minute live-run acceptance limit. [Benchmark workflow](.github/workflows/benchmark.yml) · [Measurement methodology](site/METHODOLOGY.md)

For the first end-to-end pilot, check publication access before paying for a target. Run **Publish benchmark results** on `develop` with the run ID blank. Approve the follow-up check requested by GitHub Actions in the publication environment. This checks the publisher credential, release immutability, index rules, comparison seed and workload profiles on a GitHub-hosted runner. After it passes, select `disposable` explicitly when dispatching **Benchmark** from `main` to have cleanup release the VM, boot volume and reserved IP. Check the cleanup job, approve publication, then verify the server version and all seven workload records on the site. The first unqualified pilot is research evidence. To test ranking, freeze the references from independent qualification measurements and publish two compatible server runs. [Publisher setup](site/README.md#protect-the-release-index)

Set the repository variable `BENCHMARK_LOAD_PROFILES` to a JSON object with entries for `health`, `json`, `download`, `catalog`, `webhook`, `websocket` and `upload`. Each entry needs `concurrency` and either `load_cores` (number of distinct guest cores) or `load_cpus` (explicit logical CPU IDs). For example, `{"concurrency":16,"load_cores":2}` is the shape for one workload. Methodology 8 uses six launches, one 10-second measurement per workload, a 10-second first warm-up per launch and 5-second later warm-ups. Migrate old per-scenario duration, repetition and launch-count overrides before dispatch. For example, remove the old `"launches": 2` entry or set it to 6. Remove a legacy `"warmup_seconds": 15` override to use the ten-second first warm-up, or keep it if qualification supports the longer duration. Freeze the qualified concurrency, warm-ups and runner allocation for comparisons.

GitHub Actions and Docker use the same continuous load drivers and workload checks. Actions budgets fixture storage for the actual shuffled schedule before starting the target. JSON and upload windows use 128 seeded templates each. Webhook and WebSocket windows use 120. Each connection inserts its own request identity as it sends. An upload starts with request-specific bytes, and the first JSON member in a timed webhook carries its request-specific event ID. The generator signs the final body. The evidence records the active webhook client count and the time clients spent waiting to issue their next requests. Each server starts from the same sequence for each connection. A faster server can consume more of that sequence. Remove obsolete `fixture_rate` and `fixture_rows_per_connection` settings from existing profiles. Check runner CPU, memory, network and continuous client activity when qualifying the load profile. Retained receipts and the files actually uploaded grow with completed work.

Contract 4 records five warmed compute timings per selected generator CPU before and after the launches. Check each workload's own CPU IDs against the `reference_duration_ns.generator_cpu` bounds in the qualification policy. The baseline limit uses each workload’s median upper bound on target steal. For WebSockets it also uses the larger of process CPU share against its quota and sender CPU share against one core. [Measurement gates and evidence](site/METHODOLOGY.md#what-counts-as-a-result)

Set `BENCHMARK_COMPARISON_SEED` to one random 32-character lowercase hexadecimal value for the comparison. The runner derives seven workload seeds and one launch-order seed. Without the variable it generates fresh inputs for exploration. At qualification, store `comparison_inputs_sha256` in the policy: SHA-256 of compact, key-sorted JSON mapping every workload name to its seed and `order` to the order seed. Each run publishes the derived seeds and must match this digest to join the board. Changing the inputs or workload exclusions starts a separate comparison.

| Target mode | Configuration and lifecycle |
| --- | --- |
| `persistent` (default) | Install the pinned tools and restricted SSH command once on a dedicated, fully stopped Scaleway Instance. Configure the repository project, zone and Instance ID and the lifecycle environment's provider key, SSH key and pinned host entry. Actions admits its runner /32, powers on the VM, refreshes the reviewed SHA and clears previous run state from the dedicated workspace. Cleanup verifies full power-off. The disk and reserved IPv4 continue billing. [Setup, pricing and recovery](docs/research/scaleway-persistent-target.md) |
| `disposable` | Select a dedicated empty Scaleway project/zone with Instance and Block Storage permissions. Actions creates a VM, 20 GB boot volume, IPv4 and security group, verifies the SSH host key through Scaleway, then deletes the attempt's resources. The optional `BENCHMARK_SCALEWAY_INSTANCE_TYPE` defaults to `STANDARD2-A2C-8G`. [Lifecycle settings](docs/research/scaleway-persistent-target.md#cleanup-and-optional-targets) |
| `external` | The operator owns power and ingress. Set the repository variable `BENCHMARK_TARGET_PROFILE` to the external profile above with the exact revision and without `ssh_destination` or `benchmark_endpoint`. In the `benchmark-handoff` environment restricted to `main`, set `BENCHMARK_SSH_DESTINATION`, `BENCHMARK_ENDPOINT`, `BENCHMARK_SSH_PRIVATE_KEY` and `BENCHMARK_SSH_HOST_KEYS`. |

Disposable cleanup records the boot-volume UUID on the provider before boot. Recovery detaches other disks with their contents intact. If a create response was lost before ownership was recorded, recovery powers off the VM and reports resources requiring operator inspection.

Disposable cleanup checks the attempt tag and project on the resource UUID before it changes firewall rules, stops a VM or deletes a resource. A same-named resource with unverifiable ownership is retained and reported for inspection.

Managed Ubuntu targets check masked update services and the installed tracer before measurement. Contract 4 requires a freshly bootstrapped Ubuntu image for migration from earlier managed installations. The checkout and tools are root-owned, and a separate identity runs each adapter. Preparation checks the installed tracer against the bootstrap manifest before clearing run state. Generic external Linux targets can run unscored without systemd or Debian package tools. A missing managed package inventory leaves them outside the qualified Ubuntu comparison.

A measurement retry consumes the original build artifact by ID. Evidence belongs to the attempt that measured it. A retry that only cleans up the VM produces no publication request. On a stopped persistent VM, the provider’s non-editable outbound mail denials can remain after runner access is revoked.

Before provider startup a GitHub-hosted builder packages the candidate and frozen control for the target architecture. Set the repository variable `BENCHMARK_TARGET_ARCH` to `arm64` (default) or `x64`. The x64 load generator stages seeded workload fixtures while the VM boots. It restores zrk and Gatling builds from caches keyed by platform and source inputs. The target checks each bundle against the build job’s SHA-256, installs it in a fresh directory and reuses the verified files for each process. Python installs its pinned wheels offline. The cycle measures the environment, starts the frozen control once and runs a 5-second warm-up and 5-second measurement for each of the seven workloads, then starts the candidate six times. Each fresh candidate serves the full seven-workload sequence with one measured startup. The first launch checks full conformance and later launches check every route. The runner records a shuffled workload order for each launch and reuses the same seed for a given workload across launches. Every launch uses the same fixed load profile for each workload. The final environment check closes the cycle. [Run evidence](#run-evidence)

Actions audits and checkpoints each launch. Completed checkpoints survive later interruption and expire after 30 days. Successful cycles and interrupted attempts with retained evidence request **Publish benchmark results** on `develop`. The protected environment holds the exact run ID and attempt for maintainer approval. Publication saves the seven-slot snapshot, filtered evidence and both verified executable bundles in an immutable GitHub Release and rebuilds the results site. Incomplete or unqualified measurements can be published as research evidence. To recover manually, dispatch publication from `develop` with that run ID and attempt. Keep the listener workflows on the default branch and the benchmark and cleanup code on `main`. [Publication workflow](.github/workflows/publish-benchmark.yml) · [Site guide](site/README.md) · [GitHub manual dispatch](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)

### Shoostr dependency

Fair Benchmarks maintainer `SuppieRK` also maintains Shoostr. The adapter uses the published `shoostr-core:2026.11.29.0` release from Maven Central. Its upload handler reads the file part's `Content-Type` through Shoostr's public upload API. [Shoostr release](https://github.com/SuppieRK/Shoostr/releases/tag/2026.11.29.0-core) · [Dependency pin](java/shoostr/pom.xml)

## Run evidence

For a methodology 8 Actions attempt, retain `cohort.json` and `generator-host.json` alongside `control/evidence.tar.gz` and `launch-1/evidence.tar.gz` through `launch-6/evidence.tar.gz`. Each archive has an adjacent SHA-256 file. The cohort records the revision and attempt, per-workload seeds and profiles, order seed, launch order and outcomes. Inside each archive, `evidence/launch.json` identifies that launch and its phases, `evidence/remote-target.tar.gz` carries the target-side evidence, and `evidence/workloads/<scenario>/` contains that workload's profile, window evidence and results. The final manifest records the environment checks on either side of the cycle.

The evidence records separate target and generator host inventories along with resolved runtime and artifact hashes, source hashes, and conformance results. The inventories include CPU models and allocation, guest topology, Linux version, workspace filesystem capacity, visible network interfaces, and the inherited CPU and memory ceilings. A subtree with hidden cgroup ancestors records its visible limits and the missing scope. The normal target session records launch, the first correct health response, and the first correct typed-event receipt as separate monotonic timestamps. The startup journal retains the representative request and expected receipt, a prefix of each fully read representative response, the phase of any failure, and the process CPU and peak RSS read immediately after readiness. The bundle also includes separate target and generator resource timelines. Each generator invocation records its own exit status, CPU time, and peak RSS. Workload cutoffs remain in the native window evidence. The controller records target sample round trips so readers can see the uncertainty when aligning the two clocks.

For a local target, read `evidence/application-build.sha256` in the run archive. For an external target, read the same path inside the nested `evidence/remote-target.tar.gz`. The paths in the manifest are relative to the target’s build directory and identify the compiled Java classpath files or the staged Python entry point. Webhook and WebSocket measurements also retain `gatling-build.sha256` with their generator evidence. Its paths identify the compiled generator files. Each manifest accompanies the corresponding dependency inventory.

The workload evidence shows what was checked. JSON retains the seed, shard sizes, and corpus digests needed to replay and verify the exact requests and expected receipts. For uploads, pytest checks that the exact bytes survive an application restart, and the timed verifier checks the size and SHA-256 of every acknowledged file on disk. Downloads record the corpus and verified byte counts. Catalog runs keep query sequences and expected and actual pages. Webhooks retain signed inputs, admissions, terminal responses, and latency by signature class. The webhook measurement clock starts when the first client enters the request loop. Each client admits one operation at a time until cutoff. Latency spans logical admission to receipt at the verifier. Native HTTP timing is in the Gatling log. WebSocket runs retain every publish admission, local send outcome, publisher acknowledgment, and subscriber receipt. A valid acknowledgment and all expected subscriber deliveries return the slot for that publish. The one-second drain starts at cutoff. The report credits each verified subscriber delivery before cutoff and retains late, duplicate, cross-room, and missing receipts. Outstanding work describes receipts still unverified at cutoff. Local send failures are counted separately because the service may already have processed the publish.

Verify the archive from its run directory.

```text
sha256sum -c evidence.tar.gz.sha256
tar -xzf evidence.tar.gz
```

In the extracted `evidence` directory, run `sha256sum -c SHA256SUMS` to verify its contents. Within each workload, read `profile.json` for the measurement and generator settings and `result.json` for window outcomes.

### Reproduce scoring inputs

Use the archived `profile.json` (schema 1) to identify the adapter, scenario, shared settings, and generator. Compare profiles and both host inventories before combining results. For an Actions cycle, read each workload's profile inside the corresponding launch and keep the cohort manifest with the launch archives.

- Follow `result.json` to the measured `window.json` files. When a window has reconciled counts and boundaries, divide its `goodput_count` by `(window.cutoff_ns - window.start_ns) / 1e9` to reproduce `goodput` in the recorded `goodput_unit`. For WebSocket, the numerator counts verified subscriber deliveries. The `correct` field counts publishes whose acknowledgment and full fan-out were verified before cutoff. A window that failed before reconciliation can contain only its failure and verdict.
- Use only measured windows with verdict `pass` to reproduce `median_goodput`. Keep every other outcome in the evidence. A reported median also remains descriptive when the run failed or lacks qualification.
- Read `target/startup.ndjson` in the run evidence for a local target. For an external target, verify `remote-target.tar.gz` against its checksum and extract it in a separate directory. Read `evidence/target/startup.ndjson` there. For each schema 2 record with `status: ready` and `readiness_probe: events`, the startup inputs are `readiness_elapsed_ns / 1e9` in seconds, `resources.cpu_seconds` in CPU-seconds, and `resources.peak_rss_kib` in KiB. Retain the resource scope and attempt identifier with each sample. For methodology 8, use the measured candidate startup for the same launch as the seven measurement windows. Identify it by the launch evidence and preserve conformance restarts separately.

For methodology 8, calculate one overall score for each candidate launch. Each workload contributes `1 + 99 × g / (g + R)`, using that launch's verified goodput `g` and the frozen reference `R` in the same unit. The weights within the workload score are 5% health, 20% typed JSON, 20% catalog, 15% upload, 15% webhook, 15% WebSocket and 10% download. Each startup metric uses `1 + 99 × R / (x + R)`, using the launch's own startup observation `x` and its positive reference `R`. Startup weights are 50% readiness time, 25% CPU time and 25% peak memory. Combine workloads at 90% and startup at 10% on that launch. The reported overall score is the median of the six launch scores. Their minimum and maximum give the 95% distribution-free order-statistic interval. A ranking requires all six launches, valid supporting evidence, passing qualification gates and frozen references. Historical releases retain their original methodology and scoring. [Qualification and scoring](site/METHODOLOGY.md)

## Repository layout

- [`python -m harness`](harness/__main__.py) selects the adapter and runs the shared checks and measurements.
- [`harness/`](harness/) holds lifecycle and fixture helpers, pytest checks, and load scripts.
- [`java/`](java/) holds the Java runtime profile, Maven dependency policy, shared workload code, and submissions.
- [`python/`](python/) holds the Python runtime profile and submissions.

See the [contribution guide](CONTRIBUTING.md) for the workload contract, submission rules, and CI checks. The [review guide](REVIEW.md) explains how maintainers check submissions. The [pytest suites](harness/conformance/) exercise the exact request and response cases.
