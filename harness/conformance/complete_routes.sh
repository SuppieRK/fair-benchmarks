#!/usr/bin/env bash
set -euo pipefail

here=${BASH_SOURCE[0]%/*}
source "$here/../lifecycle.sh"
source "$here/../fixtures.sh"
source "$here/../catalog.sh"

evidence="$BENCH_CONTEXT/complete-routes"
mkdir -p -- "$evidence"
url=$(base_url)
nonce=${2:-$(openssl rand -hex 16)}
document="routes-$nonce"
route=health
trap 'printf "Complete application check failed for %s. See %s.\n" "$route" "$evidence" >&2' ERR

request() {
    local path=$1 status=$2 actual
    shift 2
    actual=$(http -H 'Accept-Encoding: identity' -H 'Expect:' -D "$evidence/$route.headers" \
        -o "$evidence/$route.body" -w '%{http_code}' "$@" "$url$path") || return
    printf '%s\n' "$actual" > "$evidence/$route.status"
    if [[ $actual != "$status" ]]; then
        printf '%s expected HTTP %s, got %s.\n' "$path" "$status" "$actual" >&2
        return 1
    fi
}

check_json() {
    json_response_valid "$evidence/$route.headers" "$evidence/$route.body" "$1"
}

check_health() {
    request /health 200
    health_headers_valid "$evidence/health.headers"
    cmp -- "$evidence/health.body" <(printf 'ok\n')
}

check_events() {
    local batch receipt
    prepare_json_corpus "$evidence/events.tsv" "$nonce" 8 8 0
    IFS=$'\t' read -r batch receipt < "$evidence/events.tsv"
    request /events 200 -H 'Content-Type: application/json' --data-binary "$batch"
    check_json "$receipt"
}

check_uploads() {
    local digest
    printf '%s' "$nonce" > "$evidence/upload.input"
    digest=$(sha256sum < "$evidence/upload.input")
    request /uploads 201 --form-string "documentId=$document" \
        --form 'file=@-;filename=sample.bin;type=application/octet-stream' < "$evidence/upload.input"
    check_json "{\"id\":\"$document\",\"bytes\":32,\"sha256\":\"${digest%% *}\"}"
    cmp -- "$evidence/upload.input" "$BENCH_CONTEXT/uploads/$document.bin"
}

check_files() {
    local fixture="$BENCH_FIXTURE_DIR/files/doc-001.bin"
    if [[ -f $fixture && ! -L $fixture ]]; then
        request /files/doc-001.bin 200
        response_headers_valid "$evidence/files.headers" 'application/octet-stream'
        cmp -- "$fixture" "$evidence/files.body"
    elif [[ -n ${BENCH_STARTUP_SIGNING_KEY_HEX:-} ]]; then
        printf 'Expected a regular startup download fixture at %s.\n' "$fixture" >&2
        return 1
    else
        request /files/doc-001.bin 404
        check_json '{"error":"file_not_found"}'
    fi
}

check_catalog() {
    local catalog_page
    request '/catalog?category=books&page=1&size=1' 200
    catalog_page=$(expected_catalog_page "$BENCH_FIXTURE_DIR/catalog.json" books 1 1)
    check_catalog_response "$evidence/catalog" "$catalog_page"
}

check_webhooks() {
    local key=${BENCH_STARTUP_SIGNING_KEY_HEX:-} signature
    printf '{"eventId":"%s","kind":"document.uploaded","documentId":"%s","detail":"created"}' \
        "$document" "$document" > "$evidence/webhook.input"
    if [[ -z $key ]]; then
        key=$(od -An -v -tx1 "$BENCH_FIXTURE_DIR/signing-key" | tr -d '[:space:]')
    fi
    signature=$(openssl dgst -sha256 -mac HMAC -macopt "hexkey:$key" -r "$evidence/webhook.input")
    request /webhooks 200 -H 'Content-Type: application/json' -H "X-Benchmark-Signature: sha256=${signature%% *}" \
        --data-binary "@$evidence/webhook.input"
    check_json "{\"accepted\":true,\"eventId\":\"$document\"}"
}

check_ws() {
    local port
    read -r port < "$BENCH_CONTEXT/port"
    python3 -I "$here/websocket_transport.py" subscribe "$port" > "$evidence/ws.log"
}

# The standalone postflight checks every route. ShellSpec can select one on the same instance.
routes=(health events uploads files catalog webhooks ws)
if (( $# )); then
    case "$1" in
        health|events|uploads|files|catalog|webhooks|ws) routes=("$1") ;;
        *) printf 'Unknown application route: %s\n' "$1" >&2; exit 2 ;;
    esac
fi
for route in "${routes[@]}"; do
    "check_$route"
done
