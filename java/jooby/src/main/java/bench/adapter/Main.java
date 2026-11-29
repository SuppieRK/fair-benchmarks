package bench.adapter;

import bench.workload.Workloads;
import bench.workload.Workloads.Rejection;
import bench.workload.Rooms;
import io.jooby.Body;
import io.jooby.Context;
import io.jooby.Formdata;
import io.jooby.ForwardingContext;
import io.jooby.Jooby;
import io.jooby.MediaType;
import io.jooby.ServerOptions;
import io.jooby.jackson3.Jackson3Module;
import io.jooby.jetty.JettyServer;
import org.eclipse.jetty.server.handler.ContextHandler;
import org.eclipse.jetty.websocket.api.Callback;
import org.eclipse.jetty.websocket.api.Session;
import org.eclipse.jetty.websocket.server.WebSocketUpgradeHandler;
import tools.jackson.core.JacksonException;

import java.io.EOFException;
import java.lang.reflect.Type;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;

public final class Main {
    private static final String CACHE_CONTROL = "Cache-Control";
    private static final String NO_STORE = "no-store";
    private static final String CONTENT_TYPE = "Content-Type";
    private static final String JSON_MEDIA_TYPE = "application/json";

    private Main() {
    }

    public static void main() throws Exception {
        var uploads = Path.of(System.getenv("BENCH_UPLOAD_DIR"));
        var fixtures = Path.of(System.getenv("BENCH_FIXTURE_DIR"));
        var catalog = Workloads.loadCatalog(fixtures);
        var key = Files.readAllBytes(Path.of(System.getenv("BENCH_SIGNING_KEY_FILE")));
        var rooms = new Rooms();
        var options = new ServerOptions().setHost("127.0.0.1").setPort(Workloads.port())
                .setMaxRequestSize(Workloads.MAX_MULTIPART_BYTES);
        var app = new Jooby();
        app.setTmpdir(Path.of(System.getenv("BENCH_SPOOL_DIR")));
        app.install(new EventJacksonModule());
        app.get("/health", ctx -> ctx.setResponseHeader(CACHE_CONTROL, NO_STORE)
                .setResponseType("text/plain; charset=utf-8").send("ok\n"));
        app.post("/events", Main::ingest);
        app.post("/uploads", ctx -> upload(ctx, uploads));
        app.get("/files/{name}", ctx -> {
            try {
                var file = Workloads.download(fixtures, ctx.path("name").value());
                ctx.setResponseHeader(CACHE_CONTROL, NO_STORE).setResponseType("application/octet-stream");
                // Jooby 4.6.0 otherwise forces chunking when its native file sender sees zero bytes.
                return Files.size(file) == 0 ? ctx.send(new byte[0]) : ctx.send(file);
            } catch (Rejection rejection) {
                return json(ctx, rejection.status(), rejection.body());
            }
        });
        app.get("/catalog", ctx -> {
            try {
                return json(ctx, 200, Workloads.page(catalog, ctx.query().toMultimap()));
            } catch (Rejection rejection) {
                return json(ctx, rejection.status(), rejection.body());
            }
        });
        app.post("/webhooks", ctx -> {
            try {
                Workloads.requireMediaType(ctx.header(CONTENT_TYPE, "").value(), JSON_MEDIA_TYPE);
                return json(ctx, 200, Workloads.webhook(ctx.body().stream(), key,
                        ctx.header(Workloads.WEBHOOK_SIGNATURE).toList()));
            } catch (Rejection rejection) {
                return json(ctx, rejection.status(), rejection.body());
            }
        });
        app.onStarting(() -> {
            // Jooby 4.6.0 drops the opcode in its message callback. Upgrade at its Jetty connector.
            var jetty = app.getServices().get(org.eclipse.jetty.server.Server.class);
            var context = (ContextHandler) jetty.getHandler();
            context.insertHandler(WebSocketUpgradeHandler.from(jetty, context, container ->
                    container.addMapping("/ws", (request, response, callback) -> new RoomEndpoint(rooms))));
        });
        var server = new JettyServer(options);
        server.init(app);
        server.start(app);
        Runtime.getRuntime().addShutdownHook(Thread.ofPlatform().unstarted(server::stop));
    }

    public static final class RoomEndpoint implements Session.Listener.AutoDemanding {
        private final Rooms rooms;

        private RoomEndpoint(Rooms rooms) {
            this.rooms = rooms;
        }

        @Override
        public void onWebSocketOpen(Session session) {
            rooms.open(this, value -> {
                var completion = new CompletableFuture<Void>();
                session.sendText(value, Callback.from(() -> completion.complete(null), completion::completeExceptionally));
                completion.get();
            }, code -> session.close(code, "", Callback.NOOP));
        }

        @Override
        public void onWebSocketText(String body) {
            rooms.text(this, body);
        }

        @Override
        public void onWebSocketBinary(ByteBuffer body, Callback callback) {
            rooms.binary(this);
            callback.succeed();
        }

        @Override
        public void onWebSocketClose(int code, String reason, Callback callback) {
            rooms.closed(this);
            callback.succeed();
        }

        @Override
        public void onWebSocketError(Throwable error) {
            rooms.closed(this);
        }
    }

    private static Context ingest(Context ctx) {
        ctx.setResponseHeader(CACHE_CONTROL, NO_STORE).setResponseType(MediaType.json);
        try {
            Workloads.requireMediaType(ctx.header(CONTENT_TYPE, "").value(), JSON_MEDIA_TYPE);
            return ctx.render(Workloads.ingest(ctx.body(Workloads.Batch.class)));
        } catch (Rejection rejection) {
            return ctx.setResponseCode(rejection.status()).render(rejection.body());
        }
    }

    private static final class EventJacksonModule extends Jackson3Module {
        private EventJacksonModule() {
            super(Workloads.eventMapper());
        }

        @Override
        public Object decode(Context ctx, Type type) throws Exception {
            if (type != Workloads.Batch.class) {
                return super.decode(ctx, type);
            }
            var bytes = Workloads.readBatchBody(ctx.body().stream());
            var body = Body.of(ctx, bytes);
            var bounded = new ForwardingContext(ctx) {
                @Override
                public Body body() {
                    return body;
                }
            };
            try {
                return super.decode(bounded, type);
            } catch (JacksonException invalid) {
                throw new Rejection(400, "invalid_batch");
            }
        }
    }

    private static Context upload(Context ctx, Path uploads) throws Exception {
        try {
            Workloads.requireMediaType(ctx.header(CONTENT_TYPE, "").value(), "multipart/form-data");
            var form = uploadForm(ctx);
            var matching = form.files("file");
            if (form.files().size() != 1 || matching.size() != 1) {
                throw new Rejection(400, "invalid_upload");
            }
            var file = matching.getFirst();
            if (!"application/octet-stream".equalsIgnoreCase(file.getContentType())) {
                throw new Rejection(400, "invalid_upload");
            }
            var id = Workloads.documentId(form.toMultimap(), file.getFileName());
            return json(ctx, 201, Workloads.store(uploads, id, file.stream()));
        } catch (Rejection rejection) {
            return json(ctx, rejection.status(), rejection.body());
        }
    }

    private static Formdata uploadForm(Context ctx) {
        try {
            return ctx.form();
        } catch (Exception failure) {
            // Jooby 4.6 forwards Jetty's multipart future failure through the context.
            if (failure instanceof ExecutionException wrapped) {
                var cause = wrapped.getCause();
                if (cause instanceof EOFException) {
                    throw new Rejection(400, "invalid_upload");
                }
                if (cause instanceof IllegalStateException
                        && ("max length exceeded: " + Workloads.MAX_MULTIPART_BYTES).equals(cause.getMessage())) {
                    throw new Rejection(413, "body_too_large");
                }
            }
            throw failure;
        }
    }

    private static Context json(Context ctx, int status, Object value) {
        return ctx.setResponseCode(status).setResponseHeader(CACHE_CONTROL, NO_STORE)
                .setResponseType(JSON_MEDIA_TYPE).render(value);
    }
}
