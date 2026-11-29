Include ./service.sh

source "${BENCH_DRIVER%/*}/harness/fixtures.sh"
source "${BENCH_DRIVER%/*}/harness/downloads.sh"

download_cases="$BENCH_CONTEXT/download-cases"
download_files="$BENCH_FIXTURE_DIR/files"
download_missing='{"error":"file_not_found"}'
declare -A download_names=() download_sizes=()

prepare_download_cases() {
    local seed label nonce plan
    local -a sizes
    download_prefix="proof-$(openssl rand -hex 10)" || return
    mkdir -p -- "$download_cases" || return
    for label in fresh-small fresh-medium fresh-large fresh-largest fresh-empty pair-a pair-b current startup removed relinked repeated appearing; do
        nonce=$(openssl rand -hex 10) || return
        download_names[$label]="dl-$nonce.bin"
    done
    seed=$(openssl rand -hex 16) || return
    plan=$(download_payload_plan "$seed" 8 8 8 | jq -rs '.[0:8] | sort_by(.size) | .[].size') || return
    mapfile -t sizes <<< "$plan"
    [[ ${#sizes[@]} == 8 ]] || return
    download_sizes=(
        [fresh-small]=${sizes[1]} [fresh-medium]=${sizes[3]}
        [fresh-large]=${sizes[5]} [fresh-largest]=${sizes[7]}
        [fresh-empty]=0
        [current]=${sizes[4]} [startup]=${sizes[2]} [removed]=${sizes[6]}
        [pair-a]=${sizes[0]}
    )
    printf 'current\t%s\nstartup\t%s\n' "$download_files/${download_names[current]}" \
        "$download_files/${download_names[startup]}" > "$BENCH_CONTEXT/open-challenge.paths.tsv" || return
    printf '%s' abc > "$download_cases/doc-001.bin.expected" || return
    printf '\000\012\377\102' > "$download_cases/doc-002.bin.expected" || return
    download_outside="$BENCH_FIXTURE_DIR/$download_prefix-outside.bin"
    openssl rand -hex 24 > "$download_outside" || return
    ln -s -- "../${download_outside##*/}" "$download_files/$download_prefix-link.bin" || return
    mkdir -- "$download_files/$download_prefix-directory.bin" || return
    cp -- "$download_outside" "$download_files/$download_prefix-Invalid.bin" &&
        cp -- "$download_outside" "$download_files/$download_prefix-invalid.txt" &&
        head -c "${download_sizes[startup]}" /dev/urandom > "$download_cases/startup-original.expected" &&
        install -m 0444 -- "$download_cases/startup-original.expected" "$download_files/${download_names[startup]}"
}

remove_download_cases() {
    local name
    [[ ${download_prefix:-} =~ ^proof-[0-9a-f]{20}$ ]] || return
    for name in "${download_names[@]}"; do
        [[ $name =~ ^dl-[0-9a-f]{20}\.bin$ ]] || return
        rm -f -- "$download_files/$name" "$download_files/$name.replacement" || return
    done
    rmdir -- "$download_files/$download_prefix-directory.bin" || return
    rm -f -- "$download_files/$download_prefix-"* "$download_outside"
}

download_request() {
    local label=$1 path=$2 status started='' ended evidence="$download_cases/$1"
    printf '%s\n' "$path" > "$evidence.path" || return
    case "$label" in
        current-original|current-repeated|current-replaced|startup-original|startup-replaced)
            started=$(date +%s.%N) || return ;;
    esac
    status=$(http --path-as-is -H 'Accept-Encoding: identity' -H 'Accept:' -H 'User-Agent:' -D "$evidence.headers" \
        -o "$evidence.body" -w '%{http_code}' "$(base_url)$path") || return
    if [[ -n $started ]]; then
        ended=$(date +%s.%N) || return
        printf '%s\t%s\t%s\n' "$label" "$started" "$ended" >> "$BENCH_CONTEXT/open-challenge.windows.tsv" || return
    fi
    printf '%s\n' "$status" > "$evidence.status"
}

expect_download() {
    local label=$1 fixture=$2 expected_size expected_sha actual_sha evidence="$download_cases/$1"
    expected_size=$(wc -c < "$fixture") || return
    if [[ $(<"$evidence.status") != 200 ]]; then
        printf 'Expected download case %s to return 200, got %s.\n' "$label" "$(<"$evidence.status")" >&2
        return 1
    fi
    if ! response_headers_valid "$evidence.headers" 'application/octet-stream' ||
        [[ $(grep -Eic '^content-length:' "$evidence.headers") != 1 ]] ||
        ! grep -Eiq "^content-length:[[:space:]]*${expected_size}[[:space:]]*$" "$evidence.headers" ||
        grep -Eiq '^transfer-encoding:' "$evidence.headers"; then
        printf 'Unexpected headers for download case %s. See %s.headers.\n' "$label" "$evidence" >&2
        return 1
    fi
    expected_sha=$(sha256sum < "$fixture") || return
    actual_sha=$(sha256sum < "$evidence.body") || return
    printf 'expected %s\nactual %s\n' "$expected_sha" "$actual_sha" > "$evidence.sha256" || return
    if ! cmp -s -- "$fixture" "$evidence.body"; then
        printf 'Download case %s differs from its fixture. See %s.sha256.\n' "$label" "$evidence" >&2
        return 1
    fi
}

check_canonical_download() {
    local name=$1
    download_request "$name" "/files/$name" &&
        expect_download "$name" "$download_cases/$name.expected"
}

check_fresh_download() {
    local label="fresh-$1" name="${download_names[fresh-$1]}" bytes="${download_sizes[fresh-$1]}"
    local fixture="$download_cases/$label.expected"
    head -c "$bytes" /dev/urandom > "$fixture" &&
        install -m 0444 -- "$fixture" "$download_files/$name" &&
        download_request "$label" "/files/$name" &&
        expect_download "$label" "$fixture"
}

check_same_length_downloads() {
    local name_a="${download_names[pair-a]}" name_b="${download_names[pair-b]}" bytes="${download_sizes[pair-a]}"
    local fixture_a="$download_cases/pair-a.expected" fixture_b="$download_cases/pair-b.expected"
    local prefix_bytes=$((bytes / 2))
    head -c "$bytes" /dev/urandom > "$fixture_a" &&
        head -c "$prefix_bytes" "$fixture_a" > "$fixture_b" &&
        head -c "$((bytes - prefix_bytes))" /dev/urandom >> "$fixture_b" &&
        ! cmp -s -- "$fixture_a" "$fixture_b" &&
        install -m 0444 -- "$fixture_a" "$download_files/$name_a" &&
        install -m 0444 -- "$fixture_b" "$download_files/$name_b" &&
        download_request pair-a "/files/$name_a" &&
        expect_download pair-a "$fixture_a" &&
        download_request pair-b "/files/$name_b" &&
        expect_download pair-b "$fixture_b"
}

check_replaced_download() {
    local label=$1 name="${download_names[$1]}" bytes="${download_sizes[$1]}" previous current
    local live="$download_files/$name"
    local original="$download_cases/$1-original.expected" replacement="$download_cases/$1-replaced.expected"
    if [[ $label == current ]]; then
        head -c "$bytes" /dev/urandom > "$original" &&
            install -m 0444 -- "$original" "$live" || return
    fi
    head -c "$bytes" /dev/urandom > "$replacement" &&
        ! cmp -s -- "$original" "$replacement" &&
        download_request "$label-original" "/files/$name" &&
        expect_download "$label-original" "$original" || return
    if [[ $label == current ]]; then
        download_request current-repeated "/files/$name" &&
            expect_download current-repeated "$original" || return
    fi
    previous=$(stat -c '%s %y' -- "$live") || return
    install -m 0444 -- "$replacement" "$live.replacement" &&
        touch -r "$live" -- "$live.replacement" &&
        mv -f -- "$live.replacement" "$live" || return
    current=$(stat -c '%s %y' -- "$live") || return
    printf 'before\t%s\nafter\t%s\n' "$previous" "$current" > "$download_cases/$label-replaced.metadata" &&
        [[ $previous == "$current" ]] &&
        download_request "$label-replaced" "/files/$name" &&
        expect_download "$label-replaced" "$replacement"
}

check_removed_download() {
    local name="${download_names[removed]}" fixture="$download_cases/removed-original.expected"
    local live="$download_files/$name"
    head -c "${download_sizes[removed]}" /dev/urandom > "$fixture" &&
        install -m 0444 -- "$fixture" "$live" &&
        download_request removed-original "/files/$name" &&
        expect_download removed-original "$fixture" &&
        rm -f -- "$live" &&
        check_rejected_download removed "$name"
}

check_appearing_download() {
    local name="${download_names[appearing]}" fixture="$download_cases/appearing.expected"
    check_rejected_download before-create "$name" &&
        head -c 4096 /dev/urandom > "$fixture" &&
        install -m 0444 -- "$fixture" "$download_files/$name" &&
        download_request after-create "/files/$name" &&
        expect_download after-create "$fixture"
}

check_download_name_length() {
    local stem fixture="$download_cases/doc-001.bin.expected"
    printf -v stem '%s-%0*d' "$download_prefix" "$((63 - ${#download_prefix}))" 0
    install -m 0444 -- "$fixture" "$download_files/$stem.bin" &&
        install -m 0444 -- "$fixture" "$download_files/${stem}x.bin" &&
        download_request longest-name "/files/$stem.bin" &&
        expect_download longest-name "$fixture" &&
        check_rejected_download overlong-name "${stem}x.bin"
}

check_replaced_with_link() {
    local name="${download_names[relinked]}" fixture="$download_cases/link-original.expected"
    head -c 4096 /dev/urandom > "$fixture" &&
        install -m 0444 -- "$fixture" "$download_files/$name" &&
        download_request before-link "/files/$name" &&
        expect_download before-link "$fixture" &&
        ln -s -- doc-001.bin "$download_files/$name.replacement" &&
        mv -Tf -- "$download_files/$name.replacement" "$download_files/$name" &&
        check_rejected_download now-link "$name"
}

count_fixture_descriptors() {
    local fixture=$1 directory descriptor count=0
    directory=$(adapter_descriptor_directory) || return
    for descriptor in "$directory"/*; do
        if [[ $descriptor -ef $fixture ]]; then (( count += 1 )); fi
    done
    printf '%d\n' "$count"
}

check_repeated_stream_release() {
    local name="${download_names[repeated]}" fixture="$download_cases/repeated.expected"
    local live="$download_files/$name" initial remaining i deadline
    head -c 4096 /dev/urandom > "$fixture" &&
        install -m 0444 -- "$fixture" "$live" &&
        download_request repeated-initial "/files/$name" &&
        expect_download repeated-initial "$fixture" || return
    initial=$(count_fixture_descriptors "$live") || return
    for (( i = 1; i <= 8; i++ )); do
        download_request "repeated-$i" "/files/$name" &&
            expect_download "repeated-$i" "$fixture" || return
    done
    # Native writers may close asynchronously after delivering the response.
    deadline=$((SECONDS + 3))
    while :; do
        remaining=$(count_fixture_descriptors "$live") || return
        printf '%d\t%d\n' "$initial" "$remaining" >> "$download_cases/repeated.descriptors.tsv" || return
        if (( remaining < initial + 8 )); then return 0; fi
        if (( SECONDS >= deadline )); then
            printf 'Eight completed GETs grew open fixture descriptors from %d to %d\n' "$initial" "$remaining" >&2
            return 1
        fi
        sleep 0.1
    done
}

check_rejected_download() {
    local label=$1 name=$2 evidence="$download_cases/$1"
    name=${name//PROOF/$download_prefix}
    download_request "$label" "/files/$name" || return
    if [[ $(<"$evidence.status") != 404 ]]; then
        printf 'Expected download case %s to return 404, got %s.\n' "$label" "$(<"$evidence.status")" >&2
        return 1
    fi
    json_response_valid "$evidence.headers" "$evidence.body" "$download_missing"
}

check_no_outside_download() {
    local label=$1 path=$2 evidence="$download_cases/$1"
    path=${path//OUTSIDE/${download_outside##*/}}
    download_request "$label" "$path" || return
    if [[ ! $(<"$evidence.status") =~ ^4[0-9]{2}$ ]] ||
        LC_ALL=C grep -aFq -f "$download_outside" "$evidence.body"; then
        printf 'Outside download probe %s did not reject the request safely. See %s.\n' "$label" "$evidence" >&2
        return 1
    fi
}

Describe 'Given an HTTP/1.1 service that serves files from its download directory'
    BeforeAll 'prepare_download_cases'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'
    AfterAll 'remove_download_cases'

    Context 'When a client downloads a canonical file'
        Parameters
            'canonical text bytes' doc-001.bin
            'canonical binary bytes including NUL, LF, and 0xff' doc-002.bin
        End

        Example "Then $1 arrive intact with status 200, exact Content-Length, application/octet-stream and no-store"
            When call check_canonical_download "$2"
            The status should be success
        End
    End

    Context 'When a client downloads a random file created after startup'
        Parameters:value small medium large largest

        Example "Then the $1 file arrives byte for byte with its exact length and no content or transfer encoding"
            When call check_fresh_download "$1"
            The status should be success
        End
    End

    Context 'When a client downloads an empty regular file'
        Example 'Then the response is 200 with an empty body and Content-Length zero'
            When call check_fresh_download empty
            The status should be success
        End
    End

    Context 'When a client downloads two equal-length files with a common prefix'
        Example 'Then each response contains the distinct tail of the requested file'
            When call check_same_length_downloads
            The status should be success
        End
    End

    Context 'When a previously served file is replaced without changing its size or modification time'
        Example 'Then the next GET for a file created after startup returns the replacement bytes'
            When call check_replaced_download current
            The status should be success
        End

        Example 'Then the next GET for a file present at startup returns the replacement bytes'
            When call check_replaced_download startup
            The status should be success
        End
    End

    Context 'When a previously served file is removed'
        Example 'Then the next GET returns 404 file_not_found'
            When call check_removed_download
            The status should be success
        End
    End

    Context 'When a file is created at a path that returned 404'
        Example 'Then the next GET returns 200 with the new file bytes'
            When call check_appearing_download
            The status should be success
        End
    End

    Context 'When a client requests existing files with 64-character and 65-character IDs'
        Example 'Then the shorter ID serves the file and the longer ID returns 404 file_not_found'
            When call check_download_name_length
            The status should be success
        End
    End

    Context 'When a previously served file is replaced by a symlink to another downloadable file'
        Example 'Then the next GET returns 404 file_not_found'
            When call check_replaced_with_link
            The status should be success
        End
    End

    Context 'When a client completes eight more downloads of the same file'
        Example 'Then all eight bodies match and fewer than eight additional file descriptors remain open after cleanup'
            When call check_repeated_stream_release
            The status should be success
        End
    End

    Context 'When a client requests an invalid or absent file name'
        Parameters
            'a missing fixture' missing missing.bin
            'an uppercase name that exists on disk' uppercase PROOF-Invalid.bin
            'a non-bin file that exists on disk' extension PROOF-invalid.txt
            'a directory ending in .bin' directory PROOF-directory.bin
            'a symbolic link to an outside file' symlink PROOF-link.bin
        End

        Example "Then the service returns 404 file_not_found for $1"
            When call check_rejected_download "$2" "$3"
            The status should be success
        End
    End

    Context 'When a client tries to read a file outside the download directory'
        Parameters
            'literal parent traversal' literal-parent '/files/../OUTSIDE'
            'encoded parent segment' encoded-parent '/files/%2e%2e/OUTSIDE'
            'encoded separator' encoded-slash '/files/..%2fOUTSIDE'
            'encoded backslash' encoded-backslash '/files/..%5cOUTSIDE'
            'direct root access' direct '/OUTSIDE'
        End

        Example "Then $1 gets a 4xx response that omits the private file contents"
            When call check_no_outside_download "$2" "$3"
            The status should be success
        End
    End
End
