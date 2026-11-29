Include ./service.sh
Include ../fixtures.sh

assert_json_response() {
    local name=$1 payload=$2 expected_status=$3 expected_body=$4 content_type=$5
    local path="$BENCH_CONTEXT/json-cases/$name" status
    shift 5
    status=$(http -H "Content-Type: $content_type" -H 'Accept-Encoding: identity' "$@" \
        --data-binary "@$payload" -D "$path.headers" -o "$path.body" \
        -w '%{http_code}' "$(base_url)/events") || return
    printf '%s\n' "$status" > "$path.status"
    if [[ $status != "$expected_status" ]]; then
        printf 'JSON case %s expected HTTP %s, got %s. See %s.body.\n' \
            "$name" "$expected_status" "$status" "$path" >&2
        return 1
    fi
    if ! json_response_valid "$path.headers" "$path.body" "$expected_body"; then
        printf 'JSON case %s returned an unexpected response. See %s.headers and %s.body.\n' \
            "$name" "$path" "$path" >&2
        return 1
    fi
}


json_cases="$BENCH_CONTEXT/json-cases"
canonical_answer='{"accepted":8,"clicks":4,"durationMsTotal":36,"idSum":36,"noteBytes":19}'
invalid_batch='{"error":"invalid_batch"}'
too_large='{"error":"body_too_large"}'
chunked=(-H 'Transfer-Encoding: chunked' -H 'Content-Length:')

prepare_batches() {
    local canonical_bytes seed
    mkdir -p "$json_cases" || return
    cat > "$json_cases/canonical.json" <<'JSON'
{"events":[
  {"id":1,"kind":"view","durationMs":1,"note":"A"},
  {"id":2,"kind":"click","durationMs":2,"note":"bb"},
  {"id":3,"kind":"view","durationMs":3,"note":"C C"},
  {"id":4,"kind":"click","durationMs":4,"note":""},
  {"id":5,"kind":"view","durationMs":5,"note":"dddd"},
  {"id":6,"kind":"click","durationMs":6,"note":"x-1"},
  {"id":7,"kind":"view","durationMs":7,"note":"UP"},
  {"id":8,"kind":"click","durationMs":8,"note":"last"}
]}
JSON
    jq '.events[7] = {note:"end", durationMs:80, kind:"view", id:108}' "$json_cases/canonical.json" |
        sed 's/"A"/"\\u0041"/' > "$json_cases/escaped-reordered.json" || return
    jq '.events[0].durationMs = 0 | .events[1].durationMs = 60000 |
        .events[0].note = ("x" * 2048) | .events[0].id = 2147483647' "$json_cases/canonical.json" \
        > "$json_cases/limits.json" || return

    sed 's/"id":1/"id":1.0/' "$json_cases/canonical.json" > "$json_cases/float-id.json"
    sed 's/"id":1/"id":1,"id":1/' "$json_cases/canonical.json" > "$json_cases/duplicate-key.json"
    # Keep the duplicate in the raw JSON. Object binding would collapse the two spellings.
    sed 's/"note":"last"/"note":"last","\\u0069d":8/' "$json_cases/canonical.json" \
        > "$json_cases/nonadjacent-key.json" || return
    printf '{"events":[' > "$json_cases/malformed.json"
    cat "$json_cases/canonical.json" > "$json_cases/trailing.json"
    printf '{}' >> "$json_cases/trailing.json"
    iconv -f UTF-8 -t UTF-16LE "$json_cases/canonical.json" > "$json_cases/utf16-no-bom.json" || return
    {
        printf '\377\376'
        cat "$json_cases/utf16-no-bom.json"
    } > "$json_cases/utf16-body.json" || return

    canonical_bytes=$(wc -c < "$json_cases/canonical.json")
    {
        cat "$json_cases/canonical.json"
        head -c "$((128 * 1024 - canonical_bytes))" /dev/zero | tr '\000' ' '
    } > "$json_cases/at-limit.json" || return
    {
        cat "$json_cases/at-limit.json"
        printf ' '
    } > "$json_cases/oversized.json" || return

    seed=$(openssl rand -hex 16)
    prepare_json_corpus "$json_cases/generated.tsv" "$seed" 8 8 0
}

reject_changed_field() {
    local name=$1 filter=$2
    local payload="$json_cases/$name.json"
    jq -c "$filter" "$json_cases/canonical.json" > "$payload" || return
    assert_json_response "$name" "$payload" 400 "$invalid_batch" application/json
}

accept_generated_batch() {
    local index=$1 body answer
    IFS=$'\t' read -r body answer < <(sed -n "$((index + 1))p" "$json_cases/generated.tsv") || return
    printf '%s' "$body" > "$json_cases/generated-$index.json" &&
        assert_json_response "generated-$index" "$json_cases/generated-$index.json" 200 "$answer" application/json
}

prepare_generated_ids() {
    local body
    IFS=$'\t' read -r body reordered_answer < "$json_cases/generated.tsv" || return
    jq -c '.events[1].id as $id | .events[1].id = .events[7].id | .events[7].id = $id' \
        <<< "$body" > "$json_cases/reordered-ids.json" &&
        jq -c '.events[7].id = .events[1].id' "$json_cases/reordered-ids.json" > "$json_cases/nonadjacent-ids.json"
}

accept_ids_with_shared_low_bits() {
    local body answer base
    IFS=$'\t' read -r body answer < "$json_cases/generated.tsv" || return
    base=$(jq -er '.events[0].id % 100000000 + 100000000' <<< "$body") || return
    jq -c --argjson base "$base" '.events |= [to_entries[] | .value + {id:($base + 8 * .key)}]' \
        <<< "$body" > "$json_cases/shared-low-bits.json" || return
    answer=$(jq -c --argjson sum "$((8 * base + 224))" '.idSum = $sum' <<< "$answer") || return
    assert_json_response shared-low-bits "$json_cases/shared-low-bits.json" 200 "$answer" application/json
}

prepare_equal_length_batches() {
    local original="$json_cases/canonical.json" changed="$json_cases/equal-length.json"
    # Four JSON whitespace bytes replace the four removed note bytes.
    sed 's/"id":8,"kind":"click","durationMs":8,"note":"last"/"id":9,"kind":"click","durationMs":9,"note":""    /' \
        "$original" > "$changed" || return
    [[ $(wc -c < "$original") == "$(wc -c < "$changed")" ]]
}

Describe 'Given a service that accepts JSON event batches at POST /events'
    BeforeAll 'prepare_batches'
    BeforeAll 'start_conformance_service start'
    AfterAll 'stop_conformance_service'

    Context 'When a client posts the canonical batch of eight events'
        Example 'Then the UTF-8 JSON receipt reports 8 accepted, 4 clicks, 36 ms, an ID sum of 36 and 19 note bytes, with no content encoding and one no-store header'
            When call assert_json_response canonical "$json_cases/canonical.json" 200 "$canonical_answer" application/json
            The status should be success
        End
    End

    Context 'When a client reorders fields, escapes a note and declares UTF-8'
        Example 'Then the response counts three clicks, 108 ms, an ID sum of 136 and 18 decoded note bytes'
            When call assert_json_response escaped-reordered "$json_cases/escaped-reordered.json" 200 \
                '{"accepted":8,"clicks":3,"durationMsTotal":108,"idSum":136,"noteBytes":18}' 'application/json; charset=utf-8'
            The status should be success
        End
    End

    Context 'When a client posts eight fresh batches with different event values and note lengths'
        Parameters:value 0 1 2 3 4 5 6 7

        Example "Then batch $(($1 + 1)) returns its independently calculated counts and totals"
            When call accept_generated_batch "$1"
            The status should be success
        End
    End

    Context 'When a client permutes distinct IDs and then repeats an earlier ID in the last event'
        BeforeAll 'prepare_generated_ids'

        Example 'Then the permuted IDs keep the original totals'
            When call assert_json_response reordered-ids "$json_cases/reordered-ids.json" 200 "$reordered_answer" application/json
            The status should be success
        End

        Example 'Then the nonadjacent duplicate in the last event gets 400 invalid_batch'
            When call assert_json_response nonadjacent-ids "$json_cases/nonadjacent-ids.json" 400 "$invalid_batch" application/json
            The status should be success
        End
    End

    Context 'When a client posts eight distinct large IDs with the same low three bits'
        Example 'Then the service accepts all eight and returns their full sum'
            When call accept_ids_with_shared_low_bits
            The status should be success
        End
    End

    Context 'When two batches have the same length and first event but different last events'
        BeforeAll 'prepare_equal_length_batches'

        Example 'Then the original last event contributes to 36 ms and 19 note bytes'
            When call assert_json_response equal-length-original "$json_cases/canonical.json" 200 "$canonical_answer" application/json
            The status should be success
        End

        Example 'Then the changed last event produces 37 ms, an ID sum of 37 and 15 note bytes'
            When call assert_json_response equal-length-changed "$json_cases/equal-length.json" 200 \
                '{"accepted":8,"clicks":4,"durationMsTotal":37,"idSum":37,"noteBytes":15}' application/json
            The status should be success
        End
    End

    Context 'When a client posts empty and maximum-length notes, both duration bounds and large IDs'
        Example 'Then the batch is accepted with 2,066 note bytes and an ID sum of 2,147,483,682'
            When call assert_json_response limits "$json_cases/limits.json" 200 \
                '{"accepted":8,"clicks":4,"durationMsTotal":60033,"idSum":2147483682,"noteBytes":2066}' application/json
            The status should be success
        End
    End

    Context 'When a client posts a batch with an invalid field or structure'
        Parameters
            'seven events' short '.events |= .[:7]'
            'nine events' long '.events += [{"id":9,"kind":"view","durationMs":0,"note":""}]'
            'duplicate event IDs' duplicate-id '.events[1].id = .events[0].id'
            'a zero ID' zero-id '.events[0].id = 0'
            'an ID above signed 32-bit range' large-id '.events[0].id = 2147483648'
            'a case-changed event kind' enum '.events[0].kind = "View"'
            'a padded event kind' padded-kind '.events[0].kind = " view "'
            'an ordinal event kind' enum-number '.events[0].kind = 0'
            'a negative duration' negative-duration '.events[0].durationMs = -1'
            'a duration over 60000 ms' large-duration '.events[0].durationMs = 60001'
            'a 2049-character note' long-note '.events[0].note = ("x" * 2049)'
            'an escaped control character' control-note '.events[0].note = "\u001f"'
            'a control character at the end of the eighth note' late-control '.events[7].note = (("x" * 2047) + "\u001f")'
            'a non-ASCII note' non-ascii-note '.events[0].note = "\u00e9"'
            'a string ID' string-id '.events[0].id = "1"'
            'a numeric note' numeric-note '.events[0].note = 123'
            'a missing field' missing-field 'del(.events[0].kind)'
            'a null field' null-field '.events[0].note = null'
            'a null event' null-event '.events[0] = null'
            'an unknown root key' unknown-root '.extra = false'
            'a null root' null-root 'null'
            'an array root' array-root '.events'
        End

        Example "Then the service returns 400 invalid_batch for $1"
            When call reject_changed_field "$2" "$3"
            The status should be success
        End
    End

    Context 'When a client changes one event in an otherwise valid batch'
        Parameters:value 0 1 2 3 4 5 6 7

        Example "Then an extra field in event $(($1 + 1)) gets 400 invalid_batch"
            When call reject_changed_field "unknown-field-$1" ".events[$1].extra = false"
            The status should be success
        End

        Example "Then a fractional duration in event $(($1 + 1)) gets 400 invalid_batch"
            When call reject_changed_field "fractional-duration-$1" ".events[$1].durationMs = 1.5"
            The status should be success
        End
    End

    Context 'When a client submits a document that violates the JSON input rules'
        Parameters
            'an integral-looking float' float-id float-id application/json
            'a repeated object key' duplicate-key duplicate-key application/json
            'a repeated member after other fields, with its name escaped' nonadjacent-key nonadjacent-key application/json
            'a truncated document' malformed malformed application/json
            'a trailing JSON value' trailing trailing application/json
            'a UTF-16LE BOM and body' utf16-body utf16-body application/json
            'a UTF-16LE BOM and body with a declared charset' utf16-declared utf16-body 'application/json; charset=utf-16le'
            'a BOM-free UTF-16LE body with a declared charset' utf16-declared-no-bom utf16-no-bom 'application/json; charset=utf-16le'
        End

        Example "Then the service returns 400 invalid_batch for $1"
            When call assert_json_response "$2" "$json_cases/$3.json" 400 "$invalid_batch" "$4"
            The status should be success
        End
    End

    Context 'When a client posts a valid batch as text/plain'
        Example 'Then the service returns 415 unsupported_media_type'
            When call assert_json_response media-type "$json_cases/canonical.json" 415 '{"error":"unsupported_media_type"}' text/plain
            The status should be success
        End
    End

    Context 'When a client posts a batch with a declared Content-Length'
        Example 'Then one byte over 128 KiB gets 413 body_too_large'
            When call assert_json_response oversized "$json_cases/oversized.json" 413 "$too_large" application/json
            The status should be success
        End

        Example 'Then exactly 128 KiB gets 200 with the canonical totals'
            When call assert_json_response at-limit "$json_cases/at-limit.json" 200 "$canonical_answer" application/json
            The status should be success
        End
    End

    Context 'When a client streams a chunked batch without Content-Length'
        Example 'Then exactly 128 KiB gets 200 with the canonical totals'
            When call assert_json_response chunked-at-limit "$json_cases/at-limit.json" 200 "$canonical_answer" \
                application/json "${chunked[@]}"
            The status should be success
        End

        Example 'Then one byte over 128 KiB gets 413 body_too_large'
            When call assert_json_response chunked-oversized "$json_cases/oversized.json" 413 "$too_large" \
                application/json "${chunked[@]}"
            The status should be success
        End
    End
End
