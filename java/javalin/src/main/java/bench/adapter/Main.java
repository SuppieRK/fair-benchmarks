package bench.adapter;

import static bench.workload.HttpFields.CACHE_CONTROL;
import static bench.workload.HttpFields.CONTENT_TYPE;
import static bench.workload.HttpFields.JSON_MEDIA_TYPE;
import static bench.workload.HttpFields.NO_STORE;
import bench.workload.JsonCodecs;
import bench.workload.Rooms;
import bench.workload.Workloads;
import bench.workload.Workloads.Rejection;
import io.javalin.Javalin;
import io.javalin.config.SizeUnit;
import io.javalin.http.Context;
import io.javalin.http.UploadedFile;
import io.javalin.json.JsonMapper;
import jakarta.servlet.ServletException;
import org.eclipse.jetty.websocket.api.Callback;
import org.eclipse.jetty.websocket.api.Session;
import tools.jackson.core.JacksonException;

import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;
import java.lang.reflect.Type;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.NoSuchAlgorithmException;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;

public final class Main {
    private Main() {
        throw new UnsupportedOperationException("Cannot create instance directly");
    }

    static void main() throws IOException {
        final var fixtures = Path.of(Objects.requireNonNull(System.getenv("BENCH_FIXTURE_DIR")));
        final var uploads = Path.of(Objects.requireNonNull(System.getenv("BENCH_UPLOAD_DIR")));
        final var cacheDirectory = Objects.requireNonNull(System.getenv("BENCH_SPOOL_DIR"));
        final var key = Files.readAllBytes(Path.of(Objects.requireNonNull(System.getenv("BENCH_SIGNING_KEY_FILE"))));

        final var catalog = Workloads.loadCatalog(fixtures);
        final var rooms = new Rooms();

        Javalin.create(config -> {
            config.jsonMapper(new Jackson3JsonMapper());
            config.jetty.multipartConfig.cacheDirectory(cacheDirectory);
            config.jetty.multipartConfig.maxTotalRequestSize(Workloads.MAX_MULTIPART_BYTES, SizeUnit.BYTES);

            config.routes.get("/health", Main::health);
            config.routes.post("/events", Main::ingest);
            config.routes.post("/uploads", ctx -> upload(ctx, uploads));
            config.routes.get("/files/{name}", ctx -> download(ctx, fixtures));
            config.routes.get("/catalog", ctx -> catalog(ctx, catalog));
            config.routes.post("/webhooks", ctx -> webhook(ctx, key));

            config.routes.ws("/ws", ws -> {
                ws.onConnect(ctx -> rooms.open(ctx.sessionId(), value -> sendText(ctx.session, value),
                        code -> ctx.closeSession(code, "")));
                ws.onMessage(ctx -> rooms.text(ctx.sessionId(), ctx.message()));
                ws.onBinaryMessage(ctx -> rooms.binary(ctx.sessionId()));
                ws.onClose(ctx -> rooms.closed(ctx.sessionId()));
                ws.onError(ctx -> rooms.closed(ctx.sessionId()));
            });
        }).start("127.0.0.1", Workloads.port());
    }

    private static void health(Context ctx) {
        ctx.header(CACHE_CONTROL, NO_STORE).contentType("text/plain; charset=utf-8").result("ok\n");
    }

    private static void ingest(Context ctx) {
        ctx.header(CACHE_CONTROL, NO_STORE);
        try {
            Workloads.requireMediaType(ctx.header(CONTENT_TYPE), JSON_MEDIA_TYPE);
            ctx.json(Workloads.ingest(ctx.bodyStreamAsClass(Workloads.Batch.class)));
        } catch (Rejection rejection) {
            ctx.status(rejection.status()).json(rejection.body());
        }
    }

    private static void upload(Context ctx, Path uploads)
            throws IOException, ServletException, NoSuchAlgorithmException {
        ctx.header(CACHE_CONTROL, NO_STORE);
        try {
            Workloads.requireMediaType(ctx.header(CONTENT_TYPE), "multipart/form-data");
            Workloads.requireUploadSize(ctx.req().getContentLengthLong());
            var files = uploadFiles(ctx);
            if (files.size() != 1 || !files.containsKey("file") || files.get("file").size() != 1) {
                throw new Rejection(400, "invalid_upload");
            }
            var file = files.get("file").getFirst();
            if (!"application/octet-stream".equalsIgnoreCase(file.contentType())) {
                throw new Rejection(400, "invalid_upload");
            }
            for (var part : ctx.req().getParts()) {
                Workloads.requireFormDisposition(part.getHeaders("Content-Disposition"));
            }
            // Javalin's UploadedFile.filename() strips path components. Validate the submitted name.
            var filename = ctx.req().getPart("file").getSubmittedFileName();
            var fields = ctx.formParamMap();
            fields.entrySet().removeIf(entry -> entry.getValue().isEmpty());
            var id = Workloads.documentId(fields, filename);
            ctx.status(201).json(Workloads.store(uploads, id, file.content()));
        } catch (Rejection rejection) {
            ctx.status(rejection.status()).json(rejection.body());
        }
    }

    private static Map<String, List<UploadedFile>> uploadFiles(Context ctx) {
        try {
            return ctx.uploadedFileMap();
        } catch (Exception failure) {
            for (var cause = (Throwable) failure; cause != null; cause = cause.getCause()) {
                if (("max length exceeded: " + Workloads.MAX_MULTIPART_BYTES).equals(cause.getMessage())) {
                    throw new Rejection(413, "body_too_large");
                }
            }
            throw new Rejection(400, "invalid_upload");
        }
    }

    private static void download(Context ctx, Path fixtures) throws IOException {
        ctx.header(CACHE_CONTROL, NO_STORE);
        try {
            var file = Workloads.download(fixtures, ctx.pathParam("name"));
            var size = Files.size(file);
            ctx.writeSeekableStream(Files.newInputStream(file), "application/octet-stream", size);
        } catch (Rejection rejection) {
            ctx.status(rejection.status()).json(rejection.body());
        }
    }

    private static void catalog(Context ctx, Workloads.Catalog catalog) {
        ctx.header(CACHE_CONTROL, NO_STORE);
        try {
            ctx.json(Workloads.page(catalog, ctx.queryParamMap()));
        } catch (Rejection rejection) {
            ctx.status(rejection.status()).json(rejection.body());
        }
    }

    private static void webhook(Context ctx, byte[] key) throws IOException {
        ctx.header(CACHE_CONTROL, NO_STORE);
        try {
            Workloads.requireMediaType(ctx.header(CONTENT_TYPE), JSON_MEDIA_TYPE);
            ctx.json(Workloads.webhook(ctx.req().getInputStream(), key,
                    Collections.list(ctx.req().getHeaders(Workloads.WEBHOOK_SIGNATURE))));
        } catch (Rejection rejection) {
            ctx.status(rejection.status()).json(rejection.body());
        }
    }

    private static void sendText(Session session, String value) throws ExecutionException, InterruptedException {
        var completion = new CompletableFuture<Void>();
        session.sendText(value, Callback.from(() -> completion.complete(null), completion::completeExceptionally));
        completion.get();
    }

    private static final class Jackson3JsonMapper implements JsonMapper {
        private final tools.jackson.databind.json.JsonMapper mapper = JsonCodecs.httpMapper();

        @Override
        public <T> T fromJsonStream(InputStream input, Type type) {
            try {
                var bytes = Workloads.readBatchBody(input);
                return mapper.readValue(bytes, mapper.constructType(type));
            } catch (JacksonException _) {
                throw new Rejection(400, "invalid_batch");
            } catch (IOException failure) {
                throw new UncheckedIOException(failure);
            }
        }

        @Override
        public String toJsonString(Object value, Type type) {
            return mapper.writeValueAsString(value);
        }
    }
}
