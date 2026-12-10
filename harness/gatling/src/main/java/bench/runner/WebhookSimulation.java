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
    private static final long NOT_STARTED = Long.MIN_VALUE;

    private final PrintWriter measuredResponses;
    private final PrintWriter admissions;
    private final PrintWriter window;
    private final PrintWriter lanes;
    private final PrintWriter signatures;
    private final Path warmupFile;
    private static final String SIGNATURE_DIGEST = "signatureDigest";
    private static final String LANE = "lane";
    private static final String ENTERED = "entered";
    private final long durationNanos;
    private final Duration connectionSpread;
    private final int concurrency;
    private final AtomicInteger warmedConnections = new AtomicInteger();
    private final AtomicLong startNanos = new AtomicLong(NOT_STARTED);
    private volatile long openingNanos;

    public WebhookSimulation() throws IOException {
        var run = Path.of(System.getProperty("bench.webhooks.directory"));
        var target = System.getProperty("bench.webhooks.target");
        var seconds = Integer.getInteger("bench.webhooks.seconds", 0);
        concurrency = Integer.getInteger("bench.webhooks.concurrency", 0);
        connectionSpread = Duration.ofSeconds(Integer.getInteger("bench.webhooks.connectionSpread", 0));
        if (seconds < 1 || concurrency < 1 || connectionSpread.isZero() || connectionSpread.isNegative()) {
            throw new IllegalArgumentException("Webhook duration, concurrency and connection spread must be positive");
        }
        durationNanos = Duration.ofSeconds(seconds).toNanos();
        var measuredDirectory = run.resolve("measurement");
        measuredResponses = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("received.tsv"), UTF_8));
        admissions = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("admitted.tsv"), UTF_8));
        window = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("window.tsv"), UTF_8));
        lanes = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("lanes.tsv"), UTF_8));
        signatures = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("signatures.tsv"), UTF_8));
        warmupFile = measuredDirectory.resolve("connection-warmup.tsv");
        // Every user primes its own HTTP pool and keeps it throughout the timed loop.
        setUp(requests(measuredDirectory).injectOpen(rampUsers(concurrency).during(connectionSpread)))
                .protocols(http.baseUrl(target).acceptEncodingHeader("identity").disableWarmUp()
                        .disableFollowRedirect().disableCaching())
                .assertions(global().failedRequests().count().is(0L));
    }

    @Override
    public void before() {
        openingNanos = System.nanoTime();
    }

    @Override
    public void after() {
        if (startNanos.get() != NOT_STARTED) {
            var start = startNanos.get();
            window.println(start + "\t" + (start + durationNanos) + "\t" + System.nanoTime());
        }
        var failed = false;
        for (var writer : new PrintWriter[]{measuredResponses, admissions, window, lanes, signatures}) {
            writer.close();
            failed |= writer.checkError();
        }
        if (failed) {
            throw new IllegalStateException("Unable to write webhook evidence");
        }
        try {
            Files.writeString(warmupFile, openingNanos + "\t" + startNanos.get() + "\t"
                    + connectionSpread.toNanos() + "\t" + warmedConnections.get() + "\n", UTF_8);
        } catch (IOException error) {
            throw new java.io.UncheckedIOException(error);
        }
    }

    private ScenarioBuilder requests(Path directory) throws IOException {
        var fixtures = readFixtures(directory);
        var signer = MessageTemplate.signer(Files.readString(directory.resolve("signing-key.txt"), UTF_8).strip());
        var nextLane = new AtomicInteger();
        var users = scenario("measured")
                .exec(session -> session.set(LANE, nextLane.getAndIncrement())
                        .set(ENTERED, System.nanoTime()).set(SIGNATURE_DIGEST, newSignatureDigest()))
                .exec(primeConnection());
        return users.asLongAs(session -> withinWindow(), false).on(
                exec(session -> admit(session, fixtures, signer))
                        .doIfOrElse(session -> session.contains(ADMITTED_AT))
                        .then(sendWebhook())
                        .orElse(pause(session -> Duration.ofNanos(Math.max(0, remainingNanos())))))
                .exec(session -> {
                    MessageDigest digest = session.get(SIGNATURE_DIGEST);
                    signatures.println(session.getInt(LANE) + "\t" + HexFormat.of().formatHex(digest.digest()));
                    lanes.println(session.getInt(LANE) + "\t" + session.getLong(ENTERED) + "\t" + System.nanoTime());
                    return session;
                });
    }

    private ChainBuilder primeConnection() {
        return exec(http("connection readiness").get("/health")
                    .requestTimeout(Duration.ofSeconds(3))
                    .check(status().is(200), bodyString().is("ok\n"),
                            headerRegex("Connection", "(?i).*\\bclose\\b.*").notExists()))
                .exitHereIfFailed()
                .exec(session -> {
                    if (warmedConnections.incrementAndGet() == concurrency) {
                        startNanos.set(System.nanoTime());
                    }
                    return session;
                })
                .asLongAs(session -> waitingForConnections(), false).on(pause(Duration.ofMillis(10)))
                .exec(session -> startNanos.get() == NOT_STARTED ? session.markAsFailed() : session)
                .exitHereIfFailed();
    }

    private boolean waitingForConnections() {
        return startNanos.get() == NOT_STARTED
                && System.nanoTime() - openingNanos < connectionSpread.plusSeconds(5).toNanos();
    }

    private boolean withinWindow() {
        return remainingNanos() > 0;
    }

    private long remainingNanos() {
        return durationNanos - (System.nanoTime() - startNanos.get());
    }

    private Session admit(Session session, List<Map<String, Object>> fixtures, ThreadLocal<javax.crypto.Mac> signer) {
        var clean = session.removeAll(HEADER_COUNTS).removeAll(ADMITTED_AT, ACTUAL_BODY, ACTUAL_STATUS, LATENCY_MILLIS).markAsSucceeded();
        int lane = clean.getInt(LANE);
        long sequence = clean.contains(SEQUENCE) ? clean.getLong(SEQUENCE) : 0;
        var template = fixtures.get((int) ((lane * 8L + sequence) % fixtures.size()));
        var original = (String) template.get(REQUEST_ID);
        var id = MessageTemplate.id(original, lane, sequence);
        var body = ((String) template.get(RAW_BODY)).replace(original, id);
        var status = (int) template.get(EXPECTED_STATUS);
        var fixture = Map.of(REQUEST_ID, id, RAW_BODY, body, SIGNATURE,
                MessageTemplate.signature(signer.get(), body, status == 200),
                EXPECTED_STATUS, status, REQUEST_NAME, template.get(REQUEST_NAME));
        var now = System.nanoTime();
        if (now - startNanos.get() >= durationNanos) return clean;
        admissions.println(id + "\t" + now);
        return clean.setAll(fixture).set(SEQUENCE, sequence + 1).set(ADMITTED_AT, now);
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
        MessageDigest digest = session.get(SIGNATURE_DIGEST);
        digest.update((session.getString(REQUEST_ID) + "\t" + signature + "\n").getBytes(UTF_8));
        return signature;
    }

    private ChainBuilder sendWebhook() {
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
                .exec(this::recordResponse);
    }

    private static List<Map<String, Object>> readFixtures(Path window) throws IOException {
        var fixtures = new ArrayList<Map<String, Object>>();
        for (var line : Files.readAllLines(window.resolve("corpus.tsv"), UTF_8)) {
            var fields = line.split("\t", 5);
            var status = Integer.parseInt(fields[1]);
            fixtures.add(Map.of(REQUEST_ID, fields[0], EXPECTED_STATUS, status, RAW_BODY, fields[4],
                    REQUEST_NAME, status == 200 ? "measured_valid" : "measured_invalid"));
        }
        if (fixtures.size() != 120) {
            throw new IllegalArgumentException("Expected 120 seeded webhook templates: " + window);
        }
        return fixtures;
    }

    private Session recordResponse(Session session) {
        var recordedAt = System.nanoTime();
        var issuedAt = session.getLong(ADMITTED_AT);
        if (!session.contains(ACTUAL_BODY) || !session.contains(ACTUAL_STATUS) || !session.contains(LATENCY_MILLIS)) {
            measuredResponses.println(session.getString(REQUEST_ID) + "\t-\t\t"
                    + issuedAt + "\t" + recordedAt + "\t0\tfalse\t" + headerProof(session));
            return session.markAsFailed();
        }
        var body = Base64.getEncoder().encodeToString(session.get(ACTUAL_BODY));
        measuredResponses.println(session.getString(REQUEST_ID) + "\t" + session.getInt(ACTUAL_STATUS) + "\t" + body
                + "\t" + issuedAt + "\t" + recordedAt + "\t" + session.getInt(LATENCY_MILLIS)
                + "\t" + !session.isFailed() + "\t" + headerProof(session));
        return session;
    }

    private static String headerProof(Session session) {
        var proof = new java.util.StringJoiner(",");
        for (String key : HEADER_COUNTS) {
            proof.add(session.contains(key) ? Integer.toString(session.getInt(key)) : "-");
        }
        return proof.toString();
    }
}
