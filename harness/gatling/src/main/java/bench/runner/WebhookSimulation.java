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
import java.util.concurrent.Semaphore;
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
    private static final String WARMUP_SEQUENCE = "warmupSequence";
    private static final String WARMING = "warming";
    private static final String READY = "ready";
    private static final String OPENING = "opening";
    private static final String CONNECTED = "connected";

    private final PrintWriter measuredResponses;
    private final PrintWriter admissions;
    private final PrintWriter window;
    private final PrintWriter lanes;
    private final PrintWriter signatures;
    private final PrintWriter warmupTerminals;
    private final Path warmupFile;
    private static final String SIGNATURE_DIGEST = "signatureDigest";
    private static final String LANE = "lane";
    private static final String ENTERED = "entered";
    private final long durationNanos;
    private final Duration warmupDuration;
    private final int concurrency;
    private final Semaphore openingSlots = new Semaphore(64);
    private final AtomicLong warmupAdmissions = new AtomicLong();
    private final AtomicLong warmupResponses = new AtomicLong();
    private final AtomicInteger warmupConnectFailures = new AtomicInteger();
    private volatile long startNanos;
    private volatile long openingNanos;

    public WebhookSimulation() throws IOException {
        var run = Path.of(System.getProperty("bench.webhooks.directory"));
        var target = System.getProperty("bench.webhooks.target");
        var seconds = Integer.getInteger("bench.webhooks.seconds", 0);
        concurrency = Integer.getInteger("bench.webhooks.concurrency", 0);
        warmupDuration = Duration.ofSeconds(Integer.getInteger("bench.webhooks.warmupSeconds", 0));
        if (seconds < 1 || concurrency < 1 || warmupDuration.isZero() || warmupDuration.isNegative()) {
            throw new IllegalArgumentException("Webhook duration, client budget and warm-up must be positive");
        }
        durationNanos = Duration.ofSeconds(seconds).toNanos();
        var measuredDirectory = run.resolve("measurement");
        measuredResponses = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("received.tsv"), UTF_8));
        admissions = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("admitted.tsv"), UTF_8));
        window = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("window.tsv"), UTF_8));
        lanes = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("lanes.tsv"), UTF_8));
        signatures = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("signatures.tsv"), UTF_8));
        warmupTerminals = new PrintWriter(Files.newBufferedWriter(measuredDirectory.resolve("warmup-terminals.tsv"), UTF_8));
        warmupFile = measuredDirectory.resolve("traffic-warmup.tsv");
        setUp(requests(measuredDirectory).injectOpen(rampUsers(concurrency).during(warmupDuration)))
                .protocols(http.baseUrl(target).acceptEncodingHeader("identity").disableWarmUp()
                        .disableFollowRedirect().disableCaching());
    }

    @Override
    public void before() {
        openingNanos = System.nanoTime();
        startNanos = openingNanos + warmupDuration.toNanos();
    }

    @Override
    public void after() {
        window.println(startNanos + "\t" + (startNanos + durationNanos) + "\t" + System.nanoTime());
        var failed = false;
        for (var writer : new PrintWriter[]{measuredResponses, admissions, window, lanes, signatures, warmupTerminals}) {
            writer.close();
            failed |= writer.checkError();
        }
        if (failed) {
            throw new IllegalStateException("Unable to write webhook evidence");
        }
        try {
            Files.writeString(warmupFile, openingNanos + "\t" + warmupAdmissions.get() + "\t"
                    + warmupResponses.get() + "\t" + warmupConnectFailures.get() + "\n", UTF_8);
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
                        .set(ENTERED, System.nanoTime()).set(SIGNATURE_DIGEST, newSignatureDigest()));
        return users.asLongAs(this::hasWork, false).on(
                exec(session -> admit(session, fixtures, signer))
                        .doIfOrElse(session -> session.contains(ADMITTED_AT))
                        .then(sendWebhook().doIf(Session::isFailed).then(pause(Duration.ofMillis(100))))
                        .orElse(pause(Duration.ofMillis(10))))
                .exec(session -> {
                    if (session.contains(READY)) {
                        MessageDigest digest = session.get(SIGNATURE_DIGEST);
                        signatures.println(session.getInt(LANE) + "\t" + HexFormat.of().formatHex(digest.digest()));
                        lanes.println(session.getInt(LANE) + "\t" + session.getLong(ENTERED) + "\t" + System.nanoTime());
                    }
                    return session;
                });
    }

    private boolean hasWork(Session session) {
        long now = System.nanoTime();
        return now < startNanos || session.contains(READY) && now < startNanos + durationNanos;
    }

    private Session admit(Session session, List<Map<String, Object>> fixtures, ThreadLocal<javax.crypto.Mac> signer) {
        var clean = session.removeAll(HEADER_COUNTS).removeAll(ADMITTED_AT, ACTUAL_BODY, ACTUAL_STATUS, LATENCY_MILLIS).markAsSucceeded();
        long cutoff = startNanos + durationNanos;
        long started = System.nanoTime();
        boolean warming = started < startNanos;
        if (started >= cutoff || (!warming && !clean.contains(READY))) return clean;
        boolean opening = !clean.contains(CONNECTED);
        if (opening && !openingSlots.tryAcquire()) return clean;
        int lane = clean.getInt(LANE);
        String counter = warming ? WARMUP_SEQUENCE : SEQUENCE;
        long sequence = clean.contains(counter) ? clean.getLong(counter) : 0;
        var template = fixtures.get((int) ((lane * 8L + sequence) % fixtures.size()));
        var original = (String) template.get(REQUEST_ID);
        var id = MessageTemplate.id(original, lane, sequence + (warming ? MessageTemplate.WARMUP_SEQUENCE : 0));
        var body = ((String) template.get(RAW_BODY)).replace(original, id);
        var status = (int) template.get(EXPECTED_STATUS);
        var fixture = Map.of(REQUEST_ID, id, RAW_BODY, body, SIGNATURE,
                MessageTemplate.signature(signer.get(), body, status == 200),
                EXPECTED_STATUS, status, REQUEST_NAME, warming ? "warmup" : template.get(REQUEST_NAME));
        var now = System.nanoTime();
        if (warming != (now < startNanos) || now >= cutoff) {
            if (opening) openingSlots.release();
            return clean;
        }
        if (warming) warmupAdmissions.incrementAndGet();
        else admissions.println(id + "\t" + now);
        return clean.setAll(fixture).set(counter, sequence + 1).set(ADMITTED_AT, now)
                .set(WARMING, warming).set(OPENING, opening);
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
        if (!session.getBoolean(WARMING)) {
            digest.update((session.getString(REQUEST_ID) + "\t" + signature + "\n").getBytes(UTF_8));
        }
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
        if (session.getBoolean(OPENING)) openingSlots.release();
        session = session.contains(ACTUAL_STATUS) ? session.set(CONNECTED, true) : session.remove(CONNECTED);
        if (session.getBoolean(WARMING)) {
            return recordWarmupResponse(session, issuedAt, recordedAt);
        }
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

    private Session recordWarmupResponse(Session session, long issuedAt, long recordedAt) {
        if (session.contains(ACTUAL_STATUS)) {
            warmupResponses.incrementAndGet();
        } else if (session.getBoolean(OPENING)) {
            warmupConnectFailures.incrementAndGet();
        }
        if (recordedAt >= startNanos) {
            byte[] body = session.contains(ACTUAL_BODY) ? session.get(ACTUAL_BODY) : new byte[0];
            warmupTerminals.println(session.getString(REQUEST_ID) + "\t" + issuedAt + "\t" + recordedAt
                    + "\t" + session.getString(RAW_BODY).getBytes(UTF_8).length + "\t" + body.length);
        }
        return !session.isFailed() && recordedAt < startNanos ? session.set(READY, true) : session;
    }

    private static String headerProof(Session session) {
        var proof = new java.util.StringJoiner(",");
        for (String key : HEADER_COUNTS) {
            proof.add(session.contains(key) ? Integer.toString(session.getInt(key)) : "-");
        }
        return proof.toString();
    }
}
