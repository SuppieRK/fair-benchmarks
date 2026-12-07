package bench.runner;

import io.gatling.javaapi.core.ChainBuilder;
import io.gatling.javaapi.core.ScenarioBuilder;
import io.gatling.javaapi.core.Session;
import io.gatling.javaapi.core.Simulation;

import java.io.IOException;
import java.io.PrintWriter;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

import static io.gatling.javaapi.core.CoreDsl.*;
import static io.gatling.javaapi.http.HttpDsl.*;
import static java.nio.charset.StandardCharsets.UTF_8;

public final class WebhookSimulation extends Simulation {
    private static final String CACHE_CONTROL = "Cache-Control";
    private static final String CONTENT_TYPE = "Content-Type";
    private static final String CONTENT_ENCODING = "Content-Encoding";
    private static final String JSON_MEDIA = "(?i)^application/json(?:\\s*;\\s*charset=utf-8)?$";
    private static final String[] HEADER_COUNTS = {"typeCount", "jsonCount", "cacheCount", "noStoreCount", "encodingCount"};
    private static final String RAW_BODY = "rawBody";
    private static final String SIGNATURE = "signature";
    private static final String SEQUENCE = "sequence";
    private static final String EXPECTED_STATUS = "expectedStatus";
    private static final String REQUEST_NAME = "requestName";
    private static final String REQUEST_ID = "requestId";
    private static final String ACTUAL_STATUS = "actualStatus";
    private static final String ACTUAL_BODY = "actualBody";
    private static final String LATENCY_MILLIS = "latencyMillis";
    private static final String ADMITTED_AT = "admittedAt";
    private static final String LEGACY_DISPATCH = "dispatchTime";
    private static final long NOT_STARTED = Long.MIN_VALUE;

    private final PrintWriter warmupResponses;
    private final PrintWriter measuredResponses;
    private final PrintWriter admissions;
    private final PrintWriter window;
    private final PrintWriter lanes;
    private final PrintWriter signatures;
    private static final String SIGNATURE_DIGEST = "signatureDigest";
    private static final String LANE = "lane";
    private static final String ENTERED = "entered";
    private final long durationNanos;
    private final AtomicLong startNanos = new AtomicLong(NOT_STARTED);

    public WebhookSimulation() throws IOException {
        var run = Path.of(System.getProperty("bench.webhooks.directory"));
        var target = System.getProperty("bench.webhooks.target");
        var rate = Integer.getInteger("bench.webhooks.rate");
        var peakSeconds = Integer.getInteger("bench.webhooks.peakSeconds", 0);
        durationNanos = Duration.ofSeconds(peakSeconds).toNanos();
        warmupResponses = peakSeconds == 0
                ? new PrintWriter(Files.newBufferedWriter(run.resolve("warmup/received.tsv"), UTF_8))
                : null;
        measuredResponses = new PrintWriter(Files.newBufferedWriter(run.resolve("measurement/received.tsv"), UTF_8));
        var duration = peakSeconds == 0 ? 8 : peakSeconds;
        var concurrency = Integer.getInteger("bench.webhooks.concurrency", 0);
        var count = Integer.getInteger("bench.webhooks.fixtures", rate * duration);
        var measuredDirectory = run.resolve("measurement");
        admissions = peakSeconds == 0
                ? null : new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("admitted.tsv"), UTF_8));
        window = peakSeconds == 0
                ? null : new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("window.tsv"), UTF_8));
        lanes = peakSeconds > 0 && Files.exists(measuredDirectory.resolve("message-recipe.txt"))
                ? new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("lanes.tsv"), UTF_8))
                : null;
        signatures = lanes == null ? null
                : new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("signatures.tsv"), UTF_8));
        var request = requests(measuredDirectory, "measured", count, measuredResponses);
        var measured = peakSeconds == 0
                ? request.injectOpen(rampUsers(rate * duration).during(Duration.ofSeconds(duration)))
                : request.injectOpen(atOnceUsers(concurrency));
        var load = peakSeconds == 0
                ? requests(run.resolve("warmup"), "warmup", rate * 2, warmupResponses)
                    .injectOpen(rampUsers(rate * 2).during(Duration.ofSeconds(2))).andThen(measured)
                : measured;
        setUp(load)
                .protocols(http.baseUrl(target).acceptEncodingHeader("identity").disableWarmUp()
                        .disableFollowRedirect().disableCaching().shareConnections())
                .assertions(global().failedRequests().count().is(0L));
    }

    @Override
    public void after() {
        if (window != null && startNanos.get() != NOT_STARTED) {
            var start = startNanos.get();
            window.println(start + "\t" + (start + durationNanos) + "\t" + System.nanoTime());
        }
        var failed = false;
        for (var writer : new PrintWriter[]{warmupResponses, measuredResponses, admissions, window, lanes, signatures}) {
            if (writer != null) {
                writer.close();
                failed |= writer.checkError();
            }
        }
        if (failed) {
            throw new IllegalStateException("Unable to write webhook evidence");
        }
    }

    private ScenarioBuilder requests(Path directory, String phase, int count, PrintWriter responses)
            throws IOException {
        var templated = Files.exists(directory.resolve("message-recipe.txt"));
        var fixtures = readFixtures(directory, phase, templated ? 120 : count);
        var signer = templated ? MessageTemplate.signer(Files.readString(directory.resolve("signing-key.txt"), UTF_8).strip()) : null;
        var send = sendWebhook(responses);
        if (admissions == null) {
            return scenario(phase).feed(fixtures.iterator())
                    .exec(session -> session.set(LEGACY_DISPATCH, monotonicMillis())).exec(send);
        }
        var nextFixture = new AtomicInteger();
        var users = scenario(phase).exec(session -> {
            if (lanes == null) return session;
            return session.set(LANE, nextFixture.getAndIncrement()).set(ENTERED, System.nanoTime())
                    .set(SIGNATURE_DIGEST, newSignatureDigest());
        });
        return users.asLongAs(session -> withinWindow(), false).on(
                exec(session -> admit(session, fixtures, nextFixture, signer))
                        .doIfOrElse(session -> session.contains(ADMITTED_AT))
                        .then(send)
                        .orElse(pause(session -> Duration.ofNanos(Math.max(0, remainingNanos())))))
                .exec(session -> {
                    if (lanes != null) {
                        MessageDigest digest = session.get(SIGNATURE_DIGEST);
                        signatures.println(session.getInt(LANE) + "\t" + HexFormat.of().formatHex(digest.digest()));
                        lanes.println(session.getInt(LANE) + "\t" + session.getLong(ENTERED) + "\t" + System.nanoTime());
                    }
                    return session;
                });
    }

    private boolean withinWindow() {
        if (startNanos.get() == NOT_STARTED) {
            startNanos.compareAndSet(NOT_STARTED, System.nanoTime());
        }
        return remainingNanos() > 0;
    }

    private long remainingNanos() {
        return durationNanos - (System.nanoTime() - startNanos.get());
    }

    private Session admit(Session session, List<Map<String, Object>> fixtures, AtomicInteger nextFixture, ThreadLocal<javax.crypto.Mac> signer) {
        var clean = session.removeAll(HEADER_COUNTS).removeAll(ADMITTED_AT, ACTUAL_BODY, ACTUAL_STATUS, LATENCY_MILLIS).markAsSucceeded();
        Map<String, Object> fixture;
        if (signer != null) {
            int lane = clean.getInt(LANE);
            long sequence = clean.contains(SEQUENCE) ? clean.getLong(SEQUENCE) : 0;
            var template = fixtures.get((int) ((lane * 8L + sequence) % fixtures.size()));
            var original = (String) template.get(REQUEST_ID);
            var id = MessageTemplate.id(original, lane, sequence);
            var body = ((String) template.get(RAW_BODY)).replace(original, id);
            var status = (int) template.get(EXPECTED_STATUS);
            fixture = Map.of(REQUEST_ID, id, RAW_BODY, body, SIGNATURE,
                    MessageTemplate.signature(signer.get(), body, status == 200),
                    EXPECTED_STATUS, status, REQUEST_NAME, template.get(REQUEST_NAME));
            clean = clean.set(SEQUENCE, sequence + 1);
        } else {
            var index = nextFixture.getAndIncrement();
            if (index >= fixtures.size()) return clean;
            fixture = fixtures.get(index);
        }
        var now = System.nanoTime();
        if (now - startNanos.get() >= durationNanos) return clean;
        admissions.println(fixture.get(REQUEST_ID) + "\t" + now);
        return clean.setAll(fixture).set(ADMITTED_AT, now);
    }

    private static MessageDigest newSignatureDigest() {
        try {
            return MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException error) {
            throw new IllegalStateException(error);
        }
    }

    private static String signatureHeader(Session session) {
        String signature = session.getString(SIGNATURE);
        if (session.contains(SIGNATURE_DIGEST)) {
            MessageDigest digest = session.get(SIGNATURE_DIGEST);
            digest.update((session.getString(REQUEST_ID) + "\t" + signature + "\n").getBytes(UTF_8));
        }
        return signature;
    }

    private ChainBuilder sendWebhook(PrintWriter responses) {
        return exec(http("#{requestName}").post("/webhooks")
                .header("X-Benchmark-Signature", WebhookSimulation::signatureHeader)
                .body(StringBody(session -> session.getString(RAW_BODY))).asJson()
                .requestTimeout(Duration.ofSeconds(3))
                .check(status().saveAs(ACTUAL_STATUS), bodyBytes().saveAs(ACTUAL_BODY),
                        responseTimeInMillis().saveAs(LATENCY_MILLIS),
                        header(CONTENT_TYPE).count().withDefault(0).saveAs(HEADER_COUNTS[0]),
                        headerRegex(CONTENT_TYPE, JSON_MEDIA).count().withDefault(0).saveAs(HEADER_COUNTS[1]),
                        header(CACHE_CONTROL).count().withDefault(0).saveAs(HEADER_COUNTS[2]),
                        headerRegex(CACHE_CONTROL, "^no-store$").count().withDefault(0).saveAs(HEADER_COUNTS[3]),
                        header(CONTENT_ENCODING).count().withDefault(0).saveAs(HEADER_COUNTS[4]),
                        status().is(session -> session.getInt(EXPECTED_STATUS)),
                        header(CONTENT_TYPE).count().is(1), headerRegex(CONTENT_TYPE, JSON_MEDIA).exists(),
                        header(CACHE_CONTROL).count().is(1), header(CACHE_CONTROL).is("no-store"),
                        header(CONTENT_ENCODING).notExists()))
                .exec(session -> recordResponse(session, responses));
    }

    private static List<Map<String, Object>> readFixtures(Path window, String phase, int count) throws IOException {
        var fixtures = new ArrayList<Map<String, Object>>();
        for (var line : Files.readAllLines(window.resolve("corpus.tsv"), UTF_8)) {
            var fields = line.split("\t", 5);
            var status = Integer.parseInt(fields[1]);
            fixtures.add(Map.of(REQUEST_ID, fields[0], EXPECTED_STATUS, status, SIGNATURE, fields[2],
                    RAW_BODY, fields.length == 5 ? fields[4]
                        : Files.readString(window.resolve("requests").resolve(fields[0] + ".json"), UTF_8),
                    REQUEST_NAME, phase + (status == 200 ? "_valid" : "_invalid")));
        }
        if (fixtures.size() != count) {
            throw new IllegalArgumentException("Fixture count differs from the injection schedule: " + window);
        }
        return fixtures;
    }

    private Session recordResponse(Session session, PrintWriter responses) {
        var recordedAt = admissions == null ? monotonicMillis() : System.nanoTime();
        var issuedAt = session.getLong(admissions == null ? LEGACY_DISPATCH : ADMITTED_AT);
        if (!session.contains(ACTUAL_BODY) || !session.contains(ACTUAL_STATUS) || !session.contains(LATENCY_MILLIS)) {
            if (admissions != null) {
                responses.println(session.getString(REQUEST_ID) + "\t-\t\t"
                        + issuedAt + "\t" + recordedAt + "\t0\tfalse\t" + headerProof(session));
            }
            return session.markAsFailed();
        }
        var body = Base64.getEncoder().encodeToString(session.get(ACTUAL_BODY));
        responses.println(session.getString(REQUEST_ID) + "\t" + session.getInt(ACTUAL_STATUS) + "\t" + body
                + "\t" + issuedAt + "\t" + recordedAt + "\t" + session.getInt(LATENCY_MILLIS)
                + (admissions == null ? "" : "\t" + !session.isFailed() + "\t" + headerProof(session)));
        return session;
    }

    private static String headerProof(Session session) {
        var proof = new java.util.StringJoiner(",");
        for (String key : HEADER_COUNTS) {
            proof.add(session.contains(key) ? Integer.toString(session.getInt(key)) : "-");
        }
        return proof.toString();
    }

    private static long monotonicMillis() {
        return System.nanoTime() / 1_000_000L;
    }
}
