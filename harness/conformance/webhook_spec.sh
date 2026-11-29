Include ./service.sh

webhook_cases="$BENCH_CONTEXT/webhook-cases"
webhook_media='application/json'
webhook_invalid_signature='{"error":"invalid_signature"}'
webhook_invalid_event='{"error":"invalid_event"}'
webhook_too_large='{"error":"body_too_large"}'
webhook_unsupported='{"error":"unsupported_media_type"}'
webhook_ack='{"accepted":true,"eventId":"wh-001"}'
webhook_vector='sha256=f060f5e7b067abeca687b805804ce0ebc2058daa1d9bcc5120cd12adc63e820d'
webhook_vector_key=62656e63682d76312d746573742d6b6579
webhook_chunked=(-H 'Transfer-Encoding: chunked' -H 'Content-Length:')

webhook_hmac() {
    local digest
    digest=$(openssl dgst -sha256 -mac HMAC -macopt "hexkey:$2" -r "$1") || return
    printf 'sha256=%s\n' "${digest%% *}"
}

prepare_webhook_cases() {
    local canonical='{"eventId":"wh-001","kind":"document.uploaded","documentId":"doc-001","detail":"created"}'
    local nonce bytes
    mkdir -p -- "$webhook_cases" || return
    webhook_key=$(od -An -v -tx1 "$BENCH_FIXTURE_DIR/signing-key" | tr -d '[:space:]') || return
    [[ -n $webhook_key ]] || return
    webhook_other_key=$(openssl rand -hex 32) || return
    nonce=$(openssl rand -hex 10) || return
    webhook_event_id="evt-$nonce"
    webhook_doc_id="doc-$nonce"
    webhook_fresh_ack=$(jq -cn --arg id "$webhook_event_id" '{accepted:true,eventId:$id}') || return

    printf '%s' "$canonical" > "$webhook_cases/canonical.json" || return
    [[ $(webhook_hmac "$webhook_cases/canonical.json" "$webhook_vector_key") == "$webhook_vector" ]] || return
    gzip -n -c "$webhook_cases/canonical.json" > "$webhook_cases/gzip.json" || return
    printf '%s\n' "$canonical" > "$webhook_cases/newline.json" || return
    printf '%s' '{"kind":"document.uploaded", "detail":"creat\u0065d", "documentId":"doc-001", "eventId":"wh-001"}' \
        > "$webhook_cases/reformatted.json" || return
    printf '%s' '{"eventId":"wh-001",' > "$webhook_cases/malformed.json" || return
    : > "$webhook_cases/empty.json" || return
    printf '%s' '{"eventId":"wh-001","eventId":"wh-001","kind":"document.uploaded","documentId":"doc-001","detail":"created"}' \
        > "$webhook_cases/duplicate-key.json" || return
    sed 's/"detail":/"\\u0065ventId":"wh-001","detail":/' "$webhook_cases/canonical.json" \
        > "$webhook_cases/nonadjacent-key.json" || return
    printf '%s %s' "$canonical" '{}' > "$webhook_cases/trailing-value.json" || return
    printf '%s' "$canonical" | iconv -f UTF-8 -t UTF-16LE > "$webhook_cases/utf16.json" || return
    {
        printf '\377\376'
        cat -- "$webhook_cases/utf16.json"
    } > "$webhook_cases/utf16-bom.json" || return
    {
        printf '%s' "$canonical"
        printf '%*s' "$((32768 - ${#canonical}))" ''
    } > "$webhook_cases/at-limit.json" || return
    cp -- "$webhook_cases/at-limit.json" "$webhook_cases/oversized.json" || return
    printf ' ' >> "$webhook_cases/oversized.json" || return

    for bytes in 3072 4096 4097; do
        jq -cn --arg event "$webhook_event_id" --arg document "$webhook_doc_id" --argjson bytes "$bytes" '
            {eventId:$event,kind:"document.deleted",documentId:$document,detail:("x" * $bytes)}
        ' > "$webhook_cases/detail-$bytes.json" || return
    done
    jq -c '.detail |= (.[:-1] + "\u001f")' "$webhook_cases/detail-4096.json" \
        > "$webhook_cases/invalid-detail-tail.json" || return
    jq -c '.kind = "document.updated"' "$webhook_cases/canonical.json" > "$webhook_cases/wrong-kind.json" &&
        jq -c '.eventId = "WH-001"' "$webhook_cases/canonical.json" > "$webhook_cases/invalid-event-id.json" &&
        jq -c '.documentId = "../doc-001"' "$webhook_cases/canonical.json" > "$webhook_cases/invalid-document-id.json" &&
        jq -c '.documentId = "doc-ID"' "$webhook_cases/canonical.json" > "$webhook_cases/invalid-document-suffix.json" &&
        jq -c '.extra = true' "$webhook_cases/canonical.json" > "$webhook_cases/extra-field.json" &&
        jq -c 'del(.detail)' "$webhook_cases/canonical.json" > "$webhook_cases/missing-field.json" &&
        jq -c '.detail = null' "$webhook_cases/canonical.json" > "$webhook_cases/null-field.json" &&
        jq -c '.detail = 23' "$webhook_cases/canonical.json" > "$webhook_cases/numeric-detail.json" &&
        jq -c '.detail = "line\nbreak"' "$webhook_cases/canonical.json" > "$webhook_cases/invalid-detail.json"
}

mutate_webhook_signature() {
    local signature=$1 position=$((7 + $2)) digit=0
    if [[ ${signature:position:1} == 0 ]]; then digit=1; fi
    printf '%s%s%s\n' "${signature:0:position}" "$digit" "${signature:position+1}"
}

send_webhook() {
    local label=$1 expected=$3 mode=$4 media=$5 current wrong hex actual
    local evidence="$webhook_cases/$1" body="$webhook_cases/$2.json"
    local -a signatures=()
    shift 5
    current=$(webhook_hmac "$body" "$webhook_key") || return
    wrong=$(mutate_webhook_signature "$current" 63) || return
    case "$mode" in
        valid) signatures=("$current") ;;
        wrong-first) signatures=("$(mutate_webhook_signature "$current" 0)") ;;
        wrong-middle) signatures=("$(mutate_webhook_signature "$current" 31)") ;;
        wrong-last) signatures=("$wrong") ;;
        wrong-position:*) signatures=("$(mutate_webhook_signature "$current" "${mode#wrong-position:}")") ;;
        signed-canonical) signatures=("$(webhook_hmac "$webhook_cases/canonical.json" "$webhook_key")") ;;
        other-key) signatures=("$(webhook_hmac "$body" "$webhook_other_key")") ;;
        documented-key) signatures=("$webhook_vector") ;;
        repeated-first) signatures=("$current" "$wrong") ;;
        repeated-last) signatures=("$wrong" "$current") ;;
        repeated-same) signatures=("$current" "$current") ;;
        upper-hex) hex=${current#sha256=}; signatures=("sha256=${hex^^}") ;;
        comma-list) signatures=("$current, $wrong") ;;
        wrong-prefix) signatures=("sha512=${current#sha256=}") ;;
        bad-hex) signatures=("sha256=g${current:8}") ;;
        literal:*) signatures=("${mode#literal:}") ;;
        missing) ;;
        *) printf 'Unknown webhook signature mode %s\n' "$mode" >&2; return 1 ;;
    esac
    local -a headers=()
    local signature
    for signature in "${signatures[@]}"; do
        headers+=(-H "X-Benchmark-Signature: $signature")
    done
    printf '%s\n' "${signatures[@]}" > "$evidence.signatures" || return
    printf '%s\n' "$expected" > "$evidence.expected.json" || return
    actual=$(http -H 'Accept-Encoding: identity' -H 'Accept:' -H 'User-Agent:' -H 'Expect:' \
        -H "Content-Type: $media" "${headers[@]}" "$@" --data-binary "@$body" \
        -D "$evidence.headers" -o "$evidence.body" -w '%{http_code}' "$(base_url)/webhooks") || return
    printf '%s\n' "$actual" > "$evidence.status" || return
}

expect_webhook_response() {
    local label=$1 status=$2 expected=$3 evidence="$webhook_cases/$1" actual
    actual=$(<"$evidence.status") || return
    if [[ $actual != "$status" ]]; then
        printf 'Expected webhook case %s to return %s, got %s. See %s.body.\n' "$label" "$status" "$actual" "$evidence" >&2
        return 1
    fi
    json_response_valid "$evidence.headers" "$evidence.body" "$expected" &&
        jq -se --argjson expected "$expected" 'length == 1 and .[0] == $expected' "$evidence.body" > /dev/null
}

webhook_response() {
    local label=$1 fixture=$2 status=$3 expected=$4
    shift 4
    send_webhook "$label" "$fixture" "$expected" "$@" &&
        expect_webhook_response "$label" "$status" "$expected"
}

prepare_webhook_canary() {
    canary_directory="$BENCH_CONTEXT/uploads"
    canary="$canary_directory/$webhook_doc_id.bin"
    printf 'independent upload fixture\n' > "$webhook_cases/upload-canary.bin" &&
        cp -- "$webhook_cases/upload-canary.bin" "$canary" &&
        canary_names=$(find "$canary_directory" -mindepth 1 -printf '%P\n' | LC_ALL=C sort)
}

verify_webhook_canary() {
    local names
    names=$(find "$canary_directory" -mindepth 1 -printf '%P\n' | LC_ALL=C sort) &&
        [[ $names == "$canary_names" ]] && cmp -- "$canary" "$webhook_cases/upload-canary.bin"
}

Describe 'Given an HTTP/1.1 webhook endpoint configured with a signing key'
    BeforeAll 'prepare_webhook_cases'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'

    Context 'When a sender signs the canonical event with the active key'
        Example 'Then the endpoint returns 200 and acknowledges event wh-001'
            When call webhook_response canonical canonical 200 "$webhook_ack" valid "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender uses the documented example signature'
        Example 'Then the active example key authenticates the event'
            Skip if 'A different signing key is active' test "$webhook_key" != "$webhook_vector_key"
            When call webhook_response documented-key canonical 200 "$webhook_ack" documented-key "$webhook_media"
            The status should be success
        End

        Example 'Then a different active key makes the documented signature return 403 invalid_signature'
            Skip if 'The documented signing key is active' test "$webhook_key" = "$webhook_vector_key"
            When call webhook_response documented-key canonical 403 "$webhook_invalid_signature" documented-key "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender signs a reformatted event with reordered fields and JSON escapes'
        Example 'Then the endpoint returns 200 and acknowledges the decoded event ID'
            When call webhook_response reformatted reformatted 200 "$webhook_ack" valid 'Application/JSON; charset=UTF-8'
            The status should be success
        End
    End

    Context 'When a sender includes the trailing newline in the signature'
        Example 'Then the endpoint accepts the body with that newline'
            When call webhook_response signed-newline newline 200 "$webhook_ack" valid "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender submits a gzip-compressed event'
        Example 'Then a signature over the original plaintext gets 403 invalid_signature'
            When call webhook_response gzip-plaintext gzip 403 "$webhook_invalid_signature" signed-canonical "$webhook_media" \
                -H 'Content-Encoding: gzip'
            The status should be success
        End

        Example 'Then a signature over the compressed bytes passes authentication but gets 400 invalid_event'
            When call webhook_response gzip-exact gzip 400 "$webhook_invalid_event" valid "$webhook_media" \
                -H 'Content-Encoding: gzip'
            The status should be success
        End
    End

    Context 'When a sender signs a deletion event for a document with no corresponding file'
        Example 'Then the endpoint acknowledges the fresh event ID with a 3,072-character detail'
            When call webhook_response fresh-detail detail-3072 200 "$webhook_fresh_ack" valid "$webhook_media"
            The status should be success
        End

        Example 'Then the endpoint accepts the full 4,096-character detail'
            When call webhook_response detail-limit detail-4096 200 "$webhook_fresh_ack" valid "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender changes one hex digit in the digest of a fresh large event'
        Parameters:dynamic
            for ((position = 0; position < 64; position++)); do
                %data "$position"
            done
        End

        Example "Then changing hex digit $(($1 + 1)) of 64 gets 403 invalid_signature"
            When call webhook_response "digest-position-$1" detail-3072 403 "$webhook_invalid_signature" \
                "wrong-position:$1" "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender submits a request that fails signature validation'
        Parameters
            'the first hex digit differs' first-digit canonical wrong-first
            'an interior hex digit differs' middle-digit canonical wrong-middle
            'the final hex digit differs' last-digit canonical wrong-last
            'a fresh large event has a one-digit mismatch' wrong-fresh detail-3072 wrong-last
            'the same bytes were signed with an unrelated key' unrelated-key canonical other-key
            'an unsigned trailing newline changes the bytes' unsigned-newline newline signed-canonical
            'reordered fields and escapes change the signed bytes' unsigned-reformatted reformatted signed-canonical
            'the signature is missing' no-signature canonical missing
            'the supplied digest uses uppercase hex' upper-hex canonical upper-hex
            'the correct digest has a wrong prefix' wrong-prefix canonical wrong-prefix
            'a non-hex character occurs in an otherwise correctly shaped header' bad-hex canonical bad-hex
            'the signature has the wrong length' short-signature canonical 'literal:sha256=abcd'
            'the valid signature precedes an invalid duplicate' repeated-first canonical repeated-first
            'the valid signature follows an invalid duplicate' repeated-last canonical repeated-last
            'the same valid signature appears twice' repeated-same canonical repeated-same
            'one header contains a comma-separated list' comma-signatures canonical comma-list
            'malformed JSON also has an incorrect signature' unauthenticated-malformed malformed wrong-last
            'the last detail character is invalid and the signature is incorrect' unauthenticated-tail invalid-detail-tail wrong-last
        End

        Example "Then the endpoint returns 403 invalid_signature when $1"
            When call webhook_response "$2" "$3" 403 "$webhook_invalid_signature" "$4" "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender correctly signs a body that fails event validation'
        Parameters
            'malformed JSON' malformed
            'an empty body' empty
            'a duplicate JSON field' duplicate-key
            'a nonadjacent escaped duplicate of eventId' nonadjacent-key
            'a second JSON value' trailing-value
            'UTF-16LE JSON' utf16
            'UTF-16LE JSON with a byte order mark' utf16-bom
            'an unsupported event kind' wrong-kind
            'an invalid event ID' invalid-event-id
            'an invalid document ID' invalid-document-id
            'an uppercase character after a valid document ID prefix' invalid-document-suffix
            'an unexpected extra field' extra-field
            'a missing required field' missing-field
            'a null required field' null-field
            'a numeric detail' numeric-detail
            'a decoded control character' invalid-detail
            'an escaped control at the end of a 4,096-character detail' invalid-detail-tail
            '4,097 decoded detail characters' detail-4097
        End

        Example "Then the endpoint returns 400 invalid_event for $1"
            When call webhook_response "invalid-$2" "$2" 400 "$webhook_invalid_event" valid "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender signs UTF-16LE JSON and declares that charset'
        Example 'Then the endpoint returns 400 invalid_event'
            When call webhook_response declared-utf16 utf16 400 "$webhook_invalid_event" valid 'application/json; charset=UTF-16LE'
            The status should be success
        End
    End

    Context 'When a sender omits the signature and sends text/plain'
        Example 'Then the endpoint returns 415 unsupported_media_type before checking the signature'
            When call webhook_response wrong-media canonical 415 "$webhook_unsupported" missing text/plain
            The status should be success
        End
    End

    Context 'When a sender signs the event but omits Content-Type'
        Example 'Then the endpoint returns 415 unsupported_media_type'
            When call webhook_response missing-media canonical 415 "$webhook_unsupported" valid ''
            The status should be success
        End
    End

    Context 'When a sender posts a body with a declared Content-Length'
        Example 'Then a signed event of exactly 32 KiB is acknowledged'
            When call webhook_response limit at-limit 200 "$webhook_ack" valid "$webhook_media"
            The status should be success
        End

        Example 'Then one byte over 32 KiB gets 413 body_too_large even with no signature'
            When call webhook_response oversized oversized 413 "$webhook_too_large" missing "$webhook_media"
            The status should be success
        End
    End

    Context 'When a sender streams a chunked body without Content-Length'
        Example 'Then a signed event of exactly 32 KiB is acknowledged'
            When call webhook_response chunked-limit at-limit 200 "$webhook_ack" valid "$webhook_media" "${webhook_chunked[@]}"
            The status should be success
        End

        Example 'Then one byte over 32 KiB gets 413 body_too_large even with no signature'
            When call webhook_response chunked-oversized oversized 413 "$webhook_too_large" missing "$webhook_media" "${webhook_chunked[@]}"
            The status should be success
        End
    End

    Context 'When a sender submits a deletion event for an existing file with valid and invalid signatures'
        BeforeAll 'prepare_webhook_canary'
        # ShellSpec expands these references when it runs the hooks.
        # shellcheck disable=SC2016
        BeforeAll 'send_webhook file-canary detail-3072 "$webhook_fresh_ack" valid "$webhook_media"'
        # shellcheck disable=SC2016
        BeforeAll 'send_webhook rejected-canary detail-3072 "$webhook_invalid_signature" wrong-last "$webhook_media"'
        # shellcheck disable=SC2016
        AfterAll 'rm -- "$canary"'

        Example 'Then the signed deletion is acknowledged with the fresh event ID'
            When call expect_webhook_response file-canary 200 "$webhook_fresh_ack"
            The status should be success
        End

        Example 'Then the same deletion with a changed signature gets 403 invalid_signature'
            When call expect_webhook_response rejected-canary 403 "$webhook_invalid_signature"
            The status should be success
        End

        Example 'Then the existing upload retains its exact bytes and the directory retains its entries'
            When call verify_webhook_canary
            The status should be success
        End
    End
End
