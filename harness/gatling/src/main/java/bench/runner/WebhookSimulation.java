package bench.runner;

import io.gatling.javaapi.core.ScenarioBuilder;
import io.gatling.javaapi.core.Session;
import io.gatling.javaapi.core.Simulation;

import java.io.IOException;
import java.io.PrintWriter;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.Map;

import static io.gatling.javaapi.core.CoreDsl.*;
import static io.gatling.javaapi.http.HttpDsl.*;
import static java.nio.charset.StandardCharsets.UTF_8;

public final class WebhookSimulation extends Simulation {
    private static final String ACTUAL_STATUS = "actualStatus";
    private static final String ACTUAL_BODY = "actualBody";
    private static final String LATENCY_MILLIS = "latencyMillis";

    private final PrintWriter warmupResponses;
    private final PrintWriter measuredResponses;

    public WebhookSimulation() throws IOException {
        var run = Path.of(System.getProperty("bench.webhooks.directory"));
        var target = System.getProperty("bench.webhooks.target");
        var rate = Integer.getInteger("bench.webhooks.rate");
        warmupResponses = new PrintWriter(Files.newBufferedWriter(run.resolve("warmup/received.tsv"), UTF_8));
        measuredResponses = new PrintWriter(Files.newBufferedWriter(run.resolve("measurement/received.tsv"), UTF_8));
        var warmup = requests(run.resolve("warmup"), "warmup", rate * 2, warmupResponses);
        var measured = requests(run.resolve("measurement"), "measured", rate * 8, measuredResponses);
        setUp(warmup.injectOpen(rampUsers(rate * 2).during(Duration.ofSeconds(2)))
                .andThen(measured.injectOpen(rampUsers(rate * 8).during(Duration.ofSeconds(8)))))
                .protocols(http.baseUrl(target).acceptEncodingHeader("identity").disableWarmUp()
                        .disableFollowRedirect().disableCaching().shareConnections())
                .assertions(global().failedRequests().count().is(0L));
    }

    @Override
    public void after() {
        warmupResponses.close();
        measuredResponses.close();
        if (warmupResponses.checkError() || measuredResponses.checkError()) {
            throw new IllegalStateException("Unable to write webhook response evidence");
        }
    }

    private ScenarioBuilder requests(Path window, String phase, int count, PrintWriter responses) throws IOException {
        var fixtures = readFixtures(window, phase, count);
        return scenario(phase).feed(fixtures.iterator())
                .exec(session -> session.set("dispatchMillis", monotonicMillis()))
                .exec(http("#{requestName}").post("/webhooks")
                        .header("X-Benchmark-Signature", "#{signature}")
                        .body(StringBody(session -> session.getString("rawBody"))).asJson()
                        .requestTimeout(Duration.ofSeconds(3))
                        .check(status().saveAs(ACTUAL_STATUS),
                                status().is(session -> session.getInt("expectedStatus")),
                                header("Cache-Control").is("no-store"), header("Content-Encoding").notExists(),
                                headerRegex("Content-Type", "(?i)^application/json(?:\\s*;\\s*charset=utf-8)?$").exists(),
                                bodyBytes().saveAs(ACTUAL_BODY), responseTimeInMillis().saveAs(LATENCY_MILLIS)))
                .exec(session -> recordResponse(session, responses));
    }

    private static List<Map<String, Object>> readFixtures(Path window, String phase, int count) throws IOException {
        var fixtures = new ArrayList<Map<String, Object>>();
        for (var line : Files.readAllLines(window.resolve("corpus.tsv"), UTF_8)) {
            var fields = line.split("\t", 4);
            var status = Integer.parseInt(fields[1]);
            fixtures.add(Map.of("requestId", fields[0], "expectedStatus", status, "signature", fields[2],
                    "rawBody", Files.readString(window.resolve("requests").resolve(fields[0] + ".json"), UTF_8),
                    "requestName", phase + (status == 200 ? "_valid" : "_invalid")));
        }
        if (fixtures.size() != count) {
            throw new IllegalArgumentException("Fixture count differs from the injection schedule: " + window);
        }
        return fixtures;
    }

    private static Session recordResponse(Session session, PrintWriter responses) {
        if (!session.contains(ACTUAL_BODY) || !session.contains(ACTUAL_STATUS) || !session.contains(LATENCY_MILLIS)) {
            return session.markAsFailed();
        }
        var body = Base64.getEncoder().encodeToString(session.get(ACTUAL_BODY));
        responses.println(session.getString("requestId") + "\t" + session.getInt(ACTUAL_STATUS) + "\t" + body
                + "\t" + session.getLong("dispatchMillis") + "\t" + monotonicMillis() + "\t" + session.getInt(LATENCY_MILLIS));
        return session;
    }

    private static long monotonicMillis() {
        return System.nanoTime() / 1_000_000L;
    }
}
