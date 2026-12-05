package bench.runner;

import io.gatling.commons.util.DefaultClock;
import io.gatling.http.action.ws.WsInboundMessage;
import io.gatling.javaapi.core.ChainBuilder;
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

public final class RoomFanoutSimulation extends Simulation {
    private static final String PUBLISHER = "publisher";
    private static final String ANSWER = "answer";

    private static final List<String> SOCKETS = List.of("a", "b", "c", "observer", PUBLISHER);
    private static final int BUFFER_LIMIT = 4096;
    private final DefaultClock clock = new DefaultClock();
    private final PrintWriter subscriptions;
    private final PrintWriter publishes;
    private final PrintWriter received;

    public RoomFanoutSimulation() throws IOException {
        var directory = Path.of(System.getProperty("bench.websocket.directory"));
        var target = System.getProperty("bench.websocket.target");
        var rate = Integer.getInteger("bench.websocket.rate");
        var roomNames = Files.readString(directory.resolve("rooms.tsv"), UTF_8).strip().split("\t");
        var fixtures = readFixtures(directory, rate);
        subscriptions = new PrintWriter(Files.newBufferedWriter(directory.resolve("subscriptions.tsv"), UTF_8));
        publishes = new PrintWriter(Files.newBufferedWriter(directory.resolve("published.tsv"), UTF_8));
        received = new PrintWriter(Files.newBufferedWriter(directory.resolve("received.tsv"), UTF_8));

        setUp(scenario("room-fanout").exec(connectAndSubscribe(roomNames))
                .repeat(fixtures.size()).on(publishAndDrain(fixtures, rate).exitHereIfFailed())
                .exec(drainAndClose()).injectOpen(atOnceUsers(1)))
                .protocols(http.wsBaseUrl(target).disableWarmUp().wsUnmatchedInboundMessageBufferSize(BUFFER_LIMIT))
                .assertions(global().failedRequests().count().is(0L));
    }

    private static List<Map<String, Object>> readFixtures(Path directory, int rate) throws IOException {
        var fixtures = new ArrayList<Map<String, Object>>();
        for (var line : Files.readAllLines(directory.resolve("corpus.tsv"), UTF_8)) {
            var fields = line.split("\t", 4);
            fixtures.add(Map.of("publishId", fields[1], "body", fields[3]));
        }
        if (fixtures.size() != rate * 10) {
            throw new IllegalArgumentException("WebSocket corpus differs from the paced publish count");
        }
        return fixtures;
    }

    private ChainBuilder connectAndSubscribe(String[] roomNames) {
        var setup = exec(ws("connect-a", "a").connect("/ws"));
        for (var socket : SOCKETS.subList(1, SOCKETS.size())) {
            setup = setup.exec(ws("connect-" + socket, socket).connect("/ws"));
        }
        return setup.exec(subscribe("a", roomNames[0]), subscribe("b", roomNames[0]), subscribe("c", roomNames[1]))
                .exitHereIfFailed();
    }

    private ChainBuilder publishAndDrain(List<Map<String, Object>> fixtures, int rate) {
        var publish = pace(Duration.ofMillis(1000 / rate))
                .exec(drain(PUBLISHER))
                .feed(fixtures.iterator())
                .exec(session -> session.remove(ANSWER).set("dispatch", clock.nowMillis()))
                .exec(ws("send-publish", PUBLISHER).sendText("#{body}")
                        .await(5).on(ws.checkTextMessage("publish-ack")
                                .check(jsonPath("$.type").is("published"), bodyString().saveAs(ANSWER))))
                .exec(this::recordPublish);
        for (var socket : SOCKETS) {
            publish = publish.exec(drain(socket));
        }
        return publish;
    }

    private ChainBuilder drainAndClose() {
        var finish = pause(Duration.ofSeconds(1));
        for (var socket : SOCKETS) {
            finish = finish.exec(drain(socket));
        }
        for (var socket : SOCKETS) {
            finish = finish.exec(ws("close-" + socket, socket).close());
        }

        return finish;
    }

    private ChainBuilder subscribe(String socket, String room) {
        var body = "{\"type\":\"subscribe\",\"room\":\"" + room + "\"}";
        return exec(ws("subscribe-" + socket, socket).sendText(body)
                .await(5).on(ws.checkTextMessage("subscription-ack-" + socket)
                        .check(jsonPath("$.type").is("subscribed"), jsonPath("$.room").is(room),
                                bodyString().saveAs("subscription"))))
                .exitHereIfFailed()
                .exec(session -> {
                    subscriptions.println(socket + "\t" + encode(session.getString("subscription")));
                    return session;
                });
    }

    private ChainBuilder drain(String socket) {
        return exec(ws.processUnmatchedMessages(socket, (messages, session) -> {
            if (messages.size() >= BUFFER_LIMIT) {
                recordReceipt(socket, clock.nowMillis(), "{\"type\":\"receive_buffer_full\"}");
                return session.markAsFailed();
            }
            for (var message : messages) {
                if (message instanceof WsInboundMessage.Text text) {
                    recordReceipt(socket, text.timestamp(), text.message());
                } else {
                    recordReceipt(socket, clock.nowMillis(), "{\"type\":\"unexpected_binary\"}");
                    return session.markAsFailed();
                }
            }
            return session;
        }));
    }

    private void recordReceipt(String socket, long timestamp, String body) {
        received.println(socket + "\t" + timestamp + "\t" + encode(body));
    }

    private Session recordPublish(Session session) {
        if (!session.contains(ANSWER)) {
            return session.markAsFailed();
        }
        publishes.println(session.getString("publishId") + "\t" + session.getLong("dispatch")
                + "\t" + clock.nowMillis() + "\t" + encode(session.getString(ANSWER)));
        return session;
    }

    private static String encode(String text) {
        return Base64.getEncoder().encodeToString(text.getBytes(UTF_8));
    }

    @Override
    public void after() {
        for (var writer : List.of(subscriptions, publishes, received)) {
            writer.close();
            if (writer.checkError()) {
                throw new IllegalStateException("Unable to write WebSocket evidence");
            }
        }
    }
}
