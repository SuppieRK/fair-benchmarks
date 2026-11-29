Include ./service.sh
Include ./websocket_helpers.sh

ws_invalid='{"type":"error","code":"invalid_message"}'

check_ws_client() {
    local version
    version=$("${PILOT_WEBSOCAT:-websocat}" --version) || return
    [[ $version == 'websocat 1.14.1' ]]
}

canonical_room_delivery() {
    ws_connect a && ws_connect b && ws_connect c && ws_connect observer && ws_connect publisher &&
        ws_subscribe a alpha && ws_subscribe b alpha && ws_subscribe c beta &&
        ws_subscribe a alpha &&
        ws_send a '{"type":"subscribe","room":"beta"}' &&
        ws_expect a '{"type":"error","code":"already_subscribed"}' &&
        ws_publish publisher alpha msg-1 hello a b &&
        ws_publish publisher beta msg-2 '' c &&
        ws_publish publisher nobody msg-3 'zero recipients' &&
        ws_send b '{"type":"publish","room":"alpha","id":"forbidden","payload":"blocked"}' &&
        ws_expect b '{"type":"error","code":"publisher_must_be_unsubscribed"}' &&
        ws_quiet
}

generated_room_delivery() {
    local nonce alpha beta payload other outgoing delivery
    nonce=$(openssl rand -hex 12) || return
    alpha="room-$nonce"
    beta="$alpha-next"
    printf -v payload '%2048s%s' '' "quoted \"$nonce\" \\ tail-a"
    other="${payload%a}b"
    outgoing=$(ws_request_body "$alpha" "$nonce-a" "$payload") || return
    delivery=$(ws_delivery_body "$alpha" "$nonce-a" "$payload") || return
    ws_connect publisher && ws_connect c && ws_connect joining && ws_connect b && ws_connect a &&
        ws_subscribe a "$alpha" && ws_subscribe b "$alpha" && ws_subscribe c "$beta" &&
        ws_publish joining "$beta" "$nonce-before-joining" "$other" c &&
        ws_send publisher "$outgoing" &&
        ws_expect publisher "{\"type\":\"published\",\"id\":\"$nonce-a\",\"recipients\":2}" &&
        ws_subscribe joining "$alpha" && ws_expect a "$delivery" && ws_expect b "$delivery" &&
        ws_publish publisher "$beta" "$nonce-b" "$other" c &&
        ws_publish publisher "$alpha" "$nonce-c" "$other" a b joining &&
        ws_publish publisher "$beta" "$nonce-d" "$payload" c &&
        ws_send joining "{\"type\":\"publish\",\"room\":\"$alpha\",\"id\":\"$nonce-blocked\",\"payload\":\"blocked\"}" &&
        ws_expect joining '{"type":"error","code":"publisher_must_be_unsubscribed"}' &&
        ws_quiet
}

closed_room_membership() {
    local nonce deadline attempt=0 id count outgoing delivery
    nonce=$(openssl rand -hex 12) || return
    ws_connect a && ws_connect b && ws_connect c && ws_connect observer && ws_connect publisher &&
        ws_subscribe a alpha && ws_subscribe b alpha && ws_subscribe c beta &&
        ws_publish publisher alpha "$nonce-before" 'both members' a b &&
        ws_disconnect b || return
    deadline=$(( $(ws_ms) + 5000 ))
    while (( $(ws_ms) < deadline )); do
        id="$nonce-probe-$attempt"
        outgoing=$(ws_request_body alpha "$id" probe) || return
        delivery=$(ws_delivery_body alpha "$id" probe) || return
        ws_send publisher "$outgoing" || return
        ws_deadline=$deadline
        ws_next publisher || return
        count=$(jq -er '.recipients | select(. == 1 or . == 2)' "$ws_actual") || return
        ws_compare publisher "{\"type\":\"published\",\"id\":\"$id\",\"recipients\":$count}" &&
            ws_expect a "$delivery" || return
        if [[ $count == 1 ]]; then
            ws_connect reconnected && ws_subscribe reconnected beta &&
                ws_publish publisher alpha "$nonce-after" 'remaining member' a &&
                ws_publish publisher beta "$nonce-new-room" 'new membership' c reconnected && ws_quiet
            return
        fi
        (( attempt += 1 ))
        sleep 0.1
    done
    printf 'Closed socket still counted as a subscriber after five seconds\n' >&2
    return 1
}

invalid_messages_preserve_membership() {
    local message
    ws_connect subscriber && ws_connect publisher && ws_subscribe subscriber alpha || return
    for message in \
        '{' \
        'null' \
        '[]' \
        '{"type":"subscribe","room":"ALPHA"}' \
        '{"type":"subscribe","room":3}' \
        '{"type":"subscribe","room":"alpha","room":"beta"}' \
        '{"room":"alpha","type":"subscribe","r\u006fom":"alpha"}' \
        '{"type":"subscribe","room":"alpha"}{}' \
        '{"type":"subscribe","room":"alpha","extra":0}' \
        '{"type":"unsubscribe","room":"alpha"}' \
        '{"type":"publish","room":"alpha","id":"../bad","payload":"hello"}' \
        '{"type":"publish","room":"alpha","id":"good","payload":false}' \
        '{"type":"publish","room":"alpha","id":"good","payload":"line\nfeed"}' \
        '{"type":"publish","room":"alpha","id":"good","payload":"caf\u00e9"}'; do
        ws_send subscriber "$message" && ws_expect subscriber "$ws_invalid" || return
    done
    ws_send publisher '{"type":"publish","room":"alpha","id":"bad"}' &&
        ws_expect publisher "$ws_invalid" &&
        ws_publish publisher alpha keep-membership 'still subscribed' subscriber && ws_quiet
}

websocket_size_contract() {
    local payload message
    ws_connect subscriber && ws_connect publisher && ws_subscribe subscriber alpha || return
    printf -v payload '%16384s' ''
    ws_publish publisher alpha max-payload "$payload" subscriber || return
    message=$(ws_request_body alpha bad-size "$payload ") || return
    ws_send publisher "$message" &&
        ws_expect publisher "$ws_invalid" && ws_quiet &&
        websocket_transport_probe single-frame
}

empty_room_validation() {
    local max_room room message
    printf -v max_room 'empty-%058d' 1
    ws_connect publisher && ws_connect observer || return
    for room in 'empty/room' "${max_room}0"; do
        message=$(ws_request_body "$room" "bad-room-${#room}" 'valid payload') || return
        ws_send publisher "$message" && ws_expect publisher "$ws_invalid" || return
    done
    message=$(ws_request_body "$max_room" empty-bad-payload $'line\nfeed') || return
    ws_send publisher "$message" && ws_expect publisher "$ws_invalid" &&
        ws_publish publisher "$max_room" accepted 'valid payload' && ws_quiet
}

publisher_message_validation() {
    local max_id id message payload
    printf -v max_id '%064d' 1
    ws_connect member && ws_subscribe member alpha && ws_connect publisher &&
        ws_publish publisher alpha "$max_id" 'valid 64-character ID' member || return
    for id in 'bad/id' "${max_id}0"; do
        message=$(ws_request_body alpha "$id" 'invalid ID') || return
        ws_send publisher "$message" && ws_expect publisher "$ws_invalid" || return
    done
    ws_send publisher '{"type":"publish","room":"alpha","id":"extra-field","payload":"valid","extra":0}' &&
        ws_expect publisher "$ws_invalid" || return
    printf -v payload '%8191s\t%8192s' '' ''
    message=$(ws_request_body alpha bad-payload "$payload") || return
    ws_send publisher "$message" && ws_expect publisher "$ws_invalid" &&
        ws_publish publisher alpha after-errors 'still subscribed' member && ws_quiet
}

binary_close() {
    ws_connect binary -b && ws_send binary hello && ws_close_code binary 1003 && ws_quiet
}

websocket_transport_probe() {
    local probe=$1 port
    read -r port < "$BENCH_CONTEXT/port" || return
    timeout --kill-after=2s 40s python3 -I "${BENCH_DRIVER%/*}/harness/conformance/websocket_transport.py" \
        "$probe" "$port" > "$ws_dir/$probe.log" 2>&1 || {
        cat "$ws_dir/$probe.log" >&2
        return 1
    }
}

Describe 'Given a WebSocket service with room subscriptions and publishers'
    BeforeAll 'check_ws_client'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'

    Context 'When clients open WebSockets and publish to two occupied rooms and one empty room'
        Example 'Then the upgrade uses no subprotocol or compression and each publish reaches exactly the acknowledged room members'
            When call ws_case canonical canonical_room_delivery
            The status should be success
        End
    End

    Context 'When the first connection publishes and another publisher later subscribes'
        Example 'Then only acknowledged members receive each message and the new subscriber loses permission to publish'
            When call ws_case generated generated_room_delivery
            The status should be success
        End
    End

    Context 'When a subscriber disconnects and a new connection joins a different room'
        Example 'Then the old membership disappears within five seconds and the new connection receives messages for its chosen room'
            When call ws_case disconnect closed_room_membership
            The status should be success
        End
    End

    Context 'When clients send malformed messages while a room has a subscriber'
        Example 'Then each invalid message gets invalid_message and the subscriber still receives the next valid publish'
            When call ws_case invalid invalid_messages_preserve_membership
            The status should be success
        End
    End

    Context 'When a publisher crosses the decoded payload limit or a client exceeds the text frame limit'
        Example 'Then 16 KiB of payload is accepted, one extra character gets invalid_message and a text frame over 32 KiB closes with 1009'
            When call ws_case size websocket_size_contract
            The status should be success
        End
    End

    Context 'When a publisher sends to an empty room'
        Example 'Then an invalid room or payload gets invalid_message and a valid publish reports zero recipients'
            When call ws_case empty-room empty_room_validation
            The status should be success
        End
    End

    Context 'When an unsubscribed publisher sends to an occupied room'
        Example 'Then a valid 64-character ID reaches its member and invalid IDs, extra fields and control characters get invalid_message'
            When call ws_case publisher-validation publisher_message_validation
            The status should be success
        End
    End

    Context 'When a client sends a binary data frame'
        Example 'Then the service closes the connection with code 1003'
            When call ws_case binary binary_close
            The status should be success
        End
    End

    Context 'When a client splits a text message across frames'
        Example 'Then the service waits for the final frame, accepts 32 KiB and closes with 1009 at 32 KiB plus one byte'
            When call ws_case fragmented websocket_transport_probe fragmented
            The status should be success
        End
    End

    Context 'When a client sends a non-ASCII room name in a message padded to the byte limit'
        Example 'Then 32 KiB gets invalid_message and one extra byte in a continuation frame closes the connection with 1009'
            When call ws_case multibyte websocket_transport_probe multibyte
            The status should be success
        End
    End

    Context 'When several publishers fill the queue of a subscriber that has stopped reading'
        Example 'Then the stalled subscriber closes with 1013 and the healthy subscriber continues to receive every message'
            When call ws_case pressure websocket_transport_probe pressure
            The status should be success
        End
    End
End
