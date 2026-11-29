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
        ws_step resubscribe ws_subscribe a alpha &&
        ws_send a '{"type":"subscribe","room":"beta"}' &&
        ws_step change-room ws_expect a '{"type":"error","code":"already_subscribed"}' &&
        ws_step alpha ws_publish publisher alpha msg-1 hello a b &&
        ws_step beta ws_publish publisher beta msg-2 '' c &&
        ws_step empty ws_publish publisher nobody msg-3 'zero recipients' &&
        ws_send b '{"type":"publish","room":"alpha","id":"forbidden","payload":"blocked"}' &&
        ws_step forbidden ws_expect b '{"type":"error","code":"publisher_must_be_unsubscribed"}' &&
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
        ws_step before-joining ws_publish joining "$beta" "$nonce-before-joining" "$other" c &&
        ws_send publisher "$outgoing" &&
        ws_step snapshot ws_expect publisher "{\"type\":\"published\",\"id\":\"$nonce-a\",\"recipients\":2}" &&
        ws_subscribe joining "$alpha" && ws_expect a "$delivery" && ws_step previous-members ws_expect b "$delivery" &&
        ws_step other-tail ws_publish publisher "$beta" "$nonce-b" "$other" c &&
        ws_step after-joining ws_publish publisher "$alpha" "$nonce-c" "$other" a b joining &&
        ws_step other-room ws_publish publisher "$beta" "$nonce-d" "$payload" c &&
        ws_send joining "{\"type\":\"publish\",\"room\":\"$alpha\",\"id\":\"$nonce-blocked\",\"payload\":\"blocked\"}" &&
        ws_expect joining '{"type":"error","code":"publisher_must_be_unsubscribed"}' &&
        ws_quiet
}

closed_room_membership() {
    local nonce deadline attempt=0 id count outgoing delivery
    nonce=$(openssl rand -hex 12) || return
    ws_connect a && ws_connect b && ws_connect c && ws_connect observer && ws_connect publisher &&
        ws_subscribe a alpha && ws_subscribe b alpha && ws_subscribe c beta &&
        ws_step before-close ws_publish publisher alpha "$nonce-before" 'both members' a b &&
        ws_disconnect b || return
    deadline=$(( $(ws_ms) + 5000 ))
    while (( $(ws_ms) < deadline )); do
        id="$nonce-probe-$attempt"
        outgoing=$(ws_request_body alpha "$id" probe) || return
        delivery=$(ws_delivery_body alpha "$id" probe) || return
        ws_send publisher "$outgoing" || return
        # ws_next reads ws_deadline and sets ws_actual through ws_case's local state.
        # shellcheck disable=SC2034
        ws_deadline=$deadline
        ws_next publisher || return
        # shellcheck disable=SC2154
        count=$(jq -er '.recipients | select(. == 1 or . == 2)' "$ws_actual") || return
        ws_compare publisher "{\"type\":\"published\",\"id\":\"$id\",\"recipients\":$count}" &&
            ws_expect a "$delivery" || return
        if [[ $count == 1 ]]; then
            ws_connect reconnected && ws_subscribe reconnected beta &&
                ws_step after-close ws_publish publisher alpha "$nonce-after" 'remaining member' a &&
                ws_publish publisher beta "$nonce-new-room" 'new membership' c reconnected && ws_quiet
            return
        fi
        (( attempt += 1 ))
        sleep 0.1
    done
    printf 'Closed socket still counted as a subscriber after five seconds\n' >&2
    return 1
}

reject_ws_message() {
    ws_send "$1" "$2" && ws_expect "$1" "$ws_invalid"
}

invalid_messages_preserve_membership() {
    local description message
    ws_connect subscriber && ws_connect publisher && ws_subscribe subscriber alpha || return
    while IFS=$'\t' read -r description message; do
        ws_step "$description" reject_ws_message subscriber "$message" || return
    done < ./websocket_invalid_messages.tsv
    ws_step missing-payload reject_ws_message publisher '{"type":"publish","room":"alpha","id":"bad"}' &&
        ws_publish publisher alpha keep-membership 'still subscribed' subscriber && ws_quiet
}

websocket_size_contract() {
    local payload message
    ws_connect subscriber && ws_connect publisher && ws_subscribe subscriber alpha || return
    printf -v payload '%16384s' ''
    ws_step max-payload ws_publish publisher alpha max-payload "$payload" subscriber || return
    message=$(ws_request_body alpha bad-size "$payload ") || return
    ws_send publisher "$message" &&
        ws_expect publisher "$ws_invalid" && ws_quiet
}

reject_ws_publish() {
    local message
    message=$(ws_request_body "$1" "$2" "$3") && reject_ws_message publisher "$message"
}

empty_room_validation() {
    local max_room
    printf -v max_room 'empty-%058d' 1
    ws_connect publisher && ws_connect observer || return
    ws_step room-slash reject_ws_publish 'empty/room' bad-room-10 'valid payload' &&
        ws_step room-length reject_ws_publish "${max_room}0" bad-room-65 'valid payload' &&
        ws_step bad-payload reject_ws_publish "$max_room" empty-bad-payload $'line\nfeed' &&
        ws_publish publisher "$max_room" accepted 'valid payload' && ws_quiet
}

publisher_message_validation() {
    local max_id payload
    printf -v max_id '%064d' 1
    ws_connect member && ws_subscribe member alpha && ws_connect publisher &&
        ws_step max-id ws_publish publisher alpha "$max_id" 'valid 64-character ID' member || return
    ws_step id-slash reject_ws_publish alpha 'bad/id' 'invalid ID' &&
        ws_step id-length reject_ws_publish alpha "${max_id}0" 'invalid ID' &&
        ws_step extra-field reject_ws_message publisher '{"type":"publish","room":"alpha","id":"extra-field","payload":"valid","extra":0}' || return
    printf -v payload '%8191s\t%8192s' '' ''
    ws_step tab reject_ws_publish alpha bad-payload "$payload" &&
        ws_publish publisher alpha after-errors 'still subscribed' member && ws_quiet
}

binary_close() {
    ws_connect binary -b && ws_send binary hello && ws_close_code binary 1003 && ws_quiet
}

websocket_transport_probe() {
    local probe=$1 port
    read -r port < "$BENCH_CONTEXT/port" || return
    # ws_case creates the transcript directory for this callback.
    # shellcheck disable=SC2154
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
        BeforeAll 'record_ws_session canonical canonical_room_delivery'

        Parameters
            resubscribe 'subscribing twice to alpha gets the same acknowledgement'
            change-room 'an alpha subscriber trying to join beta gets already_subscribed'
            alpha 'both alpha members receive hello once, including the member that subscribed twice'
            beta 'the beta member receives the empty payload'
            empty 'publishing to an empty room reports zero recipients'
            forbidden 'a subscribed publisher gets publisher_must_be_unsubscribed'
            complete 'all upgrades omit compression and subprotocols and no peer receives an extra frame'
        End

        Example "Then $2"
            When call expect_ws_step canonical "$1"
            The status should be success
        End
    End

    Context 'When the first connection publishes and another publisher later subscribes'
        BeforeAll 'record_ws_session generated generated_room_delivery'

        Parameters
            before-joining 'the future subscriber can publish to beta before it joins alpha'
            snapshot 'the first publisher gets a count of two before the third subscriber joins'
            previous-members 'the two original subscribers receive the earlier message after the new subscription is acknowledged'
            other-tail 'the beta subscriber receives the generated payload with the second tail'
            after-joining 'the next alpha publish reaches all three acknowledged members'
            other-room 'the beta subscriber receives the first payload without an alpha delivery'
            complete 'the newly subscribed publisher gets publisher_must_be_unsubscribed and no extra frames arrive'
        End

        Example "Then $2"
            When call expect_ws_step generated "$1"
            The status should be success
        End
    End

    Context 'When a subscriber disconnects and a new connection joins a different room'
        BeforeAll 'record_ws_session disconnect closed_room_membership'

        Parameters
            before-close 'both original alpha members receive the publish before disconnection'
            after-close 'the publisher counts only one alpha member within five seconds and only that member receives the next publish'
            complete 'the new connection and the original beta member receive the beta publish with no extra frames'
        End

        Example "Then $2"
            When call expect_ws_step disconnect "$1"
            The status should be success
        End
    End

    Context 'When clients send malformed messages while a room has a subscriber'
        BeforeAll 'record_ws_session invalid invalid_messages_preserve_membership'

        Context 'When the subscribed socket sends invalid input'
            Parameters:dynamic
                while IFS=$'\t' read -r description message; do
                    %data "$description"
                done < ./websocket_invalid_messages.tsv
            End

            Example "Then $1 gets invalid_message"
                When call expect_ws_step invalid "$1"
                The status should be success
            End
        End

        Example 'Then the unsubscribed publisher gets invalid_message for a missing payload'
            When call expect_ws_step invalid missing-payload
            The status should be success
        End

        Example 'Then the subscriber still receives a valid publish on the same connection and no extra frames'
            When call expect_ws_step invalid complete
            The status should be success
        End
    End

    Context 'When a publisher reaches the decoded payload limit and sends one more character'
        BeforeAll 'record_ws_session size websocket_size_contract'

        Parameters
            max-payload 'a decoded payload of exactly 16,384 characters reaches the subscriber'
            complete 'one extra decoded character gets invalid_message without a delivery or close'
        End

        Example "Then $2"
            When call expect_ws_step size "$1"
            The status should be success
        End
    End

    Context 'When a client sends an unfragmented text frame at the message size limit'
        BeforeAll 'record_ws_session single-frame websocket_transport_probe single-frame'

        Example 'Then the unpadded text subscription is acknowledged'
            When call grep -Fxq 'subscribed unpadded' "$BENCH_CONTEXT/websocket-cases/single-frame/single-frame.log"
            The status should be success
        End

        Example 'Then the same subscription padded to 32 KiB is acknowledged'
            When call grep -Fxq 'subscribed 32768 bytes' "$BENCH_CONTEXT/websocket-cases/single-frame/single-frame.log"
            The status should be success
        End

        Example 'Then a 32 KiB frame plus one byte closes the connection with 1009'
            When call expect_ws_step single-frame complete
            The status should be success
        End
    End

    Context 'When a publisher sends to an empty room'
        BeforeAll 'record_ws_session empty-room empty_room_validation'

        Parameters
            room-slash 'a room containing a slash gets invalid_message'
            room-length 'a 65-character room gets invalid_message'
            bad-payload 'a payload with a decoded newline gets invalid_message even for a valid empty room'
            complete 'a valid publish to the 64-character room reports zero recipients and leaves the observer quiet'
        End

        Example "Then $2"
            When call expect_ws_step empty-room "$1"
            The status should be success
        End
    End

    Context 'When an unsubscribed publisher sends to an occupied room'
        BeforeAll 'record_ws_session publisher-validation publisher_message_validation'

        Parameters
            max-id 'a publish with a 64-character ID reaches the member'
            id-slash 'a slash in the publish ID gets invalid_message'
            id-length 'a 65-character publish ID gets invalid_message'
            extra-field 'an extra publish field gets invalid_message'
            tab 'a tab inside a full-length payload gets invalid_message'
            complete 'the member receives the next valid publish and no rejected message'
        End

        Example "Then $2"
            When call expect_ws_step publisher-validation "$1"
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
        BeforeAll 'record_ws_session fragmented websocket_transport_probe fragmented'

        Example 'Then the unpadded subscription is acknowledged only after the final frame'
            When call grep -Fxq 'subscribed unpadded' "$BENCH_CONTEXT/websocket-cases/fragmented/fragmented.log"
            The status should be success
        End

        Example 'Then a fragmented 32 KiB subscription is acknowledged only after the final frame'
            When call grep -Fxq 'subscribed 32768 bytes' "$BENCH_CONTEXT/websocket-cases/fragmented/fragmented.log"
            The status should be success
        End

        Example 'Then an assembled message one byte over 32 KiB closes the connection with 1009'
            When call expect_ws_step fragmented complete
            The status should be success
        End
    End

    Context 'When a client sends a non-ASCII room name in a message padded to the byte limit'
        BeforeAll 'record_ws_session multibyte websocket_transport_probe multibyte'

        Example 'Then the 32 KiB message gets invalid_message for the non-ASCII room'
            When call grep -Fxq 'invalid_message at 32768 bytes' "$BENCH_CONTEXT/websocket-cases/multibyte/multibyte.log"
            The status should be success
        End

        Example 'Then one more byte in a continuation frame closes the same connection with 1009'
            When call expect_ws_step multibyte complete
            The status should be success
        End
    End

    Context 'When several publishers fill the queue of a subscriber that has stopped reading'
        BeforeAll 'record_ws_session pressure websocket_transport_probe pressure'

        Example 'Then the healthy subscriber receives every acknowledged pressure message'
            When call grep -Eq '^Healthy subscriber received all [1-9][0-9]* acknowledged pressure messages$' "$BENCH_CONTEXT/websocket-cases/pressure/pressure.log"
            The status should be success
        End

        Example 'Then the stalled subscriber receives an ordered prefix and then close code 1013'
            When call grep -Eq '^Slow subscriber received [0-9]+ buffered messages and then close 1013$' "$BENCH_CONTEXT/websocket-cases/pressure/pressure.log"
            The status should be success
        End

        Example 'Then the healthy peer keeps receiving after eviction and the publisher eventually counts only one recipient'
            When call expect_ws_step pressure complete
            The status should be success
        End
    End
End
