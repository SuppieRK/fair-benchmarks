package bench.adapter;

import bench.workload.Workloads;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.web.server.reactive.context.ReactiveWebServerApplicationContext;
import org.springframework.context.annotation.Bean;
import org.springframework.http.CacheControl;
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

    public Main() throws IOException {
        catalog = Workloads.loadCatalog(Path.of(System.getenv("BENCH_FIXTURE_DIR")));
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
