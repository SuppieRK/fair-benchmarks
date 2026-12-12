# Benchmark methodology 1

A reviewed run from `main` compares one server version across seven workloads. A GitHub-hosted runner generates traffic. The server has exclusive use of the target CPU and memory allocation. The Docker target uses the same load drivers on a local path with separate generator and server CPU allocations.

## Measurement

1. Build the candidate and frozen aiohttp control on GitHub Actions. Verify and install both bundles on the target. Record the runtime, dependency and bundle identities. Java uses Temurin 27, and each result records the exact build.
2. Record the machine and environment and sample round-trip time, directional bandwidth and CPU performance. Repeat those checks after the run. They explain the measured result and support qualification.
3. Run the control once and the candidate six times. Each process serves all seven workloads in a seeded, recorded order. The first candidate and control launches undergo full conformance and a download syscall audit. Later candidate launches check every route. Startup time, CPU time and peak resident memory belong to the process that served the workloads.
4. Open clients gradually during ten seconds of warm-up. Once ready, each client starts sending real workload traffic. The generator bounds pending connection setups and paces retries. Local socket resources bound the pool. At the measurement marker, keep the warm clients running for ten seconds. An HTTP client sends again when its last operation finishes. A WebSocket publisher replenishes a slot after its acknowledgment and every expected delivery arrive.
5. Checkpoint each launch. Remove the disposable VM, disk, IP and security group, or verify power-off for a persistent target. Publication validates the measurements and uploads the permitted evidence to an immutable release. Cleanup has its own outcome.

Warm-up and measured admissions have distinct identities. Catalog warm-up queries use a separate corpus. JSON and upload clients fill in request-specific values from seeded templates. Webhook clients sign each final request body. Upload accounting checks the stored file against its credited response. The run records the inputs and interval boundaries needed to check the receipts.

## What counts as a result

Goodput is verified work admitted and completed inside the measurement interval divided by the full ten seconds. The drain reconciles late or missing work. WebSockets report verified subscriber deliveries. Latency describes completion times at the offered load.

The site reports verified rates and explains the observed limits. Ranking requires a qualified target, runner and traffic path, a passing workload control, and complete eligible measurements. The target must show sustained workload pressure while the generator and route have headroom. The six-run medians are compared with the network and round-trip share limits of 80%, generator CPU share limit of 90%, and target CPU steal limit of 5%. An inconclusive or infrastructure-limited observation remains evidence for the run.

Process identities, phase timestamps and CPU sampling bound resource measurements to the traffic window. The runner records CPU and memory use, TCP telemetry, connection activity and target startup measurements. The frozen policy records the reference values and eligibility rules for a comparison. The harness revision and workload seeds keep independently measured servers comparable.

## Scores

A candidate launch has seven goodputs and one startup sample. Each workload earns `1 + 99g/(g+r)` against the published reference `r`. Startup rewards lower readiness time, CPU time and peak memory. Throughput accounts for 90 points and startup accounts for 10. The snapshot contains the weights and references.

The reported score is the median of the six launch scores. Their minimum and maximum give the 95% distribution-free order-statistic interval. Scores with connected overlapping intervals share a rank. The site uses the same launches for the component points and overall score.
