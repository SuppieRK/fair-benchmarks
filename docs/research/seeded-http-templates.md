# Bounded HTTP input generation

The closed-window JSON and upload clients stage 128 templates for each window seed. The seed derives from the comparison seed, scenario and phase name. Each connection traverses the templates in seed order with an eight-template offset per connection. Every complete block of eight on one connection contains two requests from each size band. A faster connection takes a longer prefix of the same stream. The timing of arrivals across concurrent connections depends on the receiver. [HTTP templates](../../harness/http_templates.py) · [Window driver](../../harness/peak.py)

JSON substitutes two event IDs and a duration at fixed decimal widths. The client checks the receipt using the values sent on that connection and sequence. Upload substitutes the same 12-character connection and sequence token into the document ID and the first 12 bytes of the file. The document includes the full phase seed. The shorter multipart boundary preserves the original framing-size distribution. After timing, both the runtime verifier and publisher hash the complete expected file. The varying identity in the first block makes each subsequent SHA-256 state depend on that request. A doubled-load probe retains the same two generator workers. [JSON driver](../../harness/workloads/json.lua) · [Upload driver](../../harness/workloads/upload.lua) · [Receipt replay](../../harness/receipt_replay.py)

wrk recommends formatting request strings in worker initialization for high-rate workloads and documents the throughput cost of per-request construction and response handling. Gatling's circular feeder illustrates ordered reuse of a finite input set. TechEmpower uses fixed inputs in its JSON serialization scenario while requiring a fresh serialization for every request. These examples support selecting a fixture strategy for the intended server work. Generator headroom depends on the actual driver, receiver and machine. [wrk scripting](https://github.com/wg/wrk/blob/master/SCRIPTING) · [wrk benchmarking tips](https://github.com/wg/wrk#benchmarking-tips) · [Gatling feeders](https://docs.gatling.io/concepts/session/feeders/#circular) · [TechEmpower JSON requirements](https://github.com/TechEmpower/FrameworkBenchmarks/wiki/Project-Information-Framework-Tests-Overview#json-serialization)

## Generator smoke measurement

The CI check runs the instrumented zrk with the production verification hooks against the frozen aiohttp receiver over loopback. It records a two-second run and a ten-second run at 16 connections, then a ten-second probe at 32 connections. It checks each credited response, verifies upload hashes on disk, and compares allocated and logical fixture bytes across arms. The report lists any existing generator-capacity flags. Deployment qualification uses the actual hosted runner, network and target. [CI capacity check](../../.github/scripts/check-http-generator.py)

With the original contract-4 recipe on a local Linux run on December 6, 2026, the two generator cores were logical CPUs 2 and 4 and the receiver used CPU 6. The ten-second windows produced the following values. CPU headroom uses the full-window upper bound for generator CPU share. RAM is the generator process peak RSS. Preparation measures the input builder and replay metadata. Scratch counts allocated input-file blocks and excludes receipts and target storage.

| Scenario | Connections | Verified requests/s | CPU headroom | Peak RAM (KiB) | Fixture scratch (bytes) | Preparation (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| JSON | 16 | 5,390.4 | 84.4% | 31,256 | 716,800 | 9.1 |
| JSON | 32 | 4,136.9 | 86.1% | 31,256 | 716,800 | 8.1 |
| Upload | 16 | 538.8 | 95.9% | 59,472 | 11,567,104 | 17.1 |
| Upload | 32 | 573.3 | 95.6% | 68,680 | 11,567,104 | 17.9 |

At 16 connections the two-second and ten-second runs admitted 10,958 and 53,920 JSON requests, and 910 and 5,404 uploads. Fixture storage was identical across both durations. The first upload preparation, including creation of the template pool, took 74.0 ms. Subsequent runs with the same seed reused its SHA prefix states. The Actions native-generator job retains its own report as the `http-generator-capacity` artifact.
