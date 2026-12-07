# Contributing

Add the framework under its language directory and use that language's pinned runtime profile. The identifier `python/aiohttp-control` is reserved for the frozen workload control. A submission implements all seven scenarios. The [benchmark API](#benchmark-api) and [shared pytest-bdd checks](harness/conformance/) define the requests, responses, and edge cases for every adapter.

## Add a submission

1. Create `<language>/<adapter>/` under a supported language profile. Use a lowercase adapter ID matching `[a-z][a-z0-9-]*`. That directory name is the value of `--adapter`.
2. Add `metadata.yaml` in the submission directory. Include the public project URL as `website`, the source repository URL as `repository`, or both.
3. Follow the language profile's build and entry point conventions. Pin every direct and transitive dependency to an exact version and reuse shared pins. Justify changes to the resolved graph. Use the approved JSON codec and shared workload code. If the profile specifies a single JSON engine, the dependency graph must exclude other engines even when unused. [Java profile](harness/runtime.py) · [Python profile](harness/runtime.py)
4. Implement all seven scenarios with the framework's native APIs. Document setup in the root README and record integration exceptions and their ranking impact in this guide.

```yaml
website: https://example.org/framework
repository: https://github.com/example/framework
```

## Server lifecycle

Read `PORT` from the environment and bind to that port on `127.0.0.1`. Stay in the foreground and shut down on `SIGTERM`. The harness chooses the port before launch, records it in the evidence, and checks readiness over HTTP. The language profile controls the runtime version, dependencies, and launch settings. [Lifecycle and readiness](harness/lifecycle.py)

Before `GET /health` can return success, register all seven routes and finish the setup the adapter owns. Build the typed catalog index, read the signing key, and configure multipart handling, file serving, and WebSocket callbacks. Let the framework perform its default first-request initialization on the ordinary route. Request-specific work, such as opening a requested file or creating a WebSocket connection, belongs to the request.

Leave framework and server performance settings at the defaults of the submitted version. Explicit settings are for the documented harness lifecycle and required workload behavior. Explain each explicit setting so maintainers can check it in source review.

| Environment variable | Adapter responsibility |
| --- | --- |
| `PORT` | Listen on this TCP port on `127.0.0.1`. |
| `BENCH_UPLOAD_DIR` | Store accepted files here and preserve them across application restarts. |
| `BENCH_SPOOL_DIR` | Use this directory for the framework's multipart temporary files. |
| `BENCH_FIXTURE_DIR` | Read `catalog.json` and serve the read-only fixture files from `files/`. |
| `BENCH_SIGNING_KEY_FILE` | Read the raw HMAC key bytes from this file. |

## Benchmark API

### Rules for every route

- The harness uses HTTP/1.1 with identity encoding and offers no WebSocket compression. Send `Cache-Control: no-store` on HTTP application responses and omit `Content-Encoding`.
- Serve JSON as UTF-8 with `Content-Type: application/json`. For an HTTP rejection, return its specified status and exactly one JSON object in the form `{"error":"<code>"}`.
- Preserve repeated query parameters, form fields, and signature headers so validation can reject duplicates.
- Use the framework APIs a typical application would use. Do the specified work on every request. You may load immutable fixtures at startup. Precomputed responses, skipped processing, and alternate paths for benchmark traffic are grounds for rejection.

In Java, install the shared Jackson policy in the framework's HTTP codec and send response objects through that codec. Keep workload rules in the shared Java code and use `ReentrantLock` for explicit locking. Release the lock in a `finally` block.

### Healthcheck (`GET /health`)

- Through normal routing, return `200`, one `Content-Type: text/plain; charset=utf-8` field, and the three bytes `ok\n`.
- Use the framework's native text response API. In the Java profile, pass it the fixed `"ok\n"` string.
- On one connection, handle a request without `Accept`, one with `Accept: */*`, and one with a fresh unused query parameter and `Accept: text/plain`.
- Return `404` for unregistered paths. For an empty `POST`, `PUT`, `PATCH`, or `DELETE` to `/health`, return the framework's `404` or `405`. An unimplemented `PUT`, `PATCH`, or `DELETE` may return `501`.

### JSON ingestion (`POST /events`)

- Require `application/json` and enforce the 128 KiB raw body limit while collecting the entire body.
- Reject a leading UTF-8 byte order mark with `400 invalid_batch`.
- Decode all eight events into the shared typed model. Validate each event and compute the receipt from the decoded values.
- Serialize the receipt through the configured JSON response API.

### Multipart upload (`POST /uploads`)

- Require `multipart/form-data`. Use the native parser and accept one `documentId` text field and one `file` part of type `application/octet-stream`, in either order. Require exactly one Content-Disposition field on each part. The shared upload verifier sends conflicting fields in both orders and repeated identical fields. It expects `400 invalid_upload` and an unchanged directory. Reject a missing or empty boundary parameter and an unterminated quoted boundary with the same error. Accept a delimiter line with space or tab transport padding, including across chunks. [RFC 7578 §4.2](https://www.rfc-editor.org/rfc/rfc7578#section-4.2) · [RFC 2046 §5.1.1](https://www.rfc-editor.org/rfc/rfc2046#section-5.1.1)
- Shoostr exposes parsed form fields without the text parts’ header list. Its upload route checks Jetty’s cached parts after native form parsing. Its UTF-8 field decoder rejects US-ASCII, so the handler reads that explicitly declared text field from the same parsed parts. The shared suite verifies both charset labels, `US-ASCII` and `ASCII`. Any URL the framework routes to this handler must return the same receipt and store the same bytes. The verifier probes a trailing slash and an unreserved percent-encoded letter, allows the router’s ordinary rejection or redirect, and checks uploads on each accepted path. A missing field name or a name parameter without a value must return `400 invalid_upload` and leave the directory unchanged.
- Reject a missing or incorrect file-part media type with `400 invalid_upload` and leave the upload directory unchanged. The shared upload suite also rejects two incorrect file-part media types in one part. Measured files always carry one Content-Type field. Conflicting declarations that include a valid type depend on the native multipart parser and fall outside the workload.
- Consume the complete HTTP body. Limit the file to 16 MiB and the body to 16 MiB + 16 KiB.
- Hash and write the file in one pass with a 64 KiB buffer. Close and publish it before returning `201` with `id`, `bytes`, and `sha256`.
- Reject duplicate IDs with `409 document_exists` and preserve the accepted file across restarts. Compare the original multipart names, including leading path separators. The shared upload verifier sends `/file`, `/documentId`, and `/sample.bin` and checks for a 400 response and an unchanged directory.
- Stage uploads on the same filesystem and publish the closed file atomically without replacing an existing ID. The verifier sends concurrent submissions for one ID. It also interrupts the shared Java storage writer after its first 64 KiB and retries that ID through the HTTP server. The untimed verifier also kills each actual server with a partial upload in its spool. On the next launch the harness recreates the private spool and preserves acknowledged uploads.

### File download (`GET /files/{name}`)

- Resolve the current regular file in the corpus and send it through the framework's native file API.
- Return `200`, `application/octet-stream`, the exact `Content-Length`, and the complete bytes.
- Return `404 file_not_found` for invalid names, missing fixtures, directories, and symbolic links.

### Catalog pagination (`GET /catalog`)

- At startup, index the typed records in `catalog.json` by category and sort each category by ascending ID.
- Look up the requested category and apply the one-based `page` and requested `size`.
- Return `200` with `page`, `size`, the full category `total`, and the selected `items` in ID order.

### Signed webhook (`POST /webhooks`)

- Require `application/json`, at most 32 KiB of raw body data, and exactly one `X-Benchmark-Signature` containing `sha256=` followed by 64 lowercase hex digits.
- Verify HMAC-SHA-256 over the exact body bytes and compare decoded digests in constant time. Decode and validate the typed event after authentication.
- A correctly signed body with a leading UTF-8 byte order mark returns `400 invalid_event`. A signature computed without the mark returns `403 invalid_signature` when the request includes it.
- Return `200` with `accepted` and `eventId` for a valid event. Return `403 invalid_signature` for failed authentication.

### WebSocket rooms (`GET /ws`)

- Upgrade with `101` without negotiating a subprotocol or compression. Handle complete text messages, binary data, and close events through the native callbacks.
- The opening handshake must return the WebSocket Upgrade header and an Upgrade token in Connection. During a quiet window the client permits Ping and Pong frames and replies to Ping. Application messages and connection closure fail the quiet check. [RFC 6455](https://www.rfc-editor.org/rfc/rfc6455.html#section-4.1)
- Accept payloads of up to 16,384 decoded printable ASCII characters from U+0020 through U+007E. The shared payload-limits check verifies exact delivery at that length, rejects a payload one character longer, and rejects DEL (U+007F) at the valid length. The 32 KiB inbound limit applies to client messages. The verifier compares decoded deliveries, accepts JSON escapes and fragmentation, and bounds the complete serialized response at 128 KiB.
- Acknowledge one room membership per subscriber. For an unsubscribed publisher, take a snapshot of the selected room, send one message with the publish ID and payload to each member, and acknowledge the recipient count.
- Use actual write completion to count outstanding messages. Include the in-progress write in the 64-message limit per subscriber. Close a subscriber with `1013` when its queue cannot accept another message and continue serving the other members.

The harness controls input generation, launch settings, and load profiles. Put shared fixtures and checks in `harness/`. Use Python for orchestration and pytest-bdd for conformance. Maintainers review changes to the runner, fixtures, scoring, and dependency policy separately from submission code. If a native API would change the work being measured, propose a profile change for the whole cohort and include evidence.

See [REVIEW.md](REVIEW.md) for how maintainers check the workload rules, inspect evidence, and replay a submission.

## Integration exceptions

- **Jooby WebSockets.** Jooby 4.6.0 uses the same callback for text and binary data. The adapter registers Jetty's upgrade handler on the Jooby server so it can distinguish the two and close binary messages with code `1003`. The current policy accepts this integration for ranking. Any adapter whose native callback loses the opcode may use its bundled connector for this purpose, subject to the same route, queue, fan-out and close checks. The verifier sends identical publish bytes as text and binary, expecting an acknowledgement and a `1003` close respectively. Each historical result retains its recorded exclusions.
- **WebFlux multipart padding.** Spring Framework 7.1.0’s multipart reader has no transport-padding setting. The adapter scans each incoming buffer to normalize padded delimiters before native parsing. The upload measurement includes this additional scan even when the generated request has ordinary delimiters. Its individual throughput cost has not been measured. [Spring multipart reader](https://github.com/spring-projects/spring-framework/blob/v7.1.0/spring-web/src/main/java/org/springframework/http/codec/multipart/DefaultPartHttpMessageReader.java)
- **Jooby multipart headers.** Jooby's form API discards the original disposition headers. The upload route reads the same Jetty multipart parser with Jooby's buffer, spool and request-limit settings, then checks the disposition on both parts before storing the file.
- **Linux native libraries.** The verifier resolves executable mappings to their canonical paths. The system-name allowlist applies under `/lib`, `/lib64`, `/usr/lib` and `/usr/lib64`, including multiarch directories. It covers the system loader and standard dependencies such as `libutil.so.1`. The runtime and approved coverage extension have their own checks.
- **Jooby downloads.** For a zero-byte fixture, the adapter resolves the file and sends an explicit empty response because the native file sender uses chunked framing for that case. The nonempty measured files use Jooby's native file API. [Jooby adapter](java/jooby/src/main/java/bench/adapter/Main.java)

## Verifying locally

From the repository root, run the verifier with Docker Compose in Linux container mode. The same command works in Windows, macOS, and Linux terminals.

```sh
docker compose run --build --rm java --adapter javalin --all
```

Replace `java` and `javalin` with the submission's language and adapter directory names. The verifier checks the pinned dependencies and builds once. It probes all seven routes on a fresh instance and runs the scenario checks one at a time on that instance. Upload runs last and restarts the server to check that files survive. A setup failure stops the suite. The command exits nonzero if any check fails.

The command prints a host path under `benchmark-results/` containing the logs and probe evidence. The full suite writes `evidence/conformance/results.xml`. Docker includes the test report and retains stored upload files on failures. Keep generated evidence and lock files out of Git.

Replace `--all` with `--startup` for just the fresh-launch check, or use `--scenario upload` to rerun an individual scenario. A single-scenario run exercises the chosen workload. The full suite checks all seven routes again after the upload restart and includes that outcome in its JUnit report. Full and download-only verification run the download syscall audit on a separate instance. If a local installation lacks strace, the verifier prints `download audit skipped`.

On measured targets using contract 6, the control and first candidate launch each retain a private JUnit report for the full check and another for the traced downloads. Publication checks both against the launch, bundle and case list at the measured revision. The audit report identifies its five file-read observations by SHA-256. Changes to the shared suite must update [the case list](harness/conformance/cases.txt) to match the pytest collection. The Python suite skips the two Java storage checks.

On Linux or WSL2 with the [pinned tools](README.md#use-the-native-harness) installed, run the same suite with `python -m harness verify --all --language java --adapter javalin`.

## Branches and CI

Open contribution PRs against `develop`. PR conformance runs the fresh-launch check and all seven scenario suites for each changed adapter. Changes to language-wide inputs check that language's adapters. Changes to the shared harness check every adapter. Documentation-only PRs skip adapter checks. Each selected adapter runs in its own job, with up to eight jobs running concurrently. Pushes to `develop` and `main` and manual Conformance runs check every adapter.

CI uses `python -m harness verify --ci` to validate dependencies and workload behavior. Each adapter job has a two-minute timeout. The main suite runs without tracing and checks all seven routes again after the upload restart. A separate instance runs only the download feature under the pinned strace binary. The job fails if strace is unavailable. Failed jobs upload adapter and build logs. Timed runs collect their own benchmark evidence.

The Docker verifier jobs run the contributor command for Javalin and aiohttp. Changes to `compose.yaml` trigger verification for both languages.

Adapter verification starts after adapter selection. The required `Harness checks` job runs in parallel and checks Ruff lint and formatting. To run those checks locally, install `requirements-lint.txt`, then run `python -m ruff check harness .github python` and `python -m ruff format --check harness .github python`.

Promote verified changes from `develop` to `main` before running benchmarks. Dependabot groups version updates and opens its PRs against `develop`. When a Maven update changes the approved runtime graph, update the Java dependency policy in the same PR.

All Java CI jobs use JaCoCo to check that conformance exercises the shared workload methods. SonarQube Cloud runs after the harness and adapter checks on same-repository PRs, pushes to `develop`, and manual runs. PRs report coverage for the adapters selected by the diff. Develop and manual runs report coverage for the full cohort. Fork and Dependabot PRs run enforcement checks and skip the Sonar coverage export and scan.

## Submission checklist

- Include the submission source and its `metadata.yaml` with a website or repository URL. Describe the framework and version, language, runtime and version, server integration, and JSON codec. Justify dependency policy changes against the resolved build.
- Report the dependency check, fresh-launch check, and conformance commands and results for all seven scenarios. Include any blockers. Use the same artifact and launch profile for conformance and measurement.
- For Python submissions, pass Ruff lint and formatting checks.
- Keep submission files to `metadata.yaml`, the language manifest, and source. Java source goes under `src/main/java/bench/adapter/` with `Main.java` as the entry point. Use the `bench.adapter` package or a subpackage in every adapter source file. Python source goes in `app.py`. Use a simple `website: URL` or `repository: URL` line in the metadata.
- In an adapter POM, inherit the shared parent and declare exact release dependencies and exclusions. Put changes to plugins, repositories, and other build settings in the shared build for separate review.
- Read the harness settings directly by name. The adapter may read `PORT`, `BENCH_FIXTURE_DIR`, `BENCH_SIGNING_KEY_FILE`, `BENCH_UPLOAD_DIR`, and `BENCH_SPOOL_DIR`. It runs with a fixed locale, time zone and search path, and a harness-owned home directory and temp directory. Keep the home directory empty at shutdown and leave the signing key and fixtures untouched.
- Identify each Java adapter’s measured framework by its resolved Maven coordinate in the `frameworks` map. For Java dependency updates, pin each approved JAR's SHA-256 in `java/runtime-policy.json`. For Python, include the approved Linux wheel SHA-256 hashes after each version in `requirements.txt`.
- Explain any framework-specific dependency or setting. Reviewers inspect the source and dependency graph alongside test results and document the rule and evidence for any rejection.
- For ranked results, require valid measurements for all seven scenarios under the same contract and profile. Compare scores within the same benchmark revision, machine profile, and workload settings.
