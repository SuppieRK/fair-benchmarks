#!/usr/bin/env bash

prepare_fixtures() {
    local destination=$1
    mkdir -p "$destination/files"
    printf '%s' 'bench-v1-test-key' > "$destination/signing-key"
    printf 'abc' > "$destination/files/doc-001.bin"
    printf '\000\012\377\102' > "$destination/files/doc-002.bin"
    local size
    for size in 64 4096 65536; do
        head -c "$size" /dev/urandom > "$destination/files/size-$size.bin"
    done
    cat > "$destination/catalog.json" <<'JSON'
[
  {"id":105,"category":"books","name":"Guide","priceCents":1200},
  {"id":102,"category":"tools","name":"Driver","priceCents":750},
  {"id":101,"category":"books","name":"Guide","priceCents":1000},
  {"id":104,"category":"tools","name":"Tape","priceCents":400},
  {"id":103,"category":"books","name":"Atlas","priceCents":1800}
]
JSON
}
