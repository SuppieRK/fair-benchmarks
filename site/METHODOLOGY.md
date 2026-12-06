# Benchmark methodology 7

One manual dispatch of a reviewed commit on `main` measures one server version across seven workloads. A single GitHub-hosted runner generates all traffic. The server has the external Linux target's full CPU and memory allocation. The quantity of interest is **maximum stable verified throughput on that allocation**. Qualification establishes one concurrency per workload using the control and a fast candidate. The published rates apply to those profiles and network conditions. [Workloads and conformance](../CONTRIBUTING.md#benchmark-api)

## A dispatch, from startup to shutdown

| Phase | What happens |
| --- | --- |
| Prepare | The runner stages seeded corpora while the target starts. Before the target starts, a GitHub runner of the target architecture builds the candidate and frozen control bundles. The target checks the archive hashes, unpacks them and installs Python wheels offline. Every launch checks the prepared build and dependency hashes. Java uses Temurin 27. The dispatch records the release build and verifies Adoptium’s checksum for each architecture. Patch versions may differ across dispatches. |
| Check the environment | On the benchmark route, sample warmed round trips and transfer data for five seconds in each direction. Measure the generator's compute performance and each eligible target vCPU with a JSON and memory-copy task. Repeat these checks after the six candidate launches. Record the kernel and a hash of the installed package names, architectures and versions at both checks. A change during the cycle prevents ranking. |
| Run the control | Start one control process. For each workload, send five seconds of warm-up traffic and measure five seconds of verified work. Each workload's rate must fall within its qualified band. The release includes the control bundle and the SHA-256 of its wheelhouse. The control wheelhouse must match the one used for qualification. |
| Run the candidate | Start six fresh processes in sequence. Each serves all seven workloads in a shuffled order. Every server on the same board uses the same workload seeds and shuffled launch schedule. The first release publishes the seeds. Target fixtures, including the catalog, download files and webhook key, are in place before startup. The first launch goes through full conformance, later launches go through the all-routes check. |
| Measure a workload | Warm the first workload of a launch for ten seconds and later workloads for five seconds by default. Qualification can extend these warm-ups. Measure ten seconds at the shared concurrency. On launches 2 and 5, finish all seven baselines first. Repeat the workload order, warming each workload for five seconds at twice the concurrency before measuring another ten seconds. |
| Save and publish | Checkpoint audited evidence after each launch. Power off the persistent VM or remove the disposable resources. The publication job verifies identity and checksums, then makes the allowlisted evidence, exact candidate and control bundles, and snapshot available in a protected immutable release. |

The default schedule contains 15 minutes 40 seconds of control, warm-up and measurement traffic. The four directional transfer screens add 20 seconds. Preparation, conformance, process starts, drains, resource collection, checkpoints and shutdown add elapsed time. The persistent-target design aims for about 25 minutes. A timed run on the qualified host must establish the actual duration. Publication approval can add waiting time.

## What counts as a result

Goodput is correct completions before cutoff divided by the full measurement duration. The drain records late or missing work. The workloads cover routing, JSON ingestion, paginated reads, file upload and download, signature verification, and WebSocket room fan-out. WebSockets score correct subscriber deliveries. Webhook p95 pools all credited responses, including correct signature rejections. Earlier releases show the worst of the two signature-class p95 values. Publisher acknowledgements free concurrency slots and supply the rate for the round-trip check. Closed-loop latency describes completions at the tested load. [Scenario matrix](../README.md#workloads)

Jooby 4.6.0 uses its bundled Jetty connector to distinguish text and binary WebSocket frames. A framework with the same callback limitation may use its bundled connector under the same conformance checks. Jooby's route is eligible under the current policy. Earlier snapshots retain their published exclusions.

The workload comparison shows the median of the six baseline measurements. The individual windows, their ranges, the doubled-load probes and the startup samples remain available. The publisher replays upload and catalog receipts and signed webhook and WebSocket records against the seeded inputs. It checks uploaded file identities and digests, expected recipients, and whether responses arrived before cutoff. The serving process must span all warm-ups and measurements on the target clock. Only a workload with complete, correct evidence can qualify. For each workload, apply these checks across launches:

| Check | Required for ranking |
| --- | --- |
| Network | Median upload share and median download share each below 80% of the slower corresponding pre/post transfer rate. |
| Round trip | Median share below 80% of configured concurrency divided by the median warmed small-response round trip in seconds. |
| Machine headroom | Measure CPU and steal over the native traffic interval. Median target steal below 5% and median generator CPU share below 90%. Serving-process CPU utilization remains visible as a diagnostic. |
| Double concurrency | Require both probes to pass the generator CPU, network, round-trip and steal limits at double concurrency. Divide the mean goodput of the two doubled windows by the median of all six baseline windows. At 1.15 or above, the baseline still has headroom. Below 0.85, throughput regressed. Either outcome leaves the server unranked. |
| Environment and control | The reference path, compute checks, qualified machine capability, load profiles and workload control must match the run's frozen policy. |

Publication reports measurement and cleanup outcomes separately. A failure confined to releasing the VM leaves a complete, verified measurement eligible for ranking. Missing or cancelled measurement and missing audit evidence leave it unranked.

An individual noisy capacity reading stays visible. Its workload's aggregate determines eligibility. Errors in response verification, missing native evidence and an exhausted fixture corpus still invalidate measurement. The five-second transfer is a screen for a constrained route. Validate it against longer transfers and check warm-up and probe tolerances across independent dispatches before freezing qualification. [Qualification procedure](../docs/research/cloud-benchmark-qualification.md)

Catalog warm-up and measurement use separate query sets. JSON request sizes are unique within each 256-row generator block. Sizes can repeat in later blocks while requests retain distinct receipt IDs.

For the five zrk workloads, network accounting includes the serialized HTTP requests and parsed response bytes. Webhooks include a header allowance. WebSocket traffic includes publish, acknowledgement and delivery frame sizes. The inventory, resource logs and route measurements give context for the estimates.

## How six launches become one score

For each candidate launch, combine **that process's seven goodputs and its own startup sample**. Given measurement `g` and frozen reference `r`, a workload earns `1 + 99g/(g+r)` before weighting. For startup metrics, lower is better and the corresponding formula is `1 + 99r/(g+r)`. Throughput accounts for 90 points out of 100. Health, JSON, catalog, upload, download, webhook and WebSocket receive 5%, 20%, 20%, 15%, 10%, 15% and 15% of those 90 points. Startup accounts for 10 points, split across readiness time (50%), CPU time (25%) and peak resident memory (25%). The snapshot stores the policy and references used for that release.

Sort the six complete launch scores and average the middle two for the published score. The lowest and highest launch scores give the exact order-statistic interval for the median at the requested 95% confidence level. With six independent observations from a continuous distribution, its coverage is 96.875% (1 − 2/64). The interval describes variation across launches in this dispatch. It does not measure week-to-week cloud variation. Intervals connected by any chain of overlaps share a rank. The next group takes the rank after all members of the tied group. The breakdown reports component points from the same middle launches so the contributions sum to the displayed score.

The board identity includes its qualified input seeds and workload exclusions. A qualifying new server appears alongside compatible results when its release is published. Runs with failed checks or missing qualification remain inspectable. Each run links to the methodology at its measured Git revision. Historical versions 1–6 keep their original windows, policies, intervals and scores. [Publication and result storage](README.md)
