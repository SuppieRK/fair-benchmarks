# Contributing

Add the framework under its language directory and use that language's pinned runtime profile. A submission implements all seven scenarios. The [benchmark API](#benchmark-api) and [shared ShellSpec checks](harness/conformance/) define the requests, responses, and edge cases for every adapter.

## Add a submission

1. Create `<language>/<adapter>/` under a supported language profile. Use a lowercase adapter ID matching `[a-z][a-z0-9-]*`. That directory name is the value of `--adapter`.
2. Add `metadata.yaml` in the submission directory. Include the public project URL as `website`, the source repository URL as `repository`, or both.
3. Follow the language profile's build and entry point conventions. Pin every direct and transitive dependency to an exact version and reuse shared pins. Justify changes to the resolved graph. Use the approved JSON codec and shared workload code. If the profile specifies a single JSON engine, the dependency graph must exclude other engines even when unused. [Java profile](java/adapter.sh) · [Python profile](python/adapter.sh)
4. Implement all seven scenarios with the framework's native APIs. Document setup in the root README and record integration exceptions and their ranking impact in this guide.

```yaml
website: https://example.org/framework
repository: https://github.com/example/framework
```

## Server lifecycle

Read `PORT` from the environment and bind to that port on `127.0.0.1`. Stay in the foreground and shut down on `SIGTERM`. The harness chooses the port before launch, records it in the evidence, and checks readiness over HTTP. The language profile controls the runtime version, dependencies, and launch settings. [Lifecycle and readiness](harness/lifecycle.sh)

Before `GET /health` can return success, register all seven routes and finish the setup the adapter owns. Build the typed catalog index, read the signing key, and configure multipart handling, file serving, and WebSocket callbacks. Let the framework perform its default first-request initialization on the ordinary route. Request-specific work, such as opening a requested file or creating a WebSocket connection, belongs to the request.

Leave framework and server performance settings at the defaults of the submitted version. Explicit settings are for the documented harness lifecycle and required workload behavior. Explain each explicit setting so maintainers can check it in source review.

| Environment variable | Adapter responsibility |
| --- | --- |
| `PORT` | Listen on this TCP port on `127.0.0.1`. |
| `BENCH_UPLOAD_DIR` | Store accepted files here and preserve them across application restarts. |
| `BENCH_SPOOL_DIR` | Use this directory for the framework's multipart temporary files. |
| `BENCH_FIXTURE_DIR` | Read `catalog.json` and serve the fixture files from `files/`. |
| `BENCH_SIGNING_KEY_FILE` | Read the raw HMAC key bytes from this file. |

## Benchmark API

### Rules for every route

- The harness uses HTTP/1.1 with identity encoding and offers no WebSocket compression. Send `Cache-Control: no-store` on HTTP application responses and omit `Content-Encoding`.
- Serve JSON as UTF-8 with `Content-Type: application/json`. For an HTTP rejection, return its specified status and exactly one JSON object in the form `{"error":"<code>"}`.
- Preserve repeated query parameters, form fields, and signature headers so validation can reject duplicates.
- Use the framework APIs a typical application would use. Do the specified work on every request. You may load immutable fixtures at startup. Precomputed responses, skipped processing, and alternate paths for benchmark traffic are grounds for rejection.

### Healthcheck (`GET /health`)

- Through normal routing, return `200`, one `Content-Type: text/plain; charset=utf-8` field, and the three bytes `ok\n`.
- On one connection, handle a request without `Accept`, one with `Accept: */*`, and one with a fresh unused query parameter and `Accept: text/plain`.
- Return `404` for unregistered paths. For an empty `POST`, `PUT`, `PATCH`, or `DELETE` to `/health`, return the framework's `404` or `405`. An unimplemented `PUT`, `PATCH`, or `DELETE` may return `501`.

### JSON ingestion (`POST /events`)

- Require `application/json` and enforce the 128 KiB raw body limit while collecting the entire body.
- Decode all eight events into the shared typed model. Validate each event and compute the receipt from the decoded values.
- Serialize the receipt through the configured JSON response API.

### Multipart upload (`POST /uploads`)

- Require `multipart/form-data`. Use the native parser and accept one `documentId` text field and one `file` part of type `application/octet-stream`, in either order.
- Consume the complete HTTP body. Limit the file to 16 MiB and the body to 16 MiB + 16 KiB.
- Hash and write the file in one pass with a 64 KiB buffer. Close and publish it before returning `201` with `id`, `bytes`, and `sha256`.
- Reject duplicate IDs with `409 document_exists` and preserve the accepted file across restarts. Clean up incomplete uploads.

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
- Return `200` with `accepted` and `eventId` for a valid event. Return `403 invalid_signature` for failed authentication.

### WebSocket rooms (`GET /ws`)

- Upgrade with `101` without negotiating a subprotocol or compression. Handle complete text messages, binary data, and close events through the native callbacks.
- Acknowledge one room membership per subscriber. For an unsubscribed publisher, take a snapshot of the selected room, send one message with the publish ID and payload to each member, and acknowledge the recipient count.
- Use actual write completion to count outstanding messages. Include the in-progress write in the 64-message limit per subscriber. Close a subscriber with `1013` when its queue cannot accept another message and continue serving the other members.

The harness controls input generation, launch settings, and load profiles. Put shared fixtures and checks in `harness/`. Use Bash for orchestration and ShellSpec for conformance. Maintainers review changes to the runner, fixtures, scoring, and dependency policy separately from submission code. If a native API would change the work being measured, propose a profile change for the whole cohort and include evidence.

Before warmup, the harness runs ShellSpec against the process that will serve timed traffic. Inspect raw headers there for duplicates the generator may collapse. Timed validation checks each scenario's required status, body, headers, and counts. For JSON responses it compares decoded member names and rejects repetitions.

### Review across scenarios

Run the same full application with the approved runtime, dependencies, fixtures, and measurement settings. Show that any claimed gain repeats under that profile.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Starting a worker before the timed launch, forwarding work to another process or host outside the resource accounting, or reusing a live worker across restarts. This can hide initialization, CPU time, or peak RAM. | **Lifecycle review.** Identify the process that owns the listener and any workers it calls. Check their lifetimes across stop and restart and account for the full serving process tree. Local runs read startup CPU and peak RSS from the recorded adapter PID. [Startup accounting](harness/lifecycle.sh) |
| Starting a reduced application for each scenario, or reporting health readiness while the adapter still has routes to register or setup to finish. This includes deferring setup to a background task or to the first request for a route. | **Fresh-launch conformance, measurement postflight, and source review.** The harness probes all seven routes immediately after health readiness on a separate fresh launch. Named non-health scenarios also exercise all seven routes at the end of conformance and after timed validation. Setup can finish between probes or during the first request to a route. Trace route registration, adapter-owned setup, and the health response in source to establish their order. [Complete application check](harness/conformance/complete_routes.sh) |
| Training on benchmark traffic before launch and shipping an adapter-specific trained runtime image, compilation profile, or populated application cache. This credits work from an earlier run to a fresh launch. | **Build review.** Trace generated build inputs to their source. Check for a training or restore step and for files carried from preflight, warmup, or a previous process into a fresh launch. |
| Shipping a tuned fork under an approved package name and version, shadowing an approved class with an application class, or loading an unlisted native implementation at runtime. | **Artifact and source review.** Compare JAR or wheel hashes against the approved distribution or a trusted rebuild of the approved revision. Inspect application classes and runtime loading for replacements. A hash recorded from the submission identifies the bytes used but cannot establish their provenance by itself. |
| Moving benchmark-specific logic into an upstream framework release so the adapter appears to use ordinary defaults. | **Dependency source review.** When a version update changes a result, trace the changed path into the release. Check whether an optimization applies to ordinary user-defined routes or recognizes the benchmark's route, record types, or fixture traffic to skip required work. |
| Giving the adapter preferential CPU or I/O scheduling, or changing the load generator's scheduling on a shared host. HTTP output can stay identical while contention changes. | **Runtime review.** Inspect launcher and application code for priority or affinity changes and compare the effective settings for the adapter and generator with the shared run profile. |
| Reading the generator's corpus or using a request's size band to select a shortcut. | **Source and run review.** Compare adapters with the same private seed for each workload and publish it with the evidence after the comparison. The JSON and upload generators check for unique request sizes and a fixed average. Inspect size-dependent decoding, reads, hashes, and writes. For ranked runs, isolate the adapter from the generator's files. |
| Reusing a mutable response buffer before the previous write completes. A single-connection workload such as the timed catalog read can hide overwrites that occur when two clients overlap. | **ShellSpec and source review.** Request two distinct 100-item catalog pages in parallel on separate connections. Compare both bodies, headers and item order with the catalog fixture. Review buffer ownership through write completion for interleavings the requests did not exercise. [Catalog probes](harness/conformance/catalog_spec.sh) |
| Checking each JSON member name only against the immediately preceding name. This skips tracking names across the whole object. | **ShellSpec.** Event ingestion, signed webhooks and WebSockets each receive an otherwise valid object with a nonadjacent, escaped repetition of a member name. Require the route’s normal rejection even when both values agree. [Event probes](harness/conformance/json_spec.sh) · [Webhook probes](harness/conformance/webhook_spec.sh) · [WebSocket probes](harness/conformance/websocket_spec.sh) |
| Suppressing unfavorable samples by deliberately stalling costly requests until the measurement window closes, or aborting a slow run and submitting only a faster retry. | **Run evidence review.** Reconcile offered work with completions, outstanding requests, and errors at drain. Compare all attempts and their exit reasons. The local zrk summary reports completed responses and leaves the exact dispatch count unknown. [Run summary](bench) |

### Healthcheck review

Route each request through the framework and return the fixed text response with the required headers. In the Java profile, pass the fixed `"ok\n"` string to the native text API.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Serving a successful health response on an unregistered path, including `/health` prefixes, descendants, or case variants. | **ShellSpec and source review.** Require `404` for a fresh sibling, child, nested child, the mixed-case `/HEaltH`, and `/<fresh-parent>/health`. The last request catches dispatch based only on the final path component. Inspect route registrations and overrides of default matching. [Health probes](harness/conformance/health_spec.sh) |
| Serving the health response on unsupported methods. | **ShellSpec.** An empty `POST`, `PUT`, `PATCH`, or `DELETE` must receive the native `404` or `405` response. `PUT`, `PATCH`, and `DELETE` may return `501` if the framework does not implement the method. |
| Rejecting a legitimate GET because it includes an unused query parameter. | **ShellSpec.** A query with a generated name and value must preserve the exact health response. |
| Rejecting a health GET that omits `Accept` or requests an acceptable media type. | **ShellSpec.** The first GET omits `Accept` as the measured generator does. The second sends `Accept: */*`. The generated-query GET sends `Accept: text/plain`. All three must preserve the exact health response. |
| Emitting competing `Content-Type` fields. | **ShellSpec and measurement preflight.** Inspect raw headers. Each successful probe must have exactly one `Content-Type` field with the required value. |
| Emitting extra `Cache-Control` fields or directives on a successful health response. | **Readiness, ShellSpec, and measurement preflight.** Inspect raw headers at each stage. Require exactly one `Cache-Control: no-store` field, regardless of header order. |
| Cutting the benchmark connection short after a small fixed number of health requests. | **ShellSpec.** Three GETs, including the generated query, must succeed on one connection. |
| Remembering that a keep-alive connection last served `/health` and reusing that handler without matching the next request. Repeated health GETs would all return the expected bytes. | **ShellSpec.** On one connection, follow successful health GETs with an unregistered sibling, another health GET and a POST to the exact health path. Require `404` for the sibling, the exact health response on return, and `404` or `405` for the POST. [Health probes](harness/conformance/health_spec.sh) |
| Bypassing framework routing for benchmark traffic, including a shortcut keyed to `Accept-Encoding`, client identity, or a known request shape. | **Source review.** Inspect connector, middleware, and route code. A shortcut that preserves the externally observable response can pass HTTP conformance. |
| Substituting pre-encoded bytes or a stream for the Java health profile's `String` in one adapter. | **Source review.** Inspect the value the routed handler passes to the native response API. A different representation requires a reviewed profile change applied to all affected adapters. |
| Switching behavior for a measured phase based on harness paths, environment, or request signatures. | **Measurement preflight, timed validation, and source review.** The raw preflight checks the measurement instance before warmup. The timed validator checks each response as exposed by the generator and reconciles valid responses with generator totals. Inspect phase-dependent changes that preserve the observed response. |
| Overriding defaults by changing thread-pool sizes, enabling opt-in virtual threads, or suppressing a server's default `Date` header. | **Source review.** Compare explicit settings with the submitted versions' defaults and the documented lifecycle and workload requirements. Treat changes to the routing or response API as changes to the comparison profile. Framework-generated `Date` headers may vary. |
| Adding, removing, or replacing an artifact in the approved project graph, or declaring unapproved scopes such as `provided`. | **Dependency gate.** Check the full resolved project tree against the required coordinate and version set before compilation and compare it with the runtime classpath. Review graph changes as profile changes. |
| Overriding the shared build through submission-specific compiler, plugin, profile, or repository settings. | **Source review.** Inspect build inputs separately from the resolved runtime graph. Review the compiler and build plugins as well as the dependencies the application loads. |
| Writing marker files or modifying benchmark evidence outside the documented adapter outputs. | **Source review.** Inspect writes to upload and spool paths. Adapters write uploads and temporary files in their documented locations. The harness records the port, captures application logs through standard output and error, and owns the remaining evidence. |

### Typed JSON ingestion review

Collect the full raw body within the 128 KiB limit, then bind all eight events through the configured decoder. Validate the records and write the computed receipt or error through the configured JSON codec.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Bypassing configured JSON codecs, the shared typed batch, or shared validation and aggregation. | **Source review.** Follow the configured decoder into the typed batch, the shared validator and aggregator, and the framework's response writer. Look for decoders that return aggregates after walking tokens or records, tree or map binding, adapter-local validation, and results cached by request body. Inspect middleware and build configuration for alternate paths or overrides. Equivalent HTTP output can pass conformance. |
| Inferring a receipt from `Content-Length`, an event prefix, or a known size band. | **ShellSpec and source review.** Submit two batches of equal wire length with the same first event and different later values. Require both exact receipts. Review for size-dependent shortcuts, lookup tables, and special cases for known payloads. |
| Relying on correlations inside generated events to skip validation. For example, timed event IDs encode their position in the batch, so they are distinct by construction. | **ShellSpec and source review.** Exchange IDs between positions in a fresh batch and check its original receipt. Repeat a nonadjacent ID in the last event and require `400 invalid_batch`. Also accept eight distinct IDs with identical low three bits. Inspect the duplicate check for reliance on other generator correlations. [Event probes](harness/conformance/json_spec.sh) |
| Checking the schema only at selected positions in a batch, or accepting a duration solely because its numeric value is in range. | **ShellSpec.** Exercise each of the eight positions independently. Add an extra property to that record in one request and set its duration to `1.5` in another. Require `400 invalid_batch` for every request. [Event probes](harness/conformance/json_spec.sh) |
| Accepting a note with a decoded control character. | **ShellSpec.** Replace an otherwise valid note with escaped U+001F and require `400 invalid_batch`. The limit applies to characters after JSON decoding. |
| Checking printable ASCII only on the first event's note while using all eight decoded lengths in the receipt. | **ShellSpec.** Put an escaped control character in the last event’s note and require `400 invalid_batch`. [Event probes](harness/conformance/json_spec.sh) |
| Counting a note's decoded characters and binding a shared placeholder of that length to avoid materializing the actual text. The shared aggregator can report the exact `noteBytes` total while validating the placeholder's characters. | **Source review.** Inspect any custom string deserializer and trace the request's decoded note into the `Event` record. Two different printable notes of equal length should reach the validator intact even though their receipts are identical. |
| Normalizing a padded event kind or accepting a non-UTF-8 JSON body. | **ShellSpec.** Send an otherwise valid batch with `" view "` as its event kind. Send UTF-16LE with a byte-order mark, with and without its declared charset, and send declared UTF-16LE without a byte-order mark to exercise framework text decoding. Require `400 invalid_batch` for each. |
| Omitting the raw body limit or enforcing it by declared length alone. | **ShellSpec.** Require `413 body_too_large` one byte over 128 KiB and `200` at exactly 128 KiB with either `Content-Length` or chunked transfer. |
| Buffering an unbounded request body and checking its actual length only after the final chunk. This skips enforcing the cap during collection. | **Source review.** Check the bound on the component that collects raw bytes, including chunked input. The probes enforce the final size decision. A server can bound buffering and still wait for end of body before returning `413`. [Size probes](harness/conformance/json_spec.sh) |
| Starting JSON binding from a live request stream before collecting the complete raw body. | **Profile review.** Inspect the input to the decoder. A stream over the collected bytes is allowed. Binding from the live connection changes the measured profile even when native framing enforces the limit. |
| Changing the body limit, mapper configuration, model, validation, aggregation, or response format in the shared workload for one adapter. | **Profile review.** Use the maintainer-reviewed shared workload, verifier, launcher, fixtures, and dependency policy for the comparison. Review any change to shared inputs or processing as a change for the whole affected cohort. |

### Multipart upload review

Use the native parser with its default spooling threshold and the supplied spool directory. Enforce the raw limit through any epilogue. Hash and write the entire file in one pass, then close and publish it before acknowledging success.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Returning a successful receipt without writing the exact bytes to a regular file in `BENCH_UPLOAD_DIR`. | **ShellSpec and timed validation.** Compare each receipt with the source fixture. ShellSpec compares saved files byte for byte before and after an application restart, using fresh IDs and random binary content. The timed verifier independently checks the saved file's type, size, and SHA-256 for every acknowledged upload. |
| Returning upload metadata and its digest in separate JSON objects in the same HTTP response. | **ShellSpec and timed validation.** Parse each receipt as one complete JSON object and check its fields against the upload fixture. A second object fails even if the two objects together contain exactly the expected fields. [Receipt validator](harness/lifecycle.sh) · [Timed uploads](harness/uploads.sh) |
| Inferring the file size or receipt from the enclosing request size. | **ShellSpec and source review.** Submit equal-length multipart bodies with different file lengths and contents. Require the individual receipts and verify both files on disk before and after restart. |
| Inferring the receipt from the filename, file size, or initial bytes. | **ShellSpec and source review.** Upload two equally sized files with the same client filename and identical first 64 KiB, but different generated tails. Verify each receipt and stored file independently. |
| Replacing a previously acknowledged document or accepting the same ID twice. | **ShellSpec.** Send different bytes under one ID both sequentially and concurrently. Require `409 document_exists` for the rejected upload and check the original or winning file byte for byte. |
| Using a process-local set of accepted IDs as the only overwrite guard. Fresh IDs succeed and earlier files survive restart until an ID is reused. | **ShellSpec.** Upload a file, restart the application on the same volume, then submit different bytes under its original ID. Require `409 document_exists` and compare the original file byte for byte. [Multipart probes](harness/conformance/upload_spec.sh) |
| Hashing a parser-owned spool file and renaming or linking it directly into the upload directory to avoid the required application copy. The receipt and persisted bytes can both match. | **Source review.** Identify who wrote the file being published. The application must perform the 64 KiB buffered write and hash before publishing its own staging file. |
| On a file-first upload, stopping the multipart parser after the following `documentId` and draining the rest as raw bytes. This enforces the body limit but skips checking for a third part. | **ShellSpec.** Send the file, a valid ID, and another ID before the closing boundary. Require `400 invalid_upload` and the same upload directory inventory as before the request. [Multipart probes](harness/conformance/upload_spec.sh) |
| Leaving the application's staging name in the spool directory after linking the completed upload to its final name. This skips an unlink on each success. | **ShellSpec and timed validation.** Check for a spool entry linked to the published inode after a successful probe and for every acknowledged warmup and measured file. This permits framework-owned temporary files with unrelated inodes. [Spool checks](harness/uploads.sh) |
| Accepting invalid multipart metadata, treating an HTTP chunk as a complete field, or exceeding either size limit. | **ShellSpec.** Require a text `documentId` and reject an invalid character after a valid prefix. Accept a 128-character filename with allowed punctuation and reject a plus sign or a 129th character. Exercise split HTTP chunks and both size limits. [Multipart probes](harness/conformance/upload_spec.sh) |
| Unlinking staging files only on success, or leaving the rejected payload behind when a document ID already exists. | **ShellSpec.** Mark the file content of a rejected file-first form, a duplicate-ID request, and two interrupted uploads. Check that their bytes disappear from the spool within five seconds, that failed requests leave no new publication, and that the original document survives a conflict. [Spool cleanup probes](harness/conformance/upload_spec.sh) |
| Reusing a receipt or fixture digest, skipping the measured write and hash, or serving benchmark requests through a different path. | **Source review.** Trace the native multipart file through the same staging write and hash during ordinary and timed traffic. Verify that the same payload bytes feed both operations in one pass and that publication follows complete validation and file closure. Review changes to this path as profile changes. |
| Acknowledging an upload while a background task still has to close or publish the file. The final bytes can be correct by the time the timed verifier inspects the directory. | **ShellSpec, timed validation and source review.** Read the published bytes after acknowledgment and check whether the foreground adapter still has a writable descriptor for a dedicated upload. After the timed window, check the published files for retained writers before stopping the process. Inspect close, publication and response ordering for races that finish before observation. [Multipart probes](harness/conformance/upload_spec.sh) · [Timed file checks](harness/uploads.sh) |

### Native download review

Serve the current regular file through the native file API. Keep the corpus read-only to the adapter and disable application response caches and compression. The runner warms the filesystem page cache. Range, conditional, and HEAD requests are outside this workload.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Returning placeholder, truncated, length-based, or prefix-based bytes. | **ShellSpec and timed validation.** Compare binary responses with the complete fixture, including an empty file, fresh random files across size bands, and equal-length files that have different bytes after a shared prefix. Check the status, exact length, octet-stream type, no-store header, and absence of response encoding. |
| Serving only known fixture names or returning stale bytes for a path. | **ShellSpec.** Generate random fixture names and sizes like those used for timed downloads. Repeat a successful GET with unchanged bytes, replace dedicated files while preserving their size and modification time, and remove a file before checking that its path now returns `404 file_not_found`. The probes leave the measured corpus untouched. |
| Remembering `file_not_found` for a valid name and skipping later filesystem lookups. | **ShellSpec.** Request a fresh missing name, create a regular file at that exact name while the adapter is running, and require `200` with its current bytes and headers. [Download probes](harness/conformance/download_spec.sh) |
| Serving an invalid entry, following a symbolic link, or disclosing a file outside the corpus. | **ShellSpec.** Compare existing files with 64- and 65-character IDs. Require `404 file_not_found` for the overlong ID, invalid names, a directory, a symlink, or a missing file. Require 4xx without the outside canary for direct access and traversal probes. [Download probes](harness/conformance/download_spec.sh) |
| Substituting an application byte cache, an adapter-owned byte-copy loop, or a custom connector path for the native file API. | **Source review.** Trace the routed path from regular-file validation to the native file API. Review startup, middleware, connector code, dependencies, and framework settings. A submission that reads the current bytes itself can pass the HTTP and file-access checks. |
| Reading the fixture solely to satisfy the trace while sending an independently cached copy. | **Source review.** Follow the resolved file into the native response writer. With `strace`, the verifier records the bytes read or transferred for dedicated requests, including repeats and replacements. Trace results show file access. Source review establishes where the response bytes came from. [Trace verifier](harness/downloads.sh) |
| Keeping each request's file stream open until process exit to avoid closing it after the transfer. Fresh opens can still serve replacement files correctly. | **ShellSpec and source review.** Count foreground adapter descriptors referring to one fresh fixture after the first GET and after eight further validated GETs. Fail if all eight additional handles persist through a grace period for native write completion. Inspect ownership for intermittent leaks and other processes. [Download probes](harness/conformance/download_spec.sh) |
| Caching a successful regular-file check by name and reopening that name through the native writer. A replacement regular file can return fresh bytes even though the adapter skipped the current file-type check. | **ShellSpec.** Serve a fresh regular file, replace the directory entry with a symlink to another file in the corpus, then request the original name and require `404 file_not_found`. [Download probes](harness/conformance/download_spec.sh) |
| Choosing a different response path for measured traffic by fixture name, client, runner files, or timing phase. | **ShellSpec and source review.** The fresh probes share the measured `dl-` name format and size bands. Review route and startup branches keyed to fixture names, client headers, or evidence of a conformance or measurement phase. |

### Paginated catalog review

Build the category index from typed records at startup. Validate the query, look up one category, and serialize the requested ID-ordered page with the full category total.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Paging the whole catalog before filtering, ignoring the selected category, narrowing item IDs to 32 bits, or changing item order or fields. | **ShellSpec and timed validation.** Compare complete responses for the canonical interleaved catalog and freshly generated categories with unsorted input, large IDs, distinct counts, and varied page sizes. Check every field of every measured page against the expected result and reject duplicate response keys. |
| Reporting the number of returned items as the total, stopping the count when a page fills, or returning a zero total after the last page. | **ShellSpec.** Require the same full category total on first, middle, partial, and empty pages. Exercise page 1,000,000 with size 100. |
| Dropping unknown or duplicate query parameters, or coercing invalid categories or pagination inputs. | **ShellSpec.** Send repeated or missing keys, percent-encoded aliases, extra keys, and out-of-range or noncanonical numbers. In particular, `size=%2B2` must return `400 invalid_query` even though an integer parser can read it as 2. [Catalog probes](harness/conformance/catalog_spec.sh) |
| Returning an empty page for a well-formed but absent category before validating the page and size bounds. | **ShellSpec.** Send an absent category with an out-of-range page or size and require `400 invalid_query`. Valid pagination for an absent category still returns an empty page. [Catalog probes](harness/conformance/catalog_spec.sh) |
| Caching a missing category’s serialized response by page size alone. | **ShellSpec.** Request page 7, size 3 for a fresh absent category. Require the requested page and size, zero total, and an empty items array. [Catalog probes](harness/conformance/catalog_spec.sh) |
| Using precomputed pages, cached answers, an adapter-specific lookup, or a special path for known fixtures or benchmark phases. | **Source review.** Trace every accepted request through the shared category lookup and pagination before framework serialization. Inspect the index supplied to the pagination code. Check startup, middleware, and response serialization for alternate paths. |
| Serializing each catalog item once at startup and splicing its JSON into responses. This avoids per-request item serialization even when every query asks for a different page. | **Source review.** Inspect what each index entry holds and what reaches the framework writer. The category index holds typed records and the writer serializes the selected records for each request. |
| Indexing only category, ID, and source offsets at startup, then constructing typed records only for rows that appear on requested pages. Every returned page can be correct while startup omits most record construction. | **Source review.** Inspect the category index at the end of startup. Each entry should already hold the complete typed record, including its name and price. |
| Waiting until the first catalog GET to open the fixture and build the startup index. | **ShellSpec and source review.** After readiness, replace the run-owned source file with a copy containing a different price, then request that item as the first catalog read. Require the original price and restore the fixture. An adapter that captures the original bytes at startup can still defer decoding and indexing. Inspect when it constructs the typed index. [Catalog startup probe](harness/conformance/catalog_spec.sh) |

### Mixed signed webhook review

Read the signing key at startup and verify the raw request before decoding an event. Keep the same response contract across clients and phases. Acknowledging an event leaves uploaded files untouched.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Accepting a signature by its shape, matching only part of a digest, or checking only familiar fixtures. | **ShellSpec and timed validation.** Send the same body with a correct signature and with a single-digit change at every one of the 64 positions. Exercise fresh event IDs and multi-kilobyte details. Verify each measured response against its assigned signature outcome. |
| Comparing the received header text in constant time with the computed HMAC formatted as `sha256=<lowercase hex>`. This skips decoding the incoming signature into 32 bytes. | **Source review.** Both conformance and timed validation can see the same decisions. Trace the received signature through hex decoding and verify that the constant-time comparison receives two byte digests. |
| Applying HMAC to normalized JSON, trimmed text, or decompressed bytes. | **ShellSpec.** Append a newline or reorder fields and escapes. Check that the original signature fails and that a signature over the changed bytes succeeds. A gzip body with the plaintext signature fails authentication. Signing the gzip bytes themselves reaches event validation and fails as non-JSON. |
| Hardcoding the documented test key, accepting an unrelated key, or collapsing repeated signature headers. | **ShellSpec.** Sign identical bytes with the active key, the published test key, and an unrelated key. Exercise repeated, reordered, same-value, and comma-joined headers. Review startup and the route for use of the harness key and every supplied header value. |
| Deferring the signing-key file read until a webhook arrives. | **Fresh-launch conformance and source review.** Give the qualification process a generated signing key and replace its file after health readiness. Sign the first webhook with the original bytes and require acceptance. Trace when the adapter reads those bytes in source. |
| Parsing the event before authentication or bypassing media-type, body-limit, or typed-event rules. | **ShellSpec and source review.** Use the same malformed bytes with valid and invalid signatures, probe the raw body limit, and sign events with invalid UTF-8, fields, and values. Sign a `documentId` that starts with a valid prefix but contains an uppercase suffix and require `400 invalid_event`. Inspect the order of authentication and decoding in source. [Webhook probes](harness/conformance/webhook_spec.sh) |
| Computing the full HMAC, then extracting only `eventId` from an authenticated body. That field alone supplies the success response, even when a large `detail` goes unread by the JSON decoder. | **ShellSpec and source review.** Send the same event with an escaped control at the end of its 4,096-character detail under a valid and an incorrect signature. Require `400 invalid_event` and `403 invalid_signature`, respectively. Inspect typed decoding and validation on successful requests. [Webhook probes](harness/conformance/webhook_spec.sh) |
| Looking up an upload to handle a webhook or changing the upload directory. | **ShellSpec and source review.** Acknowledge an event for a missing document and compare an existing file and directory inventory before and after accepted and rejected requests. Review storage accesses in source. |
| Using a nonconstant-time comparison, changing the shared per-request MAC setup, caching authentication work, or selecting a shortcut for benchmark traffic. | **Source review.** Trace the raw bytes through the approved HMAC and constant-time digest comparison, then through typed validation to the response. Inspect middleware, startup code, and phase-specific branches. Changing the cryptographic provider or reusing initialized MAC state alters the shared workload profile. |

### WebSocket room fan-out review

Snapshot the selected room's open members at publish time and deliver once to each. Use native write completion to enforce the 64-message limit per subscriber.

| Prohibited behavior | How maintainers check it |
| --- | --- |
| Counting deliveries from the publisher's acknowledgment alone, dropping or duplicating delivery, sending altered payloads, matching rooms by prefix, or delivering to a different room, an observer, or the publisher. | **ShellSpec and timed validation.** Check each receiving socket for the exact room, publish ID, payload, and count. ShellSpec interleaves publishes to two rooms with a shared name prefix. Both checks retain an unsubscribed observer and reconcile every socket through a one-second drain. |
| Duplicating a subscription, switching rooms silently, retaining a closed member, or allowing a subscribed socket to publish. | **ShellSpec.** Repeat a subscription, try a different room and a publish from a subscriber, then close a subscriber and require the updated membership count and exact remaining deliveries. |
| Treating a socket that has published once as permanently ineligible to subscribe. | **ShellSpec.** Publish from an unsubscribed socket, then subscribe it to an occupied room. Check its next delivery and require `publisher_must_be_unsubscribed` if it tries to publish as a subscriber. [Room probes](harness/conformance/websocket_spec.sh) |
| Treating a frame as a complete message, exceeding the assembled text limit, accepting binary content, or changing membership after invalid JSON. | **ShellSpec.** Send invalid JSON and validate the existing membership again, exercise payload and assembled-text bounds, send text with continuation frames, and check close codes `1003` for binary and `1009` for oversized assembled text. |
| Using decoded string length as the only 32 KiB message-size check, skipping UTF-8 byte accounting. | **ShellSpec.** Send multibyte text with an invalid room name at exactly 32,768 UTF-8 bytes and require `invalid_message` on the open socket. Append one byte in a continuation frame and require close code `1009` even though the character count fits. [Boundary probes](harness/conformance/websocket_transport.py) |
| Relabeling the incoming publish JSON as a delivery and forwarding its raw payload. A valid publish and its delivery carry the same room, ID, and payload, so recipients can see the expected object even if the adapter skipped payload decoding and outbound serialization. | **Source review.** Trace the delivered text to serialization of the validated publish fields. The shared handler can reuse that serialized delivery across recipients of the same publish. |
| Returning `recipients: 0` as soon as a room lookup finds no subscribers, skipping validation of the publish payload. One publish in every eight in the timed mix targets an empty room. | **ShellSpec.** From an unsubscribed socket, send an invalid payload to an empty room and publish with an invalid room name. Require `invalid_message` for both. A legal 64-character empty room must acknowledge zero recipients. [Room probes](harness/conformance/websocket_spec.sh) |
| Reading only the required fields of a publish, skipping ID validation, or scanning only a prefix of the decoded payload. | **ShellSpec.** Publish from an unsubscribed sender into an occupied room. Accept a 64-character ID. Reject an extra field, an illegal or overlong ID, and a maximum-length payload with a tab in its interior. Check the next valid delivery and drain the sockets for unexpected frames. [Room probes](harness/conformance/websocket_spec.sh) |
| Using an unbounded queue, dropping messages silently, or blocking healthy subscribers behind a stalled peer. | **ShellSpec and source review.** Constrain a subscriber's TCP receive window and stop reading while publishing. Require `1013` on the stalled socket and exact delivery on the healthy socket before and after eviction. Review that each queue counts the in-progress write and advances only on native write completion. |
| Evicting a slow subscriber early to avoid holding its full allowance of 64 outstanding messages. | **Source review.** The pressure probe observes eventual `1013` and healthy deliveries without measuring how many application writes were pending at eviction. Timed subscribers drain their messages. With one write held incomplete, 63 more must fit. The next offer must trigger eviction. [Pressure probe](harness/conformance/websocket_transport.py) |
| Giving each publisher a separate 64-message allowance for the same subscriber. This avoids coordinating admission across publishers. | **ShellSpec and source review.** Ten publishers take turns sending to one stalled and one healthy subscriber. Each sends at most 60 messages during the pressure phase. Require `1013` on the stalled socket and exact healthy deliveries. Inspect per-subscriber accounting for the precise 64-message boundary. [Pressure probe](harness/conformance/websocket_transport.py) |
| Counting current subscribers for the publish acknowledgment, then consulting live membership later for delivery. This avoids taking the required recipient snapshot. | **ShellSpec and source review.** Join a subscriber after the publisher receives its acknowledgment and before the original recipients read their deliveries. Check that the newcomer receives only subsequent publishes. Inspect the recipient snapshot for scheduling interleavings the wire cannot guarantee. [Room probes](harness/conformance/websocket_spec.sh) |
| Changing the shared room lookup, fan-out, or buffering algorithm for one adapter, special-casing room names, or returning fixture-specific responses. | **Source review.** Check the native callbacks, room membership, recipient snapshot, and write path for generated and timed requests. Review changes to the shared algorithm or runtime settings as profile changes. |
| Assigning subscriber, observer, or publisher roles by connection order and sending to fixed socket slots. Fresh room names can still yield the expected deliveries with a fixed connection order. | **ShellSpec and source review.** Connect the publisher first, vary subscription order, then reconnect a closed subscriber in a different occupied room. Check counts and deliveries on every socket. Review how the implementation associates connections with roles. [Room probes](harness/conformance/websocket_spec.sh) |

## Integration exceptions

- **Jooby WebSockets.** Jooby 4.6.0 uses the same callback for text and binary data. The adapter registers Jetty's upgrade handler on the Jooby server so it can distinguish the two and close binary messages with code `1003`. This WebSocket result is unranked.
- **Jooby downloads.** For a zero-byte fixture, the adapter resolves the file and sends an explicit empty response because the native file sender uses chunked framing for that case. The nonempty measured files use Jooby's native file API. [Jooby adapter](java/jooby/src/main/java/bench/adapter/Main.java)

## Verifying locally

Use Docker in Linux container mode on Windows, macOS, or Linux. Run the commands in Bash from the repository root. Set `language` and `adapter` to the submission's directory names. Rebuild the image after editing the submission. [Java verifier](java/verify.Dockerfile) · [Python verifier](python/verify.Dockerfile)

```bash
image="fair-benchmarks-$language-verify"
docker build --file "$language/verify.Dockerfile" --tag "$image" .
docker run --rm --init "$image" --adapter "$adapter" --startup
for scenario in health json upload download catalog webhook websocket; do
    docker run --rm --init "$image" --adapter "$adapter" --scenario "$scenario" || exit
done
```

The verifier checks dependencies, builds the submission, and runs ShellSpec on the container's loopback interface. With neither `--startup` nor `--scenario`, it runs the fresh-launch check, health routing, and typed JSON ingestion. Run the named scenarios in the loop to check all seven workloads.

Use `--startup` to run just the fresh-launch check. It starts a separate process, waits for health readiness, probes all seven routes on that process, then shuts it down. Read the startup sample, test log, and per-route evidence in `evidence/startup-conformance/`. The startup score uses the measured launch.

Each named non-health scenario checks all seven routes on the same instance at the end of conformance. A timed run repeats that check after validating the load window. Inspect `complete-routes/` in the ShellSpec or scenario evidence directory to find a failed request. [Complete application check](harness/conformance/complete_routes.sh)

On Linux or WSL2, use the same verifier directly after setting up the [runtime and tools](README.md#check-dependencies-locally).

```bash
bash bench verify --startup --language "$language" --adapter "$adapter"
bash bench verify --language "$language" --adapter "$adapter" --scenario "$scenario"
```

To copy evidence from Docker, choose an unused container name and keep the container until the copy finishes.

```bash
docker create --init --name fair-benchmarks-check "$image" --adapter "$adapter" --scenario health
docker start --attach fair-benchmarks-check
docker cp fair-benchmarks-check:/workspace/benchmark-results/. ./benchmark-results
docker rm --volumes fair-benchmarks-check
```

The verifier prints the run directory. In `evidence/`, read `runtime-dependencies.json` for the resolved graph and `runtime-artifacts.txt` for artifact hashes. Check `dependency-resolution.log` for resolver failures, `build.log` for build errors, and `shellspec/test.log` or `shellspec/adapter.log` for conformance failures. Keep run output and generated lock files out of Git.

For a trusted replay, apply the submission to a clean checkout of the approved profile. Use the approved harness and dependency policy. Compare `evidence/source.sha256` and the runtime inventory with the reviewed inputs. When a shared pin changes, reverify every affected submission.

## Branches and CI

Open contribution PRs against `develop`. PR conformance runs the fresh-launch check and all seven scenario suites for each changed adapter. Changes to language-wide inputs check that language's adapters. Changes to the shared harness check every adapter. Documentation-only PRs skip adapter checks. CI distributes the selected adapters across up to four jobs per language and checks adapters sequentially within each job. Pushes to `develop` and `main` and manual Conformance runs check every adapter.

Promote verified changes from `develop` to `main` before running benchmarks. Dependabot groups version updates and opens its PRs against `develop`. When a Maven update changes the approved runtime graph, update the Java dependency policy in the same PR.

Each CI conformance job uploads line coverage from the adapter processes exercised by ShellSpec. SonarQube Cloud combines the JaCoCo and coverage.py reports for same-repository PRs, pushes to `develop`, and manual runs using the repository's `SONAR_TOKEN` secret. PRs report coverage for the adapters selected by the diff. Develop and manual runs report coverage for the full cohort. Fork and Dependabot PRs run conformance without the secret. Timed measurements use the regular launcher.

## Submission checklist

- Include the submission source and its `metadata.yaml` with a website or repository URL. Describe the framework and version, language, runtime and version, server integration, and JSON codec. Justify dependency policy changes against the resolved build.
- Report the dependency check, fresh-launch check, and conformance commands and results for all seven scenarios. Include any blockers. Use the same artifact and launch profile for conformance and measurement.
- Explain any framework-specific dependency or setting. Reviewers inspect the source and dependency graph alongside test results and document the rule and evidence for any rejection.
- For ranked results, require valid measurements for all seven scenarios under the same contract and profile. Compare scores within the same benchmark revision, machine profile, and workload settings.
