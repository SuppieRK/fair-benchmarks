#!/usr/bin/env bash
set -euo pipefail

env -u BENCHMARK_SCALEWAY_SECRET_KEY -u BENCHMARK_SSH_PRIVATE_KEY -u BENCHMARK_SSH_HOST_KEYS \
  python -B -m harness.benchmark_actions stage &
stage=$!
trap 'kill "$stage" 2>/dev/null || true' EXIT
case "$BENCHMARK_TARGET_MODE" in
  persistent)
    python -B -m harness.scaleway_target power-on
    python -B -m harness.scaleway_target prepare ;;
  disposable) python -B -m harness.scaleway_target provision ;;
  external) ;;
  *) echo "::error::Unknown benchmark target mode"; exit 1 ;;
esac
wait "$stage"
trap - EXIT
