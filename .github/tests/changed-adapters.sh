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
    (.include | length) == 6 and
    ([.include[].adapters[]] | length) == 100 and
    ([.include[].adapters[]] | unique | length) == 100 and
    all(.include[]; (.adapters | length) > 0 and (.adapters | length) <= 20)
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

touch java/sample-{002..020}/Main.java
git add java/sample-{002..020}/Main.java
git commit --quiet -m 'Twenty adapters change'
bash "$selector" "$base" HEAD |
    jq -e '(.include | length) == 1 and
        (.include[0] | .language == "java" and .shard == 1 and (.adapters | length) == 20)' >/dev/null

touch java/sample-021/Main.java
git add java/sample-021/Main.java
git commit --quiet -m 'Twenty-one adapters change'
bash "$selector" "$base" HEAD |
    jq -e '(.include | length) == 2 and
        (.include[0].adapters | length) == 20 and
        .include[1] == {language:"java",shard:2,adapters:["sample-021"]}' >/dev/null

touch java/pom.xml
git add java/pom.xml
git commit --quiet -m 'One language changes'
bash "$selector" HEAD^ HEAD |
    jq -e '(.include | length) == 4 and all(.include[]; .language == "java") and
        ([.include[].adapters[]] | length) == 79' >/dev/null

touch bench
git add bench
git commit --quiet -m 'The shared harness changes'
[[ $(bash "$selector" HEAD^ HEAD) == "$full" ]]
printf 'Matrix selection and 20-adapter batching passed on 100 adapters.\n'
