Include ./service.sh
Include ../catalog.sh

catalog_file="$BENCH_FIXTURE_DIR/catalog.json"
catalog_cases="$BENCH_CONTEXT/catalog-cases"
catalog_invalid='{"error":"invalid_query"}'

prepare_catalog_cases() {
    local selections
    mkdir -p -- "$catalog_cases" || return
    selections=$(jq -er '
        group_by(.category) |
        map(select(length > 100 and (.[0].category | startswith("cat-")))) |
        sort_by(length) |
        if length < 2 or (first | length) == (last | length) then
            error("catalog needs at least two fresh categories with different totals above 100")
        else [first, last][] | [.[0].category, length] | @tsv end
    ' "$catalog_file") || return
    IFS=$'\t' read -r catalog_primary catalog_total <<< "${selections%%$'\n'*}"
    IFS=$'\t' read -r catalog_secondary _ <<< "${selections#*$'\n'}"
    catalog_last_size=100
    while (( catalog_total % catalog_last_size == 0 )); do
        (( catalog_last_size -= 1 ))
    done
    catalog_last_page=$(( (catalog_total - 1) / catalog_last_size + 1 ))
    printf '%s\n' "$selections" > "$catalog_cases/selected-categories.tsv"
}

catalog_response() {
    local label=$1 query=$2 status=$3 expected=$4 actual
    local evidence="$catalog_cases/$1"
    printf '%s\n' "$query" > "$evidence.query" || return
    printf '%s\n' "$expected" > "$evidence.expected.json" || return
    actual=$(http -H 'Accept-Encoding: identity' -H 'Accept:' -H 'User-Agent:' \
        -D "$evidence.headers" -o "$evidence.body" -w '%{http_code}' "$(base_url)/catalog?$query") || return
    printf '%s\n' "$actual" > "$evidence.status" || return
    if [[ $actual != "$status" ]]; then
        printf 'Expected catalog case %s to return %s, got %s.\n' "$label" "$status" "$actual" >&2
        return 1
    fi
    check_catalog_response "$evidence" "$expected"
}

catalog_page() {
    local label=$1 category=$2 page=$3 size=$4 expected
    expected=$(expected_catalog_page "$catalog_file" "$category" "$page" "$size") || return
    catalog_response "$label" "size=$size&category=$category&page=$page" 200 "$expected"
}

check_startup_catalog() (
    local expected id replacement
    expected=$(expected_catalog_page "$catalog_file" "$catalog_primary" 101 1) || return
    id=$(jq -er '.items[0].id' <<< "$expected") || return
    replacement=$(mktemp -- "$BENCH_FIXTURE_DIR/catalog-probe.XXXXXXXX") || return
    trap 'rm -f -- "$replacement"' EXIT
    jq --argjson id "$id" 'map(if .id == $id then .priceCents += 1 else . end)' \
        "$catalog_file" > "$replacement" || return
    chmod --reference="$catalog_file" -- "$replacement" || return
    ln -- "$catalog_file" "$replacement.original" || return
    trap 'mv -Tf -- "$replacement.original" "$catalog_file" && rm -f -- "$replacement" || exit 1' EXIT
    mv -Tf -- "$replacement" "$catalog_file" || return
    catalog_response startup-catalog "category=$catalog_primary&page=101&size=1" 200 "$expected"
)

request_concurrent_catalog_pages() {
    local url category evidence statuses
    local -a transfers=()
    url=$(base_url) || return
    for category in "$catalog_primary" "$catalog_secondary"; do
        evidence="$catalog_cases/concurrent-$category"
        if (( ${#transfers[@]} )); then transfers+=(--next); fi
        transfers+=("${http_options[@]}" -H 'Accept-Encoding: identity' -D "$evidence.headers" -o "$evidence.body"
            -w '%{http_code} %{num_connects}\n' "$url/catalog?category=$category&page=1&size=100")
    done
    statuses=$(curl --no-progress-meter --parallel --parallel-immediate "${transfers[@]}") || return
    printf '%s\n' "$statuses" > "$catalog_cases/concurrent.status"
}

check_concurrent_page() {
    local category=$1 expected
    expected=$(expected_catalog_page "$catalog_file" "$category" 1 100) &&
        check_catalog_response "$catalog_cases/concurrent-$category" "$expected"
}

Describe 'Given an HTTP/1.1 service with a catalog loaded at startup'
    BeforeAll 'prepare_catalog_cases'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'

    Context 'When the catalog file is replaced before the first request'
        Example 'Then the first request still returns the startup price for the item on page 101'
            When call check_startup_catalog
            The status should be success
        End
    End

    Context 'When a reader requests pages from the canonical catalog'
        Parameters
            'the second page of books at size two contains the full record for ID 105' books-second 'category=books&page=2&size=2' '{"page":2,"size":2,"total":3,"items":[{"id":105,"category":"books","name":"Guide","priceCents":1200}]}'
            'the first page of books at size two contains IDs 101 and 103 in that order' books-first 'category=books&page=1&size=2' '{"page":1,"size":2,"total":3,"items":[{"id":101,"category":"books","name":"Guide","priceCents":1000},{"id":103,"category":"books","name":"Atlas","priceCents":1800}]}'
            'page three of books at size two is empty and still reports three matches' books-after 'category=books&page=3&size=2' '{"page":3,"size":2,"total":3,"items":[]}'
            'the games category returns no items and zero matches' games 'category=games&page=1&size=2' '{"page":1,"size":2,"total":0,"items":[]}'
            'reordered, percent-encoded names and values select tool 104 on page two of size one' tools-encoded 'size=%31&pa%67e=2&categor%79=to%6fls' '{"page":2,"size":1,"total":2,"items":[{"id":104,"category":"tools","name":"Tape","priceCents":400}]}'
            'a 32-character lowercase category is accepted and returns zero matches' maximum-category 'category=abcdefghijklmnopqrstuvwxyzabcdef&page=1&size=1' '{"page":1,"size":1,"total":0,"items":[]}'
        End

        Example "Then $1"
            When call catalog_response "$2" "$3" 200 "$4"
            The status should be success
        End
    End

    Context 'When two connections request different categories at the same time'
        BeforeAll 'request_concurrent_catalog_pages'

        Example 'Then each parallel transfer opens one connection and gets 200'
            When call cat "$catalog_cases/concurrent.status"
            The output should equal $'200 1\n200 1'
        End

        Example 'Then the first connection gets the primary category page and total'
            When call check_concurrent_page "$catalog_primary"
            The status should be success
        End

        Example 'Then the other connection gets the secondary category page and total'
            When call check_concurrent_page "$catalog_secondary"
            The status should be success
        End
    End

    Context 'When a reader pages through categories with freshly generated, shuffled records'
        Example 'Then a first page of size one contains one item and the total number of category matches'
            When call catalog_page fresh-first "$catalog_primary" 1 1
            The status should be success
        End

        Example 'Then page three of size 17 contains complete records in ascending ID order'
            When call catalog_page fresh-middle "$catalog_primary" 3 17
            The status should be success
        End

        Example 'Then page two of a different category contains the next 100 matching records or the remaining matches'
            When call catalog_page fresh-alternate "$catalog_secondary" 2 100
            The status should be success
        End

        Example 'Then the partial final page contains the remaining records and the full category total'
            When call catalog_page fresh-final "$catalog_primary" "$catalog_last_page" "$catalog_last_size"
            The status should be success
        End

        Example 'Then the page immediately after the final page is empty and keeps the category total'
            When call catalog_page fresh-after "$catalog_primary" "$((catalog_last_page + 1))" "$catalog_last_size"
            The status should be success
        End

        Example 'Then page 1,000,000 of size 100 is empty and keeps the category total'
            When call catalog_page fresh-boundary "$catalog_secondary" 1000000 100
            The status should be success
        End

        Example 'Then an absent category returns page seven as requested, with no items and zero matches'
            When call catalog_page absent-later "absent-${catalog_primary#cat-}" 7 3
            The status should be success
        End
    End

    Context 'When a reader sends an invalid catalog query'
        Parameters
            'a missing category' missing-category 'page=1&size=2'
            'a missing page' missing-page 'category=books&size=2'
            'a missing size' missing-size 'category=books&page=1'
            'an extra option with a value' extra-option 'category=books&page=1&size=2&extra=1'
            'an extra bare option' extra-bare 'category=books&page=1&size=2&extra'
            'an uppercase option name' uppercase-option 'Category=books&page=1&size=2'
            'a repeated category with different values' repeated-category 'category=books&category=tools&page=1&size=2'
            'a repeated category with the same value' repeated-same 'category=books&category=books&page=1&size=2'
            'a bare category followed by a value' repeated-bare-first 'category&category=books&page=1&size=2'
            'a value followed by a bare category' repeated-bare-last 'category=books&category&page=1&size=2'
            'a repeated page with an encoded key' repeated-encoded 'category=books&page=1&p%61ge=2&size=2'
            'a repeated size' repeated-size 'category=books&page=1&size=2&size=1'
            'an empty category' empty-category 'category=&page=1&size=2'
            'a category without a value' bare-category 'category&page=1&size=2'
            'an uppercase category' uppercase-category 'category=Books&page=1&size=2'
            'a category starting with a digit' digit-category 'category=0books&page=1&size=2'
            'a category with an underscore' underscore-category 'category=book_s&page=1&size=2'
            'a category longer than 32 characters' long-category 'category=abcdefghijklmnopqrstuvwxyzabcdefg&page=1&size=2'
            'a zero page' zero-page 'category=books&page=0&size=2'
            'a page without a value' bare-page 'category=books&page&size=2'
            'a negative page' negative-page 'category=books&page=-1&size=2'
            'a plus-signed page' signed-page 'category=books&page=%2B1&size=2'
            'a page with a leading zero' padded-page 'category=books&page=01&size=2'
            'a fractional page' fractional-page 'category=books&page=1.5&size=2'
            'an out-of-range page' large-page 'category=books&page=1000001&size=2'
            'a page exceeding the integer range' overflowing-page 'category=books&page=2147483648&size=2'
            'a zero size' zero-size 'category=books&page=1&size=0'
            'a size without a value' bare-size 'category=books&page=1&size'
            'a negative size' negative-size 'category=books&page=1&size=-2'
            'a positive sign on an otherwise valid size' signed-size 'category=books&page=1&size=%2B2'
            'a size with a leading zero' padded-size 'category=books&page=1&size=02'
            'an out-of-range size' large-size 'category=books&page=1&size=101'
            'an out-of-range size for an absent category' absent-size 'category=games&page=1&size=101'
            'an out-of-range page for an absent category' absent-page 'category=games&page=1000001&size=2'
        End

        Example "Then the service returns 400 invalid_query for $1"
            When call catalog_response "$2" "$3" 400 "$catalog_invalid"
            The status should be success
        End
    End
End
