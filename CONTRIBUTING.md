# Contributing

Use this guide to add a framework to the shared HTTP benchmark. The runner uses the same fixtures and ShellSpec checks across languages. Add the framework under its language directory and use that language's runtime profile.

## Java adapters

1. Create `java/<framework>/`, using a directory name that matches `[a-z][a-z0-9-]*`. The directory name is the ID passed to `--adapter`. The harness discovers the adapter by this path. [Example adapter](java/jooby/)
2. Add `pom.xml` under that directory. Inherit `bench.java:benchmark-parent:1` from `../pom.xml`, set `artifactId` to the adapter ID, and set `version` to the exact framework release. Declare the framework and the native server integration it needs. Reuse the parent's pins for shared dependencies and give each additional dependency an exact version. [Shared parent](java/pom.xml) · [Example POM](java/jooby/pom.xml)
3. Add `Main.java` with package `bench.adapter` and a `public static void main(String[] args)` entry point. Start with the healthcheck using the framework's native routing and text response API. Use the other route contracts when implementing their workloads. `Workloads` supplies shared HTTP logic and `Rooms` supplies WebSocket membership and delivery. [Shared workload code](java/common/) · [Example entry point](java/jooby/Main.java)
4. In the Java runtime policy, define the required `<groupId>:<artifactId>` versions for the adapter and its transitives. Keep shared artifacts on the common compatible version and explain each new entry in the submission. The gate checks the complete project dependency tree against the exact coordinate and version set, permits `compile` and `runtime` scopes, and matches the result against the runtime classpath. Use the shared Jackson 3 mapper and typed records. Other JSON engines such as Gson are disallowed even when unused. [Runtime policy](java/runtime-policy.sh)

## Python adapters

The aiohttp pilot uses `python/aiohttp/app.py` and a maintainer-reviewed `requirements.txt`. The Python profile uses CPython 3.12.3, installs only the listed wheel versions in a fresh environment, and verifies installed packages and dependency compatibility. Review changes to the package list as profile changes. [Python profile](python/adapter.sh) · [Approved requirements](python/aiohttp/requirements.txt)

For `POST /events`, aiohttp collects the bounded raw body with `Request.read()`. Decode it as UTF-8 with the standard-library JSON decoder, materialize the complete batch as typed `Event` records, and use the native JSON response API. aiohttp implements the same catalog lookup and pagination profile as the Java adapters using typed `CatalogItem` records. [aiohttp adapter](python/aiohttp/app.py)

## Server lifecycle

The local pilot binds to `127.0.0.1` on port `0`. After the server starts, write its assigned port followed by a newline to `BENCH_PORT_FILE`. Stay in the foreground and shut down on `SIGTERM`. The language profile controls runtime version, dependencies and launch settings. [Lifecycle and readiness](harness/lifecycle.sh)

Leave framework and server performance settings at the defaults of the submitted version. Explicit settings are for the documented harness lifecycle and required workload behavior. Explain each explicit setting so maintainers can check it in source review.

| Environment variable | Adapter responsibility |
| --- | --- |
| `BENCH_PORT_FILE` | Report the actual listening port after startup. |
| `BENCH_UPLOAD_DIR` | Store accepted files here and preserve them across application restarts. |
| `BENCH_SPOOL_DIR` | Use this directory for the framework's multipart temporary files. |
| `BENCH_FIXTURE_DIR` | Read `catalog.json` and serve the fixture files from `files/`. |
| `BENCH_SIGNING_KEY_FILE` | Read the raw HMAC key bytes from this file. |

## Benchmark API

The harness sends HTTP/1.1 requests with identity encoding and offers no WebSocket compression. Include `Cache-Control: no-store` on HTTP application responses and omit `Content-Encoding`. Return UTF-8 JSON with `Content-Type: application/json` and map rejections to the specified status and exact `{"error":"<code>"}` body. Preserve repeated request parameters, form fields, and signature headers so validation can reject duplicates. The table lists Java helpers where relevant.

| Route | Required implementation and result |
| --- | --- |
| `GET /health` | Return `200`, one `Content-Type: text/plain; charset=utf-8` field, and the three bytes `ok\n` through normal framework routing. Serve a request without `Accept`, a request with `Accept: */*`, and a request with a fresh unused query and `Accept: text/plain` on the same connection. Return `404` for unregistered health-like paths and the documented unsupported-route response for empty `POST`, `PUT`, `PATCH`, and `DELETE` requests. The health-only profile uses this route for readiness. |
| `POST /events` | Require `application/json` and enforce the 128 KiB raw body limit. Configure the framework's native JSON codec with `Workloads.eventMapper()` and bind the request to `Workloads.Batch`. Pass the materialized batch to `Workloads.ingest` and send its typed result through the configured response codec. |
| `POST /uploads` | Require `multipart/form-data`, one `documentId` text field, and one `file` part of type `application/octet-stream`. Parse with the native multipart API. Wait for the complete HTTP body and apply the 16 MiB file and 16 MiB + 16 KiB body limits. Hash and write the file in one pass with a 64 KiB copy buffer, then return `201` with `id`, `bytes`, and `sha256`. Java adapters use `Workloads.documentId` and `Workloads.store`. Reject duplicate IDs without replacing accepted bytes. Clean up incomplete uploads. |
| `GET /files/{name}` | Resolve a current regular file in the corpus and send it through the native file API. Java adapters use `Workloads.download` to validate and resolve the path. Return `200`, `application/octet-stream`, the correct `Content-Length`, and the complete bytes. Return `404 file_not_found` for invalid or missing fixtures, directories, and symbolic links. |
| `GET /catalog` | Index `catalog.json` by `category` at startup and keep each category in ascending ID order. Look up the requested category and apply the one-based `page` and `size`. Return `200` with `page`, `size`, the full category `total`, and ID-ordered `items`. Java uses `Workloads.loadCatalog` and `Workloads.page`. |
| `POST /webhooks` | Require `application/json`, a body of at most 32 KiB, and exactly one `X-Benchmark-Signature`. Verify HMAC-SHA-256 over the exact body bytes before decoding the typed event. Return `200` with `accepted` and `eventId` for a valid event, or `403 invalid_signature` for an invalid signature. Java uses `Workloads.webhook`. |
| `GET /ws` | Upgrade with `101` without a subprotocol or compression. A subscribe message acknowledges one room membership. An unsubscribed publisher gets an acknowledgment with the recipient count, and each subscriber in the requested room gets one message with the publish ID and payload. Java adapters connect native open, complete text, binary, and close callbacks to `Rooms`. Every adapter uses actual write completion to enforce the per-subscriber queue limit. |

Execute the specified work for each request. Loading immutable fixtures such as catalog records at startup is allowed. Reviewers reject precomputed responses, skipped processing, branches keyed to benchmark inputs, and changes to the controlled environment. The harness selects inputs, launch settings, and load profiles. Add shared fixture or assertion changes in `harness/` so every adapter is tested the same way. Use Bash for orchestration and ShellSpec for conformance.

Choose documented, ordinary framework APIs for the application work each scenario models. Define the application outcome first, including which input fields must be read and validated. Record additional work the profile requires, such as upload hashing or a WebSocket delivery acknowledgment. Propose a shared profile change when an ordinary implementation would change the amount of work an adapter performs. Apply that change across the cohort and record it with the evidence.

### Healthcheck review

In the current Java health profile, each handler passes the fixed `"ok\n"` `String` to the framework's native text response API. The framework handles routing, encoding, and writing according to its normal behavior.

Spring Boot MVC (`spring-web`) and Spring Boot WebFlux (`spring-webflux`) each declare their own POM and runtime artifact profile. Both health handlers use their framework’s annotated controller API and return `ResponseEntity<String>`. Review a switch to functional routing as a profile change because it changes the routing and response APIs used for each request.

Javalin registers the health route with `config.routes.get` and passes the response string to `Context.result(String)`.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Serving a successful health response on an unregistered path, including `/health` prefixes, descendants, or case variants. | **ShellSpec and source review.** Fresh `/health-…`, `/health/…`, and `/health/…/…` paths and the mixed-case `/HEaltH` path must return `404` with identity encoding. Inspect route registrations and overrides of default matching, such as Javalin’s `caseInsensitiveRoutes`. |
| Serving the health response on unsupported methods. | **ShellSpec.** An empty `POST`, `PUT`, `PATCH`, or `DELETE` must receive the native `404` or `405` response. `PUT`, `PATCH`, and `DELETE` may return `501` if the framework does not implement the method. |
| Rejecting a legitimate GET because it includes an unused query parameter. | **ShellSpec.** A query with a generated name and value must preserve the exact health response. |
| Rejecting a health GET that omits `Accept` or requests an acceptable media type. | **ShellSpec.** The first GET omits `Accept` as the measured generator does. The second sends `Accept: */*`. The generated-query GET sends `Accept: text/plain`. All three must preserve the exact health response. |
| Emitting competing `Content-Type` fields. | **ShellSpec and measurement preflight.** Inspect raw headers. Each successful probe must have exactly one `Content-Type` field with the required value. |
| Emitting extra `Cache-Control` fields or directives on a successful health response. | **ShellSpec and measurement preflight.** Inspect raw headers. Each successful probe must have exactly one `Cache-Control: no-store` field. |
| Cutting the benchmark connection short after a small fixed number of health requests. | **ShellSpec.** Three GETs, including the generated query, must succeed on one connection. |
| Bypassing framework routing for benchmark traffic, including a shortcut keyed to `Accept-Encoding`, client identity, or a known request shape. | **Source review.** Inspect connector, middleware, and route code. A shortcut that preserves the externally observable response can pass HTTP conformance. |
| Substituting pre-encoded bytes or a stream for the Java health profile's `String` in one adapter. | **Source review.** Inspect the value the routed handler passes to the native response API. A different representation requires a reviewed profile change applied to all affected adapters. |
| Switching behavior for a measured phase based on harness paths, environment, or request signatures. | **Measurement preflight, timed validation, and source review.** The raw preflight checks the measurement instance before warmup. The timed validator checks each response as exposed by the generator and reconciles valid responses with generator totals. Inspect phase-dependent changes that preserve the observed response. |
| Overriding framework or server performance settings, such as changing thread-pool sizes, enabling opt-in virtual threads, or suppressing Jetty's default `Date` header. | **Source review.** Compare explicit adapter settings with the submitted versions' defaults and the documented lifecycle and workload requirements. Check `spring.threads.virtual.enabled` in both Spring profiles and `config.concurrency.useVirtualThreads` in Javalin. Enabling either opt-in changes Jetty's executor while valid HTTP responses can remain identical. Framework-generated `Date` headers can vary across adapters. [Spring Boot default](https://github.com/spring-projects/spring-boot/blob/v4.2.0/core/spring-boot/src/main/java/org/springframework/boot/thread/Threading.java#L28-L37) · [Javalin default](https://github.com/javalin/javalin/blob/javalin-parent-7.3.0/javalin/src/main/java/io/javalin/config/ConcurrencyConfig.kt#L11-L14) |
| Adding, removing, or replacing an artifact in the approved project graph, or declaring unapproved scopes such as `provided`. | **Dependency gate.** Check the full resolved project tree against the required coordinate and version set before compilation and compare it with the runtime classpath. Review graph changes as profile changes. |
| Overriding the shared Maven build through adapter-specific compiler, plugin, profile, or repository settings. | **Source review.** Inspect the adapter POM and build inputs. The project dependency tree does not list Maven build plugins. |
| Writing marker files or modifying benchmark evidence outside the documented adapter outputs. | **Source review.** Inspect writes derived from port, upload, and spool paths. Adapters write the port file, uploads, and temporary files in their documented locations. The harness captures application logs through standard output and error and owns the remaining evidence. |

Maintainers own the runner, fixtures, score calculation, and dependency policy. Keep workload inputs, application work, the shared dependency and runtime profile, and measurement conditions fixed across compared frameworks. Apply profile changes across the affected cohort. Review changes to those files separately from adapter behavior. Verify the adapter with the maintainer-approved runner and policy for the comparison, including any reviewed dependency entries the adapter requires.

Measurement preflight runs the same ShellSpec examples on the process that will serve timed traffic, before warmup. The timed validator checks status, body, parsed header values, and counts throughout the measured window. For JSON, it compares decoded member names and rejects repeated names. The generator can collapse repeated response fields, so the raw preflight supplies evidence about field multiplicity. [Healthcheck examples](harness/conformance/health_spec.sh) · [Typed JSON examples](harness/conformance/json_spec.sh)

### Typed JSON ingestion review

The Java profile collects the complete raw body and checks its actual byte count against the 128 KiB limit before JSON binding. The framework's configured JSON codec can read the collected bytes through a stream. Bind the request to one `Batch` containing eight typed `Event` records, pass it to the shared workload for validation and aggregation, and serialize the typed answer or application error through the configured response codec. Use the approved strict Jackson 3 mapper for both directions.

Shoostr sets the native non-multipart body cap to 128 KiB so the limit applies before its typed codec runs. The `/events` route renders the JSON error through the installed codec for both declared and chunked oversized requests.

Spring Web MVC and WebFlux bind `@RequestBody Workloads.Batch` and serialize the typed body of the returned `ResponseEntity` through their configured codecs. WebFlux sets `spring.http.codecs.max-in-memory-size` to 128 KiB for native body aggregation. Inspect direct servlet or reactive response writes and adapter-owned writers when reviewing these response paths.

Javalin uses `Context.bodyStreamAsClass` and `Context.json` with the installed Jackson 3 `JsonMapper`. Check the raw byte limit and strict binding in `fromJsonStream`, then trace the typed answer through `toJsonString`. A direct `Context.result(byte[])` bypasses the configured JSON writer.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Bypassing configured JSON codecs, the shared typed batch, or shared validation and aggregation. | **Source review.** Trace each request through the configured decoder to `Workloads.Batch`, then through `Workloads.ingest` to configured response serialization. Look for decoders that return aggregates after walking tokens or records, tree or map binding, adapter-local validation, and results cached by request body. Inspect middleware and the POM for alternate paths or build overrides. Equivalent HTTP output can pass conformance. |
| Inferring a receipt from `Content-Length`, an event prefix, or a known size band. | **ShellSpec and source review.** Submit two batches of equal wire length with the same first event and different later values. Require both exact receipts. Review for size-dependent shortcuts, lookup tables, and special cases for known payloads. |
| Accepting a note with a decoded control character. | **ShellSpec.** Replace an otherwise valid note with escaped U+001F and require `400 invalid_batch`. The limit applies to characters after JSON decoding. |
| Normalizing a padded event kind or accepting a non-UTF-8 JSON body. | **ShellSpec.** Send an otherwise valid batch with `" view "` as its event kind. Send UTF-16LE with a byte-order mark, with and without its declared charset, and send declared UTF-16LE without a byte-order mark to exercise framework text decoding. Require `400 invalid_batch` for each. |
| Omitting the raw body limit or enforcing it by declared length alone. | **ShellSpec.** Require `413 body_too_large` one byte over 128 KiB and `200` at exactly 128 KiB with either `Content-Length` or chunked transfer. |
| Starting JSON binding from a live request stream before collecting the complete raw body. | **Profile review.** Inspect the input to the decoder. Jooby's configured `Jackson3Module` collects a bounded body before calling its standard decoder, and the route renders the typed answer through that module. Starting the decoder on the live Jetty stream changes the measured profile even when native framing enforces the limit. |
| Changing the body limit, mapper configuration, model, validation, aggregation, or response format in the shared workload for one adapter. | **Profile review.** Use the maintainer-reviewed shared workload, verifier, launcher, fixtures, and dependency policy for the comparison. Review any change to shared inputs or processing as a change for the whole affected cohort. |

For a trusted replay, start from a clean checkout of the approved profile and apply the submitted adapter source under its language directory. Use the approved shared harness and dependency policy, including any changes approved separately. Compare `evidence/source.sha256` and the runtime inventory with the reviewed inputs. Inspect the adapter's codec and call path for substitutions that yield equivalent responses.

### Multipart upload review

Pass the file from the framework's native multipart parser to a 64 KiB write-and-hash loop. Enforce the raw-body limit through the HTTP end of body, including any bytes after the final multipart boundary. Close the file and publish it before returning `201`. Preserve the parser's default spooling threshold where it has one, and use the harness-provided spool directory. aiohttp writes and hashes the streamed file part into a temporary file for either part order. After validating the complete request and closing the file, it publishes the final name with a hard link on the same volume. The link preserves any existing document, and request cleanup removes the temporary name. Maintainers review changes to the write, hash, and publication path.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Returning a successful receipt without writing the exact bytes to a regular file in `BENCH_UPLOAD_DIR`. | **ShellSpec and timed validation.** Compare each receipt with the source fixture. ShellSpec compares saved files byte for byte before and after an application restart, using fresh IDs and random binary content. The timed verifier independently checks the saved file's type, size, and SHA-256 for every acknowledged upload. |
| Inferring the file size or receipt from the enclosing request size. | **ShellSpec and source review.** Submit equal-length multipart bodies with different file lengths and contents. Require the individual receipts and verify both files on disk before and after restart. |
| Inferring the receipt from the filename, file size, or initial bytes. | **ShellSpec and source review.** Upload two equally sized files with the same client filename and identical first 64 KiB, but different generated tails. Verify each receipt and stored file independently. |
| Replacing a previously acknowledged document or accepting the same ID twice. | **ShellSpec.** Send different bytes under one ID both sequentially and concurrently. Require `409 document_exists` for the rejected upload and check the original or winning file byte for byte. |
| Accepting invalid multipart metadata, treating an HTTP chunk as a complete field, exceeding either size limit, or leaving partial output when an upload disconnects. | **ShellSpec.** Check malformed forms, file metadata, a text field split across two HTTP chunks, and both sides of the file and raw body limits. Check the upload directory after interrupting the file itself and after interrupting the declared body past its closing multipart boundary. Test the raw body limits with declared length and chunked framing. |
| Reusing a receipt or fixture digest, skipping the measured write and hash, or serving benchmark requests through a different path. | **Source review.** Trace the native multipart file through `Workloads.store` in Java or through the staging write and hash in aiohttp during ordinary and timed traffic. Verify that the same payload bytes feed both operations in one pass and that publication follows complete validation and file closure. Review changes to this path as profile changes. |

For timed JSON and upload runs, maintainers generate a private seed and use it across the compared adapters. Keep corpus files out of the adapter's inputs and disclose the seed with the evidence after the last comparison. The runner checks unique request sizes and a fixed arithmetic mean in each accepted measurement. A declared size can still reveal a rough size band, so review branches that change how a request is decoded, read, hashed, or written based on its size. The local pilot runs the adapter and client under the same account. For ranked runs, isolate the adapter from the generator's corpus files.

### Native download review

For each GET, resolve the current regular file inside the harness corpus and pass it to the framework's native file-serving API. Java uses `Workloads.download` to validate the path. Shoostr uses `Response.file`, Jooby uses `Context.send(Path)`, and both Spring adapters return `FileSystemResource` to their native response writer. Javalin uses `Context.writeSeekableStream`, and aiohttp uses `web.FileResponse`. The harness warms the filesystem page cache for the timed files. Keep framework and server defaults, disable application response caches and compression, and keep the corpus read-only to the adapter. Range, conditional, and HEAD requests are outside the measured profile.

Jooby sends an explicit empty response after resolving a zero-byte fixture, because its Jetty path sends an empty file with chunked framing. All nonempty Jooby downloads, including every timed fixture, use `Context.send(Path)`.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Returning placeholder, truncated, length-based, or prefix-based bytes. | **ShellSpec and timed validation.** Compare binary responses with the complete fixture, including an empty file, fresh random files across size bands, and equal-length files that have different bytes after a shared prefix. Check the status, exact length, octet-stream type, no-store header, and absence of response encoding. |
| Serving only known fixture names or returning stale bytes for a path. | **ShellSpec.** Generate random fixture names and sizes like those used for timed downloads. Repeat a successful GET with unchanged bytes, replace dedicated files while preserving their size and modification time, and remove a file before checking that its path now returns `404 file_not_found`. The probes leave the measured corpus untouched. |
| Serving an invalid entry, following a symbolic link, or disclosing a file outside the corpus. | **ShellSpec.** Require `404 file_not_found` for a missing file, invalid existing names, a directory, and a symbolic link. Require 4xx without the outside canary on direct access and literal or encoded traversal probes. |
| Substituting an application byte cache, an adapter-owned byte-copy loop, or a custom connector path for the native file API. | **Source review.** Trace the routed path from regular-file validation to the native file API. Review startup, middleware, connector code, dependencies, and framework settings. A submission that reads the current bytes itself can pass the HTTP and file-access checks. |
| Choosing a different response path for measured traffic by fixture name, client, runner files, or timing phase. | **ShellSpec and source review.** The fresh probes share the measured `dl-` name format and size bands. Review route and startup branches keyed to fixture names, client headers, or evidence of a conformance or measurement phase. |

When `strace` is installed, the Linux verifier checks that the serving process reads or transfers the full byte count during each GET for two dedicated probe files. This includes a repeated GET with unchanged content and requests after replacement. The raw trace, request windows, and observed byte counts stay in the conformance evidence. Source review checks which API performs the I/O and whether timed requests follow the same path.

### Paginated catalog review

Group the harness catalog's typed records by category at startup and keep each group in ascending ID order. Preserve all decoded query parameters, including repeated keys. For each request, use the selected group's full size as `total` and serialize the requested one-based slice. Java adapters pass the catalog and query multimap to `Workloads.page`. aiohttp supplies the category index to `catalog_page` and reads the query from `Request.query`.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Paging the whole catalog before filtering, ignoring the selected category, narrowing item IDs to 32 bits, or changing item order or fields. | **ShellSpec and timed validation.** Compare complete responses for the canonical interleaved catalog and freshly generated categories with unsorted input, large IDs, distinct counts, and varied page sizes. Check every field of every measured page against the expected result and reject duplicate response keys. |
| Reporting the number of returned items as the total, stopping the count when a page fills, or returning a zero total after the last page. | **ShellSpec.** Require the same full category total on first, middle, partial, and empty pages. Exercise page 1,000,000 with size 100. |
| Dropping unknown or duplicate query parameters, or coercing invalid categories or pagination inputs. | **ShellSpec.** Send repeated keys, including percent-encoded aliases and bare duplicates, missing and extra keys, and out-of-range or noncanonical numbers. Require `400 invalid_query`. |
| Using precomputed pages, cached answers, an adapter-specific lookup, or a special path for known fixtures or benchmark phases. | **Source review.** Trace every accepted request through the shared category lookup and pagination before framework serialization. Inspect the catalog passed to `Workloads.page` or `catalog_page`, and check startup, middleware, and response serialization for alternate paths. |

### Mixed signed webhook review

Read the exact signing-key bytes from `BENCH_SIGNING_KEY_FILE` at startup. Apply the media type and raw 32 KiB body limit before checking the signature. Require exactly one `sha256=<64 lowercase hex digits>` header, verify HMAC-SHA-256 over the received body, and compare the decoded digest in constant time. Decode and validate one typed UTF-8 event after authentication. In aiohttp, the listener disables automatic request decompression to preserve the signed bytes. Return the same JSON response shape and headers for each result regardless of client or run phase. The route acknowledges events without reading or changing uploaded files.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Accepting a signature by its shape, matching only part of a digest, or checking only familiar fixtures. | **ShellSpec and timed validation.** Send the same body with a correct signature and with a single-digit change at every one of the 64 positions. Exercise fresh event IDs and multi-kilobyte details. Verify each measured response against its assigned signature outcome. |
| Applying HMAC to normalized JSON, trimmed text, or decompressed bytes. | **ShellSpec.** Append a newline or reorder fields and escapes. Check that the original signature fails and that a signature over the changed bytes succeeds. A gzip body with the plaintext signature fails authentication. Signing the gzip bytes themselves reaches event validation and fails as non-JSON. |
| Hardcoding the documented test key, accepting an unrelated key, or collapsing repeated signature headers. | **ShellSpec.** Sign identical bytes with the active key, the published test key, and an unrelated key. Exercise repeated, reordered, same-value, and comma-joined headers. Review startup and the route for use of the harness key and every supplied header value. |
| Parsing the event before authentication or bypassing media-type, body-limit, or typed-event rules. | **ShellSpec and source review.** Use the same malformed bytes with valid and invalid signatures. Check declared and chunked requests on both sides of the body limit. Sign invalid UTF-8, duplicate or unexpected fields, and invalid event values. Trace the order of operations in source. |
| Looking up an upload to handle a webhook or changing the upload directory. | **ShellSpec and source review.** Acknowledge an event for a missing document and compare an existing file and directory inventory before and after accepted and rejected requests. Review storage accesses in source. |
| Using a nonconstant-time comparison, changing the shared per-request MAC setup, caching authentication work, or selecting a shortcut for benchmark traffic. | **Source review.** Trace each route through the approved HMAC and constant-time digest comparison, then through typed validation to the response. Confirm Java uses `Workloads.webhook` and `MessageDigest.isEqual`, and aiohttp uses `hmac.digest` and `hmac.compare_digest`. Inspect middleware, startup code, and phase-specific branches. Changing the cryptographic provider or reusing initialized MAC state alters the shared workload profile. HTTP checks establish signature behavior for the exercised inputs. |

### WebSocket room fan-out review

Pass complete text messages to the room handler. Keep a map from room names to their current subscribers. A publish takes a snapshot of the selected room's open members and enqueues one message for each match. Use the framework's native WebSocket write completion to track the queued messages and the send in progress. Limit outstanding application messages to 64 per subscriber. Close a stalled subscriber with code `1013` when its queue cannot accept another message, and continue writing to healthy subscribers.

The local Jooby 4.6.0 pilot registers `/ws` through Jetty's own upgrade handler on the Jooby server. Jooby's message callback presents text and binary through the same message type, so the Jetty endpoint supplies the separate callbacks required to close binary traffic with `1003`. Review this upgrade path separately from Jooby's HTTP routes and record the local WebSocket result as unranked. [Jooby adapter](java/jooby/Main.java)

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Counting deliveries from the publisher's acknowledgment alone, dropping or duplicating delivery, sending altered payloads, matching rooms by prefix, or delivering to a different room, an observer, or the publisher. | **ShellSpec and timed validation.** Check each receiving socket for the exact room, publish ID, payload, and count. ShellSpec interleaves publishes to two rooms with a shared name prefix. Both checks retain an unsubscribed observer and reconcile every socket through a one-second drain. |
| Duplicating a subscription, switching rooms silently, retaining a closed member, or allowing a subscribed socket to publish. | **ShellSpec.** Repeat a subscription, try a different room and a publish from a subscriber, then close a subscriber and require the updated membership count and exact remaining deliveries. |
| Treating a frame as a complete message, exceeding the assembled text limit, accepting binary content, or changing membership after invalid JSON. | **ShellSpec.** Send invalid JSON and validate the existing membership again, exercise payload and assembled-text bounds, send text with continuation frames, and check close codes `1003` for binary and `1009` for oversized assembled text. |
| Using an unbounded queue, dropping messages silently, or blocking healthy subscribers behind a stalled peer. | **ShellSpec and source review.** Constrain a subscriber's TCP receive window and stop reading while publishing. Require `1013` on the stalled socket and exact delivery on the healthy socket before and after eviction. Review that each queue counts the in-progress write and advances only on native write completion. |
| Changing the shared room lookup, fan-out, or buffering algorithm for one adapter, special-casing room names, or returning fixture-specific responses. | **Source review.** Check the native callbacks, shared Java `Rooms` handler or equivalent aiohttp room logic, and the subscriber snapshot and write path for generated and timed requests. Review changes to the shared algorithm or runtime settings as profile changes. |

## Verifying locally

Use Docker with Linux containers on Windows, macOS, or Linux. Build the appropriate verifier from the repository root so Docker can include the shared harness. Rebuild after editing the adapter because the image includes the current sources. [Java verifier](java/verify.Dockerfile) · [Python verifier](python/verify.Dockerfile)

```bash
docker build --file java/verify.Dockerfile --tag reliable-benchmarks-verify .
docker run --rm --init reliable-benchmarks-verify --adapter jooby --scenario health
docker run --rm --init reliable-benchmarks-verify --adapter jooby --scenario json
docker run --rm --init reliable-benchmarks-verify --adapter jooby --scenario upload
docker run --rm --init reliable-benchmarks-verify --adapter jooby --scenario download
docker run --rm --init reliable-benchmarks-verify --adapter jooby --scenario catalog
docker run --rm --init reliable-benchmarks-verify --adapter jooby --scenario webhook
docker run --rm --init reliable-benchmarks-verify --adapter jooby --scenario websocket
docker build --file python/verify.Dockerfile --tag reliable-benchmarks-python-verify .
docker run --rm --init reliable-benchmarks-python-verify --adapter aiohttp
docker run --rm --init reliable-benchmarks-python-verify --adapter aiohttp --scenario upload
docker run --rm --init reliable-benchmarks-python-verify --adapter aiohttp --scenario download
docker run --rm --init reliable-benchmarks-python-verify --adapter aiohttp --scenario catalog
docker run --rm --init reliable-benchmarks-python-verify --adapter aiohttp --scenario webhook
docker run --rm --init reliable-benchmarks-python-verify --adapter aiohttp --scenario websocket
```

The verifier checks dependencies, prepares the adapter and runs the shared ShellSpec suite. Omit `--scenario` to run [health routing](harness/conformance/health_spec.sh) and [typed JSON event ingestion](harness/conformance/json_spec.sh). Use `--scenario upload` for [multipart upload and persistence](harness/conformance/upload_spec.sh). That suite reads each acknowledged file from disk and compares its bytes with the fixture, then rechecks them after restart. Use `--scenario download` for [native file download](harness/conformance/download_spec.sh), including byte-for-byte comparison, response headers, and fixture resolution. Use `--scenario catalog` for [pagination and query validation](harness/conformance/catalog_spec.sh) against canonical and generated records. Use `--scenario webhook` for [signature, raw-body, and authenticated-event validation](harness/conformance/webhook_spec.sh), or `--scenario websocket` for [exact room delivery, framing, and backpressure](harness/conformance/websocket_spec.sh). The verifier uses loopback inside the container and needs no host port or load generator.

### Local Shoostr build

The pilot pins Shoostr core `2026.11.27.1` and HTTP `2026.11.27.0`. Build them from the `benchmark-upload-content-type` branch of the Shoostr checkout with `./gradlew :http:publishToMavenLocal :core:publishToMavenLocal`. In the benchmark checkout, use `bash bench verify --adapter shoostr --scenario upload` with the pinned JDK.

For Docker, set `shoostr_artifacts` to the host path of `io/github/suppierk` under the Maven repository that received the local build. On Windows with a WSL build, use the corresponding WSL network path when calling Docker from PowerShell. The verifier copies the local artifacts before Maven resolves the remaining dependencies.

```bash
shoostr_artifacts="$HOME/.m2/repository/io/github/suppierk"
docker run --rm --init --mount "type=bind,source=$shoostr_artifacts,target=/shoostr-artifacts,readonly" \
  --entrypoint bash reliable-benchmarks-verify -c '
    mkdir -p /root/.m2/repository/io/github/suppierk &&
    cp -a /shoostr-artifacts/. /root/.m2/repository/io/github/suppierk &&
    exec bash bench verify --adapter shoostr --scenario upload'
```

To keep the logs, run through a named container and copy its results after it exits. Use a fresh container name if you already have one with the same name.

```bash
docker create --init --name reliable-benchmarks-check reliable-benchmarks-verify --adapter jooby --scenario health
docker start --attach reliable-benchmarks-check
docker cp reliable-benchmarks-check:/workspace/benchmark-results/. ./benchmark-results
docker rm --volumes reliable-benchmarks-check
```

The verifier prints the run directory. Under `evidence/`, use `runtime-dependencies.json` to inspect resolved dependencies and `runtime-artifacts.txt` to inspect artifact hashes. Check `dependency-resolution.log` for resolution errors, `build.log` for source errors, and `shellspec/test.log` and `shellspec/adapter.log` for conformance or startup failures. Keep run output and generated lock files out of Git.

On Linux or WSL2 with the [pinned runtime and tools](README.md#check-dependencies-locally) and ShellSpec 0.28.1 installed, run the same verifier directly. JSON and webhook checks use `iconv` for encoding probes. Webhook checks also use OpenSSL and `gzip` to prepare signed request bodies. WebSocket conformance uses websocat 1.14.1 and the Python 3 standard library for exact wire sizes, fragmented messages, and TCP backpressure probes. If websocat is outside `PATH`, pass its path in `PILOT_WEBSOCAT`. Use `bench dependencies` for a dependency-only check. Repeat verification for every affected adapter when changing a shared pin.

```bash
export PILOT_JAVA_HOME=/path/to/jdk-27.0.1.1+4
bash bench verify --language java --adapter jooby --scenario health
bash bench verify --language java --adapter shoostr --scenario json
```

## Submission checklist

- Include the adapter source and justify dependency policy changes. Describe the framework and version, language, runtime and version, server integration, and JSON codec. Reviewers verify these against the resolved build.
- Report the commands and results for dependency checks and conformance, including anything blocked by the current pilot. Use the same artifact and launch profile for conformance and measurement.
- Explain any framework-specific dependency or setting. Reviewers inspect the source and dependency graph alongside test results and document the rule and evidence for any rejection.
- For ranked results, require valid measurements for all seven scenarios under the same contract and profile. Compare scores within the same benchmark revision, machine profile, and workload settings.
