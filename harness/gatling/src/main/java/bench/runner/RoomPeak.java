package bench.runner;

import tools.jackson.core.JacksonException;
import tools.jackson.core.StreamReadFeature;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.json.JsonMapper;

import java.io.IOException;
import java.io.PrintWriter;
import java.lang.management.ManagementFactory;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.WebSocket;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Base64;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.locks.LockSupport;

import static java.nio.charset.StandardCharsets.UTF_8;

final class RoomPeak {
    private static final System.Logger LOG = System.getLogger(RoomPeak.class.getName());
    private static final JsonMapper JSON = JsonMapper.builder()
            .enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION)
            .enable(DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
            .build();

    private record Frame(long receivedAt, String text) {}
    private record SocketEvent(long occurredAt, String kind, String detail) {}
    private record Window(long start, long cutoff, long drainEnd) {}
    private record Publish(String id, int recipients, String body) {}
    private record SendOutcome(long completedAt, String status) {}
    private record SenderReading(long sampledAt, long cpuNanos) {}

    private static FutureTask<SenderReading> sampleSenderAtCutoff(long cutoff, long sender, long initialCpu) {
        var metrics = ManagementFactory.getThreadMXBean();
        var sample = new FutureTask<>(() -> {
            await(cutoff);
            long cpu = metrics.isThreadCpuTimeEnabled() ? metrics.getThreadCpuTime(sender) : -1;
            return new SenderReading(System.nanoTime(), cpu < 0 || initialCpu < 0 ? -1 : cpu - initialCpu);
        });
        Thread.ofPlatform().daemon().name("sender-cutoff").start(sample);
        return sample;
    }
    private record Membership(String peer, String room) {}
    private record PendingPublish(int recipients, long admittedAt) {}

    static final class PublishSlots {
        private final Semaphore slots;
        private final Map<String, PendingPublish> pending = new ConcurrentHashMap<>();

        PublishSlots(int depth) {
            slots = new Semaphore(depth);
        }

        boolean acquireBefore(long cutoff) throws InterruptedException {
            long remaining = cutoff - System.nanoTime();
            return remaining > 0 && slots.tryAcquire(remaining, TimeUnit.NANOSECONDS);
        }

        void admit(String id, int recipients, long admittedAt) {
            if (pending.putIfAbsent(id, new PendingPublish(recipients, admittedAt)) != null) {
                throw new IllegalStateException("Publish ID already pending: " + id);
            }
        }

        void accept(String text, long receivedAt) {
            try {
                var message = JSON.readTree(text);
                if (message == null || !message.isObject() || message.size() != 3
                        || !message.path("type").asString("").equals("published")) {
                    return;
                }
                var recipients = message.path("recipients");
                var id = message.path("id");
                if (!id.isString() || !recipients.isIntegralNumber() || !recipients.canConvertToInt()) {
                    return;
                }
                var publish = pending.get(id.asString());
                if (publish != null && receivedAt > publish.admittedAt() && recipients.asInt() == publish.recipients()
                        && pending.remove(id.asString(), publish)) {
                    slots.release();
                }
            } catch (JacksonException _) {
                // Receipt verification reports malformed acknowledgments from the retained frames.
            }
        }
    }

    private static final class Peer implements WebSocket.Listener {
        private final PrintWriter receipts;
        private final List<SocketEvent> events = new ArrayList<>();
        private final CompletableFuture<Frame> subscription = new CompletableFuture<>();
        private final StringBuilder fragments = new StringBuilder();
        private final String name;
        private final WebSocket socket;
        private final PublishSlots publishSlots;
        private boolean awaitingSubscription;
        private long captureEnd = Long.MAX_VALUE;
        private boolean sealed;

        Peer(HttpClient client, URI uri, String name, boolean subscriber, PublishSlots publishSlots, PrintWriter receipts) {
            this.receipts = receipts;
            this.name = name;
            this.publishSlots = publishSlots;
            awaitingSubscription = subscriber;
            socket = client.newWebSocketBuilder().buildAsync(uri, this).orTimeout(5, TimeUnit.SECONDS).join();
        }

        String subscribe(String room) {
            send("{\"type\":\"subscribe\",\"room\":\"" + room + "\"}", TimeUnit.SECONDS.toNanos(2));
            return name + "\t" + encode(subscription.orTimeout(5, TimeUnit.SECONDS).join().text());
        }

        void send(String body, long timeoutNanos) {
            socket.sendText(body, true).orTimeout(timeoutNanos, TimeUnit.NANOSECONDS).join();
        }

        synchronized void captureThrough(long end) {
            captureEnd = end;
        }

        synchronized void seal() {
            sealed = true;
        }

        private synchronized Frame recordFrame(String text) {
            long time = System.nanoTime();
            if (sealed || time >= captureEnd) {
                return null;
            }
            var frame = new Frame(time, text);
            if (awaitingSubscription) {
                awaitingSubscription = false;
                subscription.complete(frame);
            } else {
                receipts.println(name + "\t" + time + "\t" + encode(text));
            }
            return frame;
        }

        private synchronized boolean recordEvent(String kind, String detail) {
            long time = System.nanoTime();
            if (sealed || time >= captureEnd) {
                return false;
            }
            events.add(new SocketEvent(time, kind, detail));
            return true;
        }

        @Override
        public CompletableFuture<?> onText(WebSocket connection, CharSequence data, boolean last) {
            fragments.append(data);
            if (last) {
                String text = fragments.toString();
                fragments.setLength(0);
                var frame = recordFrame(text);
                if (frame != null && publishSlots != null) {
                    publishSlots.accept(frame.text(), frame.receivedAt());
                }
            }
            connection.request(1);
            return null;
        }

        @Override
        public CompletableFuture<?> onBinary(WebSocket connection, ByteBuffer bytes, boolean last) {
            recordFrame("{\"type\":\"unexpected_binary\"}");
            connection.request(1);
            return null;
        }

        @Override
        public CompletableFuture<?> onClose(WebSocket connection, int statusCode, String reason) {
            recordEvent("close", Integer.toString(statusCode));
            return null;
        }

        @Override
        public void onError(WebSocket connection, Throwable error) {
            if (recordEvent("error", error.getClass().getName())) {
                LOG.log(System.Logger.Level.WARNING, name, error);
            }
            subscription.completeExceptionally(error);
        }
    }

    public static void main(String[] args) throws IOException, InterruptedException, ExecutionException {
        Path directory = Path.of(args[0]);
        URI endpoint = URI.create(args[1]);
        int seconds = Integer.parseInt(args[2]);
        var slots = new PublishSlots(Integer.parseInt(args[3]));
        var rooms = Files.readString(directory.resolve("rooms.tsv"), UTF_8).strip().split("\t");
        if (rooms.length != 3 || new HashSet<>(List.of(rooms)).size() != 3) {
            throw new IllegalArgumentException("Expected three distinct WebSocket room names");
        }
        var memberships = List.of(new Membership("a", rooms[0]), new Membership("b", rooms[0]),
                new Membership("c", rooms[1]));
        var roomSizes = new HashMap<String, Integer>();
        for (String room : rooms) {
            roomSizes.put(room, 0);
        }
        memberships.forEach(member -> roomSizes.merge(member.room(), 1, Integer::sum));
        var fixtures = fixtures(directory, roomSizes);
        boolean templated = Files.exists(directory.resolve("message-recipe.txt"));
        var peers = new ArrayList<Peer>();
        try (var client = HttpClient.newHttpClient();
             var receipts = new PrintWriter(Files.newBufferedWriter(directory.resolve("received.tsv"), UTF_8))) {
            try {
                for (var member : memberships) {
                    peers.add(new Peer(client, endpoint, member.peer(), true, null, receipts));
                }
                peers.add(new Peer(client, endpoint, "observer", false, null, receipts));
                var publisher = new Peer(client, endpoint, "publisher", false, slots, receipts);
                peers.add(publisher);
                var subscriptionAcks = new ArrayList<String>();
                for (int i = 0; i < memberships.size(); i++) {
                    subscriptionAcks.add(peers.get(i).subscribe(memberships.get(i).room()));
                }
                Files.write(directory.resolve("subscriptions.tsv"), subscriptionAcks, UTF_8);
                try (var admissions = Files.newBufferedWriter(directory.resolve("admitted.tsv"), UTF_8);
                     var outcomes = Files.newBufferedWriter(directory.resolve("send-outcomes.tsv"), UTF_8)) {
                    var metrics = ManagementFactory.getThreadMXBean();
                    long initialCpu = metrics.isThreadCpuTimeEnabled() ? metrics.getCurrentThreadCpuTime() : -1;
                    long start = System.nanoTime();
                    long cutoff = start + TimeUnit.SECONDS.toNanos(seconds);
                    var window = new Window(start, cutoff, cutoff + TimeUnit.SECONDS.toNanos(1));
                    var sample = sampleSenderAtCutoff(cutoff, Thread.currentThread().threadId(), initialCpu);
                    long ackWait = 0;
                    long writeWait = 0;
                    peers.forEach(peer -> peer.captureThrough(window.drainEnd()));
                    Files.writeString(directory.resolve("window.tsv"),
                            window.start() + "\t" + window.cutoff() + "\t" + window.drainEnd() + "\n", UTF_8);
                    long sequence = 0;
                    boolean canPublish = true;
                    String exitReason = "exhausted";
                    long finalOperationStart = start;
                    while (canPublish && (templated || sequence < fixtures.size())) {
                        long waiting = System.nanoTime();
                        finalOperationStart = waiting;
                        boolean available = slots.acquireBefore(cutoff);
                        long admittedAt = System.nanoTime();
                        ackWait += Math.max(0, Math.min(cutoff, admittedAt) - waiting);
                        if (!available || admittedAt >= cutoff) {
                            exitReason = "cutoff";
                            break;
                        }
                        var fixture = publishFixture(fixtures, sequence, templated);
                        sequence++;
                        slots.admit(fixture.id(), fixture.recipients(), admittedAt);
                        admissions.write(fixture.id() + "\t" + admittedAt + "\n");
                        long writing = System.nanoTime();
                        finalOperationStart = writing;
                        var outcome = send(publisher, fixture, window);
                        writeWait += Math.max(0, Math.min(cutoff, outcome.completedAt()) - writing);
                        outcomes.write(fixture.id() + "\t" + outcome.completedAt() + "\t" + outcome.status() + "\t" + writing + "\n");
                        canPublish = outcome.status().equals("sent");
                    }
                    long loopEnd = System.nanoTime();
                    Files.writeString(directory.resolve("sender-loop.tsv"),
                            (canPublish ? exitReason : "send_failed") + "\t" + finalOperationStart + "\t" + loopEnd + "\n", UTF_8);
                    var reading = sample.get();
                    Files.writeString(directory.resolve("sender.tsv"), start + "\t" + cutoff + "\t"
                            + reading.sampledAt() + "\t" + reading.cpuNanos() + "\t"
                            + writeWait + "\t" + ackWait + "\n", UTF_8);
                    await(window.drainEnd());
                }
            } finally {
                peers.forEach(Peer::seal);
                peers.forEach(peer -> peer.socket.abort());
                client.shutdownNow();
                writeSocketEvents(directory, peers);
            }
            if (receipts.checkError()) {
                throw new IOException("Failed to retain WebSocket frame evidence");
            }
        }
    }

    private static Publish publishFixture(List<Publish> fixtures, long sequence, boolean templated) {
        var fixture = fixtures.get((int) (sequence % fixtures.size()));
        if (!templated) {
            return fixture;
        }
        var id = MessageTemplate.id(fixture.id(), 0, sequence);
        return new Publish(id, fixture.recipients(), fixture.body().replace(fixture.id(), id));
    }

    private static List<Publish> fixtures(Path directory, Map<String, Integer> roomSizes) throws IOException {
        var fixtures = new ArrayList<Publish>();
        var ids = new HashSet<String>();
        for (String line : Files.readAllLines(directory.resolve("corpus.tsv"), UTF_8)) {
            var fields = line.split("\t", 4);
            var count = roomSizes.get(fields[2]);
            if (count == null || !ids.add(fields[1])) {
                throw new IllegalArgumentException("Invalid WebSocket fixture: " + fields[1]);
            }
            fixtures.add(new Publish(fields[1], count, fields[3]));
        }
        return fixtures;
    }

    private static SendOutcome send(Peer publisher, Publish fixture, Window window) {
        long remaining = Math.max(0, window.drainEnd() - System.nanoTime());
        try {
            publisher.send(fixture.body(), Math.min(TimeUnit.SECONDS.toNanos(2), remaining));
            return new SendOutcome(System.nanoTime(), "sent");
        } catch (CompletionException | IllegalStateException failure) {
            long completedAt = System.nanoTime();
            LOG.log(System.Logger.Level.WARNING, "Publish failed: " + fixture.id(), failure);
            return new SendOutcome(completedAt, failure.getCause() instanceof TimeoutException ? "timeout" : "failed");
        }
    }

    private static void writeSocketEvents(Path directory, List<Peer> peers) throws IOException {
        try (var events = Files.newBufferedWriter(directory.resolve("socket-events.tsv"), UTF_8)) {
            for (var peer : peers) {
                for (var event : peer.events) {
                    events.write(peer.name + "\t" + event.occurredAt() + "\t" + event.kind() + "\t" + event.detail() + "\n");
                }
            }
        }
    }

    private static void await(long scheduled) {
        long remaining;
        while ((remaining = scheduled - System.nanoTime()) > 0) {
            LockSupport.parkNanos(remaining);
        }
    }

    private static String encode(String text) {
        return Base64.getEncoder().encodeToString(text.getBytes(UTF_8));
    }
}
