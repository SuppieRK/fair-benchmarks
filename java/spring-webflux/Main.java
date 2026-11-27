package bench.adapter;

import bench.workload.Workloads;
import bench.workload.Rooms;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.web.server.reactive.context.ReactiveWebServerApplicationContext;
import org.springframework.context.annotation.Bean;
import org.springframework.core.io.buffer.DataBufferLimitException;
import org.springframework.core.io.buffer.DataBufferUtils;
import org.springframework.http.CacheControl;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.http.server.reactive.ServerHttpRequest;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.server.ContentTooLargeException;
import org.springframework.web.server.ServerWebInputException;
import org.springframework.web.server.UnsupportedMediaTypeStatusException;
import org.springframework.web.reactive.handler.SimpleUrlHandlerMapping;
import org.springframework.web.reactive.socket.CloseStatus;
import org.springframework.web.reactive.socket.WebSocketMessage;
import org.springframework.web.reactive.socket.WebSocketHandler;
import reactor.core.publisher.Mono;
import tools.jackson.databind.json.JsonMapper;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;

@SpringBootApplication
@RestController
public class Main {
    private final List<Workloads.CatalogItem> catalog;
    private final byte[] webhookKey;
    private final Rooms rooms = new Rooms();

    public Main() throws IOException {
        catalog = Workloads.loadCatalog(Path.of(System.getenv("BENCH_FIXTURE_DIR")));
        webhookKey = Files.readAllBytes(Path.of(System.getenv("BENCH_SIGNING_KEY_FILE")));
    }

    @Bean
    SimpleUrlHandlerMapping roomWebSockets() {
        WebSocketHandler handler = session -> {
            var id = session.getId();
            rooms.open(id, text -> session.send(Mono.just(session.textMessage(text))).block(),
                    code -> session.close(new CloseStatus(code)).onErrorComplete().subscribe());
            return session.receive().doOnNext(message -> {
                try {
                    if (message.getType() == WebSocketMessage.Type.TEXT) {
                        rooms.text(id, message.getPayloadAsText());
                    } else if (message.getType() == WebSocketMessage.Type.BINARY) {
                        rooms.binary(id);
                    }
                } finally {
                    message.release();
                }
            }).doFinally(ignored -> rooms.closed(id)).then();
        };
        return new SimpleUrlHandlerMapping(Map.of("/ws", handler), -1);
    }

    public static void main(String[] args) throws IOException {
        var application = new SpringApplication(Main.class);
        application.setDefaultProperties(Map.of("server.address", "127.0.0.1", "server.port", "0",
                "spring.http.codecs.max-in-memory-size", Workloads.MAX_BATCH_BYTES + "B"));
        var context = (ReactiveWebServerApplicationContext) application.run(args);
        Files.writeString(Path.of(System.getenv("BENCH_PORT_FILE")), context.getWebServer().getPort() + "\n");
    }

    @GetMapping(value = "/health", produces = "text/plain;charset=UTF-8")
    public ResponseEntity<String> health() {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body("ok\n");
    }

    @Bean
    JsonMapper jsonMapper() {
        return Workloads.eventMapper();
    }

    @PostMapping(value = "/events", consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Workloads.BatchAnswer> events(@RequestBody Workloads.Batch batch) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore())
                .contentType(MediaType.APPLICATION_JSON).body(Workloads.ingest(batch));
    }

    @GetMapping("/catalog")
    public ResponseEntity<Workloads.CatalogPage> catalog(ServerHttpRequest request) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore())
                .contentType(MediaType.APPLICATION_JSON).body(Workloads.page(catalog, request.getQueryParams()));
    }

    @PostMapping("/webhooks")
    public Mono<ResponseEntity<Workloads.HookAnswer>> webhook(ServerHttpRequest request) {
        Workloads.requireMediaType(request.getHeaders().getFirst(HttpHeaders.CONTENT_TYPE),
                MediaType.APPLICATION_JSON_VALUE);
        var signatures = request.getHeaders().getOrEmpty(Workloads.WEBHOOK_SIGNATURE);
        return DataBufferUtils.join(request.getBody(), Workloads.MAX_WEBHOOK_BYTES)
                .onErrorMap(DataBufferLimitException.class, ignored -> new Workloads.Rejection(413, "body_too_large"))
                .map(buffer -> {
                    try {
                        var bytes = new byte[buffer.readableByteCount()];
                        buffer.read(bytes);
                        return bytes;
                    } finally {
                        DataBufferUtils.release(buffer);
                    }
                })
                .defaultIfEmpty(new byte[0])
                .map(bytes -> ResponseEntity.ok().cacheControl(CacheControl.noStore())
                        .contentType(MediaType.APPLICATION_JSON).body(Workloads.webhook(bytes, webhookKey, signatures)));
    }

    @RestControllerAdvice
    static class EventErrors {
        @ExceptionHandler(Workloads.Rejection.class)
        ResponseEntity<Map<String, String>> rejected(Workloads.Rejection rejection) {
            return ResponseEntity.status(rejection.status()).cacheControl(CacheControl.noStore())
                    .contentType(MediaType.APPLICATION_JSON).body(rejection.body());
        }

        @ExceptionHandler(ServerWebInputException.class)
        ResponseEntity<Map<String, String>> invalidBatch() {
            return rejected(new Workloads.Rejection(400, "invalid_batch"));
        }

        @ExceptionHandler(UnsupportedMediaTypeStatusException.class)
        ResponseEntity<Map<String, String>> unsupportedMediaType() {
            return rejected(new Workloads.Rejection(415, "unsupported_media_type"));
        }

        @ExceptionHandler(ContentTooLargeException.class)
        ResponseEntity<Map<String, String>> bodyTooLarge() {
            return rejected(new Workloads.Rejection(413, "body_too_large"));
        }
    }
}
