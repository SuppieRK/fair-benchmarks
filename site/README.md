# Benchmark results site

The Astro site builds static pages under `/fair-benchmarks/`. Every comparison and framework page is tied to one published benchmark attempt. The overview uses the newest complete snapshot when one is available. The archive keeps partial and failed snapshots visible.

## Run and publish

1. Promote the reviewed benchmark code to `main`. Dispatch **Benchmark** from `main` after the Java review and authorization. The controller gives each framework a fresh process in each round and rotates a recorded shuffle. The Benchmark job scans evidence files and nested archives for private connection details before it uploads temporary Actions artifacts. Artifacts expire after 30 days.
2. Dispatch **Publish benchmark results** from `develop` with the Benchmark run ID and attempt. Review the evidence in the protected `benchmark-publication` environment. GitHub requires an approver other than the dispatcher. Publication verifies the `main` revision, profiles, measured medians, machine identity, and archive hashes. A failed attempt can retain partial data. Use **Re-run all jobs** for a new complete attempt. **Re-run failed jobs** creates a partial attempt because successful scenarios remain with their original attempt.
3. Publication builds a public archive for each framework and scenario from an explicit list of structured summaries. The archives exclude tool logs, raw inventories, and nested target archives. It creates the draft tag at the measured `main` SHA, verifies uploaded digests, and publishes it as an immutable release. Retry an interrupted publication with the same attempt. The publisher restores expected draft assets and removes extras before publishing.
4. The publisher records the release tag in `benchmark-releases.json` on the `benchmark-release-index` branch. The Pages build checks the index for missing releases, verifies asset digests, and builds all views from the snapshots. A published attempt can be redeployed after the temporary artifacts expire.

Enable repository release immutability and protect the `benchmark-publication` environment so only `develop` can deploy. Keep required reviewers and prevent self-review enabled. Set the environment secret `BENCHMARK_RELEASE_TOKEN` to a repository-scoped credential with Actions read, Administration read, Contents write, and Workflows write. GitHub’s built-in workflow token cannot target a measured commit that differs from the default branch in workflow files. [Release permissions](https://docs.github.com/en/rest/releases/releases#create-a-release) · [Protected environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)

To activate deployment after review, set **Settings → Pages → Build and deployment → Source** to **GitHub Actions**. In the `github-pages` environment, allow deployments from `develop`. Run **Benchmark results site** from `develop` if enabling Pages after the first site merge. [Astro GitHub Pages guide](https://docs.astro.build/en/guides/deploy/github/) · [Pages environment rules](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments#deployment-branches-and-tags)

## Snapshot format

Schema 1 identifies the Actions run, attempt, source commit, methodology, and its seven scenario slots. A missing scenario uses `null`. A framework listed by the cohort without an evidence archive has status `missing`. The snapshot retains each available launch verdict, measured window, startup observation, and public evidence link. The temporary, audited Actions artifacts contain the full telemetry and replay inputs. The release preserves the selected summaries and their SHA-256 digests.

The publisher freezes the full policy, scores, and contributions in the snapshot. Qualification in `site/scoring.json` binds references to `target_fingerprint`, `methodology_sha256`, and `load_profiles`. It also sets `minimum_launches` and positive references for `workloads` and `startup`. Startup uses nanoseconds, CPU seconds, and accounted bytes. The exact intervals for the overall score require enough independent samples across workloads and startup. Snapshots remain unranked until qualification supplies those inputs. [Benchmark methodology](METHODOLOGY.md)

## Develop locally

Use the Node version in `.node-version` in this directory.

```sh
npm ci --ignore-scripts
npm test
npm run dev
```

By default the site shows the empty results state. Set `BENCHMARK_SNAPSHOTS` to an absolute path to a JSON array of snapshots to preview results. The site tests build the empty state and populated pages using synthetic evidence. They never start a benchmark.
