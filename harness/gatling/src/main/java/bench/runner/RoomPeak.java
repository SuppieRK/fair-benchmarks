package bench.runner;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.WebSocket;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.locks.LockSupport;

import static java.nio.charset.StandardCharsets.UTF_8;

final class RoomPeak {
    private static final System.Logger LOG = System.getLogger(RoomPeak.class.getName());

    private record Frame(long receivedAt, String text) {}

    private static final class Peer implements WebSocket.Listener {
        private final ConcurrentLinkedQueue<Frame> frames = new ConcurrentLinkedQueue<>();
        private final CompletableFuture<Frame> subscription = new CompletableFuture<>();
        private final StringBuilder fragments = new StringBuilder();
        private final String name;
        private final WebSocket socket;
        private boolean awaitingSubscription;
        private volatile int closeCode;
        private volatile Semaphore publishSlots;

        Peer(HttpClient client, URI uri, String name, boolean subscriber) {
            this.name = name;
            awaitingSubscription = subscriber;
            socket = client.newWebSocketBuilder().buildAsync(uri, this).orTimeout(5, TimeUnit.SECONDS).join();
        }

        String subscribe(String room) {
            send("{\"type\":\"subscribe\",\"room\":\"" + room + "\"}");
            return name + "\t" + encode(subscription.orTimeout(5, TimeUnit.SECONDS).join().text());
        }

        void send(String body) {
            socket.sendText(body, true).orTimeout(2, TimeUnit.SECONDS).join();
        }

        @Override
        public CompletableFuture<?> onText(WebSocket connection, CharSequence data, boolean last) {
            fragments.append(data);
            if (last) {
                var frame = new Frame(System.nanoTime(), fragments.toString());
                fragments.setLength(0);
                if (awaitingSubscription) {
                    awaitingSubscription = false;
                    subscription.complete(frame);
                } else {
                    frames.add(frame);
                    if (publishSlots != null) {
                        publishSlots.release();
                    }
                }
            }
            connection.request(1);
            return null;
        }

        @Override
        public CompletableFuture<?> onBinary(WebSocket connection, ByteBuffer bytes, boolean last) {
            frames.add(new Frame(System.nanoTime(), "{\"type\":\"unexpected_binary\"}"));
            connection.request(1);
            return null;
        }

        @Override
        public CompletableFuture<?> onClose(WebSocket connection, int statusCode, String reason) {
            closeCode = statusCode;
            return null;
        }

        @Override
        public void onError(WebSocket connection, Throwable error) {
            LOG.log(System.Logger.Level.WARNING, name, error);
            subscription.completeExceptionally(error);
        }
    }

    public static void main(String[] args) throws Exception {
        Path directory = Path.of(args[0]);
        URI endpoint = URI.create(args[1]);
        int rate = Integer.parseInt(args[2]);
        int seconds = Integer.parseInt(args[3]);
        int depth = Integer.parseInt(args[4]);
        var rooms = Files.readString(directory.resolve("rooms.tsv"), UTF_8).strip().split("\t");
        var fixtures = Files.readAllLines(directory.resolve("corpus.tsv"), UTF_8);
        var client = HttpClient.newHttpClient();
        var subscribers = new ArrayList<Peer>();
        try {
            subscribers.add(new Peer(client, endpoint, "a", true));
            subscribers.add(new Peer(client, endpoint, "b", true));
            subscribers.add(new Peer(client, endpoint, "c", true));
            subscribers.add(new Peer(client, endpoint, "observer", false));
            var publisher = new Peer(client, endpoint, "publisher", false);
            if (depth > 0) {
                publisher.publishSlots = new Semaphore(depth);
            }
            subscribers.add(publisher);
            Files.write(directory.resolve("subscriptions.tsv"), List.of(
                    subscribers.get(0).subscribe(rooms[0]), subscribers.get(1).subscribe(rooms[0]),
                    subscribers.get(2).subscribe(rooms[1])), UTF_8);
            publish(directory, publisher, fixtures, rate, seconds);
            TimeUnit.SECONDS.sleep(1);
        } finally {
            subscribers.forEach(peer -> peer.socket.abort());
            writeReceipts(directory, subscribers);
            Files.write(directory.resolve("closed.tsv"), subscribers.stream()
                    .filter(peer -> peer.closeCode != 0)
                    .map(peer -> peer.name + "\t" + peer.closeCode)
                    .toList(), UTF_8);
        }
    }

    private static void writeReceipts(Path directory, List<Peer> peers) throws Exception {
        try (var writer = Files.newBufferedWriter(directory.resolve("received.tsv"), UTF_8)) {
            for (var peer : peers) {
                for (var frame : peer.frames) {
                    writer.write(peer.name + "\t" + frame.receivedAt() + "\t" + encode(frame.text()) + "\n");
                }
            }
        }
    }

    private static void publish(Path directory, Peer publisher, List<String> fixtures, int rate, int seconds) throws Exception {
        var rows = fixtures.stream().map(line -> line.split("\t", 4)).toList();
        try (var writer = Files.newBufferedWriter(directory.resolve("published.tsv"), UTF_8)) {
            long start = System.nanoTime();
            long deadline = start + TimeUnit.SECONDS.toNanos(seconds);
            Files.writeString(directory.resolve("deadline-ns"), Long.toString(deadline), UTF_8);
            for (int index = 0; index < rows.size(); index++) {
                String[] row = rows.get(index);
                long scheduled;
                if (publisher.publishSlots == null) {
                    scheduled = start + index * 1_000_000_000L / rate;
                    await(scheduled);
                } else {
                    long remaining = deadline - System.nanoTime();
                    if (remaining <= 0 || !publisher.publishSlots.tryAcquire(remaining, TimeUnit.NANOSECONDS)) {
                        break;
                    }
                    scheduled = System.nanoTime();
                    if (scheduled >= deadline) {
                        break;
                    }
                }
                long dispatched = System.nanoTime();
                try {
                    publisher.send(row[3]);
                } catch (CompletionException failure) {
                    LOG.log(System.Logger.Level.WARNING, "Publish stopped after " + index + " messages", failure);
                    break;
                }
                writer.write(row[1] + "\t" + scheduled + "\t" + dispatched + "\n");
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
