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
    (.include | length) == 100 and
    (.include | unique_by([.language, .adapter]) | length) == 100 and
    ([.include[] | select(.language == "java")] | length) == 79 and
    ([.include[] | select(.language == "python")] | length) == 21
' <<< "$full" >/dev/null

touch README.md
git add README.md
git commit --quiet -m 'Documentation change'
bash "$selector" HEAD^ HEAD | jq -e '.include == []' >/dev/null

touch java/sample-001/Main.java
git add java/sample-001/Main.java
git commit --quiet -m 'One adapter changes'
bash "$selector" HEAD^ HEAD |
    jq -e '.include == [{language:"java",adapter:"sample-001"}]' >/dev/null

touch java/sample-002/Main.java python/sample-080/app.py
git add java/sample-002/Main.java python/sample-080/app.py
git commit --quiet -m 'Select one adapter from each language'
bash "$selector" HEAD^ HEAD |
    jq -e '.include == [{language:"java",adapter:"sample-002"},{language:"python",adapter:"sample-080"}]' >/dev/null

touch java/pom.xml
git add java/pom.xml
git commit --quiet -m 'One language changes'
bash "$selector" HEAD^ HEAD |
    jq -e '(.include | length) == 79 and all(.include[]; .language == "java")' >/dev/null

touch bench
git add bench
git commit --quiet -m 'The shared harness changes'
[[ $(bash "$selector" HEAD^ HEAD) == "$full" ]]
printf 'Matrix selection passed with one job per adapter on 100 adapters.\n'
