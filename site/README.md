# Benchmark results site

The Astro site builds static pages under `/fair-benchmarks/`. Every comparison and framework page is tied to one published benchmark attempt. The overview uses the newest complete snapshot when one is available. The archive keeps partial and failed snapshots visible.

## Run and publish

1. Promote the reviewed benchmark code to `main`. Dispatch **Benchmark** from `main` after the Java review and authorization. Each matrix entry generates traffic from GitHub Actions and writes a cohort manifest and evidence archives. Temporary Actions artifacts have seven-day retention.
2. Inspect the exact attempt's archives before making them public. Replay commands use `${BENCHMARK_HTTP_ORIGIN}` or `${BENCHMARK_WS_ORIGIN}` in place of the network origin. Check the entire archive, including the nested target archive and tool logs, for credentials and private infrastructure details. Publish only attempts whose archives are suitable for public disclosure.
3. Dispatch **Publish benchmark results** from `develop`. Enter the Benchmark run ID and attempt number and confirm the evidence review. Publication verifies that the attempt came from **Benchmark** on `main`, then checks cohort identities and archive SHA-256 digests. A failed attempt can be published with the available measurements and missing results marked.
4. The publication task creates the GitHub Release `benchmark-<run-id>-<attempt>`. It uploads `snapshot.json` and one archive for each scenario and adapter with evidence, then checks the uploaded asset digests before publishing the draft. The tag belongs to the default branch. The snapshot identifies the measured `main` commit and the publication workflow revision. If uploading fails, rerun publication for the same attempt to resume its draft. A published attempt can be redeployed without downloading the temporary artifacts again.
5. Publication calls the same Pages workflow used for site changes on `develop`. The build verifies the digests of the release snapshot and every linked archive using GitHub’s asset metadata. It builds the overview, run, framework, and comparison routes from the release snapshots. The archive files stay in Releases and are linked from the static pages.

To activate deployment after review, set **Settings → Pages → Build and deployment → Source** to **GitHub Actions**. In the `github-pages` environment, allow deployments from `develop`. Run **Benchmark results site** from `develop` if enabling Pages after the first site merge. [Astro GitHub Pages guide](https://docs.astro.build/en/guides/deploy/github/) · [Pages environment rules](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments#deployment-branches-and-tags)

## Snapshot format

Schema 1 identifies an immutable pair of Actions run ID and attempt, its source commit, and its seven scenario slots. A missing scenario uses `null`. A framework listed by the cohort without an evidence archive has status `missing`. The snapshot retains each available run verdict, measured window, startup observation, and source evidence link. Raw bundles preserve the full telemetry, replay inputs, and internal `SHA256SUMS`. Readers can compare the SHA-256 digest printed by the site with the downloaded archive before opening it.

The site computes an overall score when all seven scenarios for a framework are marked eligible and measured, and the snapshot has the qualified scoring policy for the measured revision. The profile remains unranked during preparation. Once qualification defines the references, record `site/scoring.json` with `version` set to `v1`, `revision`, `precision`, `startup_minimum`, `goodput` references by scenario, and `startup` references in nanoseconds, CPU seconds, and bytes under `readiness_elapsed_ns`, `cpu_seconds`, and `peak_memory_bytes`. The qualified run must provide the matching startup metrics.

## Develop locally

Use the Node version in `.node-version` in this directory.

```sh
npm ci --ignore-scripts
npm test
npm run dev
```

By default the site shows the empty results state. Set `BENCHMARK_SNAPSHOTS` to an absolute path to a JSON array of snapshots to preview results. The site tests build the empty state and populated pages using synthetic evidence. They never start a benchmark.
