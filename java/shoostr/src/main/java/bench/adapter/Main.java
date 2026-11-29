package bench.adapter;

import bench.workload.Workloads;
import bench.workload.Workloads.Rejection;
import bench.workload.Rooms;
import io.github.suppierk.shoostr.Codec;
import io.github.suppierk.shoostr.Options;
import io.github.suppierk.shoostr.Request;
import io.github.suppierk.shoostr.Response;
import io.github.suppierk.shoostr.Shoostr;
import io.github.suppierk.shoostr.http.exceptions.BadRequestException;
import io.github.suppierk.shoostr.http.exceptions.ContentTooLargeException;
import org.slf4j.LoggerFactory;
import tools.jackson.core.JacksonException;

import java.io.IOException;
import java.net.HttpURLConnection;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;

public final class Main {
    private static final String CACHE_CONTROL = "Cache-Control";
    private static final String NO_STORE = "no-store";
    private static final String CONTENT_TYPE = "Content-Type";
    private static final String JSON_MEDIA_TYPE = "application/json";
    private static final String ERROR_FIELD = "error";
    private static final String BODY_TOO_LARGE = "body_too_large";

    private Main() {
    }

    public static void main() throws Exception {
        var uploads = Path.of(System.getenv("BENCH_UPLOAD_DIR"));
        var fixtures = Path.of(System.getenv("BENCH_FIXTURE_DIR"));
        var catalog = Workloads.loadCatalog(fixtures);
        var key = Files.readAllBytes(Path.of(System.getenv("BENCH_SIGNING_KEY_FILE")));
        var rooms = new Rooms();
        var options = new Options();
        options.setHost("127.0.0.1");
        options.setPort(Workloads.port());
        options.setMaxRequestBytes(Workloads.MAX_BATCH_BYTES);
        options.getMultipart().setTemporaryDirectory(Path.of(System.getenv("BENCH_SPOOL_DIR")));
        options.getMultipart().setMaxBytes((long) Workloads.MAX_MULTIPART_BYTES);
        options.getMultipart().setMaxFileBytes((long) Workloads.MAX_FILE_BYTES);
        var codec = new JsonCodec();
        var app = new Shoostr(options)
                .routes(routes -> routes
                        .get("/health", (request, response) ->
                                response.setHeader(CACHE_CONTROL, NO_STORE).text("ok\n"))
                        .path("/uploads", documents -> documents
                                .exception(ContentTooLargeException.class,
                                        (failure, request, response) ->
                                                json(response, 413, Map.of(ERROR_FIELD, BODY_TOO_LARGE)))
                                .post((request, response) -> upload(request, response, uploads)))
                        .get("/files/{name}", (request, response) -> {
                            try {
                                response.setHeader(CACHE_CONTROL, NO_STORE).file(
                                        Workloads.download(fixtures, request.pathParam("name").orElse(null)),
                                        "application/octet-stream");
                            } catch (Rejection rejection) {
                                json(response, rejection.status(), rejection.body());
                            }
                        })
                        .get("/catalog", (request, response) -> {
                            try {
                                json(response, 200, Workloads.page(catalog, request.queryParamMap()));
                            } catch (Rejection rejection) {
                                json(response, rejection.status(), rejection.body());
                            }
                        })
                        .path("/webhooks", hooks -> hooks
                                .exception(ContentTooLargeException.class,
                                        (failure, request, response) -> rejectOversizedWebhook(request, response))
                                .post((request, response) -> webhook(request, response, key)))
                        .websocket("/ws", ws -> ws
                                .onOpen(connection -> rooms.open(connection, connection::send,
                                        code -> connection.close(code, "")))
                                .onText(rooms::text)
                                .onBinary((connection, ignored) -> rooms.binary(connection))
                                .onClose((connection, code, reason) -> rooms.closed(connection))))
                .codec(codec)
                .routes(routes -> routes.path("/events", events -> events
                        .exception(ContentTooLargeException.class,
                                (failure, request, response) -> rejectOversizedBatch(request, response, codec))
                        .post(Main::ingest)))
                .start();
        Runtime.getRuntime().addShutdownHook(Thread.ofPlatform().unstarted(() -> {
            try {
                app.close();
            } catch (IOException failure) {
                LoggerFactory.getLogger(Main.class).warn("Shoostr shutdown failed", failure);
            }
        }));
    }

    private static void webhook(Request request, Response response, byte[] key) throws IOException {
        try {
            Workloads.requireMediaType(request.header(CONTENT_TYPE).orElse(null), JSON_MEDIA_TYPE);
            json(response, 200, Workloads.webhook(request.input(), key, request.headers(Workloads.WEBHOOK_SIGNATURE)));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        }
    }

    private static void rejectOversizedWebhook(Request request, Response response) {
        try {
            Workloads.requireMediaType(request.header(CONTENT_TYPE).orElse(null), JSON_MEDIA_TYPE);
            json(response, 413, Map.of(ERROR_FIELD, BODY_TOO_LARGE));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        }
    }

    private static void ingest(Request.Typed request, Response.Typed response) throws Exception {
        response.setHeader(CACHE_CONTROL, NO_STORE);
        try {
            Workloads.requireMediaType(request.header(CONTENT_TYPE).orElse(null), JSON_MEDIA_TYPE);
            var batch = request.body(Workloads.Batch.class);
            response.body(JSON_MEDIA_TYPE, Workloads.ingest(batch));
        } catch (Rejection rejection) {
            response.status(rejection.status()).body(JSON_MEDIA_TYPE, rejection.body());
        }
    }

    private static void rejectOversizedBatch(Request request, Response response, JsonCodec codec) {
        int status = 413;
        var body = Map.of(ERROR_FIELD, BODY_TOO_LARGE);
        try {
            Workloads.requireMediaType(request.header(CONTENT_TYPE).orElse(null), JSON_MEDIA_TYPE);
        } catch (Rejection rejection) {
            status = rejection.status();
            body = rejection.body();
        }
        response.status(status).setHeader(CACHE_CONTROL, NO_STORE)
                .body(JSON_MEDIA_TYPE, codec.write(body));
    }

    private static final class JsonCodec implements Codec {
        private final tools.jackson.databind.json.JsonMapper mapper = Workloads.eventMapper();

        @Override
        public <T> T read(byte[] body, Class<T> type) {
            try {
                var value = mapper.readValue(body, type);
                if (value != null) {
                    return value;
                }
            } catch (JacksonException invalid) {
                throw new Rejection(HttpURLConnection.HTTP_BAD_REQUEST, "invalid_batch");
            }
            throw new Rejection(HttpURLConnection.HTTP_BAD_REQUEST, "invalid_batch");
        }

        @Override
        public byte[] write(Object value) {
            return mapper.writeValueAsBytes(value);
        }
    }

    private static void upload(Request request, Response response, Path uploads) throws Exception {
        try {
            Workloads.requireMediaType(request.header(CONTENT_TYPE).orElse(null), "multipart/form-data");
            var fields = request.formParamMap();
            var files = request.files();
            var matching = files.getOrDefault("file", List.of());
            if (files.size() != 1 || matching.size() != 1) {
                throw new Rejection(400, "invalid_upload");
            }
            var file = matching.getFirst();
            if (file.contentType().filter("application/octet-stream"::equalsIgnoreCase).isEmpty()) {
                throw new Rejection(400, "invalid_upload");
            }
            var id = Workloads.documentId(fields, file.fileName());
            json(response, 201, Workloads.store(uploads, id, file.content()));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        } catch (ContentTooLargeException tooLarge) {
            json(response, 413, Map.of(ERROR_FIELD, BODY_TOO_LARGE));
        } catch (BadRequestException malformed) {
            json(response, 400, Map.of(ERROR_FIELD, "invalid_upload"));
        }
    }

    private static void json(Response response, int status, Object value) {
        response.status(status).setHeader(CACHE_CONTROL, NO_STORE)
                .body(JSON_MEDIA_TYPE, Workloads.JSON.writeValueAsBytes(value));
    }
}
