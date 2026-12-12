package bench.runner;

import tools.jackson.core.JacksonException;
import tools.jackson.core.StreamReadFeature;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

import java.io.IOException;
import java.io.BufferedWriter;
import java.io.PrintWriter;
import java.lang.management.ManagementFactory;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpTimeoutException;
import java.net.http.WebSocket;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collection;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.FutureTask;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.ExecutorService;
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
    private record Publish(String id, String room, int deliveryMask, String body) {}
    private record SendOutcome(long completedAt, String status) {}
    private record SenderReading(long sampledAt, long cpuNanos) {}
    private record Sender(int lane, String suffix, Peer peer, PublishSlots slots) {}
    private record Lane(int index, int depth, String suffix) {}
    private record ConnectionWarmup(long started, long spread, AtomicLong failures) {
        long opening(int index, int publishers) {
            return started + spread * index / publishers;
        }
    }
    private record ConnectedSender(Sender sender, List<String> subscriptions) {}
    private record SenderResult(String resources, String terminal, long warmupAdmissions) {}
    private record RunningSender(ConnectedSender connection, Future<SenderResult> result) {}

    private record RoomConnections(HttpClient client, URI endpoint, Path directory, List<String> rooms,
                                   Collection<Peer> peers) {
        ConnectedSender join(Collection<Peer> cohort, Lane lane) throws IOException {
            var subscriptions = new ArrayList<String>();
            var slots = new PublishSlots(lane.depth());
            for (int member = 0; member < 3; member++) {
                String name = String.valueOf((char) ('a' + member)) + lane.suffix();
                var peer = new Peer(client, endpoint, name, true, slots,
                        FIRST_SUBSCRIBER << member, directory);
                cohort.add(peer);
                subscriptions.add(peer.subscribe(rooms.get(member == 2 ? 1 : 0) + lane.suffix()));
            }
            var peer = new Peer(client, endpoint, "publisher-" + lane.index(), false, slots, ACK, directory);
            cohort.add(peer);
            return new ConnectedSender(new Sender(lane.index(), lane.suffix(), peer, slots), subscriptions);
        }
    }

    private static FutureTask<SenderReading> sampleSender(Window window, long sender) {
        var metrics = ManagementFactory.getThreadMXBean();
        var sample = new FutureTask<>(() -> {
            await(window.start());
            long atStart = System.nanoTime();
            long initialCpu = metrics.isThreadCpuTimeEnabled() ? metrics.getThreadCpuTime(sender) : -1;
            await(window.cutoff());
            long cpu = metrics.isThreadCpuTimeEnabled() ? metrics.getThreadCpuTime(sender) : -1;
            return new SenderReading(System.nanoTime(), cpu < 0 || initialCpu < 0 ? -1
                    : cpu - initialCpu + atStart - window.start());
        });
        Thread.ofPlatform().daemon().name("sender-cutoff").start(sample);
        return sample;
    }
    private static final int ACK = 1;
    private static final int FIRST_SUBSCRIBER = 2;
    private record PendingPublish(Publish fixture, long admittedAt, AtomicInteger seen) {}

    static final class PublishSlots {
        private final Semaphore slots;
        private final AtomicLong warmupResponses = new AtomicLong();
        private final Map<String, PendingPublish> pending = new ConcurrentHashMap<>();

        PublishSlots(int depth) {
            slots = new Semaphore(depth);
        }

        boolean acquireBefore(long cutoff) throws InterruptedException {
            long remaining = cutoff - System.nanoTime();
            return remaining > 0 && slots.tryAcquire(remaining, TimeUnit.NANOSECONDS);
        }

        void admit(Publish fixture, long admittedAt) {
            var entry = new PendingPublish(fixture, admittedAt, new AtomicInteger());
            if (pending.putIfAbsent(fixture.id(), entry) != null) {
                throw new IllegalStateException("Publish ID already pending: " + fixture.id());
            }
        }

        void accept(String text, long receivedAt, int bit) {
            try {
                var message = JSON.readTree(text);
                if (message == null || !message.isObject() || !message.path("id").isString()) {
                    return;
                }
                var id = message.path("id").asString();
                var publish = pending.get(id);
                if (publish == null || receivedAt <= publish.admittedAt()) {
                    return;
                }
                var fixture = publish.fixture();
                int expected = ACK | fixture.deliveryMask();
                if ((bit & expected) == 0 || !matchesFrame(message, fixture, bit)) {
                    return;
                }
                if (publish.seen().updateAndGet(flags -> flags | bit) == expected
                        && pending.remove(id, publish)) {
                    if (MessageTemplate.isWarmup(id)) warmupResponses.incrementAndGet();
                    slots.release();
                }
            } catch (JacksonException _) {
                // Receipt verification reports malformed frames from the retained evidence.
            }
        }

        private static boolean matchesFrame(JsonNode message, Publish fixture, int bit) {
            String type = message.path("type").asString("");
            if (bit == ACK) {
                var recipients = message.path("recipients");
                return message.size() == 3 && type.equals("published") && recipients.isIntegralNumber()
                        && recipients.canConvertToInt()
                        && recipients.asInt() == Integer.bitCount(fixture.deliveryMask());
            }
            return message.size() == 4 && type.equals("message") && message.path("payload").isString()
                    && message.path("room").asString("").equals(fixture.room());
        }
    }

    private static final class Peer implements WebSocket.Listener {
        private final PrintWriter receipts;
        private final Path receiptPath;
        private final List<SocketEvent> events = new ArrayList<>();
        private final CompletableFuture<Frame> subscription = new CompletableFuture<>();
        private final StringBuilder fragments = new StringBuilder();
        private final String name;
        private final WebSocket socket;
        private final PublishSlots publishSlots;
        private final int completionBit;
        private boolean awaitingSubscription;
        private long captureStart;
        private long captureEnd = Long.MAX_VALUE;
        private boolean sealed;

        Peer(HttpClient client, URI uri, String name, boolean subscriber, PublishSlots publishSlots, int completionBit, Path directory)
                throws IOException {
            receiptPath = directory.resolve("received-" + name + ".tsv");
            receipts = new PrintWriter(new BufferedWriter(Files.newBufferedWriter(receiptPath, UTF_8), 128 * 1024));
            this.name = name;
            this.publishSlots = publishSlots;
            this.completionBit = completionBit;
            awaitingSubscription = subscriber;
            try {
                socket = client.newWebSocketBuilder().connectTimeout(Duration.ofSeconds(5))
                        .buildAsync(uri, this).join();
            } catch (RuntimeException failure) {
                receipts.close();
                throw failure;
            }
        }

        String subscribe(String room) {
            send("{\"type\":\"subscribe\",\"room\":\"" + room + "\"}", TimeUnit.SECONDS.toNanos(2));
            return name + "\t" + encode(subscription.orTimeout(5, TimeUnit.SECONDS).join().text());
        }

        void send(String body, long timeoutNanos) {
            socket.sendText(body, true).orTimeout(timeoutNanos, TimeUnit.NANOSECONDS).join();
        }

        synchronized void capture(Window window) {
            captureStart = window.start();
            captureEnd = window.drainEnd();
        }

        synchronized void seal() {
            sealed = true;
        }

        private synchronized void recordFrame(String text) {
            long time = System.nanoTime();
            if (sealed || time >= captureEnd) {
                return;
            }
            var frame = new Frame(time, text);
            if (awaitingSubscription) {
                awaitingSubscription = false;
                subscription.complete(frame);
            } else {
                if (publishSlots != null) {
                    publishSlots.accept(frame.text(), frame.receivedAt(), completionBit);
                }
                if (time >= captureStart) receipts.println(name + "\t" + time + "\t" + encode(text));
            }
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
                recordFrame(text);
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

    private static Peer connectObserver(HttpClient client, URI endpoint, Path directory) throws IOException {
        try {
            return new Peer(client, endpoint, "observer", false, null, 0, directory);
        } catch (CompletionException failure) {
            if (!(failure.getCause() instanceof HttpTimeoutException)) {
                throw failure;
            }
            LOG.log(System.Logger.Level.WARNING, "Retrying WebSocket observer after handshake timeout");
            return new Peer(client, endpoint, "observer", false, null, 0, directory);
        }
    }

    public static void main(String[] args) throws IOException, InterruptedException, ExecutionException {
        Path directory = Path.of(args[0]);
        URI endpoint = URI.create(args[1]);
        int seconds = Integer.parseInt(args[2]);
        int concurrency = Integer.parseInt(args[3]);
        long spread = TimeUnit.SECONDS.toNanos(Integer.parseInt(args[4]));
        var rooms = List.of(Files.readString(directory.resolve("rooms.tsv"), UTF_8).strip().split("\t"));
        if (rooms.size() != 3 || new HashSet<>(rooms).size() != 3) {
            throw new IllegalArgumentException("Expected three distinct WebSocket room names");
        }
        var roomMasks = Map.of(rooms.get(0), FIRST_SUBSCRIBER | (FIRST_SUBSCRIBER << 1),
                rooms.get(1), FIRST_SUBSCRIBER << 2, rooms.get(2), 0);
        var fixtures = fixtures(directory, roomMasks);
        if (!Files.isRegularFile(directory.resolve("message-recipe.txt"))) {
            throw new IllegalArgumentException("Expected seeded WebSocket templates");
        }
        var peers = new ConcurrentLinkedQueue<Peer>();
        try (var client = HttpClient.newHttpClient()) {
            try {
                var observer = connectObserver(client, endpoint, directory);
                peers.add(observer);
                var warmup = new ConnectionWarmup(System.nanoTime(), spread, new AtomicLong());
                var start = warmup.started() + warmup.spread();
                var cutoff = start + TimeUnit.SECONDS.toNanos(seconds);
                var window = new Window(start, cutoff, cutoff + TimeUnit.SECONDS.toNanos(1));
                observer.capture(window);
                var connections = new RoomConnections(client, endpoint, directory, rooms, peers);
                runSenders(connections, concurrency, fixtures, warmup, window);
            } finally {
                peers.forEach(Peer::seal);
                peers.forEach(peer -> peer.socket.abort());
                peers.forEach(peer -> peer.receipts.close());
                client.shutdownNow();
                writeSocketEvents(directory, peers);
            }
            try (var receipts = Files.newOutputStream(directory.resolve("received.tsv"))) {
                for (var peer : peers) {
                    if (peer.receipts.checkError()) {
                        throw new IOException("Failed to retain WebSocket frame evidence for " + peer.name);
                    }
                    Files.copy(peer.receiptPath, receipts);
                    Files.delete(peer.receiptPath);
                }
            }
        }
    }

    private static List<RunningSender> startSenders(RoomConnections room, int concurrency,
                                                     ConnectionWarmup warmup, Window window, Path nativeFiles,
                                                     List<Publish> fixtures, ExecutorService senders)
            throws InterruptedException, ExecutionException {
        int publishers = Math.ceilDiv(concurrency, 8);
        var running = new ArrayList<RunningSender>();
        try (var connections = Executors.newFixedThreadPool(Math.min(publishers, 64))) {
            var pending = new ArrayList<Future<RunningSender>>();
            for (int index = 0; index < publishers; index++) {
                int depth = concurrency / publishers + (index < concurrency % publishers ? 1 : 0);
                var lane = new Lane(index, depth, publishers == 1 ? "" : "-" + index);
                pending.add(connections.submit(() -> {
                    await(warmup.opening(lane.index(), publishers));
                    var connected = openSender(room, lane, warmup, window);
                    if (connected == null) return null;
                    var result = senders.submit(() -> runSender(nativeFiles, connected.sender(), window, fixtures));
                    return new RunningSender(connected, result);
                }));
            }
            for (var future : pending) {
                var sender = future.get();
                if (sender != null) running.add(sender);
            }
        }
        return running;
    }

    private static ConnectedSender openSender(RoomConnections room, Lane lane,
                                               ConnectionWarmup warmup, Window window) throws IOException {
        while (System.nanoTime() < window.start()) {
            var cohort = new ArrayList<Peer>();
            try {
                var connected = room.join(cohort, lane);
                if (System.nanoTime() >= window.start()) {
                    closePeers(cohort);
                    return null;
                }
                cohort.forEach(peer -> peer.capture(window));
                room.peers().addAll(cohort);
                return connected;
            } catch (CompletionException failure) {
                warmup.failures().incrementAndGet();
                closePeers(cohort);
                LOG.log(System.Logger.Level.DEBUG, "Unable to join room lane " + lane.index(), failure);
                await(System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(100));
            }
        }
        return null;
    }

    private static void closePeers(Collection<Peer> peers) throws IOException {
        for (var peer : peers) {
            peer.seal();
            peer.socket.abort();
            peer.receipts.close();
            Files.deleteIfExists(peer.receiptPath);
        }
    }

    private static void runSenders(RoomConnections room, int concurrency, List<Publish> fixtures,
                                   ConnectionWarmup warmup, Window window)
            throws IOException, InterruptedException, ExecutionException {
        var directory = room.directory();
        var nativeFiles = Files.createDirectory(directory.resolve("writers"));
        try (var executor = Executors.newThreadPerTaskExecutor(Thread.ofPlatform().factory())) {
            Files.writeString(directory.resolve("window.tsv"),
                    window.start() + "\t" + window.cutoff() + "\t" + window.drainEnd() + "\n", UTF_8);
            var senders = startSenders(room, concurrency, warmup, window, nativeFiles, fixtures, executor);
            var subscriptions = senders.stream().flatMap(sender -> sender.connection().subscriptions().stream()).toList();
            Files.write(directory.resolve("subscriptions.tsv"), subscriptions, UTF_8);
            long warmupAdmissions = 0;
            try (var admissions = Files.newOutputStream(directory.resolve("admitted.tsv"));
                 var warmupLog = Files.newOutputStream(directory.resolve("warmup-admitted.tsv"));
                 var outcomes = Files.newOutputStream(directory.resolve("send-outcomes.tsv"));
                 var resources = Files.newBufferedWriter(directory.resolve("sender.tsv"), UTF_8);
                 var terminals = Files.newBufferedWriter(directory.resolve("sender-loop.tsv"), UTF_8)) {
                for (var running : senders) {
                    int lane = running.connection().sender().lane();
                    var result = running.result().get();
                    warmupAdmissions += result.warmupAdmissions();
                    String prefix = lane + "\t";
                    resources.write(prefix + result.resources());
                    terminals.write(prefix + result.terminal());
                    copyRows(nativeFiles.resolve("admitted-" + lane), admissions);
                    copyRows(nativeFiles.resolve("warmup-" + lane), warmupLog);
                    copyRows(nativeFiles.resolve("outcomes-" + lane), outcomes);
                }
            }
            await(window.drainEnd());
            long responses = senders.stream().mapToLong(running -> running.connection().sender().slots()
                    .warmupResponses.get()).sum();
            Files.writeString(directory.resolve("traffic-warmup.tsv"), warmup.started() + "\t"
                    + warmupAdmissions + "\t" + responses + "\t" + warmup.failures().get() + "\n", UTF_8);
        }
        Files.delete(nativeFiles);
    }

    private static void copyRows(Path path, java.io.OutputStream destination) throws IOException {
        Files.copy(path, destination);
        Files.delete(path);
    }

    private static SenderResult runSender(Path directory, Sender sender, Window window,
                                           List<Publish> fixtures)
            throws IOException, InterruptedException, ExecutionException {
        try (var admissions = Files.newBufferedWriter(directory.resolve("admitted-" + sender.lane()), UTF_8);
             var outcomes = Files.newBufferedWriter(directory.resolve("outcomes-" + sender.lane()), UTF_8);
             var warmupLog = Files.newBufferedWriter(directory.resolve("warmup-" + sender.lane()), UTF_8)) {
            long cutoff = window.cutoff();
            var sample = sampleSender(window, Thread.currentThread().threadId());
            long ackWait = 0;
            long writeWait = 0;
            long sequence = 0;
            long warmupSequence = 0;
            String exitReason = "cutoff";
            long finalOperationStart = window.start();
            while (exitReason.equals("cutoff")) {
                long waiting = System.nanoTime();
                finalOperationStart = waiting;
                boolean available = sender.slots().acquireBefore(cutoff);
                long admittedAt = System.nanoTime();
                ackWait += Math.max(0, Math.min(cutoff, admittedAt) - Math.max(window.start(), waiting));
                if (!available || admittedAt >= cutoff) {
                    break;
                }
                boolean warming = admittedAt < window.start();
                long id = warming ? MessageTemplate.WARMUP_SEQUENCE + warmupSequence++ : sequence++;
                var fixture = publishFixture(fixtures, sender, id);
                sender.slots().admit(fixture, admittedAt);
                long writing = System.nanoTime();
                finalOperationStart = writing;
                var outcome = send(sender.peer(), fixture, window, writing);
                if (warming) {
                    warmupLog.write(fixture.id() + "\t" + admittedAt + "\n");
                } else {
                    writeWait += Math.max(0, Math.min(cutoff, outcome.completedAt()) - writing);
                    admissions.write(fixture.id() + "\t" + admittedAt + "\n");
                    outcomes.write(fixture.id() + "\t" + outcome.completedAt() + "\t" + outcome.status()
                            + "\t" + writing + "\n");
                }
                if (!outcome.status().equals("sent")) {
                    exitReason = "send_failed";
                }
            }
            long loopEnd = System.nanoTime();
            var reading = sample.get();
            return new SenderResult(
                    window.start() + "\t" + cutoff + "\t" + reading.sampledAt() + "\t" + reading.cpuNanos()
                            + "\t" + writeWait + "\t" + ackWait + "\n",
                    exitReason + "\t" + Math.max(window.start(), finalOperationStart) + "\t" + Math.max(window.start(), loopEnd) + "\n",
                    warmupSequence);
        }
    }

    private static Publish publishFixture(List<Publish> fixtures, Sender sender, long sequence) {
        var fixture = fixtures.get((int) ((sender.lane() * 8L + sequence) % fixtures.size()));
        var id = MessageTemplate.id(fixture.id(), sender.lane(), sequence);
        String room = fixture.room() + sender.suffix();
        String body = fixture.body().replace(fixture.id(), id);
        if (!sender.suffix().isEmpty()) {
            body = body.replace("\"room\":\"" + fixture.room() + "\"", "\"room\":\"" + room + "\"");
        }
        return new Publish(id, room, fixture.deliveryMask(), body);
    }

    private static List<Publish> fixtures(Path directory, Map<String, Integer> roomMasks) throws IOException {
        var fixtures = new ArrayList<Publish>();
        var ids = new HashSet<String>();
        for (String line : Files.readAllLines(directory.resolve("corpus.tsv"), UTF_8)) {
            var fields = line.split("\t", 4);
            var mask = roomMasks.get(fields[2]);
            if (mask == null || !ids.add(fields[1])) {
                throw new IllegalArgumentException("Invalid WebSocket fixture: " + fields[1]);
            }
            fixtures.add(new Publish(fields[1], fields[2], mask, fields[3]));
        }
        return fixtures;
    }

    private static SendOutcome send(Peer publisher, Publish fixture, Window window, long writing) {
        long remaining = Math.max(0, window.drainEnd() - writing);
        try {
            publisher.send(fixture.body(), Math.min(TimeUnit.SECONDS.toNanos(2), remaining));
            return new SendOutcome(System.nanoTime(), "sent");
        } catch (CompletionException | IllegalStateException failure) {
            long completedAt = System.nanoTime();
            LOG.log(System.Logger.Level.WARNING, "Publish failed: " + fixture.id(), failure);
            return new SendOutcome(completedAt, failure.getCause() instanceof TimeoutException ? "timeout" : "failed");
        }
    }

    private static void writeSocketEvents(Path directory, Collection<Peer> peers) throws IOException {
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
