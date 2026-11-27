package bench.adapter;

import bench.workload.Workloads;
import bench.workload.Workloads.Rejection;
import bench.workload.Rooms;
import io.github.suppierk.shoostr.Options;
import io.github.suppierk.shoostr.Request;
import io.github.suppierk.shoostr.Response;
import io.github.suppierk.shoostr.Shoostr;
import io.github.suppierk.shoostr.http.exceptions.BadRequestException;
import io.github.suppierk.shoostr.http.exceptions.ContentTooLargeException;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;

public final class Main {
    public static void main(String[] args) throws Exception {
        var uploads = Path.of(System.getenv("BENCH_UPLOAD_DIR"));
        var fixtures = Path.of(System.getenv("BENCH_FIXTURE_DIR"));
        var catalog = Workloads.loadCatalog(fixtures);
        var key = Files.readAllBytes(Path.of(System.getenv("BENCH_SIGNING_KEY_FILE")));
        var rooms = new Rooms();
        var options = new Options();
        options.setHost("127.0.0.1");
        options.setPort(0);
        options.getMultipart().setTemporaryDirectory(Path.of(System.getenv("BENCH_SPOOL_DIR")));
        options.getMultipart().setMaxBytes((long) Workloads.MAX_MULTIPART_BYTES);
        options.getMultipart().setMaxFileBytes((long) Workloads.MAX_FILE_BYTES);
        var app = new Shoostr(options)
                .routes(routes -> routes
                        .get("/health", (request, response) ->
                                response.setHeader("Cache-Control", "no-store").text("ok\n"))
                        .post("/events", Main::ingest)
                        .post("/uploads", (request, response) -> upload(request, response, uploads))
                        .get("/files/{name}", (request, response) -> {
                            try {
                                response.setHeader("Cache-Control", "no-store").file(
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
                        .post("/webhooks", (request, response) -> {
                            try {
                                Workloads.requireMediaType(request.header("Content-Type").orElse(null),
                                        "application/json");
                                json(response, 200, Workloads.webhook(request.input(), key,
                                        request.headers("X-Benchmark-Signature")));
                            } catch (Rejection rejection) {
                                json(response, rejection.status(), rejection.body());
                            }
                        })
                        .websocket("/ws", ws -> ws
                                .onOpen(connection -> rooms.open(connection, connection::send,
                                        code -> connection.close(code, "")))
                                .onText(rooms::text)
                                .onBinary((connection, ignored) -> rooms.binary(connection))
                                .onClose((connection, code, reason) -> rooms.closed(connection))))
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

    private static void ingest(Request request, Response response) throws IOException {
        try {
            Workloads.requireMediaType(request.header("Content-Type").orElse(null), "application/json");
            json(response, 200, Workloads.ingest(request.input()));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        }
    }

    private static void upload(Request request, Response response, Path uploads) throws Exception {
        try {
            Workloads.requireMediaType(request.header("Content-Type").orElse(null), "multipart/form-data");
            var fields = request.formParamMap();
            var files = request.files();
            var matching = files.getOrDefault("file", List.of());
            if (files.size() != 1 || matching.size() != 1) {
                throw new Rejection(400, "invalid_upload");
            }
            var file = matching.getFirst();
            var id = Workloads.documentId(fields, file.fileName());
            json(response, 201, Workloads.store(uploads, id, file.content()));
        } catch (Rejection rejection) {
            json(response, rejection.status(), rejection.body());
        } catch (ContentTooLargeException tooLarge) {
            json(response, 413, Map.of("error", "body_too_large"));
        } catch (BadRequestException malformed) {
            json(response, 400, Map.of("error", "invalid_upload"));
        }
    }

    private static void json(Response response, int status, Object value) {
        response.status(status).setHeader("Cache-Control", "no-store")
                .body("application/json", Workloads.JSON.writeValueAsBytes(value));
    }
}
