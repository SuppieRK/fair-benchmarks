#!/usr/bin/env bash

prepare_upload_corpus() {
    local directory=$1 seed=$2 count=$3 planned=$4 offset=$5
    local index hash id boundary file size digest envelope filename file_first
    local line_format='%s\r\n'
    mkdir -p "$directory"
    payload_plan "$seed" "$count" "$planned" "$offset" '[5120,15360,66560,263168]' 64 |
        jq -r '[.slot,.size,.envelope] | @tsv' > "$directory/plan.tmp"
    while IFS=$'\t' read -r index size envelope; do
        hash=$(printf '%s:%s' "$seed" "$index" | sha256sum)
        hash=${hash%% *}
        id="up-${hash:0:20}"
        boundary="bench-${hash:20:32}"
        file="$directory/$id.multipart"
        file_first=$((16#${hash:52:2} % 2))
        printf -v filename 'sample-%*s.bin' "$((24 + envelope))" ''
        filename=${filename// /x}

        # Produce replayable binary content independently of the timed clients and server.
        # Put the file index above the AES block counter so files never share a counter range.
        head -c "$size" /dev/zero | openssl enc -aes-128-ctr -K "$seed" \
            -iv "$(printf '%016x%016x' "$index" 0)" -out "$directory/payload.tmp"
        digest=$(sha256sum "$directory/payload.tmp")
        {
            printf "$line_format" "--$boundary"
            if (( ! file_first )); then
                printf "$line_format" 'Content-Disposition: form-data; name="documentId"' '' "$id" "--$boundary"
            fi
            printf "$line_format" "Content-Disposition: form-data; name=\"file\"; filename=\"$filename\"" \
                'Content-Type: application/octet-stream' ''
            cat "$directory/payload.tmp"
            printf '\r\n'
            if (( file_first )); then
                printf "$line_format" "--$boundary" 'Content-Disposition: form-data; name="documentId"' '' "$id"
            fi
            printf "$line_format" "--$boundary--"
        } > "$file"
        printf '%s\t%s\t%s\t%s\t%s\n' "$id.multipart" "multipart/form-data; boundary=$boundary" \
            "$id" "$size" "${digest%% *}"
        printf '%s\t%s\n' "$(stat -c '%s' -- "$file")" "$size" >&3
    done < "$directory/plan.tmp" > "$directory/corpus.tsv" 3> "$directory/payload-sizes.tsv"
    rm -f -- "$directory/payload.tmp" "$directory/plan.tmp"
}

check_upload_spool_link() {
    local spool=$1 saved=$2 staging_name
    staging_name=$(find "$spool" -type f -samefile "$saved" -print -quit) || return
    if [[ -n $staging_name ]]; then
        printf 'Published file %s still has a staging name in the spool: %s\n' "$saved" "$staging_name" >&2
        return 1
    fi
}

# An open staging descriptor may refer to a published inode through a different name.
check_upload_writers_closed() {
    local directory descriptor field value flags saved
    directory=$(adapter_descriptor_directory) || return
    for descriptor in "$directory"/*; do
        [[ -f $descriptor ]] || continue
        flags=''
        while read -r field value; do
            if [[ $field == flags: ]]; then flags=$value; break; fi
        done 2>/dev/null < "${directory%/*}/fdinfo/${descriptor##*/}" || :
        [[ -f $descriptor ]] || continue
        if [[ ! $flags =~ ^[0-7]+$ ]]; then
            printf 'Cannot read open flags for %s\n' "$descriptor" >&2
            return 1
        fi
        if (( 8#$flags & 3 )); then
            for saved do
                if [[ $descriptor -ef $saved ]]; then
                    printf 'Acknowledged upload still has a writable descriptor: %s\n' "$saved" >&2
                    return 1
                fi
            done
        fi
    done
    return 0
}

verify_upload_window() {
    local directory=$1 acknowledged=$2 uploads=$3 spool=$4 file _type id size digest receipt expected path actual
    local checked=0
    mkdir -p "$directory/receipts"
    {
        printf 'id\tbytes\tsha256\n'
        while (( checked < acknowledged )) && IFS=$'\t' read -r file _type id size digest; do
            if ! IFS= read -r -d '' receipt <&3; then
                printf 'Missing timed upload receipt for %s\n' "$id" >&2
                return 1
            fi
            printf '%s' "$receipt" > "$directory/receipts/$id.json"
            printf -v expected '{"id":"%s","bytes":%s,"sha256":"%s"}' "$id" "$size" "$digest"
            if ! json_body_valid "$directory/receipts/$id.json" "$expected"; then
                printf 'Unexpected timed upload receipt for %s\n' "$id" >&2
                return 1
            fi
            path="$uploads/$id.bin"
            if [[ ! -f $path || -L $path ]] || [[ $(stat -c '%s' -- "$path") != "$size" ]]; then
                printf 'Acknowledged upload %s is missing or has the wrong length on disk\n' "$id" >&2
                return 1
            fi
            actual=$(sha256sum "$path") || return
            if [[ ${actual%% *} != "$digest" ]]; then
                printf 'Acknowledged upload %s has the wrong SHA-256 on disk\n' "$id" >&2
                return 1
            fi
            check_upload_spool_link "$spool" "$path" || return
            printf '%s\t%s\t%s\n' "$id" "$size" "$digest"
            (( checked += 1 ))
        done
        if (( checked != acknowledged )) || IFS= read -r -d '' receipt <&3; then
            printf 'Upload response count differs from the fixture inventory\n' >&2
            return 1
        fi
    } < "$directory/corpus.tsv" 3< "$directory/responses.bin" > "$directory/files-on-disk.tsv"
}
