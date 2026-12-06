# Benchmark results site

The Astro site builds static pages under `/fair-benchmarks/`. Every comparison and framework page is tied to one published benchmark attempt. The overview ranks the latest complete qualified release per server. Each comparison uses one measurement harness and one qualification and scoring policy. A first qualified server receives rank one, and additional eligible results join immediately. Historical leaderboards remain linked.

## Run and publish

1. Promote the reviewed tree to `main` and dispatch **Benchmark** with the server identifier and Java review confirmation. GitHub Actions sends the load and audits and uploads each completed launch. The artifacts expire after 30 days.
2. A successful benchmark automatically requests **Publish benchmark results** on `develop` for its exact run ID and attempt. The protected environment holds publication for maintainer approval. A maintainer can also dispatch publication manually for research evidence or recovery. The publisher checks the measured main revision, harness, server version, build identity, machine, medians, and archive hashes. Use **Re-run all jobs** for a fresh complete attempt.
3. Publication creates a filtered evidence archive per workload and tags the immutable release at the measured commit. It initializes the release index branch on first publication, records the immutable snapshot's digest, and automatically rebuilds Pages. The build verifies the catalog and evidence digests before showing the new version and recomputing its ranks.

Enable repository release immutability and protect the `benchmark-publication` environment so only `develop` can deploy. Keep required reviewers and prevent self-review enabled. GitHub treats the bot as the initiator of an automatic publication request. The person who started the benchmark can approve that request. A manual publication request requires a different approver when self-review prevention is enabled. Set the environment secret `BENCHMARK_RELEASE_TOKEN` to a repository-scoped credential with Actions read, Administration read, Contents write, and Workflows write. GitHub’s built-in workflow token cannot target a measured commit that differs from the default branch in workflow files. [Release permissions](https://docs.github.com/en/rest/releases/releases#create-a-release) · [Protected environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)

To activate deployment after review, set **Settings → Pages → Build and deployment → Source** to **GitHub Actions**. In the `github-pages` environment, allow deployments from `develop`. Run **Benchmark results site** from `develop` if enabling Pages after the first site merge. [Astro GitHub Pages guide](https://docs.astro.build/en/guides/deploy/github/) · [Pages environment rules](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments#deployment-branches-and-tags)

## Snapshot format

Schema 2 adds the resolved server version, build and dependency hashes, measurement harness revision, and comparison identity to the run, attempt, source commit, and seven scenario slots. Schema 1 releases retain their original presentation. A missing scenario uses `null`. A framework listed by the cohort without an evidence archive has status `missing`. The snapshot retains each available launch verdict, measured window, startup observation, and public evidence link. The temporary, audited Actions artifacts contain the full telemetry and replay inputs. The release preserves the selected summaries and their SHA-256 digests.

The publisher freezes the full policy, scores, and contributions in the snapshot. Qualification in `site/scoring.json` binds references to the exact `harness_revision`, `target_capability` (target architecture, effective CPU capacity, effective memory rounded to the nearest GiB, declared machine labels and traffic route), roles' host profiles, and normalized workload profiles. For each workload, `runner_profiles` records the hosted runner label, architecture and effective CPU capacity. Within an attempt, publication also checks the strict target fingerprint and boot identity. Across attempts, CPU model, kernel and exact kernel-reported memory remain evidence. The target CPU timing and control throughput checks qualify each replacement VM. The snapshot retains the runner’s actual CPU models, kernel and image version. In `load_profiles`, use the number of selected cores as `load_cores`. Set `reference_duration_ns` bands for the medians of five warmed observations per phase for `small`, `bulk`, `target_cpu` and `generator_cpu`. Record `python/aiohttp-control` and its build and dependency hashes in `anchor_build`. Its source and wheel lock in `controls/aiohttp` remain fixed across upgrades to the ranked aiohttp submission. Record per-workload goodput bands in `anchor_goodput`, and an acceptable fractional change between controls in `anchor_max_relative_drift`. Derive the limits from independent host qualification runs. Updating a guard band or the qualification record’s provenance preserves the leaderboard. Increment the optional `comparison_epoch` to explicitly start a new comparison. Changes to reference rates, scoring, the anchor build or measurement harness create a new comparison. It also sets `minimum_launches` and positive references for `workloads` and `startup`. Startup uses nanoseconds, CPU seconds, and peak RSS in KiB for the verified serving process. The exact intervals for the overall score require enough independent samples across workloads and startup. Snapshots remain unranked until qualification supplies those inputs. [Benchmark methodology](METHODOLOGY.md)

## Develop locally

Use the Node version in `.node-version` in this directory.

```sh
npm ci --ignore-scripts
npm test
npm run dev
```

By default the site shows the empty results state. Set `BENCHMARK_SNAPSHOTS` to an absolute path to a JSON array of snapshots to preview results. The site tests build the empty state and populated pages using synthetic evidence. They never start a benchmark.

## Measurement revision and external hosting

The target-session contract owns exclusive execution, readiness, resource sampling, target-side verification, and checksummed evidence. Local and remote sessions speak the same versioned contract. The Git-based measurement revision hashes the tracked workload, generator and measurement code, plus shared build inputs. Provider allocation, the external transport, connection secrets, and result publication are outside the digest. A provider change keeps the same harness revision. A different machine or traffic path needs separate qualification. A changed measurement revision opens a separate leaderboard and calls for rerunning all registered servers. Qualified results rank as they arrive, and earlier measurements keep their original scores and comparison context.
