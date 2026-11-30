#!/usr/bin/env bash

download_payload_plan() {
    payload_plan "$@" '[5120,15360,66560,263168]' 64
}

prepare_download_corpus() {
    local directory=$1 served=$2 seed=$3 count=$4 planned=$5 offset=$6
    local slot size hash name digest
    mkdir -p "$directory/files"
    download_payload_plan "$seed" "$count" "$planned" "$offset" |
        jq -r '[.slot,.size] | @tsv' > "$directory/plan.tmp"
    while IFS=$'\t' read -r slot size; do
        hash=$(printf '%s:%s' "$seed" "$slot" | sha256sum)
        name="dl-${hash:0:20}.bin"
        head -c "$size" /dev/zero | openssl enc -aes-128-ctr -K "$seed" \
            -iv "$(printf '%016x%016x' "$slot" 0)" -out "$directory/files/$name"
        install -m 0444 "$directory/files/$name" "$served/$name"
        digest=$(sha256sum "$directory/files/$name")
        printf '%s\t%s\t%s\n' "$name" "$size" "${digest%% *}"
    done < "$directory/plan.tmp" > "$directory/corpus.tsv"
    rm -- "$directory/plan.tmp"
    cut -f2 "$directory/corpus.tsv" > "$directory/payload-sizes.tsv"
}

warm_download_corpus() {
    local corpus=$1 served=$2 name size digest
    while IFS=$'\t' read -r name size digest; do
        cat -- "$served/$name" > /dev/null || return
    done < "$corpus"
}

verify_download_corpus() {
    local corpus=$1 served=$2
    awk -F '\t' '{print $3 "  " $1}' "$corpus" |
        (cd "$served" && sha256sum --quiet -c -)
}

prepare_download_challenge() {
    local context=$1 served=$2 cases="$1/download-cases"
    local seed current startup
    local -a sizes
    mkdir -p -- "$cases" || return
    seed=$(openssl rand -hex 16) || return
    download_payload_plan "$seed" 8 8 8 | jq -rs '.[0:8] | sort_by(.size) | .[].size' > "$cases/sizes" || return
    mapfile -t sizes < "$cases/sizes"
    [[ ${#sizes[@]} == 8 ]] || return
    current=$(openssl rand -hex 10) || return
    startup=$(openssl rand -hex 10) || return
    printf 'current\t%s/dl-%s.bin\nstartup\t%s/dl-%s.bin\n' \
        "$served" "$current" "$served" "$startup" > "$context/open-challenge.paths.tsv" || return
    head -c "${sizes[2]}" /dev/urandom > "$cases/startup-original.expected" &&
        install -m 0444 -- "$cases/startup-original.expected" "$served/dl-$startup.bin"
}

configure_download_trace() {
    local requested=$1
    if [[ -n $requested ]]; then
        BENCH_DOWNLOAD_TRACER=$(command -v -- "$requested") || {
            printf 'Could not find the requested strace executable: %s\n' "$requested" >&2
            return 2
        }
    else
        BENCH_DOWNLOAD_TRACER=$(command -v strace || :)
    fi
    export BENCH_DOWNLOAD_TRACER
    if [[ -n $BENCH_DOWNLOAD_TRACER ]]; then
        "$BENCH_DOWNLOAD_TRACER" --version > "$BENCH_CONTEXT/strace-version.txt"
    fi
}

trace_download_adapter() {
    local tracer=$BENCH_DOWNLOAD_TRACER path
    local -a filters=()
    while IFS=$'\t' read -r _ path; do
        filters+=(-P "$path")
    done < "$BENCH_CONTEXT/open-challenge.paths.tsv" || return
    unset BENCH_DOWNLOAD_TRACER
    # Keep unrelated syscalls out of the tracer while other checks use the same process.
    exec "$tracer" --seccomp-bpf -D -f -yy -qq -ttt -s 0 "${filters[@]}" \
        -e signal=none -e trace=open,openat,openat2,read,readv,pread64,preadv,preadv2,sendfile,splice,copy_file_range,mmap \
        -o "$BENCH_CONTEXT/file-access.strace" -- "$@"
}

verify_download_trace() {
    local context=$1 path label start end bytes lines
    lines=$(wc -l < "$context/file-access.strace") || return
    for label in current-original current-repeated current-replaced startup-original startup-replaced; do
        path=$(awk -F '\t' -v group="${label%-*}" '$1 == group {print $2}' "$context/open-challenge.paths.tsv") || return
        [[ -n $path ]] || return 1
        # Bound each probe by successive requests. A sendfile return can be logged after curl has the bytes.
        read -r start end < <(awk -v request="$label" -v limit="$lines" '
            $1 == request { from = $2; if (getline) limit = $2; print from, limit; exit }
        ' "$context/open-challenge.requests.tsv") || return
        bytes=$(stat -c '%s' -- "$context/download-cases/$label.body") || return
        if ! LC_ALL=C awk -v path="$path" -v start="$start" -v end="$end" -v expected="$bytes" '
            NR > start && NR <= end {
                if (index($0, "<" path ">") && / (read|readv|pread64|preadv|preadv2|sendfile|splice|copy_file_range)\(/) {
                    if (/<unfinished \.\.\.>$/) { pending[$1] = 1; next }
                } else if ($1 in pending && /<\.\.\. .* resumed>/) {
                    delete pending[$1]
                } else {
                    next
                }
                if (sub(/^.* = /, "") && /^[1-9][0-9]*( |$)/) bytes += $1
            }
            END { print bytes + 0; exit !(expected > 0 && bytes >= expected) }
        ' "$context/file-access.strace" > "$context/$label.read-bytes"; then
            printf 'Trace did not show a full file read or transfer for %s. See %s/file-access.strace.\n' \
                "$label" "$context" >&2
            return 1
        fi
    done
    printf 'Verified file reads during five download requests. Trace %s/file-access.strace\n' "$context"
}
