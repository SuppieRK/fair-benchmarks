package bench.workload;

import com.fasterxml.jackson.annotation.JsonCreator;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.json.JsonMapper;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.io.IOException;
import java.io.InputStream;
import java.nio.file.FileAlreadyExistsException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.DigestOutputStream;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Collection;
import java.util.Arrays;
import java.util.Comparator;
import java.util.HashSet;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;
import java.util.stream.Collectors;

/**
 * Shared HTTP workload logic for the Java adapters. Each adapter handles routing, request metadata,
 * and framework-specific I/O. These helpers apply the same validation, computation, and response
 * models across adapters.
 */
public final class Workloads {
    /**
     * Application buffer size for copying upload bytes.
     */
    public static final int COPY_BUFFER_BYTES = 64 * 1024;
    /**
     * Maximum number of bytes in the uploaded file part.
     */
    public static final int MAX_FILE_BYTES = 16 * 1024 * 1024;
    /**
     * Maximum multipart request size, including the file, fields, and multipart framing.
     */
    public static final int MAX_MULTIPART_BYTES = MAX_FILE_BYTES + 16 * 1024;
    /**
     * Maximum raw size of a JSON ingestion request.
     */
    public static final int MAX_BATCH_BYTES = 128 * 1024;
    /**
     * Maximum raw size of a signed webhook request.
     */
    public static final int MAX_WEBHOOK_BYTES = 32 * 1024;
    /**
     * HTTP header carrying the webhook HMAC.
     */
    public static final String WEBHOOK_SIGNATURE = "X-Benchmark-Signature";
    private static final Pattern DOCUMENT_ID = Pattern.compile("[a-z0-9-]{1,64}");
    private static final Pattern FILENAME = Pattern.compile("[A-Za-z0-9._-]{1,128}");
    private static final Pattern PRINTABLE_ASCII = Pattern.compile("[ -~]{0,2048}");
    private static final JsonMapper WEBHOOK_JSON = JsonCodecs.httpMapper();

    private Workloads() {
    }

    /**
     * Returns the nonzero loopback port supplied by the benchmark harness.
     */
    public static int port() {
        int port = Integer.parseInt(System.getenv("PORT"));
        if (port < 1 || port > 65535) {
            throw new IllegalArgumentException("PORT must be between 1 and 65535");
        }
        return port;
    }

    /**
     * Loads and indexes the catalog fixture at application startup.
     *
     * @param fixtures directory containing {@code catalog.json}
     * @return catalog with immutable category groups in ascending ID order
     * @throws IOException      if the fixture cannot be read
     * @throws JacksonException if the fixture cannot be decoded as catalog items
     */
    public static Catalog loadCatalog(Path fixtures) throws IOException {
        try (var input = Files.newInputStream(fixtures.resolve("catalog.json"))) {
            var categories = Arrays.stream(JsonCodecs.readCatalog(input))
                    .sorted(Comparator.comparingLong(CatalogItem::id))
                    .collect(Collectors.groupingBy(CatalogItem::category, Collectors.toUnmodifiableList()));
            return new Catalog(Map.copyOf(categories));
        }
    }

    /**
     * Looks up the category, then returns the requested one-based page in ascending ID order.
     * The total covers all category matches, including when the requested page is empty.
     *
     * @param catalog catalog from {@link #loadCatalog}
     * @param query   decoded query parameters with exactly one value each for {@code category},
     *                {@code page}, and {@code size}
     * @return requested page and total matches
     * @throws Rejection with status 400 if the query parameters are invalid
     */
    public static CatalogPage page(Catalog catalog, Map<String, List<String>> query) {
        var category = parameter(query, "category");
        if (query.size() != 3 || !category.matches("[a-z][a-z0-9-]{0,31}")) {
            throw new Rejection(400, "invalid_query");
        }
        int number = paginationParameter(query, "page", "[1-9]\\d{0,6}", 1_000_000);
        int limit = paginationParameter(query, "size", "[1-9]\\d{0,2}", 100);

        var matches = catalog.categories.getOrDefault(category, List.of());
        return selectPage(matches, number, limit);
    }

    private static CatalogPage selectPage(List<CatalogItem> matches, int number, int limit) {
        long offset = (long) (number - 1) * limit;
        int first = (int) Math.min(offset, matches.size());
        int last = (int) Math.min(offset + limit, matches.size());
        return new CatalogPage(number, limit, matches.size(), matches.subList(first, last));
    }

    private static int paginationParameter(Map<String, List<String>> query, String key, String pattern, int maximum) {
        var value = parameter(query, key);
        if (!value.matches(pattern)) {
            throw new Rejection(400, "invalid_query");
        }
        int number = Integer.parseInt(value);
        if (number > maximum) {
            throw new Rejection(400, "invalid_query");
        }
        return number;
    }

    private static String parameter(Map<String, List<String>> query, String key) {
        var values = query.get(key);
        if (values == null || values.size() != 1 || values.getFirst() == null) {
            throw new Rejection(400, "invalid_query");
        }
        return values.getFirst();
    }

    /**
     * Resolves a valid binary fixture name to a regular file for the adapter's native file API.
     *
     * @param fixtures directory containing the {@code files} subdirectory
     * @param filename requested fixture name, or {@code null} if absent
     * @return path to the file in the fixture directory
     * @throws Rejection with status 404 if the name is invalid or the entry is missing, a symbolic
     *                   link, or otherwise not a regular file
     */
    public static Path download(Path fixtures, String filename) {
        if (filename != null && filename.matches("[a-z0-9-]{1,64}\\.bin")) {
            var file = fixtures.resolve("files").resolve(filename);
            if (Files.isRegularFile(file, java.nio.file.LinkOption.NOFOLLOW_LINKS)) {
                return file;
            }
        }
        throw new Rejection(404, "file_not_found");
    }

    /**
     * Verifies the HMAC-SHA256 signature against the raw request bytes before decoding the event
     * as typed JSON. The caller owns the request stream.
     *
     * @param input      raw request body
     * @param key        shared HMAC key bytes
     * @param signatures all supplied signature header values, each in {@code sha256=<hex>} form
     * @return acknowledgment containing the validated event ID
     * @throws Rejection   with status 413 for a body over 32 KiB, 403 for a missing, malformed,
     *                     duplicate, or incorrect signature, or 400 for an invalid authenticated event
     * @throws IOException if the body cannot be read
     */
    public static HookAnswer webhook(InputStream input, byte[] key, List<String> signatures) throws IOException {
        return webhook(input.readNBytes(MAX_WEBHOOK_BYTES + 1), key, signatures);
    }

    /**
     * Authenticates the exact bounded body bytes, then decodes and validates the UTF-8 event.
     *
     * @param bytes      raw request body
     * @param key        shared HMAC key bytes
     * @param signatures all received signature header values
     * @return acknowledgment containing the validated event ID
     * @throws Rejection if the size, signature, or event fails validation
     */
    public static HookAnswer webhook(byte[] bytes, byte[] key, List<String> signatures) {
        if (bytes.length > MAX_WEBHOOK_BYTES) {
            throw new Rejection(413, "body_too_large");
        }
        verifySignature(bytes, key, signatures);
        var event = readAuthenticatedEvent(bytes);
        return new HookAnswer(true, event.eventId());
    }

    private static void verifySignature(byte[] bytes, byte[] key, List<String> signatures) {
        if (signatures.size() != 1 || !signatures.getFirst().matches("sha256=[0-9a-f]{64}")) {
            throw new Rejection(403, "invalid_signature");
        }
        try {
            var mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            var signature = HexFormat.of().parseHex(signatures.getFirst().substring(7));
            if (!MessageDigest.isEqual(mac.doFinal(bytes), signature)) {
                throw new Rejection(403, "invalid_signature");
            }
        } catch (GeneralSecurityException unavailable) {
            throw new IllegalStateException("Unable to initialize webhook HMAC", unavailable);
        }
    }

    private static Hook readAuthenticatedEvent(byte[] bytes) {
        Hook event;
        try {
            event = WEBHOOK_JSON.readValue(bytes, Hook.class);
        } catch (JacksonException _) {
            throw new Rejection(400, "invalid_event");
        }
        if (event == null || !DOCUMENT_ID.matcher(event.eventId()).matches()
                || !DOCUMENT_ID.matcher(event.documentId()).matches()
                || !List.of("document.uploaded", "document.deleted").contains(event.kind())
                || !event.detail().matches("[ -~]{0,4096}")) {
            throw new Rejection(400, "invalid_event");
        }
        return event;
    }

    /**
     * Checks the media type case-insensitively and ignores any parameters.
     *
     * @param actual   request Content-Type value, or {@code null} if absent
     * @param expected required type and subtype without parameters
     * @throws Rejection with status 415 if the media type is missing or differs from the expected type
     */
    public static void requireMediaType(String actual, String expected) {
        if (actual == null || !actual.split(";", 2)[0].strip().equalsIgnoreCase(expected)) {
            throw new Rejection(415, "unsupported_media_type");
        }
    }

    /**
     * Validates a fully decoded batch of exactly eight typed events and computes its aggregates.
     *
     * @param batch complete batch from the framework's configured JSON codec
     * @return aggregate statistics for the validated batch
     * @throws Rejection with status 400 for an invalid batch
     */
    public static BatchAnswer ingest(Batch batch) {
        if (batch == null || batch.events().size() != 8) {
            throw new Rejection(400, "invalid_batch");
        }
        var seen = new HashSet<Integer>();
        long idSum = 0;
        int clicks = 0;
        int duration = 0;
        int noteBytes = 0;
        for (var event : batch.events()) {
            validateEvent(event, seen);
            idSum += event.id();
            clicks += event.kind() == Kind.CLICK ? 1 : 0;
            duration += event.durationMs();
            noteBytes += event.note().length();
        }
        return new BatchAnswer(8, clicks, duration, idSum, noteBytes);
    }

    private static void validateEvent(Event event, Set<Integer> seenIds) {
        if (event == null || event.id() < 1 || !seenIds.add(event.id())
                || event.durationMs() < 0 || event.durationMs() > 60_000
                || !PRINTABLE_ASCII.matcher(event.note()).matches()) {
            throw new Rejection(400, "invalid_batch");
        }
    }

    /**
     * Rejects raw JSON request bodies larger than the shared 128 KiB limit.
     */
    public static void requireBatchSize(long bytes) {
        if (bytes > MAX_BATCH_BYTES) {
            throw new Rejection(413, "body_too_large");
        }
    }

    /**
     * Collects a bounded JSON batch before decoding. The framework owns the input stream.
     */
    public static byte[] readBatchBody(InputStream input) throws IOException {
        var bytes = input.readNBytes(MAX_BATCH_BYTES + 1);
        requireBatchSize(bytes.length);
        return bytes;
    }

    /**
     * Rejects an upload whose known raw body length exceeds the multipart limit.
     *
     * @param bytes raw body length, or a negative value if the length is unknown
     * @throws Rejection with status 413 if the length exceeds {@link #MAX_MULTIPART_BYTES}
     */
    public static void requireUploadSize(long bytes) {
        if (bytes > MAX_MULTIPART_BYTES) {
            throw new Rejection(413, "body_too_large");
        }
    }

    /**
     * Validates the multipart text fields and the uploaded file's client-supplied name.
     * The adapter checks the number and field name of the file parts.
     *
     * @param fields   parsed text fields, with exactly one {@code documentId} value
     * @param filename client-supplied filename of the file part
     * @return validated document ID to use as the storage key
     * @throws Rejection with status 400 if the fields or filename are invalid
     */
    public static String documentId(Map<String, List<String>> fields, String filename) {
        var ids = fields.getOrDefault("documentId", List.of());
        if (fields.size() != 1 || ids.size() != 1 || !DOCUMENT_ID.matcher(ids.getFirst()).matches()
                || filename == null || !FILENAME.matcher(filename).matches()) {
            throw new Rejection(400, "invalid_upload");
        }
        return ids.getFirst();
    }

    /** Require exactly one RFC 7578 form-data disposition on a part from the native parser. */
    public static void requireFormDisposition(Collection<String> headers) {
        if (headers != null && headers.size() == 1) {
            var header = headers.iterator().next();
            var end = header.indexOf(';');
            var type = end < 0 ? header : header.substring(0, end);
            if ("form-data".equalsIgnoreCase(type.trim())) {
                return;
            }
        }
        throw new Rejection(400, "invalid_upload");
    }

    /**
     * Hashes and stages the upload in the launch spool. Once both streams are closed, links the
     * complete file atomically at {@code <id>.bin} without replacing an earlier submission.
     * Unlinks the staging name after each attempt. The harness clears any abandoned spool
     * entries before the next process starts.
     *
     * @param uploads existing upload storage directory
     * @param id      storage key validated by {@link #documentId}
     * @param input   stream for the file part, closed by this method once storage is attempted
     * @return stored document ID, byte count, and digest
     * @throws Rejection                with status 409 if the document already exists or 413 if the file exceeds
     *                                  {@link #MAX_FILE_BYTES}
     * @throws IOException              if reading, writing, or closing a stream fails
     * @throws NoSuchAlgorithmException if the runtime cannot supply SHA-256
     */
    public static UploadAnswer store(Path uploads, String id, InputStream input)
            throws IOException, NoSuchAlgorithmException {
        var stored = uploads.resolve(id + ".bin");
        var digest = MessageDigest.getInstance("SHA-256");
        long count;
        var spool = Path.of(System.getenv("BENCH_SPOOL_DIR"));
        try (var stage = new UploadStage()) {
            count = stage.write(spool, input, digest);
            stage.publish(stored);
        }
        return new UploadAnswer(id, count, HexFormat.of().formatHex(digest.digest()));
    }

    /** Owns the staging name even if writing the file or closing either stream fails. */
    private static final class UploadStage implements AutoCloseable {
        private Path path;
        private boolean published;

        long write(Path spool, InputStream input, MessageDigest digest) throws IOException {
            try (input; var output = openOutput(spool, digest)) {
                return copyUpload(input, output);
            }
        }

        private DigestOutputStream openOutput(Path spool, MessageDigest digest) throws IOException {
            path = Files.createTempFile(spool, "bench-upload-", ".part");
            return new DigestOutputStream(Files.newOutputStream(path), digest);
        }

        void publish(Path stored) throws IOException {
            try {
                Files.createLink(stored, path);
                published = true;
            } catch (FileAlreadyExistsException _) {
                throw new Rejection(409, "document_exists");
            }
        }

        @Override
        public void close() throws IOException {
            if (path == null) {
                return;
            }
            try {
                Files.deleteIfExists(path);
            } catch (IOException failure) {
                if (!published) {
                    throw failure;
                }
                System.getLogger(Workloads.class.getName()).log(System.Logger.Level.WARNING,
                        "Could not remove the staging name after publishing an upload", failure);
            }
        }
    }

    private static long copyUpload(InputStream input, DigestOutputStream output) throws IOException {
        var buffer = new byte[COPY_BUFFER_BYTES];
        long count = 0;
        int read;
        while ((read = input.read(buffer)) != -1) {
            count += read;
            if (count > MAX_FILE_BYTES) {
                throw new Rejection(413, "body_too_large");
            }
            output.write(buffer, 0, read);
        }
        return count;
    }

    /**
     * Event categories accepted by the ingestion workload.
     */
    public enum Kind {
        VIEW, CLICK;

        @JsonCreator(mode = JsonCreator.Mode.DELEGATING)
        static Kind fromJson(String value) {
            return switch (value) {
                case "view" -> VIEW;
                case "click" -> CLICK;
                case null, default -> throw new IllegalArgumentException("Invalid event kind");
            };
        }
    }

    /**
     * The immutable catalog fixture, loaded once and passed to {@link Workloads#page}.
     */
    public static final class Catalog {
        private final Map<String, List<CatalogItem>> categories;

        private Catalog(Map<String, List<CatalogItem>> categories) {
            this.categories = categories;
        }
    }

    /**
     * Expected workload rejection carrying the status and error code for the adapter's response.
     */
    public static final class Rejection extends RuntimeException {
        /**
         * HTTP status to use for the response.
         */
        private final int status;

        /**
         * Creates a rejection to translate into an HTTP response.
         *
         * @param status HTTP response status
         * @param code   machine-readable workload error code
         */
        public Rejection(int status, String code) {
            super(code);
            this.status = status;
        }

        /**
         * Returns the HTTP status for this rejection.
         *
         * @return HTTP status code
         */
        public int status() {
            return status;
        }

        /**
         * Builds the response body for this rejection.
         *
         * @return response body carrying the workload code in the {@code error} field
         */
        public Map<String, String> body() {
            return Map.of("error", getMessage());
        }
    }

    /**
     * JSON request containing all events in one batch.
     */
    public record Batch(List<Event> events) {
    }

    /**
     * One typed event supplied in a batch.
     */
    public record Event(int id, Kind kind, int durationMs, String note) {
    }

    /**
     * Aggregates for a successfully validated event batch.
     *
     * @param accepted        number of events accepted
     * @param clicks          number of click events
     * @param durationMsTotal sum of event durations in milliseconds
     * @param idSum           sum of event IDs
     * @param noteBytes       total bytes in the ASCII event notes
     */
    public record BatchAnswer(int accepted, int clicks, int durationMsTotal, long idSum, int noteBytes) {
    }

    /**
     * Receipt for a stored upload.
     *
     * @param id     stored document ID
     * @param bytes  number of file bytes written
     * @param sha256 lowercase hexadecimal SHA-256 digest of the file bytes
     */
    public record UploadAnswer(String id, long bytes, String sha256) {
    }

    /**
     * Item read from the catalog fixture and returned in catalog pages.
     *
     * @param id         item ID used for sorting
     * @param category   category used for filtering
     * @param name       display name
     * @param priceCents item price in cents
     */
    public record CatalogItem(long id, String category, String name, long priceCents) {
    }

    /**
     * One page of category matches.
     *
     * @param page  requested one-based page number
     * @param size  requested maximum number of items per page
     * @param total number of matches across all pages
     * @param items matches on the requested page in catalog order
     */
    public record CatalogPage(int page, int size, long total, List<CatalogItem> items) {
    }

    private record Hook(String eventId, String kind, String documentId, String detail) {
    }

    /**
     * Acknowledgment for an authenticated and validated webhook event.
     *
     * @param accepted whether the event was accepted, always {@code true} for a successful response
     * @param eventId  ID of the accepted event
     */
    public record HookAnswer(boolean accepted, String eventId) {
    }
}
