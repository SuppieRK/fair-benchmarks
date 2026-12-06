package bench.adapter;

import bench.workload.JsonCodecs;
import bench.workload.Rooms;
import bench.workload.Workloads;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.Part;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.context.annotation.Bean;
import org.springframework.core.MethodParameter;
import org.springframework.core.io.FileSystemResource;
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
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.multipart.MaxUploadSizeExceededException;
import org.springframework.web.multipart.MultipartException;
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
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.NoSuchAlgorithmException;
import java.util.Collection;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.Objects;

@SpringBootApplication
@RestController
@EnableWebSocket
public class Main implements WebSocketConfigurer {
    private static final String CACHE_DIRECTORY = System.getenv("BENCH_SPOOL_DIR");

    private final Path fixtures;
    private final Path uploads;
    private final Workloads.Catalog catalog;
    private final byte[] webhookKey;
    private final Rooms rooms;

    public Main() throws IOException {
        this.fixtures = Path.of(Objects.requireNonNull(System.getenv("BENCH_FIXTURE_DIR")));
        this.uploads = Path.of(Objects.requireNonNull(System.getenv("BENCH_UPLOAD_DIR")));
        this.webhookKey = Files.readAllBytes(Path.of(Objects.requireNonNull(System.getenv("BENCH_SIGNING_KEY_FILE"))));

        this.catalog = Workloads.loadCatalog(fixtures);
        this.rooms = new Rooms();
    }

    static void main() {
        var application = new SpringApplication(Main.class);
        application.setDefaultProperties(Map.of(
                "server.address", "127.0.0.1",
                "server.port", Workloads.port(),
                "spring.servlet.multipart.location", Objects.requireNonNull(CACHE_DIRECTORY),
                "spring.servlet.multipart.max-file-size", Workloads.MAX_FILE_BYTES + "B",
                "spring.servlet.multipart.max-request-size", Workloads.MAX_MULTIPART_BYTES + "B"));
        application.run();
    }

    private static String readDocumentId(Part part) throws IOException {
        try (var field = part.getInputStream()) {
            return new String(field.readNBytes(65), StandardCharsets.UTF_8);
        }
    }

    @Bean
    JsonMapper jsonMapper() {
        return JsonCodecs.httpMapper();
    }

    @Override
    public void registerWebSocketHandlers(WebSocketHandlerRegistry registry) {
        registry.addHandler(new RoomHandler(), "/ws");
    }

    @GetMapping(value = "/health", produces = "text/plain;charset=UTF-8")
    public ResponseEntity<String> health() {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body("ok\n");
    }

    @PostMapping(value = "/events", consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Workloads.BatchAnswer> events(@RequestBody Workloads.Batch batch) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore())
                .contentType(MediaType.APPLICATION_JSON).body(Workloads.ingest(batch));
    }

    @PostMapping("/uploads")
    public ResponseEntity<Workloads.UploadAnswer> upload(HttpServletRequest request)
            throws IOException, ServletException, NoSuchAlgorithmException {
        Workloads.requireMediaType(request.getContentType(), MediaType.MULTIPART_FORM_DATA_VALUE);
        Workloads.requireUploadSize(request.getContentLengthLong());
        var answer = storeUpload(request.getParts());
        return ResponseEntity.status(201).cacheControl(CacheControl.noStore()).contentType(MediaType.APPLICATION_JSON)
                .body(answer);
    }

    private Workloads.UploadAnswer storeUpload(Collection<Part> parts) throws IOException, NoSuchAlgorithmException {
        for (var part : parts) {
            Workloads.requireFormDisposition(part.getHeaders("Content-Disposition"));
        }
        var ids = parts.stream().filter(part -> part.getName().equals("documentId")
                && part.getSubmittedFileName() == null).toList();
        var files = parts.stream().filter(part -> part.getName().equals("file")
                && part.getSubmittedFileName() != null).toList();
        if (parts.size() != 2 || ids.size() != 1 || files.size() != 1
                || !MediaType.APPLICATION_OCTET_STREAM_VALUE.equalsIgnoreCase(files.getFirst().getContentType())) {
            throw new Workloads.Rejection(400, "invalid_upload");
        }
        Part file = files.getFirst();
        var id = Workloads.documentId(Map.of("documentId", List.of(readDocumentId(ids.getFirst()))),
                file.getSubmittedFileName());
        return Workloads.store(uploads, id, file.getInputStream());
    }

    @GetMapping("/files/{name}")
    public ResponseEntity<FileSystemResource> download(@PathVariable("name") String name) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).contentType(MediaType.APPLICATION_OCTET_STREAM)
                .body(new FileSystemResource(Workloads.download(fixtures, name)));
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

        @ExceptionHandler(MaxUploadSizeExceededException.class)
        ResponseEntity<Map<String, String>> uploadTooLarge() {
            return rejected(new Workloads.Rejection(413, "body_too_large"));
        }

        @ExceptionHandler(MultipartException.class)
        ResponseEntity<Map<String, String>> invalidUpload() {
            return rejected(new Workloads.Rejection(400, "invalid_upload"));
        }
    }

    private final class RoomHandler extends AbstractWebSocketHandler {
        private static void closeSession(WebSocketSession session, int code) {
            try {
                session.close(new CloseStatus(code));
            } catch (IOException _) {
                // The transport may already have closed.
            }
        }

        @Override
        public void afterConnectionEstablished(WebSocketSession session) {
            rooms.open(session.getId(), text -> session.sendMessage(new TextMessage(text)),
                    code -> closeSession(session, code));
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
    }
}
