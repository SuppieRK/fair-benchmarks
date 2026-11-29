Include ./service.sh

source "${BENCH_DRIVER%/*}/harness/uploads.sh"

upload_cases="$BENCH_CONTEXT/upload-cases"
upload_directory="$BENCH_CONTEXT/uploads"
max_upload_file=$((16 * 1024 * 1024))
max_upload_body=$((max_upload_file + 16 * 1024))
invalid_upload='{"error":"invalid_upload"}'
document_exists='{"error":"document_exists"}'
upload_too_large='{"error":"body_too_large"}'

prepare_upload_cases() {
    mkdir -p "$upload_cases" || return
    printf abc > "$upload_cases/text"
    printf '%s\n' '{"id":"doc-001","bytes":3}' \
        '{"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}' > "$upload_cases/split-receipt.json"
    printf '\000\012\377\102' > "$upload_cases/binary"
    : > "$upload_cases/empty"
    LC_ALL=C awk -v max="$max_upload_file" 'BEGIN {
        for (i = 0; i < 256; i++) block = block sprintf("%c", (31 * i + 17) % 256)
        for (i = 0; i < max / 256; i++) printf "%s", block
        printf "%c", 17
    }' > "$upload_cases/pattern" || return
    head -c 65537 "$upload_cases/pattern" > "$upload_cases/interrupted.file" || return
    head -c "$max_upload_file" "$upload_cases/pattern" > "$upload_cases/max.file" || return
    : > "$upload_cases/acknowledged.tsv"
}

upload_document_part() {
    printf '%s\r\n' "--$boundary" "Content-Disposition: form-data; name=\"$1\"" '' "$2"
}

upload_file_part() {
    printf '%s\r\n' "--$boundary" "Content-Disposition: form-data; name=\"$1\"; filename=\"$2\""
    if [[ -n $3 ]]; then printf 'Content-Type: %s\r\n' "$3"; fi
    printf '\r\n'
    cat -- "$4" || return
    printf '\r\n'
}

create_upload_request() {
    local name=$1 id=$2 fixture=$3 variant=$4 boundary=$5
    local filename=${6:-sample.bin} part_type=application/octet-stream file_field=file
    case "$variant" in
        wrong-type) part_type=text/plain ;;
        missing-type) part_type='' ;;
        wrong-file-field) file_field=attachment ;;
        invalid-filename) filename='bad name.bin' ;;
        punctuation-filename) filename='part+two.bin' ;;
        longest-filename) printf -v filename 'A-_.%0124d' 0 ;;
        overlong-filename) printf -v filename 'A-_.%0125d' 0 ;;
        empty-filename) filename='' ;;
        binary-first) filename=binary.bin ;;
    esac
    {
        if [[ $variant == binary-first || $variant == file-first-duplicate-id ]]; then
            upload_file_part "$file_field" "$filename" "$part_type" "$fixture" || return
            upload_document_part documentId "$id"
            if [[ $variant == file-first-duplicate-id ]]; then upload_document_part documentId other-id; fi
        else
            if [[ $variant == id-as-file ]]; then
                upload_file_part documentId id.txt text/plain <(printf '%s' "$id") || return
            elif [[ $variant != missing-id ]]; then
                upload_document_part documentId "$id"
            fi
            if [[ $variant == duplicate-id ]]; then upload_document_part documentId "$id"; fi
            if [[ $variant == extra-field ]]; then upload_document_part unknown value; fi
            if [[ $variant != missing-file ]]; then
                upload_file_part "$file_field" "$filename" "$part_type" "$fixture" || return
            fi
            if [[ $variant == duplicate-file ]]; then
                upload_file_part file extra.bin "$part_type" "$fixture" || return
            fi
        fi
        printf '%s\r\n' "--$boundary--"
    } > "$upload_cases/$name.request"
}

send_upload() {
    local name=$1 content_type=$2
    shift 2
    capture_upload_response "$name" "$content_type" "$@" --data-binary "@$upload_cases/$name.request"
}

capture_upload_response() {
    local name=$1 content_type=$2 status
    shift 2
    local path="$upload_cases/$name"
    status=$(http --max-time 15 -H "Content-Type: $content_type" -H 'Accept-Encoding: identity' \
        -H 'Expect:' "$@" -D "$path.headers" -o "$path.body" \
        -w '%{http_code}' "$(base_url)/uploads") || return
    printf '%s\n' "$status" > "$path.status"
}

expect_upload_response() {
    local name=$1 expected_status=$2 expected_body=$3 actual
    local path="$upload_cases/$name"
    actual=$(<"$path.status")
    if [[ $actual != "$expected_status" ]]; then
        printf 'Upload case %s expected HTTP %s, got %s. See %s.body.\n' \
            "$name" "$expected_status" "$actual" "$path" >&2
        return 1
    fi
    if ! json_response_valid "$path.headers" "$path.body" "$expected_body"; then
        printf 'Upload case %s returned an unexpected response. See %s.headers and .body.\n' "$name" "$path" >&2
        return 1
    fi
}

verify_upload_bytes() {
    local id=$1 fixture=$2 saved="$upload_directory/$1.bin"
    if [[ ! -f $saved || -L $saved ]] || ! cmp -s -- "$fixture" "$saved"; then
        printf 'Upload %s was not saved as a regular file with the exact bytes of %s.\n' "$id" "$fixture" >&2
        return 1
    fi
}

expect_saved_upload() {
    local name=$1 id=$2 fixture=$3 bytes hash expected
    bytes=$(wc -c < "$fixture") || return
    hash=$(sha256sum < "$fixture") || return
    printf -v expected '{"id":"%s","bytes":%s,"sha256":"%s"}' "$id" "$bytes" "${hash%% *}"
    expect_upload_response "$name" 201 "$expected" &&
        verify_upload_bytes "$id" "$fixture" &&
        printf '%s\t%s\n' "$id" "$fixture" >> "$upload_cases/acknowledged.tsv"
}

accept_upload() {
    local fixture="$upload_cases/$3"
    create_upload_request "$1" "$2" "$fixture" "$4" "$5" &&
        send_upload "$1" "multipart/form-data; boundary=$5" &&
        expect_saved_upload "$1" "$2" "$fixture"
}

upload_output_names() {
    find "$upload_directory" -mindepth 1 -maxdepth 1 -printf '%f\n' | LC_ALL=C sort
}

reject_upload() {
    local name=$1 id=$2 variant=$3 content_type=$4 before
    before=$(upload_output_names) || return
    create_upload_request "$name" "$id" "${7:-$upload_cases/binary}" "$variant" check-boundary &&
        send_upload "$name" "$content_type" &&
        expect_upload_response "$name" "$5" "$6" &&
        [[ $(upload_output_names) == "$before" ]]
}

expect_spool_cleanup() {
    local marker=$1 deadline=$((SECONDS + $2)) matches status
    while :; do
        status=0
        matches=$(LC_ALL=C grep -rslFa --devices=skip -- "$marker" "$BENCH_CONTEXT/spool") || status=$?
        if (( status == 1 )); then return 0; fi
        if (( SECONDS >= deadline )); then
            printf 'Could not verify spool cleanup for %s (grep status %d). Matching files: %s\n' \
                "$marker" "$status" "$matches" >&2
            return 1
        fi
        sleep 0.1
    done
}

reject_after_file_part() {
    local marker fixture="$upload_cases/rejected-staging.file"
    marker=$(openssl rand -hex 32) || return
    { printf '%s' "$marker" && cat -- "$upload_cases/interrupted.file"; } > "$fixture" &&
        reject_upload file-first-duplicate-id invalid-file-first file-first-duplicate-id \
            'multipart/form-data; boundary=check-boundary' 400 "$invalid_upload" "$fixture" &&
        expect_spool_cleanup "$marker" 5
}

accept_sized_file() {
    local name=$1 bytes=$2
    head -c "$bytes" "$upload_cases/pattern" > "$upload_cases/$name.file" &&
        accept_upload "$name" "$name" "$name.file" regular check-boundary
}

accept_generated_file() {
    local suffix
    suffix=$(od -An -N8 -tx1 /dev/urandom | tr -d '[:space:]') || return
    head -c 10003 /dev/urandom > "$upload_cases/generated.file" &&
        accept_upload generated "fresh-$suffix" generated.file regular check-boundary
}

prepare_equal_length_uploads() {
    local boundary=check-boundary
    # The longer filename replaces one byte of file content in the request body.
    create_upload_request equal-a equal-a "$upload_cases/binary" regular "$boundary" sample.bin &&
        create_upload_request equal-b equal-b "$upload_cases/text" regular "$boundary" samples.bin &&
        [[ $(wc -c < "$upload_cases/equal-a.request") == "$(wc -c < "$upload_cases/equal-b.request")" ]]
}

check_upload_staging_cleanup() {
    accept_sized_file check-spool 65537 &&
        check_upload_spool_link "$BENCH_CONTEXT/spool" "$upload_directory/check-spool.bin"
}

check_upload_writer_closed() {
    accept_sized_file check-closed 65537 &&
        check_upload_writers_closed "$upload_directory/check-closed.bin"
}

prepare_shared_prefix_files() {
    local first="$upload_cases/shared-prefix-first.file" second="$upload_cases/shared-prefix-second.file"
    head -c 65536 /dev/urandom > "$first" &&
        cp -- "$first" "$second" &&
        head -c 4097 /dev/urandom >> "$first" &&
        head -c 4097 /dev/urandom >> "$second" &&
        ! cmp -s -- "$first" "$second"
}

accept_fragmented_id() {
    local boundary=check-boundary id split_at
    local path="$upload_cases/fragmented-id.request" fixture="$upload_cases/binary"
    printf -v id 'fragmented-document-%044d' 1
    create_upload_request fragmented-id "$id" "$fixture" regular "$boundary" || return
    split_at=$(upload_document_part documentId "${id:0:24}" | wc -c) || return
    {
        head -c "$((split_at - 2))" "$path" &&
            sleep 0.25 &&
            tail -c "+$((split_at - 1))" "$path"
    } | capture_upload_response fragmented-id "multipart/form-data; boundary=$boundary" \
        --request POST --upload-file - -H 'Transfer-Encoding: chunked' -H 'Content-Length:' || return
    expect_saved_upload fragmented-id "$id" "$fixture"
}

reject_overlong_file() {
    local before
    before=$(upload_output_names) || return
    create_upload_request file-over-limit file-over-limit "$upload_cases/pattern" regular check-boundary &&
        send_upload file-over-limit 'multipart/form-data; boundary=check-boundary' &&
        expect_upload_response file-over-limit 413 "$upload_too_large" &&
        [[ $(upload_output_names) == "$before" ]]
}

body_boundary_upload() {
    local name=$1 bytes=$2 status=$3 before current
    local -a framing=()
    if [[ ${4:-} == chunked ]]; then framing=(-H 'Transfer-Encoding: chunked' -H 'Content-Length:'); fi
    before=$(upload_output_names) || return
    create_upload_request "$name" "$name" "$upload_cases/max.file" regular check-boundary || return
    current=$(wc -c < "$upload_cases/$name.request") || return
    # MIME permits epilogue bytes beyond the closing boundary, which still count as request bytes.
    head -c "$((bytes - current))" /dev/zero | tr '\000' ' ' >> "$upload_cases/$name.request" || return
    send_upload "$name" 'multipart/form-data; boundary=check-boundary' "${framing[@]}" || return
    if [[ $status == 201 ]]; then
        expect_saved_upload "$name" "$name" "$upload_cases/max.file"
    else
        expect_upload_response "$name" 413 "$upload_too_large" && [[ $(upload_output_names) == "$before" ]]
    fi
}

send_replacement_upload() {
    local fixture="$upload_cases/duplicate-replacement.file"
    replacement_marker=$(openssl rand -hex 32) || return
    printf '%s' "$replacement_marker" > "$fixture" &&
        accept_upload duplicate-original duplicate-check binary regular check-boundary &&
        create_upload_request duplicate-replacement duplicate-check "$fixture" regular check-boundary &&
        send_upload duplicate-replacement 'multipart/form-data; boundary=check-boundary'
}

send_concurrent_duplicates() {
    local one_pid two_pid one_result=0 two_result=0
    create_upload_request race-one race-check "$upload_cases/text" regular check-boundary &&
        create_upload_request race-two race-check "$upload_cases/binary" regular check-boundary || return
    send_upload race-one 'multipart/form-data; boundary=check-boundary' &
    one_pid=$!
    send_upload race-two 'multipart/form-data; boundary=check-boundary' &
    two_pid=$!
    wait "$one_pid" || one_result=$?
    wait "$two_pid" || two_result=$?
    (( one_result == 0 && two_result == 0 )) || return
    if [[ $(<"$upload_cases/race-two.status") == 201 ]]; then
        race_winner=race-two
        race_loser=race-one
        race_fixture="$upload_cases/binary"
    else
        race_winner=race-one
        race_loser=race-two
        race_fixture="$upload_cases/text"
    fi
}

interrupt_upload() {
    local name=$1 sent_offset=$2 declared_offset=$3 port socket length status marker
    interrupted_path="$upload_cases/$1"
    local path=$interrupted_path
    upload_output_names > "$path.before" && : > "$path.status" || return
    marker=$(openssl rand -hex 32) || return
    { printf '%s' "$marker" && cat -- "$upload_cases/interrupted.file"; } > "$path.file" &&
        create_upload_request "$name" "$name" "$path.file" regular check-boundary || return
    if (( declared_offset > 0 )); then
        # Allow a parser to consume its epilogue lookahead and still leave the HTTP body incomplete.
        printf '%s\r\n' 'first epilogue line' 'second epilogue line' >> "$path.request" || return
    fi
    length=$(wc -c < "$path.request") || return
    read -r port < "$BENCH_CONTEXT/port" || return
    (
        exec {socket}<>"/dev/tcp/127.0.0.1/$port" || exit
        printf 'POST /uploads HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: multipart/form-data; boundary=check-boundary\r\nContent-Length: %s\r\nConnection: close\r\n\r\n' \
            "$((length + declared_offset))" >&"$socket" || exit
        head -c "$((length + sent_offset))" "$path.request" >&"$socket" || exit
        if IFS= read -r -t 0.25 status <&"$socket"; then
            printf '%s\n' "$status" > "$path.status"
        fi
    ) || return
    sleep 5 && upload_output_names > "$path.after" || return
    interrupted_spool_status=0
    expect_spool_cleanup "$marker" 0 > "$path.spool.log" 2>&1 || interrupted_spool_status=$?
}

restart_upload_service() {
    if upload_measurement_preflight; then return 0; fi
    accept_upload restart restart-check binary regular check-boundary &&
        bash "$BENCH_DRIVER" step stop &&
        bash "$BENCH_DRIVER" step start-health
}

verify_acknowledged_uploads() {
    local id fixture
    while IFS=$'\t' read -r id fixture; do
        verify_upload_bytes "$id" "$fixture" || return
    done < "$upload_cases/acknowledged.tsv"
}

replace_after_restart() {
    create_upload_request restart-replacement restart-check "$upload_cases/text" regular check-boundary &&
        send_upload restart-replacement 'multipart/form-data; boundary=check-boundary' &&
        expect_upload_response restart-replacement 409 "$document_exists" &&
        verify_upload_bytes restart-check "$upload_cases/binary"
}

upload_measurement_preflight() {
    [[ ${BENCH_PREFLIGHT:-0} == 1 ]]
}

Describe 'Given a multipart document upload service and its receipt verifier'
    BeforeAll 'prepare_upload_cases'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'

    Context 'When the verifier reads a receipt whose fields span two JSON documents'
        Example 'Then it rejects the receipt'
            When call json_body_valid "$upload_cases/split-receipt.json" \
                '{"id":"doc-001","bytes":3,"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}'
            The status should be failure
        End
    End

    Context 'When a client uploads a file with a new document ID'
        Example 'Then the text abc is saved byte for byte and its receipt gives the length and SHA-256 digest'
            When call accept_upload canonical-text doc-001 text regular bench-a
            The status should be success
        End

        Example 'Then a file part sent first preserves NUL, newline and non-UTF-8 bytes on disk'
            When call accept_upload canonical-binary doc-002 binary binary-first bench-b
            The status should be success
        End

        Example 'Then an empty file is saved and its receipt contains the SHA-256 digest of zero bytes'
            When call accept_upload empty empty-check empty regular check-boundary
            The status should be success
        End

        Example 'Then a file with a 128-character filename containing allowed punctuation is saved intact'
            When call accept_upload longest-filename check-longest-name binary longest-filename check-boundary
            The status should be success
        End

        Example 'Then fresh binary data is saved under its submitted ID and the receipt matches its digest'
            When call accept_generated_file
            The status should be success
        End
    End

    Context 'When the service acknowledges a newly published file'
        Example 'Then the published file has no remaining name in the staging directory'
            When call check_upload_staging_cleanup
            The status should be success
        End

        Example 'Then the service has no writer open on the published file'
            When call check_upload_writer_closed
            The status should be success
        End
    End

    Context 'When two equal-size multipart bodies carry files of different lengths'
        BeforeAll 'prepare_equal_length_uploads'

        Parameters
            equal-a binary 'four-byte binary file with the shorter filename'
            equal-b text 'three-byte text file with the longer filename'
        End

        Example "Then the $3 is stored with its own length and digest"
            When call send_upload "$1" 'multipart/form-data; boundary=check-boundary'
            The status should be success
            Assert expect_saved_upload "$1" "$1" "$upload_cases/$2"
        End
    End

    Context 'When two files share a filename, length and the first 64 KiB'
        BeforeAll 'prepare_shared_prefix_files'

        Parameters:value first second

        Example "Then the $1 file retains its own tail on disk and its receipt gives the matching digest"
            When call accept_upload "shared-prefix-$1" "shared-prefix-$1" "shared-prefix-$1.file" regular check-boundary
            The status should be success
        End
    End

    Context 'When the document ID spans two HTTP chunks'
        Example 'Then the service stores the exact binary file under the complete ID'
            When call accept_fragmented_id
            The status should be success
        End
    End

    Context 'When a client sends malformed multipart data'
        Parameters
            'a missing documentId field' missing-id invalid-missing-id missing-id 'multipart/form-data; boundary=check-boundary'
            'a duplicate documentId field' duplicate-id invalid-duplicate-id duplicate-id 'multipart/form-data; boundary=check-boundary'
            'a filename-bearing documentId part containing a valid ID' id-as-file invalid-file-id id-as-file 'multipart/form-data; boundary=check-boundary'
            'an extra text field' extra-field invalid-extra-field extra-field 'multipart/form-data; boundary=check-boundary'
            'a missing file part' missing-file invalid-missing-file missing-file 'multipart/form-data; boundary=check-boundary'
            'a duplicate file part' duplicate-file invalid-duplicate-file duplicate-file 'multipart/form-data; boundary=check-boundary'
            'a different file field name' wrong-file-field invalid-wrong-file-field wrong-file-field 'multipart/form-data; boundary=check-boundary'
            'an invalid document ID' invalid-id 'Bad ID' regular 'multipart/form-data; boundary=check-boundary'
            'an invalid character after a valid document ID prefix' id-suffix 'doc_ID' regular 'multipart/form-data; boundary=check-boundary'
            'an invalid filename' invalid-filename invalid-filename invalid-filename 'multipart/form-data; boundary=check-boundary'
            'a plus sign inside a filename' punctuation-filename invalid-punctuation punctuation-filename 'multipart/form-data; boundary=check-boundary'
            'a 129-character filename' overlong-filename invalid-length overlong-filename 'multipart/form-data; boundary=check-boundary'
            'an empty filename' empty-filename invalid-empty-filename empty-filename 'multipart/form-data; boundary=check-boundary'
            'a wrong file content type' wrong-type invalid-wrong-type wrong-type 'multipart/form-data; boundary=check-boundary'
            'a missing file content type' missing-type invalid-missing-type missing-type 'multipart/form-data; boundary=check-boundary'
            'a mismatched boundary' wrong-boundary invalid-wrong-boundary regular 'multipart/form-data; boundary=wrong-boundary'
            'a missing boundary' missing-boundary invalid-missing-boundary regular 'multipart/form-data'
        End

        Example "Then the service returns 400 invalid_upload for $1 and leaves the upload directory unchanged"
            When call reject_upload "$2" "$3" "$4" "$5" 400 "$invalid_upload"
            The status should be success
        End
    End

    Context 'When a client posts application/octet-stream to the upload endpoint'
        Example 'Then the service returns 415 unsupported_media_type and creates no file'
            When call reject_upload media-type valid-id regular application/octet-stream 415 '{"error":"unsupported_media_type"}'
            The status should be success
        End
    End

    Context 'When a second document ID arrives after the file part'
        Example 'Then the service returns 400 invalid_upload and discards the staged bytes'
            When call reject_after_file_part
            The status should be success
        End
    End

    Context 'When a client uploads a file at a streaming or size boundary'
        Parameters:value 65535 65536 65537 16777216

        Example "Then all $1 bytes are saved and the receipt matches the file"
            When call accept_sized_file "file-$1" "$1"
            The status should be success
        End
    End

    Context 'When the file part exceeds 16 MiB by one byte'
        Example 'Then the service returns 413 body_too_large and creates no file'
            When call reject_overlong_file
            The status should be success
        End
    End

    Context 'When a client sends a multipart body with a declared Content-Length'
        Example 'Then a body of exactly 16 MiB plus 16 KiB gets 201 and the file is saved intact'
            When call body_boundary_upload body-at-limit "$max_upload_body" 201
            The status should be success
        End

        Example 'Then one extra body byte gets 413 body_too_large and creates no file'
            When call body_boundary_upload body-over-limit "$((max_upload_body + 1))" 413
            The status should be success
        End
    End

    Context 'When a client streams the multipart body without Content-Length'
        Example 'Then a body of exactly 16 MiB plus 16 KiB gets 201 and the file is saved intact'
            When call body_boundary_upload chunked-body-at-limit "$max_upload_body" 201 chunked
            The status should be success
        End

        Example 'Then one extra body byte gets 413 body_too_large and creates no file'
            When call body_boundary_upload chunked-body-over-limit "$((max_upload_body + 1))" 413 chunked
            The status should be success
        End
    End

    Context 'When a client uploads a replacement for an existing document ID'
        BeforeAll 'send_replacement_upload'

        Example 'Then the replacement gets 409 document_exists'
            When call expect_upload_response duplicate-replacement 409 "$document_exists"
            The status should be success
        End

        Example 'Then the original file still contains the acknowledged bytes'
            When call verify_upload_bytes duplicate-check "$upload_cases/binary"
            The status should be success
        End

        Example 'Then the staged replacement disappears within five seconds'
            When call expect_spool_cleanup "$replacement_marker" 5
            The status should be success
        End
    End

    Context 'When two clients concurrently upload different files under the same new ID'
        BeforeAll 'send_concurrent_duplicates'

        Example 'Then one request gets 201 with a receipt and stored bytes matching its own upload'
            When call expect_saved_upload "$race_winner" race-check "$race_fixture"
            The status should be success
        End

        Example 'Then the competing request gets 409 document_exists'
            When call expect_upload_response "$race_loser" 409 "$document_exists"
            The status should be success
        End
    End

    Context 'When a client disconnects partway through the file'
        BeforeAll 'interrupt_upload interrupted-file -64 0'

        Example 'Then the incomplete request receives no early success acknowledgement'
            When call cat "$interrupted_path.status"
            The output should not match pattern 'HTTP/* 2[0-9][0-9] *'
        End

        Example 'Then no file has been published five seconds after the disconnect'
            When call cmp -- "$interrupted_path.before" "$interrupted_path.after"
            The status should be success
        End

        Example 'Then the staged bytes have been discarded within five seconds'
            When call cat "$interrupted_path.spool.log"
            The output should be blank
            Assert test "$interrupted_spool_status" -eq 0
        End
    End

    Context 'When a client sends the closing multipart boundary but disconnects before the declared body ends'
        BeforeAll 'interrupt_upload interrupted-epilogue 0 64'

        Example 'Then the incomplete request receives no early success acknowledgement'
            When call cat "$interrupted_path.status"
            The output should not match pattern 'HTTP/* 2[0-9][0-9] *'
        End

        Example 'Then no file has been published five seconds after the disconnect'
            When call cmp -- "$interrupted_path.before" "$interrupted_path.after"
            The status should be success
        End

        Example 'Then the staged bytes have been discarded within five seconds'
            When call cat "$interrupted_path.spool.log"
            The output should be blank
            Assert test "$interrupted_spool_status" -eq 0
        End
    End

    Context 'When the service restarts after acknowledging uploads'
        Skip if 'The measurement process stays running during preflight' upload_measurement_preflight
        BeforeAll 'restart_upload_service'

        Example 'Then every acknowledged upload still has its original bytes'
            When call verify_acknowledged_uploads
            The status should be success
        End

        Example 'Then replacing a pre-restart ID gets 409 and preserves the original bytes'
            When call replace_after_restart
            The status should be success
        End
    End
End
