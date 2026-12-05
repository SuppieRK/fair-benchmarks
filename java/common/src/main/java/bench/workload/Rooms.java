package bench.workload;

import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.locks.ReentrantLock;
import java.util.function.IntConsumer;

/**
 * Shared WebSocket room protocol for the benchmark adapters. Each connection can subscribe to one
 * room. Unsubscribed connections can publish to that room's subscribers. A bounded queue
 * serializes outbound writes for each connection.
 */
public final class Rooms {
    /**
     * Maximum assembled incoming text message size, in UTF-8 bytes.
     */
    public static final int MAX_TEXT_BYTES = 32 * 1024;
    private static final int MAX_PENDING_WRITES = 64;

    // Guards both indexes and each peer's room. Queue state has its own lock.
    private final ReentrantLock membershipLock;
    private final Map<Object, Peer> peers;
    private final Map<String, Set<Peer>> membersByRoom;

    public Rooms() {
        this.membershipLock = new ReentrantLock();
        this.peers = new HashMap<>();
        this.membersByRoom = new HashMap<>();
    }

    private static JsonNode readMessage(String text) {
        try {
            return JsonCodecs.readRoomMessage(text);
        } catch (JacksonException _) {
            return null;
        }
    }

    private static void reply(Peer peer, Map<String, Object> response) {
        peer.offer(JsonCodecs.writeRoomMessage(response));
    }

    private static String field(JsonNode node, String key) {
        var value = node.get(key);
        return value != null && value.isString() ? value.asString() : null;
    }

    private static boolean token(String value) {
        return value != null && value.matches("[a-z0-9-]{1,64}");
    }

    private static Map<String, Object> error(String code) {
        return Map.of("type", "error", "code", code);
    }

    /**
     * Registers a new connection. The adapter uses the same key for all subsequent callbacks.
     *
     * @param key   unique key for the connection's lifetime
     * @param send  callback for outbound text messages
     * @param close callback that requests a framework close with the supplied WebSocket status code
     */
    public void open(Object key, Send send, IntConsumer close) {
        membershipLock.lock();
        try {
            peers.put(key, new Peer(send, close));
        } finally {
            membershipLock.unlock();
        }
    }

    /**
     * Removes a connection after the transport reports that it closed and discards queued messages.
     *
     * @param key connection key passed to {@link #open}
     */
    public void closed(Object key) {
        detach(key);
    }

    /**
     * Handles a binary message by requesting a close with code 1003 (unsupported data).
     *
     * @param key connection key passed to {@link #open}
     */
    public void binary(Object key) {
        close(key, 1003);
    }

    /**
     * Handles one complete text message. Subscriptions and publishes enqueue a JSON acknowledgment,
     * and invalid requests enqueue a JSON error. A publish acknowledgment reports how many
     * subscribers matched the room when the request was processed. Messages over 32 KiB in UTF-8
     * request a close with code 1009. A peer whose outbound queue cannot accept another message
     * is asked to close with code 1013.
     *
     * @param key  connection key passed to {@link #open}
     * @param text complete incoming text message
     */
    public void text(Object key, String text) {
        if (text.getBytes(StandardCharsets.UTF_8).length > MAX_TEXT_BYTES) {
            close(key, 1009);
            return;
        }
        var input = readMessage(text);
        if (input == null) {
            rejectMessage(key);
            return;
        }
        switch (field(input, "type")) {
            case "subscribe" -> subscribe(key, input);
            case "publish" -> publish(key, input);
            case null, default -> rejectMessage(key);
        }
    }

    private void subscribe(Object key, JsonNode input) {
        var room = field(input, "room");
        if (input.size() != 2 || !token(room)) {
            rejectMessage(key);
            return;
        }
        Peer sender;
        Map<String, Object> response;
        membershipLock.lock();
        try {
            sender = peers.get(key);
            if (sender == null) {
                return;
            }
            response = subscribeToRoom(sender, room);
        } finally {
            membershipLock.unlock();
        }
        reply(sender, response);
    }

    private void publish(Object key, JsonNode input) {
        var room = field(input, "room");
        var id = field(input, "id");
        var payload = field(input, "payload");
        if (input.size() != 4 || !token(room) || !token(id) || payload == null || !payload.matches("[ -~]{0,16384}")) {
            rejectMessage(key);
            return;
        }
        Peer sender;
        List<Peer> recipients;
        membershipLock.lock();
        try {
            sender = peers.get(key);
            if (sender == null) {
                return;
            }
            recipients = sender.room == null ? snapshotRecipients(room) : null;
        } finally {
            membershipLock.unlock();
        }
        if (recipients == null) {
            reply(sender, error("publisher_must_be_unsubscribed"));
            return;
        }
        var message = JsonCodecs.writeRoomMessage(
                Map.of("type", "message", "room", room, "id", id, "payload", payload));
        for (var recipient : recipients) {
            recipient.offer(message);
        }
        reply(sender, Map.of("type", "published", "id", id, "recipients", recipients.size()));
    }

    private List<Peer> snapshotRecipients(String room) {
        return membersByRoom.getOrDefault(room, Set.of()).stream().filter(Peer::isOpen).toList();
    }

    private void rejectMessage(Object key) {
        Peer sender;
        membershipLock.lock();
        try {
            sender = peers.get(key);
        } finally {
            membershipLock.unlock();
        }
        if (sender != null) {
            reply(sender, error("invalid_message"));
        }
    }

    // Called under the room lock so membership takes effect before the acknowledgement.
    private Map<String, Object> subscribeToRoom(Peer sender, String room) {
        if (sender.room != null && !sender.room.equals(room)) {
            return error("already_subscribed");
        }
        if (sender.room == null) {
            sender.room = room;
            membersByRoom.computeIfAbsent(room, ignored -> new HashSet<>()).add(sender);
        }
        return Map.of("type", "subscribed", "room", room);
    }

    private void close(Object key, int code) {
        var peer = detach(key);
        if (peer != null) {
            peer.close.accept(code);
        }
    }

    private Peer detach(Object key) {
        membershipLock.lock();
        try {
            var peer = removePeer(key);
            if (peer != null) {
                peer.discard();
            }
            return peer;
        } finally {
            membershipLock.unlock();
        }
    }

    private Peer removePeer(Object key) {
        var peer = peers.remove(key);
        if (peer != null && peer.room != null) {
            var members = membersByRoom.get(peer.room);
            members.remove(peer);
            if (members.isEmpty()) {
                membersByRoom.remove(peer.room);
            }
        }
        return peer;
    }

    /**
     * Sends outbound text through the framework's WebSocket connection.
     */
    @FunctionalInterface
    public interface Send {
        /**
         * Sends one text message. The room handler calls this from a virtual thread and waits
         * for it to return before sending the next message on the same connection.
         *
         * @param value serialized JSON message
         * @throws IOException          if the transport cannot write the message
         * @throws ExecutionException   if an asynchronous write fails
         * @throws InterruptedException if waiting until write is interrupted
         */
        void text(String value) throws IOException, ExecutionException, InterruptedException;
    }

    private static final class Peer {
        private final Send send;
        private final IntConsumer close;
        private final ReentrantLock queueLock = new ReentrantLock();
        private final ArrayDeque<String> queue = new ArrayDeque<>();
        private int pending;
        private boolean writing;
        // Recipient snapshots read this flag without acquiring each peer's queue lock.
        private volatile boolean closed;
        private String room;

        Peer(Send send, IntConsumer close) {
            this.send = send;
            this.close = close;
        }

        void offer(String message) {
            queueLock.lock();
            try {
                if (closed) {
                    return;
                }
                if (pending < MAX_PENDING_WRITES) {
                    enqueue(message);
                    return;
                }
                discardQueuedMessages();
            } finally {
                queueLock.unlock();
            }
            Thread.startVirtualThread(() -> close.accept(1013));
        }

        private void enqueue(String message) {
            pending++;
            queue.addLast(message);
            if (!writing) {
                writing = true;
                Thread.startVirtualThread(this::drain);
            }
        }

        private void drain() {
            for (var next = nextMessage(); next != null; next = nextMessage()) {
                try {
                    send.text(next);
                    writeCompleted();
                } catch (Exception failure) {
                    closeAfterWriteFailure(failure);
                    return;
                }
            }
        }

        private String nextMessage() {
            queueLock.lock();
            try {
                var next = queue.pollFirst();
                if (closed || next == null) {
                    writing = false;
                    return null;
                }
                return next;
            } finally {
                queueLock.unlock();
            }
        }

        private void writeCompleted() {
            queueLock.lock();
            try {
                pending--;
            } finally {
                queueLock.unlock();
            }
        }

        private void closeAfterWriteFailure(Exception failure) {
            if (failure instanceof InterruptedException) {
                Thread.currentThread().interrupt();
            }
            if (discard()) {
                close.accept(1011);
            }
        }

        boolean discard() {
            queueLock.lock();
            try {
                if (closed) {
                    return false;
                }
                discardQueuedMessages();
                return true;
            } finally {
                queueLock.unlock();
            }
        }

        private void discardQueuedMessages() {
            closed = true;
            queue.clear();
        }

        boolean isOpen() {
            return !closed;
        }
    }
}
