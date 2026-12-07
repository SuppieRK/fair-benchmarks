package bench.adapter;

import bench.workload.JsonCodecs;
import bench.workload.Rooms;
import bench.workload.Workloads;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.context.annotation.Bean;
import org.springframework.core.ResolvableType;
import org.springframework.core.codec.DecodingException;
import org.springframework.core.io.FileSystemResource;
import org.springframework.core.io.buffer.DataBuffer;
import org.springframework.core.io.buffer.DataBufferLimitException;
import org.springframework.core.io.buffer.DataBufferMatcher;
import org.springframework.core.io.buffer.DefaultDataBufferFactory;
import org.springframework.core.io.buffer.DataBufferUtils;
import org.springframework.core.io.buffer.DataBuffers;
import org.springframework.http.CacheControl;
import org.springframework.http.HttpHeaders;
import org.springframework.http.InvalidMediaTypeException;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.http.codec.ServerCodecConfigurer;
import org.springframework.http.codec.multipart.FilePart;
import org.springframework.http.codec.multipart.FormFieldPart;
import org.springframework.http.codec.multipart.MultipartHttpMessageReader;
import org.springframework.http.codec.multipart.Part;
import org.springframework.http.server.reactive.ServerHttpRequest;
import org.springframework.http.server.reactive.ServerHttpRequestDecorator;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.reactive.handler.SimpleUrlHandlerMapping;
import org.springframework.web.reactive.socket.CloseStatus;
import org.springframework.web.reactive.socket.WebSocketHandler;
import org.springframework.web.reactive.socket.WebSocketMessage;
import org.springframework.web.reactive.socket.WebSocketSession;
import org.springframework.web.server.ContentTooLargeException;
import org.springframework.web.server.ServerWebInputException;
import org.springframework.web.server.UnsupportedMediaTypeStatusException;
import reactor.core.publisher.Flux;
import reactor.core.publisher.Mono;
import reactor.core.scheduler.Schedulers;
import tools.jackson.databind.json.JsonMapper;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.atomic.AtomicLong;

@SpringBootApplication
@RestController
public class Main {
    private static final String BODY_TOO_LARGE = "body_too_large";
    private static final String INVALID_UPLOAD = "invalid_upload";
    private static final String DOCUMENT_ID = "documentId";

    private static final String CACHE_DIRECTORY = System.getenv("BENCH_SPOOL_DIR");
    private static final ResolvableType PART_TYPE = ResolvableType.forClass(Part.class);

    private final Path fixtures;
    private final Path uploads;
    private final Workloads.Catalog catalog;
    private final byte[] webhookKey;
    private final MultipartHttpMessageReader multipart;
    private final Rooms rooms;

    public Main(ServerCodecConfigurer codecs) throws IOException {
        this.fixtures = Path.of(Objects.requireNonNull(System.getenv("BENCH_FIXTURE_DIR")));
        this.uploads = Path.of(Objects.requireNonNull(System.getenv("BENCH_UPLOAD_DIR")));
        this.webhookKey = Files.readAllBytes(Path.of(Objects.requireNonNull(System.getenv("BENCH_SIGNING_KEY_FILE"))));

        this.catalog = Workloads.loadCatalog(fixtures);
        this.multipart = codecs.getReaders().stream()
                .filter(MultipartHttpMessageReader.class::isInstance)
                .map(MultipartHttpMessageReader.class::cast)
                .findFirst()
                .orElseThrow();
        this.rooms = new Rooms();
    }

    static void main() {
        var application = new SpringApplication(Main.class);
        application.setDefaultProperties(Map.of(
                "server.address", "127.0.0.1",
                "server.port", Workloads.port(),
                "spring.webflux.multipart.file-storage-directory", Objects.requireNonNull(CACHE_DIRECTORY),
                "spring.http.codecs.max-in-memory-size", Workloads.MAX_BATCH_BYTES + "B",
                "spring.webflux.multipart.max-disk-usage-per-part", Workloads.MAX_FILE_BYTES + "B"
        ));
        application.run();
    }

    @Bean
    static JsonMapper jsonMapper() {
        return JsonCodecs.httpMapper();
    }

    @Bean
    SimpleUrlHandlerMapping roomWebSockets() {
        WebSocketHandler handler = this::handleRoom;
        return new SimpleUrlHandlerMapping(Map.of("/ws", handler), -1);
    }

    private static Flux<DataBuffer> limitMultipartBody(Flux<DataBuffer> body) {
        var bytes = new AtomicLong();
        return body.handle((buffer, sink) -> {
            if (bytes.addAndGet(buffer.readableByteCount()) > Workloads.MAX_MULTIPART_BYTES) {
                DataBuffers.release(buffer);
                sink.error(new Workloads.Rejection(413, BODY_TOO_LARGE));
            } else {
                sink.next(buffer);
            }
        });
    }

    // Spring 7.1 treats RFC 2046 transport padding as the first part header. Remove only
    // SP/HTAB immediately after a delimiter; raw request bytes have already been counted.
    private static final class BoundaryPadding {
        private final DataBufferMatcher delimiter;
        private boolean afterDelimiter;

        BoundaryPadding(String boundary) {
            var marker = "\r\n--" + boundary;
            delimiter = DataBuffers.matcher(marker.getBytes(StandardCharsets.US_ASCII));
            // The first delimiter starts at byte zero, without the CRLF of later delimiters.
            delimiter.match(DefaultDataBufferFactory.sharedInstance.wrap(new byte[]{'\r', '\n'}));
        }

        List<DataBuffer> normalize(DataBuffer buffer) {
            var parts = new ArrayList<DataBuffer>();
            while (buffer.readableByteCount() > 0) {
                if (afterDelimiter) {
                    var next = buffer.indexOf(value -> value != ' ' && value != '\t', buffer.readPosition());
                    if (next < 0) {
                        break;
                    }
                    buffer.readPosition(next);
                    afterDelimiter = false;
                }
                var end = delimiter.match(buffer);
                if (end < 0) {
                    parts.add(buffer);
                    return parts;
                }
                parts.add(buffer.split(end + 1));
                afterDelimiter = true;
            }
            DataBuffers.release(buffer);
            return parts;
        }
    }

    private static Flux<DataBuffer> normalizeBoundaryPadding(Flux<DataBuffer> body, HttpHeaders headers) {
        final MediaType media;
        try {
            media = headers.getContentType();
        } catch (InvalidMediaTypeException _) {
            throw new Workloads.Rejection(400, INVALID_UPLOAD);
        }
        var boundary = media.getParameter("boundary");
        if (boundary == null || boundary.isEmpty() || boundary.equals("\"\"")) {
            throw new Workloads.Rejection(400, INVALID_UPLOAD);
        }
        if (boundary.length() >= 2 && boundary.startsWith("\"") && boundary.endsWith("\"")) {
            boundary = boundary.substring(1, boundary.length() - 1);
        }
        var padding = new BoundaryPadding(boundary);
        return body.concatMapIterable(padding::normalize, 1);
    }

    private static byte[] copyAndRelease(DataBuffer buffer) {
        try {
            var bytes = new byte[buffer.readableByteCount()];
            buffer.read(bytes);
            return bytes;
        } finally {
            DataBuffers.release(buffer);
        }
    }

    private Mono<Void> handleRoom(WebSocketSession session) {
        var id = session.getId();
        rooms.open(id, text -> session.send(Mono.just(session.textMessage(text))).block(),
                code -> session.close(new CloseStatus(code)).onErrorComplete().subscribe());
        return session.receive()
                .doOnNext(message -> receiveRoomMessage(id, message))
                .doFinally(ignored -> rooms.closed(id))
                .then();
    }

    private void receiveRoomMessage(String id, WebSocketMessage message) {
        try {
            if (message.getType() == WebSocketMessage.Type.TEXT) {
                rooms.text(id, message.getPayloadAsText());
            } else if (message.getType() == WebSocketMessage.Type.BINARY) {
                rooms.binary(id);
            }
        } finally {
            message.release();
        }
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
    public Mono<ResponseEntity<Workloads.UploadAnswer>> upload(ServerHttpRequest request) {
        Workloads.requireMediaType(request.getHeaders().getFirst(HttpHeaders.CONTENT_TYPE),
                MediaType.MULTIPART_FORM_DATA_VALUE);
        Workloads.requireUploadSize(request.getHeaders().getContentLength());
        return normalizeBoundaryPadding(limitMultipartBody(request.getBody()), request.getHeaders())
                .publish(body -> parseAndStoreUpload(request, body), 1)
                .doOnDiscard(DataBuffer.class, DataBuffers::release)
                .single()
                .onErrorMap(DataBufferLimitException.class, ignored -> new Workloads.Rejection(413, BODY_TOO_LARGE))
                .onErrorMap(DecodingException.class, ignored -> new Workloads.Rejection(400, INVALID_UPLOAD))
                .map(answer -> ResponseEntity.status(201).cacheControl(CacheControl.noStore())
                        .contentType(MediaType.APPLICATION_JSON).body(answer));
    }

    private Mono<Workloads.UploadAnswer> parseAndStoreUpload(ServerHttpRequest request, Flux<DataBuffer> body) {
        var bounded = new ServerHttpRequestDecorator(request) {
            @Override
            public Flux<DataBuffer> getBody() {
                return body;
            }
        };
        // Spring finishes parsing at the MIME delimiter. Consume the epilogue before storing the file.
        return Mono.usingWhen(Mono.fromSupplier(ArrayList<Part>::new),
                parts -> multipart.getPartReader().read(PART_TYPE, bounded, Map.of())
                        .onErrorMap(IllegalArgumentException.class, ignored -> new Workloads.Rejection(400, INVALID_UPLOAD))
                        .doOnNext(parts::add).thenMany(body.doOnNext(DataBuffers::release))
                        .then(Mono.defer(() -> storeUpload(parts))),
                parts -> Flux.fromIterable(parts).flatMap(Part::delete).then());
    }

    private Mono<Workloads.UploadAnswer> storeUpload(List<Part> parts) {
        if (parts.size() != 2) {
            return Mono.error(new Workloads.Rejection(400, INVALID_UPLOAD));
        }
        var first = parts.getFirst();
        var last = parts.getLast();
        var fieldPart = first instanceof FormFieldPart ? first : last;
        var filePart = first instanceof FormFieldPart ? last : first;
        if (!(fieldPart instanceof FormFieldPart field) || !(filePart instanceof FilePart file)
                || !DOCUMENT_ID.equals(field.headers().getContentDisposition().getName())
                || !"file".equals(file.headers().getContentDisposition().getName())
                || !MediaType.APPLICATION_OCTET_STREAM_VALUE.equalsIgnoreCase(
                file.headers().getFirst(HttpHeaders.CONTENT_TYPE))) {
            return Mono.error(new Workloads.Rejection(400, INVALID_UPLOAD));
        }
        Workloads.requireFormDisposition(field.headers().get(HttpHeaders.CONTENT_DISPOSITION));
        Workloads.requireFormDisposition(file.headers().get(HttpHeaders.CONTENT_DISPOSITION));
        var id = Workloads.documentId(Map.of(DOCUMENT_ID, List.of(field.value())), file.filename());
        return Mono.fromCallable(() -> Workloads.store(uploads, id,
                        DataBufferUtils.subscriberInputStream(file.content(), 1)))
                .subscribeOn(Schedulers.boundedElastic());
    }

    @GetMapping("/files/{name}")
    public ResponseEntity<FileSystemResource> download(@PathVariable("name") String name) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).contentType(MediaType.APPLICATION_OCTET_STREAM)
                .body(new FileSystemResource(Workloads.download(fixtures, name)));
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
                .onErrorMap(DataBufferLimitException.class, ignored -> new Workloads.Rejection(413, BODY_TOO_LARGE))
                .map(Main::copyAndRelease)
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
            return rejected(new Workloads.Rejection(413, BODY_TOO_LARGE));
        }
    }
}
