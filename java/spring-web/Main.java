package bench.adapter;

import bench.workload.Workloads;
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
import org.springframework.web.HttpMediaTypeNotSupportedException;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.servlet.mvc.method.annotation.RequestBodyAdviceAdapter;
import tools.jackson.databind.json.JsonMapper;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Type;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;

@SpringBootApplication
@RestController
public class Main {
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
            var bytes = input.getBody().readNBytes(Workloads.MAX_BATCH_BYTES + 1);
            Workloads.requireBatchSize(bytes.length);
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
