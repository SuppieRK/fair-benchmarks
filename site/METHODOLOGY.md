# Benchmark methodology v2

The maintainer authorizes a reviewed revision on `main`. GitHub Actions sends traffic to one dedicated Linux target, running each framework alone under the target's full CPU and memory allocation. Every submission passes the same untimed workload contract. Maintainers read adapter code for properties the response cannot prove. [Workload contract](../CONTRIBUTING.md#benchmark-api)

Each scenario uses one shared closed-loop concurrency and input profile. A fixed level gives the frameworks the same client configuration and avoids choosing a separate winning setting for each framework. The resulting throughput applies to that profile. A separate qualification exercise can establish whether it reaches the target's limit.

The controller shuffles the adapter order from the recorded order seed and rotates it across rounds. Each round starts a fresh process for every framework. After checking readiness, it warms the service with representative traffic. Publication requires at least 15 seconds of warm-up and 10 seconds per measurement window. Qualification can set longer durations based on observed startup, JIT compilation, garbage collection, and throughput stability.

Goodput divides correctly completed work by the full measurement window. A short drain accounts for late and missing work. The scenario score uses the median of passing windows, with the observed minimum and maximum available for comparison. The launch-level 95% confidence interval uses the median for each fresh launch as one sample. An interval is omitted when the samples cannot support it. Generator saturation can invalidate a window. Low target CPU is reported separately because network or storage can limit the workload.

Closed-loop latency is the observed latency of verified completions at the configured load. Clients issue more slowly when responses slow down, so these percentiles do not estimate the latency distribution at a common fixed arrival rate. The evidence retains the verdict, cutoff accounting, and available resource information for the controller and target.

A qualified snapshot records its scoring references, weights and formula. For v2, a throughput ratio is normalized to `1 + 99 × measured / (measured + reference)`. For startup, smaller values earn more points, using `1 + 99 × reference / (measured + reference)`. The weighted arithmetic average compresses large differences at the top. Compare raw scenario rates when comparing speedups. The release preserves both the policy and the score contributions so future policies cannot change a historical score.

The score bounds treat a launch as one sample. They enclose the pooled median using the launch minima and maxima, with a Bonferroni adjustment for the ten score inputs. The startup score uses the first readiness sample from each health-check launch. The leaderboard groups ranks whose score bounds overlap. The overlap rule expresses uncertainty in the ordering and does not test pairwise differences.

Startup memory uses the kernel's peak resident memory for the serving process and its threads. The readiness check verifies the process session and the evidence records the resource scope alongside the sample. Historic snapshots retain their published startup metric and scoring policy.
