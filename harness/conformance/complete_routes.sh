#!/usr/bin/env bash
set -euo pipefail

here=${BASH_SOURCE[0]%/*}
source "$here/../lifecycle.sh"
source "$here/../fixtures.sh"
source "$here/../catalog.sh"

evidence="$BENCH_CONTEXT/complete-routes"
mkdir -p -- "$evidence"
url=$(base_url)
nonce=$(openssl rand -hex 16)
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

request /health 200
health_headers_valid "$evidence/health.headers"
cmp -- "$evidence/health.body" <(printf 'ok\n')

route=events
prepare_json_corpus "$evidence/events.tsv" "$nonce" 8 8 0
IFS=$'\t' read -r batch receipt < "$evidence/events.tsv"
request /events 200 -H 'Content-Type: application/json' --data-binary "$batch"
check_json "$receipt"

route=uploads
document="routes-$nonce"
printf '%s' "$nonce" > "$evidence/upload.input"
digest=$(sha256sum < "$evidence/upload.input")
request /uploads 201 --form-string "documentId=$document" \
    --form 'file=@-;filename=sample.bin;type=application/octet-stream' < "$evidence/upload.input"
check_json "{\"id\":\"$document\",\"bytes\":32,\"sha256\":\"${digest%% *}\"}"
cmp -- "$evidence/upload.input" "$BENCH_CONTEXT/uploads/$document.bin"

route=files
if [[ -f "$BENCH_FIXTURE_DIR/files/doc-001.bin" && ! -L "$BENCH_FIXTURE_DIR/files/doc-001.bin" ]]; then
    request /files/doc-001.bin 200
    response_headers_valid "$evidence/files.headers" 'application/octet-stream'
    cmp -- "$BENCH_FIXTURE_DIR/files/doc-001.bin" "$evidence/files.body"
else
    request /files/doc-001.bin 404
    check_json '{"error":"file_not_found"}'
fi

route=catalog
request '/catalog?category=books&page=1&size=1' 200
catalog_page=$(expected_catalog_page "$BENCH_FIXTURE_DIR/catalog.json" books 1 1)
check_catalog_response "$evidence/catalog" "$catalog_page"

route=webhooks
printf '{"eventId":"%s","kind":"document.uploaded","documentId":"%s","detail":"created"}' \
    "$document" "$document" > "$evidence/webhook.input"
key=$(od -An -v -tx1 "$BENCH_FIXTURE_DIR/signing-key" | tr -d '[:space:]')
signature=$(openssl dgst -sha256 -mac HMAC -macopt "hexkey:$key" -r "$evidence/webhook.input")
request /webhooks 200 -H 'Content-Type: application/json' -H "X-Benchmark-Signature: sha256=${signature%% *}" \
    --data-binary "@$evidence/webhook.input"
check_json "{\"accepted\":true,\"eventId\":\"$document\"}"

route=ws
read -r port < "$BENCH_CONTEXT/port"
python3 -I "$here/websocket_transport.py" subscribe "$port" > "$evidence/ws.log"
