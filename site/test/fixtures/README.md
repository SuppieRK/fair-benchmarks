# Historical snapshot fixtures

These are synthetic snapshots from the publication code at the listed revisions. Each uses a distinct fixture run ID so one Astro build can render all eight. Keep the JSON files frozen when the current publisher changes. Add a fixture when a new schema or methodology ships.

| Schema | Methodology | Publisher revision | Evidence exercised |
| --- | --- | --- | --- |
| 1 | 1 | `7fc17df` | Multi-adapter run with missing evidence for one adapter |
| 2 | 1 | `15fdb68` | First per-server publication with build identity |
| 2 | 2 | `4b2efa7` | Before and after workload control results |
| 2 | 3 | `fc6a39e` | Network-limited JSON window |
| 2 | 4 | `7ff6e14` | Bidirectional traffic estimates |
| 2 | 5 | `baea445` | Required target CPU share and an RTT-limited window |
| 2 | 6 | `f31fad1` | Warmed double-concurrency probe |
| 2 | 7 | `186a609` | Partial cycle with the shared control and one candidate launch |

The additional qualified methodology 2 snapshot uses the passing inputs from `test_versioned_score_uses_same_harness_runner_and_path_bounds` at `4b2efa7`. Its comparison ID, score, contributions, and bounds come from that revision's scoring code. The run and server identity fields come from the methodology 2 publication fixture, with a separate run ID and successful completion status. The rendered leaderboard must place Javalin first with 50.50 points and a 50.5–50.5 interval.

Run `npm test` in `site` to validate and render these fixtures offline after installing dependencies. For pull requests, the site job also fetches the published index and immutable release assets with read-only access and builds the catalog with the proposed code.
