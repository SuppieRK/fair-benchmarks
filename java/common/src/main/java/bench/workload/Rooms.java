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
import java.util.function.IntConsumer;

/**
 * Shared WebSocket room protocol for the benchmark adapters. Each connection can subscribe to one
 * room. Unsubscribed connections can publish to that room's subscribers. A bounded queue
 * serializes outbound writes for each connection.
 */
public final class Rooms {
    /** Maximum assembled incoming text message size, in UTF-8 bytes. */
    public static final int MAX_TEXT_BYTES = 32 * 1024;

    private final Map<Object, Peer> peers = new HashMap<>();
    private final Map<String, Set<Peer>> membersByRoom = new HashMap<>();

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
         * @throws IOException if the transport cannot write the message
         * @throws ExecutionException if an asynchronous write fails
         * @throws InterruptedException if waiting for a write is interrupted
         */
        void text(String value) throws IOException, ExecutionException, InterruptedException;
    }

    /**
     * Registers a new connection. The adapter uses the same key for all subsequent callbacks.
     *
     * @param key   unique key for the connection's lifetime
     * @param send  callback for outbound text messages
     * @param close callback that requests a framework close with the supplied WebSocket status code
     */
    public synchronized void open(Object key, Send send, IntConsumer close) {
        peers.put(key, new Peer(send, close));
    }

    /**
     * Removes a connection after the transport reports that it closed and discards queued messages.
     *
     * @param key connection key passed to {@link #open}
     */
    public synchronized void closed(Object key) {
        var peer = removePeer(key);
        if (peer != null) {
            peer.discard();
        }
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
        Peer sender;
        Map<String, Object> response;
        List<Peer> recipients = List.of();
        String message = null;
        JsonNode input;
        try {
            input = Workloads.JSON.readTree(text);
        } catch (JacksonException _) {
            input = null;
        }
        synchronized (this) {
            sender = peers.get(key);
            if (sender == null) {
                return;
            }
            var type = field(input, "type");
            var room = field(input, "room");
            var id = field(input, "id");
            var payload = field(input, "payload");
            if ("subscribe".equals(type) && input.size() == 2 && token(room)) {
                response = subscribe(sender, room);
            } else if ("publish".equals(type) && input.size() == 4 && token(room)
                    && token(id) && payload != null && payload.matches("[ -~]{0,16384}")) {
                if (sender.room != null) {
                    response = error("publisher_must_be_unsubscribed");
                } else {
                    recipients = membersByRoom.getOrDefault(room, Set.of()).stream().filter(Peer::isOpen).toList();
                    message = Workloads.JSON.writeValueAsString(
                            Map.of("type", "message", "room", room, "id", id, "payload", payload));
                    response = Map.of("type", "published", "id", id, "recipients", recipients.size());
                }
            } else {
                response = error("invalid_message");
            }
        }
        for (var recipient : recipients) {
            recipient.offer(message);
        }
        sender.offer(Workloads.JSON.writeValueAsString(response));
    }

    // Called under the room lock so membership takes effect before the acknowledgement.
    private Map<String, Object> subscribe(Peer sender, String room) {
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
        Peer peer;
        synchronized (this) {
            peer = removePeer(key);
        }
        if (peer != null) {
            peer.discard();
            peer.close.accept(code);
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

    private static String field(JsonNode node, String key) {
        var value = node == null ? null : node.get(key);
        return value != null && value.isString() ? value.asString() : null;
    }

    private static boolean token(String value) {
        return value != null && value.matches("[a-z0-9-]{1,64}");
    }

    private static Map<String, Object> error(String code) {
        return Map.of("type", "error", "code", code);
    }

    private static final class Peer {
        private final Send send;
        private final IntConsumer close;
        private final ArrayDeque<String> queue = new ArrayDeque<>();
        private int pending;
        private boolean writing;
        private boolean closed;
        private String room;

        Peer(Send send, IntConsumer close) {
            this.send = send;
            this.close = close;
        }

        void offer(String message) {
            synchronized (this) {
                if (closed) {
                    return;
                }
                if (pending < 64) {
                    pending++;
                    queue.addLast(message);
                    if (!writing) {
                        writing = true;
                        Thread.startVirtualThread(this::drain);
                    }
                    return;
                }
                discard();
            }
            Thread.startVirtualThread(() -> close.accept(1013));
        }

        private void drain() {
            while (true) {
                String next;
                synchronized (this) {
                    next = queue.pollFirst();
                    if (closed || next == null) {
                        writing = false;
                        return;
                    }
                }
                try {
                    send.text(next);
                    synchronized (this) {
                        pending--;
                    }
                } catch (Exception failure) {
                    if (failure instanceof InterruptedException) {
                        Thread.currentThread().interrupt();
                    }
                    if (discard()) {
                        close.accept(1011);
                    }
                    return;
                }
            }
        }

        synchronized boolean discard() {
            if (closed) {
                return false;
            }
            closed = true;
            queue.clear();
            return true;
        }

        synchronized boolean isOpen() {
            return !closed;
        }
    }
}
