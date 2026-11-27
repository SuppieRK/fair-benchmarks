#!/usr/bin/env bash

catalog_entropy() {
    local seed=$1 stream=$2 rows=$3
    # A 32-byte row stays aligned across GNU and uutils od block boundaries.
    head -c "$((rows * 32))" /dev/zero |
        openssl enc -aes-128-ctr -K "$seed" -iv "$(printf '%016x%016x' "$stream" 0)" |
        od -An -v -w32 -tu4
}

prepare_catalog_fixture() {
    local fixture=$1 seed=$2
    catalog_entropy "$seed" 1 16400 | jq -Rnc --slurpfile canonical "$fixture" '
        [inputs | [scan("[0-9]+") | tonumber]] as $words |
        [$words[:16][] | "cat-\(.[0])-\(.[1])"] as $categories |
        $canonical[0] + [
            range(16384) as $i | $words[$i + 16] as $row |
            ($row[1] % 32 | if . < 16 then . else . % 8 end) as $category |
            {id:(1000 + ($row[0] % 1048576) * 16384 + $i), category:$categories[$category],
             name:("Item \($row[2]) " + (["edition", "\"special\"", "part\\kit", "set\tpack"][$row[3] % 4])),
             priceCents:(100 + $row[4] % 100000)}
        ]
    ' > "$fixture.tmp"
    mv -- "$fixture.tmp" "$fixture"
}

prepare_catalog_requests() {
    local destination=$1 fixture=$2 seed=$3 phase
    mkdir -p "$destination/warmup" "$destination/measurement"
    catalog_entropy "$seed" 2 2880 | jq -Rnr --slurpfile fixture "$fixture" '
        [inputs | [scan("[0-9]+") | tonumber]] as $words |
        [$fixture[0] | group_by(.category)[] | select(.[0].category | startswith("cat-")) | sort_by(.id)] as $groups |
        if ($groups | length) != 16 or any($groups[]; length <= 300) then error("unexpected catalog profile") else . end |
        [range(1600) | {group:(. / 100 | floor), size:(. % 100 + 1), order:$words[.][0]}] | sort_by(.order) as $pairs |
        range(0; 1280; 8) as $block |
        [range(8) as $lane | ($block + $lane) as $i |
            $words[$i + 1600] as $random | $pairs[$i] as $pair |
            ["first", "first", "middle", "middle", "last", "last", "past_end", "absent"][$lane] as $kind |
            (if $kind == "absent" then [] else $groups[$pair.group] end) as $matches |
            ($matches | length) as $total | $pair.size as $size |
            ($total / $size | ceil) as $last |
            (if $kind == "absent" then "cat-\($random[1])-\($random[2])" else $matches[0].category end) as $category |
            (if $kind == "first" or $kind == "absent" then 1
             elif $kind == "middle" then (2 + $random[3] % ($last - 2))
             elif $kind == "last" then $last else ($last + 1 + $random[3] % 3) end) as $page |
            (($page - 1) * $size) as $offset |
            ["category=\($category)", "page=\($page)", "size=\($size)"] as $parameters |
            [[0,1,2],[0,2,1],[1,0,2],[1,2,0],[2,0,1],[2,1,0]][$random[4] % 6] as $order |
            {kind:$kind, order:$random[0], path:("/catalog?" + ([$order[] | $parameters[.]] | join("&"))),
             answer:{page:$page, size:$size, total:$total, items:$matches[$offset:($offset + $size)]}}
        ] | sort_by(.order)[] | [.path, (.answer | tojson), .kind] | join("\t")
    ' > "$destination/plan.tsv"
    for phase in warmup measurement; do
        if [[ $phase == warmup ]]; then
            head -n 256 "$destination/plan.tsv" > "$destination/$phase/corpus.tsv"
        else
            tail -n +257 "$destination/plan.tsv" > "$destination/$phase/corpus.tsv"
        fi
        cut -f1 "$destination/$phase/corpus.tsv" > "$destination/$phase/requests.txt"
        cut -f2 "$destination/$phase/corpus.tsv" > "$destination/$phase/expected.ndjson"
    done
    rm -- "$destination/plan.tsv"
}

verify_catalog_window() {
    local directory=$1 verified=$2
    iconv -f UTF-8 -t UTF-8 "$directory/responses.bin" > /dev/null || return
    jq -Rse --slurpfile expected "$directory/expected.ndjson" --argjson count "$verified" '
        split("\u0000") as $responses |
        if ($responses | length) != ($count + 1) or $responses[-1] != "" or $count > ($expected | length) then
            error("catalog response count differs from acknowledged requests")
        else range($count) as $i |
            if ($responses[$i] | fromjson) == $expected[$i] then true
            else error("catalog response \($i + 1) does not match its query") end
        end
    ' "$directory/responses.bin" > /dev/null || return
    # Preserve repeated fields and check all ordered array positions as well as values.
    tr '\000' '\n' < "$directory/responses.bin" |
        jq --stream -ne --slurpfile expected "$directory/expected.ndjson" --argjson count "$verified" '
            reduce inputs as $event ({index:0, leaves:[]};
                if ($event | length) == 2 then .leaves += [$event]
                elif ($event[0] | length) == 1 then .index as $i |
                    if (.leaves | sort) == ([$expected[$i] | tostream | select(length == 2)] | sort) then
                        .index += 1 | .leaves = []
                    else error("catalog response \($i + 1) has different JSON fields") end
                else . end
            ) | .index == $count and .leaves == []
        ' > /dev/null
}
