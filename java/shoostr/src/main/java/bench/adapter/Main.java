package bench.adapter;

import static bench.workload.HttpFields.CACHE_CONTROL;
import static bench.workload.HttpFields.CONTENT_TYPE;
import static bench.workload.HttpFields.JSON_MEDIA_TYPE;
import static bench.workload.HttpFields.NO_STORE;
import bench.workload.JsonCodecs;
import bench.workload.Rooms;
import bench.workload.Workloads;
import bench.workload.Workloads.Rejection;
import io.github.suppierk.shoostr.Codec;
import io.github.suppierk.shoostr.Options;
import io.github.suppierk.shoostr.Request;
import io.github.suppierk.shoostr.Response;
import io.github.suppierk.shoostr.Routes;
import io.github.suppierk.shoostr.Shoostr;
import io.github.suppierk.shoostr.http.exceptions.BadRequestException;
import io.github.suppierk.shoostr.http.exceptions.ContentTooLargeException;
import io.github.suppierk.shoostr.http.exceptions.UnsupportedMediaTypeException;
import org.eclipse.jetty.http.HttpField;
import org.eclipse.jetty.http.HttpHeader;
import org.eclipse.jetty.http.MultiPartFormData;
import org.eclipse.jetty.server.Handler;
import org.eclipse.jetty.util.Callback;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.json.JsonMapper;

import java.io.IOException;
import java.net.HttpURLConnection;
import java.nio.charset.Charset;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.TreeMap;

public final class Main {
    private static final String ERROR_FIELD = "error";
    private static final String BODY_TOO_LARGE = "body_too_large";

    private static final ScopedValue<org.eclipse.jetty.server.Request> UPLOAD_REQUEST = ScopedValue.newInstance();

    private Main() {
        throw new UnsupportedOperationException("Cannot create instance directly");
    }

    static void main() throws Exception {
        final var fixtures = Path.of(Objects.requireNonNull(System.getenv("BENCH_FIXTURE_DIR")));
        final var uploads = Path.of(Objects.requireNonNull(System.getenv("BENCH_UPLOAD_DIR")));
        final var cacheDirectory = Path.of(Objects.requireNonNull(System.getenv("BENCH_SPOOL_DIR")));
        final var key = Files.readAllBytes(Path.of(Objects.requireNonNull(System.getenv("BENCH_SIGNING_KEY_FILE"))));

        final var catalog = Workloads.loadCatalog(fixtures);
        final var rooms = new Rooms();

        new Shoostr(serverOptions(cacheDirectory))
                .modifyServer(server -> server.insertHandler(new UploadRequestBinding()))
                .codec(new JsonCodec())
                .routes(routes -> registerRoutes(routes, fixtures, uploads, catalog, key, rooms))
                .start();
    }

    // Shoostr exposes text field values without their part headers. Keep the framework parser
    // and inspect Jetty's cached result after Shoostr has parsed this same request.
    private static final class UploadRequestBinding extends Handler.Wrapper {
        @Override
        public boolean handle(org.eclipse.jetty.server.Request request,
                              org.eclipse.jetty.server.Response response, Callback callback) throws Exception {
            if ("POST".equals(request.getMethod())) {
                return ScopedValue.where(UPLOAD_REQUEST, request)
                        .call(() -> super.handle(request, response, callback));
            }
            return super.handle(request, response, callback);
        }
    }

    private static Options serverOptions(Path cacheDirectory) {
        var options = new Options();
        options.setHost("127.0.0.1");
        options.setPort(Workloads.port());
        options.setMaxRequestBytes(Workloads.MAX_BATCH_BYTES);
        options.getMultipart().setTemporaryDirectory(cacheDirectory);
        options.getMultipart().setMaxBytes((long) Workloads.MAX_MULTIPART_BYTES);
        options.getMultipart().setMaxFileBytes((long) Workloads.MAX_FILE_BYTES);
        return options;
    }

    private static void registerRoutes(Routes.Typed routes, Path fixtures, Path uploads,
                                       Workloads.Catalog catalog, byte[] key, Rooms rooms) {
        routes
                .get("/health", (_, response) -> health(response))
                .path("/uploads", documents -> documents
                        .exception(
                                ContentTooLargeException.class,
                                (_, _, response) -> json(response, 413, Map.of(ERROR_FIELD, BODY_TOO_LARGE)))
                        .post((request, response) -> upload(request, response, uploads)))
                .get("/files/{name}", (request, response) -> download(request, response, fixtures))
                .get("/catalog", (request, response) -> catalog(request, response, catalog))
                .path("/webhooks", hooks -> hooks
                        .exception(
                                ContentTooLargeException.class,
                                (_, request, response) -> rejectOversizedJsonBody(request, response))
                        .post((request, response) -> webhook(request, response, key)))
                .websocket("/ws", ws -> ws
                        .onOpen(connection -> rooms.open(connection, connection::send, code -> connection.close(code, "")))
                        .onText(rooms::text)
                        .onBinary((connection, ignored) -> rooms.binary(connection))
                        .onClose((connection, _, _) -> rooms.closed(connection)))
                .path("/events", events -> events
                        .exception(
                                ContentTooLargeException.class,
                                (_, request, response) -> rejectOversizedJsonBody(request, response))
                        .post(Main::ingest));
    }

    private static void health(Response response) {
        response.setHeader(CACHE_CONTROL, NO_STORE).text("ok\n");
    }

    private static void download(Request request, Response.Typed response, Path fixtures) throws Exception {
        try {
            response.setHeader(CACHE_CONTROL, NO_STORE).file(
                    Workloads.download(fixtures, request.pathParam("name").orElse(null)),
                    "application/octet-stream");
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        }
    }

    private static void catalog(Request request, Response.Typed response, Workloads.Catalog catalog) throws Exception {
        try {
            json(response, 200, Workloads.page(catalog, request.queryParamMap()));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        }
    }

    private static void webhook(Request request, Response.Typed response, byte[] key) throws Exception {
        try {
            Workloads.requireMediaType(request.header(CONTENT_TYPE).orElse(null), JSON_MEDIA_TYPE);
            json(response, 200, Workloads.webhook(request.input(), key, request.headers(Workloads.WEBHOOK_SIGNATURE)));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        }
    }

    private static void rejectOversizedJsonBody(Request request, Response.Typed response) throws Exception {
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

    private static void upload(Request request, Response.Typed response, Path uploads) throws Exception {
        try {
            Workloads.requireMediaType(request.header(CONTENT_TYPE).orElse(null), "multipart/form-data");
            json(response, 201, storeUpload(request, uploads));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        } catch (ContentTooLargeException _) {
            json(response, 413, Map.of(ERROR_FIELD, BODY_TOO_LARGE));
        } catch (BadRequestException _) {
            json(response, 400, Map.of(ERROR_FIELD, "invalid_upload"));
        }
    }

    private static Workloads.UploadAnswer storeUpload(Request request, Path uploads) throws Exception {
        if (!UPLOAD_REQUEST.isBound()) {
            throw new IllegalStateException("Shoostr upload route requires its Jetty request binding");
        }
        var files = request.files();
        var parts = MultiPartFormData.getParts(UPLOAD_REQUEST.get());
        for (var part : parts) {
            Workloads.requireFormDisposition(part.getHeaders().getValuesList(HttpHeader.CONTENT_DISPOSITION));
        }
        var matching = files.getOrDefault("file", List.of());
        if (files.size() != 1 || matching.size() != 1) {
            throw new Rejection(400, "invalid_upload");
        }
        var file = matching.getFirst();
        if (file.header(CONTENT_TYPE).filter("application/octet-stream"::equalsIgnoreCase).isEmpty()) {
            throw new Rejection(400, "invalid_upload");
        }
        var id = Workloads.documentId(uploadFields(request, parts), file.fileName());
        return Workloads.store(uploads, id, file.content());
    }

    private static Map<String, List<String>> uploadFields(Request request, MultiPartFormData.Parts parts)
            throws IOException {
        try {
            return request.formParamMap();
        } catch (UnsupportedMediaTypeException rejected) {
            // Shoostr's field decoder accepts only UTF-8. The document ID is also valid US-ASCII.
            var field = parts.getFirst("documentId");
            if (parts.size() != 2 || field == null || field.getFileName() != null) {
                throw rejected;
            }
            var parameters = new TreeMap<String, String>(String.CASE_INSENSITIVE_ORDER);
            var type = HttpField.getValueParameters(field.getHeaders().get(HttpHeader.CONTENT_TYPE), parameters);
            if ("text/plain".equalsIgnoreCase(type)
                    && StandardCharsets.US_ASCII.equals(Charset.forName(parameters.getOrDefault("charset", ""), null))) {
                return Map.of(field.getName(), List.of(field.getContentAsString(StandardCharsets.US_ASCII)));
            }
            throw rejected;
        }
    }

    private static void json(Response.Typed response, int status, Object value) throws Exception {
        response.status(status).setHeader(CACHE_CONTROL, NO_STORE);
        response.body(JSON_MEDIA_TYPE, value);
    }

    private static final class JsonCodec implements Codec {
        private final JsonMapper mapper = JsonCodecs.httpMapper();

        @Override
        public <T> T read(byte[] body, Class<T> type) {
            try {
                var value = mapper.readValue(body, type);
                if (value != null) {
                    return value;
                }
            } catch (JacksonException _) {
                throw new Rejection(HttpURLConnection.HTTP_BAD_REQUEST, "invalid_batch");
            }
            throw new Rejection(HttpURLConnection.HTTP_BAD_REQUEST, "invalid_batch");
        }

        @Override
        public byte[] write(Object value) {
            return mapper.writeValueAsBytes(value);
        }
    }
}
