## Review across scenarios

Reviewer checklist. See [the contribution guide](https://github.com/SuppieRK/fair-benchmarks/blob/develop/CONTRIBUTING.md#review-across-scenarios) for the checks behind each item.

- [ ] The serving process and its workers start with the adapter, stop with it, and are included in resource accounting.
- [ ] Check that all seven routes are registered and adapter-owned setup finishes before health readiness. Review the fresh-launch probe evidence and trace setup order in source.
- [ ] The build and launch use approved inputs. The adapter starts without a benchmark-trained runtime image, compilation profile, or populated application cache.
- [ ] Runtime artifacts match approved releases or trusted rebuilds. Check for shadowed classes and unlisted native code.
- [ ] Changes in an upstream framework work for ordinary routes. Inspect any optimization that recognizes benchmark fixtures, routes, or types.
- [ ] The adapter and generator use the shared CPU and I/O scheduling settings.
- [ ] Concurrent responses keep their own buffers through write completion. Check both distinct catalog pages.
- [ ] JSON ingestion, webhooks, and WebSockets reject repeated member names even when the keys are separated or escaped.
- [ ] The run evidence accounts for offered work, completions, outstanding requests, and errors. Review all attempts, including aborted runs and retries.
