package bench.adapter;

import io.javalin.Javalin;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;

public final class Main {
    public static void main(String[] args) throws IOException {
        var app = Javalin.create(config -> config.routes.get("/health", ctx -> ctx
                .header("Cache-Control", "no-store")
                .contentType("text/plain; charset=utf-8")
                .result("ok\n"))).start("127.0.0.1", 0);
        Files.writeString(Path.of(System.getenv("BENCH_PORT_FILE")), app.port() + "\n");
    }
}
