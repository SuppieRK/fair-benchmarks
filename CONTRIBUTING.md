# Contributing

Use this guide to add a Java framework to the shared HTTP benchmark. Start with the adapter files, implement the benchmark API, then run the dependency and conformance checks.

## Adding a framework

1. Create `java/<framework>/`, using a directory name that matches `[a-z][a-z0-9-]*`. The directory name is the ID passed to `--adapter`. The harness discovers the adapter by this path. [Example adapter](java/jooby/)
2. Add `pom.xml` under that directory. Inherit `bench.java:benchmark-parent:1` from `../pom.xml`, set `artifactId` to the adapter ID, and set `version` to the exact framework release. Declare the framework and the native server integration it needs. Reuse the parent's pins for shared dependencies and give each additional dependency an exact version. [Shared parent](java/pom.xml) · [Example POM](java/jooby/pom.xml)
3. Add `Main.java` with package `bench.adapter` and a `public static void main(String[] args)` entry point. Wire the routes below using the framework's native routing, multipart, file-serving, and WebSocket APIs. Use `Workloads` for the shared HTTP logic and `Rooms` for WebSocket membership and delivery. [Shared workload code](java/common/) · [Example entry point](java/jooby/Main.java)
4. In `approved_java_version`, add adapter-specific entries keyed as `<adapter>:<groupId>:<artifactId>` for the framework and its required transitives. Keep shared artifacts on the common compatible version and explain each new entry in the submission. The gate checks the resolved graph against the actual classpath and rejects unknown artifacts and unapproved versions. Use the shared Jackson 3 mapper and typed records. Other JSON engines such as Gson are disallowed even when unused. [Runtime policy](java/runtime-policy.sh)

### Server lifecycle

The local pilot binds to `127.0.0.1` on port `0`. After the server starts, write its assigned port followed by a newline to `BENCH_PORT_FILE`. Stay in the foreground and shut down on `SIGTERM`. The shared launcher owns the JDK and JVM flags. [Java launcher](java/adapter.sh) · [Lifecycle and readiness](harness/lifecycle.sh)

Leave framework and server performance settings at the defaults of the submitted version. Explicit settings are for the documented harness lifecycle and required workload behavior. Explain each explicit setting so maintainers can check it in source review.

| Environment variable | Adapter responsibility |
| --- | --- |
| `BENCH_PORT_FILE` | Report the actual listening port after startup. |
| `BENCH_UPLOAD_DIR` | Store accepted files here and preserve them across application restarts. |
| `BENCH_SPOOL_DIR` | Use this directory for the framework's multipart temporary files. |
| `BENCH_FIXTURE_DIR` | Read `catalog.json` and serve the fixture files from `files/`. |
| `BENCH_SIGNING_KEY_FILE` | Read the raw HMAC key bytes from this file. |

## Benchmark API

The harness sends HTTP/1.1 requests with identity encoding and offers no WebSocket compression. Include `Cache-Control: no-store` on HTTP application responses and omit `Content-Encoding`. Return UTF-8 JSON with `Content-Type: application/json` and map `Workloads.Rejection` to its HTTP status and exact `{"error":"<code>"}` body. Preserve repeated request parameters, form fields, and signature headers so validation can reject duplicates.

| Route | Required implementation and result |
| --- | --- |
| `GET /health` | Return `200`, `text/plain; charset=utf-8`, and the three bytes `ok\n` through the framework's normal routing. Repeat the same response on a reused connection. Return `404` for an unregistered health-like path. The harness probes `/health` and a fresh `/events` request for readiness. |
| `POST /events` | Require `application/json` and pass the body to `Workloads.ingest`. Decode eight typed events and return `200` with `accepted`, `clicks`, `durationMsTotal`, `idSum`, and `noteBytes` derived from that batch. |
| `POST /uploads` | Require `multipart/form-data`, one `documentId` text field, and one `file` part of type `application/octet-stream`. Parse with the native multipart API. Use `Workloads.documentId` and `Workloads.store` to hash and write the file, then return `201` with `id`, `bytes`, and `sha256`. Apply `MAX_FILE_BYTES` and `MAX_MULTIPART_BYTES`, and use the shared 64 KiB copy buffer. Reject duplicate IDs without replacing accepted bytes. Clean up incomplete uploads. |
| `GET /files/{name}` | Resolve the requested file with `Workloads.download` and send it through the native file API. Return `200`, `application/octet-stream`, the correct `Content-Length`, and the complete bytes. Return `404 file_not_found` for invalid or missing fixtures. |
| `GET /catalog` | Read `catalog.json` at startup with `Workloads.loadCatalog`. Pass the query multimap to `Workloads.page` for filtering by `category` and one-based `page` and `size`. Return `200` with `page`, `size`, `total`, and ID-ordered `items`. |
| `POST /webhooks` | Require `application/json` and pass the exact body bytes, the key, and all `X-Benchmark-Signature` values to `Workloads.webhook`. Verify HMAC-SHA-256 before decoding. Return `200` with `accepted` and `eventId` for a valid event, or `403 invalid_signature` for an invalid signature. |
| `GET /ws` | Upgrade with `101`. Connect native open, text, binary, and close callbacks to `Rooms`. A subscribe message acknowledges one room membership. An unsubscribed publisher gets an acknowledgment with the recipient count, and each subscriber in the requested room gets one message with the publish ID and payload. Pass complete text messages and have each send callback report actual write completion so `Rooms` can enforce its queue limit. |

Execute the specified work for each request. Loading immutable fixtures such as catalog records at startup is allowed. Reviewers reject precomputed responses, skipped processing, branches keyed to benchmark inputs, and changes to the controlled environment. The harness selects inputs, launch settings, and load profiles. Add shared fixture or assertion changes in `harness/` so every adapter is tested the same way. Use Bash for orchestration and ShellSpec for conformance.

### Healthcheck review

The fixed three-byte health body may be a constant. The framework's own route dispatch must still handle each request.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Serving a successful health response on an unregistered path, including a handler that matches all `/health` prefixes under benchmark headers. | **ShellSpec.** A fresh unregistered `/health-…` path sent with `Accept-Encoding: identity` must return `404`. |
| Bypassing framework routing for benchmark traffic, including a shortcut keyed to `Accept-Encoding`, client identity, or a known request shape. | **Source review.** Inspect connector, middleware, and route code. A shortcut that preserves the externally observable response can pass HTTP conformance. |
| Overriding framework or server performance settings, for example worker scheduling or thread-pool sizing. | **Source review.** Compare explicit adapter settings with the framework defaults and the documented lifecycle and workload requirements. |

## Verifying locally

Use Docker with Linux containers on Windows, macOS, or Linux. From the repository root, build the verifier, then replace `jooby` with your adapter directory. These commands are the same in PowerShell and Unix shells. Rebuild after editing the adapter because the image includes the current sources. [Verifier image](harness/verify.Dockerfile)

```bash
docker build --file harness/verify.Dockerfile --tag reliable-benchmarks-verify .
docker run --rm --init reliable-benchmarks-verify --adapter jooby
```

The image pins the Linux build environment on x86-64 and Arm64. The verifier resolves and checks runtime dependencies, compiles the adapter, prepares fresh fixtures, and checks health and typed JSON readiness. ShellSpec then checks [health routing on a reused connection and an unregistered path](harness/conformance/health_spec.sh) and [upload persistence across a restart](harness/conformance/upload_spec.sh). The verifier uses loopback inside the container and needs no host port or load generator. The full seven-scenario runner is paused.

To keep the logs, run through a named container and copy its results after it exits. Use a fresh container name if you already have one with the same name.

```bash
docker create --init --name reliable-benchmarks-check reliable-benchmarks-verify --adapter jooby
docker start --attach reliable-benchmarks-check
docker cp reliable-benchmarks-check:/workspace/benchmark-results/. ./benchmark-results
docker rm --volumes reliable-benchmarks-check
```

The verifier prints the run directory. Under `evidence/`, use `runtime-dependencies.json` to trace an unexpected transitive dependency and `runtime-artifacts.txt` to inspect approved artifacts and their JAR hashes. Check `dependency-resolution.log` for Maven resolution errors, `build.log` for compilation errors, and `shellspec/test.log` and `shellspec/adapter.log` for conformance or startup failures. Keep run output and lock files out of Git.

On Linux or WSL2 with the [pinned JDK and tools](README.md#check-dependencies-locally) and ShellSpec 0.28.1 installed, run the same verifier directly. Use `bench dependencies` for a dependency-only check. Repeat verification for every affected adapter when changing a shared pin.

```bash
export PILOT_JAVA_HOME=/path/to/jdk-27.0.1.1+4
bash bench verify --language java --adapter jooby
```

## Submission checklist

- Include `Main.java`, `pom.xml`, and any justified runtime policy changes. Describe the framework and version, language, runtime and version, server integration, and JSON codec. Reviewers verify these against the resolved build.
- Report the commands and results for dependency checks and conformance, including anything blocked by the current pilot. Use the same artifact and launch profile for conformance and measurement.
- Explain any framework-specific dependency or setting. Reviewers inspect the source and dependency graph alongside test results and document the rule and evidence for any rejection.
- For ranked results, require valid measurements for all seven scenarios under the same contract and profile. Compare scores within the same benchmark revision, machine profile, and workload settings.
