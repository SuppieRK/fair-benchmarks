package bench.adapter;

import bench.workload.Workloads;
import bench.workload.Rooms;
import bench.workload.Workloads.Rejection;
import io.javalin.Javalin;
import io.javalin.http.Context;
import io.javalin.json.JsonMapper;
import org.eclipse.jetty.websocket.api.Callback;
import tools.jackson.core.JacksonException;

import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;
import java.lang.reflect.Type;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Collections;
import java.util.concurrent.CompletableFuture;

public final class Main {
    public static void main(String[] args) throws IOException {
        var catalog = Workloads.loadCatalog(Path.of(System.getenv("BENCH_FIXTURE_DIR")));
        var key = Files.readAllBytes(Path.of(System.getenv("BENCH_SIGNING_KEY_FILE")));
        var rooms = new Rooms();
        var app = Javalin.create(config -> {
            config.jsonMapper(new Jackson3JsonMapper());
            config.routes.get("/health", ctx -> ctx.header("Cache-Control", "no-store")
                    .contentType("text/plain; charset=utf-8").result("ok\n"));
            config.routes.post("/events", Main::ingest);
            config.routes.get("/catalog", ctx -> {
                ctx.header("Cache-Control", "no-store");
                try {
                    ctx.json(Workloads.page(catalog, ctx.queryParamMap()));
                } catch (Rejection rejection) {
                    ctx.status(rejection.status()).json(rejection.body());
                }
            });
            config.routes.post("/webhooks", ctx -> {
                ctx.header("Cache-Control", "no-store");
                try {
                    Workloads.requireMediaType(ctx.header("Content-Type"), "application/json");
                    ctx.json(Workloads.webhook(ctx.req().getInputStream(), key,
                            Collections.list(ctx.req().getHeaders(Workloads.WEBHOOK_SIGNATURE))));
                } catch (Rejection rejection) {
                    ctx.status(rejection.status()).json(rejection.body());
                }
            });
            config.routes.ws("/ws", ws -> {
                ws.onConnect(ctx -> rooms.open(ctx.sessionId(), value -> {
                    var completion = new CompletableFuture<Void>();
                    ctx.session.sendText(value, Callback.from(() -> completion.complete(null), completion::completeExceptionally));
                    completion.get();
                }, code -> ctx.closeSession(code, "")));
                ws.onMessage(ctx -> rooms.text(ctx.sessionId(), ctx.message()));
                ws.onBinaryMessage(ctx -> rooms.binary(ctx.sessionId()));
                ws.onClose(ctx -> rooms.closed(ctx.sessionId()));
                ws.onError(ctx -> rooms.closed(ctx.sessionId()));
            });
        }).start("127.0.0.1", 0);
        Files.writeString(Path.of(System.getenv("BENCH_PORT_FILE")), app.port() + "\n");
    }

    private static void ingest(Context ctx) {
        ctx.header("Cache-Control", "no-store");
        try {
            Workloads.requireMediaType(ctx.header("Content-Type"), "application/json");
            ctx.json(Workloads.ingest(ctx.bodyStreamAsClass(Workloads.Batch.class)));
        } catch (Rejection rejection) {
            ctx.status(rejection.status()).json(rejection.body());
        }
    }

    private static final class Jackson3JsonMapper implements JsonMapper {
        private final tools.jackson.databind.json.JsonMapper mapper = Workloads.eventMapper();

        @Override
        public <T> T fromJsonStream(InputStream input, Type type) {
            try {
                var bytes = Workloads.readBatchBody(input);
                return mapper.readValue(bytes, mapper.constructType(type));
            } catch (JacksonException invalid) {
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
