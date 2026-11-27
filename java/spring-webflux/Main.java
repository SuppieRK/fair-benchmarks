package bench.adapter;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.web.server.reactive.context.ReactiveWebServerApplicationContext;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;

@SpringBootApplication
@RestController
public class Main {
    public static void main(String[] args) throws IOException {
        var application = new SpringApplication(Main.class);
        application.setDefaultProperties(Map.of("server.address", "127.0.0.1", "server.port", "0"));
        var context = (ReactiveWebServerApplicationContext) application.run(args);
        Files.writeString(Path.of(System.getenv("BENCH_PORT_FILE")), context.getWebServer().getPort() + "\n");
    }

    @GetMapping(value = "/health", produces = "text/plain;charset=UTF-8")
    public ResponseEntity<String> health() {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body("ok\n");
    }
}
