#!/usr/bin/env bash
set -euo pipefail

selector=$PWD/.github/scripts/changed-adapters.sh
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
cd "$fixture"
git init --quiet
git config user.name 'CI fixture'
git config user.email 'fixture@example.test'

for number in {001..079}; do
    mkdir -p "java/sample-$number"
    touch "java/sample-$number/pom.xml"
done
for number in {080..100}; do
    mkdir -p "python/sample-$number"
    touch "python/sample-$number/requirements.txt"
done
git add .
git commit --quiet -m '100 adapters'

full=$(bash "$selector")
jq -e '
    (.include | length) == 26 and
    ([.include[].adapters[]] | length) == 100 and
    ([.include[].adapters[]] | unique | length) == 100 and
    all(.include[]; (.adapters | length) > 0 and (.adapters | length) <= 4)
' <<< "$full" >/dev/null

touch README.md
git add README.md
git commit --quiet -m 'Documentation change'
bash "$selector" HEAD^ HEAD | jq -e '.include == []' >/dev/null

touch java/sample-001/Main.java
git add java/sample-001/Main.java
git commit --quiet -m 'One adapter changes'
base=$(git rev-parse HEAD^)
bash "$selector" "$base" HEAD |
    jq -e '.include == [{language:"java",shard:1,adapters:["sample-001"]}]' >/dev/null

touch java/sample-{002..004}/Main.java
git add java/sample-{002..004}/Main.java
git commit --quiet -m 'Four adapters change'
bash "$selector" "$base" HEAD |
    jq -e '.include == [{language:"java",shard:1,adapters:["sample-001","sample-002","sample-003","sample-004"]}]' >/dev/null

touch java/sample-005/Main.java
git add java/sample-005/Main.java
git commit --quiet -m 'Five adapters change'
bash "$selector" "$base" HEAD |
    jq -e '.include == [
        {language:"java",shard:1,adapters:["sample-001","sample-002","sample-003","sample-004"]},
        {language:"java",shard:2,adapters:["sample-005"]}
    ]' >/dev/null

touch java/pom.xml
git add java/pom.xml
git commit --quiet -m 'One language changes'
bash "$selector" HEAD^ HEAD |
    jq -e '(.include | length) == 20 and all(.include[]; .language == "java") and
        ([.include[].adapters[]] | length) == 79' >/dev/null

touch bench
git add bench
git commit --quiet -m 'The shared harness changes'
[[ $(bash "$selector" HEAD^ HEAD) == "$full" ]]
printf 'Matrix selection and four-adapter batching passed on 100 adapters.\n'
