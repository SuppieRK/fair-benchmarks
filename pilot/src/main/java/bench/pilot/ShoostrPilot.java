package bench.pilot;

import io.github.suppierk.shoostr.Options;
import io.github.suppierk.shoostr.Request;
import io.github.suppierk.shoostr.Response;
import io.github.suppierk.shoostr.Shoostr;
import io.github.suppierk.shoostr.Upload;
import io.github.suppierk.shoostr.http.exceptions.BadRequestException;
import io.github.suppierk.shoostr.http.exceptions.ContentTooLargeException;
import tools.jackson.core.JacksonException;
import tools.jackson.core.StreamReadFeature;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.MapperFeature;
import tools.jackson.databind.json.JsonMapper;

import java.io.IOException;
import java.nio.file.FileAlreadyExistsException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.security.DigestOutputStream;
import java.security.MessageDigest;
import java.util.HashSet;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.regex.Pattern;

public final class ShoostrPilot {
    private static final int KIB = 1024;
    private static final long MAX_FILE_BYTES = 16L * KIB * KIB;
    private static final int MAX_BATCH_BYTES = 128 * KIB;
    private static final Pattern DOCUMENT_ID = Pattern.compile("[a-z0-9-]{1,64}");
    private static final Pattern FILENAME = Pattern.compile("[A-Za-z0-9._-]{1,128}");
    private static final Pattern PRINTABLE_ASCII = Pattern.compile("[ -~]{0,2048}");
    private static final JsonMapper JSON = JsonMapper.builder()
            .enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION)
            .enable(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES,
                    DeserializationFeature.FAIL_ON_MISSING_CREATOR_PROPERTIES,
                    DeserializationFeature.FAIL_ON_NULL_CREATOR_PROPERTIES,
                    DeserializationFeature.FAIL_ON_NULL_FOR_PRIMITIVES,
                    DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
            .disable(MapperFeature.ALLOW_COERCION_OF_SCALARS)
            .disable(DeserializationFeature.ACCEPT_FLOAT_AS_INT)
            .build();

    public static void main(String[] args) throws Exception {
        var uploads = Path.of(System.getenv("BENCH_UPLOAD_DIR"));
        var spool = Path.of(System.getenv("BENCH_SPOOL_DIR"));
        var options = new Options();
        options.setHost("127.0.0.1");
        options.setPort(0);
        options.setCompression(false);
        options.setHttp2(false);
        options.setVirtualThreads(false);
        options.getMultipart().setTemporaryDirectory(spool);
        options.getMultipart().setMaxBytes(MAX_FILE_BYTES + 16 * KIB);
        options.getMultipart().setMaxFileBytes(MAX_FILE_BYTES);
        options.getMultipart().setMaxMemoryPartBytes(64L * KIB);

        var app = new Shoostr(options)
                .routes(routes -> routes
                        .get("/health", (request, response) ->
                                response.setHeader("Cache-Control", "no-store").text("ok\n"))
                        .post("/events", ShoostrPilot::ingest)
                        .post("/uploads", (request, response) -> upload(request, response, uploads)))
                .start();
        Runtime.getRuntime().addShutdownHook(Thread.ofPlatform().unstarted(() -> {
            try {
                app.close();
            } catch (IOException failure) {
                failure.printStackTrace(System.err);
            }
        }));
        Files.writeString(Path.of(System.getenv("BENCH_PORT_FILE")), app.port() + "\n");
    }

    private static String mediaType(Request request) {
        return request.header("Content-Type").orElse("").split(";", 2)[0].strip();
    }

    private static void ingest(Request request, Response response) throws IOException {
        if (!mediaType(request).equalsIgnoreCase("application/json")) {
            error(response, 415, "unsupported_media_type");
            return;
        }
        var bytes = request.input().readNBytes(MAX_BATCH_BYTES + 1);
        if (bytes.length > MAX_BATCH_BYTES) {
            error(response, 413, "body_too_large");
            return;
        }
        Batch batch;
        try {
            batch = JSON.readValue(bytes, Batch.class);
        } catch (JacksonException badJson) {
            error(response, 400, "invalid_batch");
            return;
        }
        if (batch == null || batch.events().size() != 8) {
            error(response, 400, "invalid_batch");
            return;
        }

        var seen = new HashSet<Integer>();
        long idSum = 0;
        int clicks = 0;
        int duration = 0;
        int noteBytes = 0;
        for (var event : batch.events()) {
            if (event == null || event.id() < 1 || !seen.add(event.id())
                    || event.durationMs() < 0 || event.durationMs() > 60_000
                    || !PRINTABLE_ASCII.matcher(event.note()).matches()) {
                error(response, 400, "invalid_batch");
                return;
            }
            idSum += event.id();
            clicks += event.kind() == Kind.click ? 1 : 0;
            duration += event.durationMs();
            noteBytes += event.note().length();
        }
        json(response, 200, new BatchAnswer(8, clicks, duration, idSum, noteBytes));
    }

    private static void upload(Request request, Response response, Path uploads) throws Exception {
        if (!mediaType(request).equalsIgnoreCase("multipart/form-data")) {
            error(response, 415, "unsupported_media_type");
            return;
        }
        Map<String, List<String>> fields;
        Map<String, List<Upload>> files;
        try {
            fields = request.formParamMap();
            files = request.files();
        } catch (ContentTooLargeException tooLarge) {
            error(response, 413, "body_too_large");
            return;
        } catch (BadRequestException malformed) {
            error(response, 400, "invalid_upload");
            return;
        }
        var ids = fields.getOrDefault("documentId", List.of());
        var fileParts = files.getOrDefault("file", List.of());
        if (fields.size() != 1 || ids.size() != 1 || !DOCUMENT_ID.matcher(ids.getFirst()).matches()
                || files.size() != 1 || fileParts.size() != 1
                || !FILENAME.matcher(fileParts.getFirst().fileName()).matches()) {
            error(response, 400, "invalid_upload");
            return;
        }
        var id = ids.getFirst();
        var stored = uploads.resolve(id + ".bin");
        var digest = MessageDigest.getInstance("SHA-256");
        long count = 0;
        boolean created = false;
        try (var input = fileParts.getFirst().content();
             var output = new DigestOutputStream(
                     Files.newOutputStream(stored, StandardOpenOption.CREATE_NEW, StandardOpenOption.WRITE), digest)) {
            created = true;
            var buffer = new byte[64 * KIB];
            int read;
            while ((read = input.read(buffer)) != -1) {
                output.write(buffer, 0, read);
                count += read;
            }
        } catch (FileAlreadyExistsException duplicate) {
            error(response, 409, "document_exists");
            return;
        } catch (IOException failed) {
            if (created) {
                Files.deleteIfExists(stored);
            }
            throw failed;
        }
        json(response, 201, new UploadAnswer(id, count, HexFormat.of().formatHex(digest.digest())));
    }

    private static void error(Response response, int status, String code) {
        json(response, status, Map.of("error", code));
    }

    private static void json(Response response, int status, Object value) {
        response.status(status).setHeader("Cache-Control", "no-store")
                .body("application/json", JSON.writeValueAsBytes(value));
    }

    private record Batch(List<Event> events) {}
    private enum Kind { view, click }
    private record Event(int id, Kind kind, int durationMs, String note) {}
    private record BatchAnswer(int accepted, int clicks, int durationMsTotal, long idSum, int noteBytes) {}
    private record UploadAnswer(String id, long bytes, String sha256) {}
}
