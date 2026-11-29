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
    ws_connect publisher && ws_connect c && ws_connect observer && ws_connect b && ws_connect a &&
        ws_subscribe a "$alpha" && ws_subscribe b "$alpha" && ws_subscribe c "$beta" &&
        ws_send publisher "$outgoing" &&
        ws_expect publisher "{\"type\":\"published\",\"id\":\"$nonce-a\",\"recipients\":2}" &&
        ws_subscribe observer "$alpha" && ws_expect a "$delivery" && ws_expect b "$delivery" &&
        ws_publish publisher "$beta" "$nonce-b" "$other" c &&
        ws_publish publisher "$alpha" "$nonce-c" "$other" a b observer &&
        ws_publish publisher "$beta" "$nonce-d" "$payload" c &&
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
    ws_connect publisher && ws_connect observer &&
        ws_send publisher '{"type":"publish","room":"empty","id":"bad","payload":"line\nfeed"}' &&
        ws_expect publisher "$ws_invalid" &&
        ws_publish publisher empty accepted 'valid payload' && ws_quiet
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

Describe 'WebSocket room fan-out'
    BeforeAll 'check_ws_client'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'

    It 'upgrades without a subprotocol or compression and delivers exactly to each selected room'
        When call ws_case canonical canonical_room_delivery
        The status should be success
    End

    It 'routes by acknowledged memberships when the publisher connects first and a subscriber joins later'
        When call ws_case generated generated_room_delivery
        The status should be success
    End

    It 'removes a closed subscriber within five seconds and routes a new connection to its chosen room'
        When call ws_case disconnect closed_room_membership
        The status should be success
    End

    It 'rejects invalid messages while preserving an open connection and its room'
        When call ws_case invalid invalid_messages_preserve_membership
        The status should be success
    End

    It 'enforces the decoded payload limit and closes over 32 KiB of text with 1009'
        When call ws_case size websocket_size_contract
        The status should be success
    End

    It 'validates the payload even when the published room has no members'
        When call ws_case empty-room empty_room_validation
        The status should be success
    End

    It 'closes a socket that sends binary data with code 1003'
        When call ws_case binary binary_close
        The status should be success
    End

    It 'assembles fragmented text before handling it and closes an oversized assembled message with 1009'
        When call ws_case fragmented websocket_transport_probe fragmented
        The status should be success
    End

    It 'counts UTF-8 bytes across continuation frames before validating message fields'
        When call ws_case multibyte websocket_transport_probe multibyte
        The status should be success
    End

    It 'evicts a stalled subscriber with 1013 under combined pressure from multiple publishers'
        When call ws_case pressure websocket_transport_probe pressure
        The status should be success
    End
End
