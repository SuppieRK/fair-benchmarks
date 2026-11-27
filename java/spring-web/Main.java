package bench.adapter;

import bench.workload.Workloads;
import bench.workload.Rooms;
import jakarta.servlet.http.HttpServletRequest;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.web.server.context.WebServerApplicationContext;
import org.springframework.context.annotation.Bean;
import org.springframework.core.MethodParameter;
import org.springframework.http.CacheControl;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpInputMessage;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.http.converter.HttpMessageConverter;
import org.springframework.http.converter.HttpMessageNotReadableException;
import org.springframework.util.MultiValueMap;
import org.springframework.web.HttpMediaTypeNotSupportedException;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.servlet.mvc.method.annotation.RequestBodyAdviceAdapter;
import org.springframework.web.socket.BinaryMessage;
import org.springframework.web.socket.CloseStatus;
import org.springframework.web.socket.TextMessage;
import org.springframework.web.socket.WebSocketSession;
import org.springframework.web.socket.config.annotation.EnableWebSocket;
import org.springframework.web.socket.config.annotation.WebSocketConfigurer;
import org.springframework.web.socket.config.annotation.WebSocketHandlerRegistry;
import org.springframework.web.socket.handler.AbstractWebSocketHandler;
import tools.jackson.databind.json.JsonMapper;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Type;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Collections;
import java.util.List;
import java.util.Map;

@SpringBootApplication
@RestController
@EnableWebSocket
public class Main implements WebSocketConfigurer {
    private final List<Workloads.CatalogItem> catalog;
    private final byte[] webhookKey;
    private final Rooms rooms = new Rooms();

    public Main() throws IOException {
        catalog = Workloads.loadCatalog(Path.of(System.getenv("BENCH_FIXTURE_DIR")));
        webhookKey = Files.readAllBytes(Path.of(System.getenv("BENCH_SIGNING_KEY_FILE")));
    }

    @Override
    public void registerWebSocketHandlers(WebSocketHandlerRegistry registry) {
        registry.addHandler(new AbstractWebSocketHandler() {
            @Override
            public void afterConnectionEstablished(WebSocketSession session) {
                rooms.open(session.getId(), text -> session.sendMessage(new TextMessage(text)), code -> {
                    try {
                        session.close(new CloseStatus(code));
                    } catch (IOException ignored) {
                        // The transport may already have closed.
                    }
                });
            }

            @Override
            protected void handleTextMessage(WebSocketSession session, TextMessage message) {
                rooms.text(session.getId(), message.getPayload());
            }

            @Override
            protected void handleBinaryMessage(WebSocketSession session, BinaryMessage message) {
                rooms.binary(session.getId());
            }

            @Override
            public void afterConnectionClosed(WebSocketSession session, CloseStatus status) {
                rooms.closed(session.getId());
            }

            @Override
            public void handleTransportError(WebSocketSession session, Throwable error) {
                rooms.closed(session.getId());
            }
        }, "/ws");
    }

    public static void main(String[] args) throws IOException {
        var application = new SpringApplication(Main.class);
        application.setDefaultProperties(Map.of("server.address", "127.0.0.1", "server.port", "0"));
        var context = (WebServerApplicationContext) application.run(args);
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
    public ResponseEntity<Workloads.CatalogPage> catalog(@RequestParam MultiValueMap<String, String> query) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore())
                .contentType(MediaType.APPLICATION_JSON).body(Workloads.page(catalog, query));
    }

    @PostMapping("/webhooks")
    public ResponseEntity<Workloads.HookAnswer> webhook(HttpServletRequest request) throws IOException {
        Workloads.requireMediaType(request.getContentType(), MediaType.APPLICATION_JSON_VALUE);
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).contentType(MediaType.APPLICATION_JSON)
                .body(Workloads.webhook(request.getInputStream(), webhookKey,
                        Collections.list(request.getHeaders(Workloads.WEBHOOK_SIGNATURE))));
    }

    @RestControllerAdvice
    static class EventBodyAdvice extends RequestBodyAdviceAdapter {
        @Override
        public boolean supports(MethodParameter parameter, Type target,
                                Class<? extends HttpMessageConverter<?>> converter) {
            return target == Workloads.Batch.class;
        }

        @Override
        public HttpInputMessage beforeBodyRead(HttpInputMessage input, MethodParameter parameter,
                                               Type target, Class<? extends HttpMessageConverter<?>> converter)
                throws IOException {
            var bytes = Workloads.readBatchBody(input.getBody());
            var body = new ByteArrayInputStream(bytes);
            var headers = new HttpHeaders();
            headers.setContentType(MediaType.APPLICATION_JSON);
            return new HttpInputMessage() {
                @Override
                public InputStream getBody() {
                    return body;
                }

                @Override
                public HttpHeaders getHeaders() {
                    return headers;
                }
            };
        }

        @ExceptionHandler(Workloads.Rejection.class)
        ResponseEntity<Map<String, String>> rejected(Workloads.Rejection rejection) {
            return ResponseEntity.status(rejection.status()).cacheControl(CacheControl.noStore())
                    .contentType(MediaType.APPLICATION_JSON).body(rejection.body());
        }

        @ExceptionHandler(HttpMessageNotReadableException.class)
        ResponseEntity<Map<String, String>> invalidBatch() {
            return rejected(new Workloads.Rejection(400, "invalid_batch"));
        }

        @ExceptionHandler(HttpMediaTypeNotSupportedException.class)
        ResponseEntity<Map<String, String>> unsupportedMediaType() {
            return rejected(new Workloads.Rejection(415, "unsupported_media_type"));
        }
    }
}
