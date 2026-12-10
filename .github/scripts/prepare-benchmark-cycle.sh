#!/usr/bin/env bash
set -euo pipefail

case "$BENCHMARK_TARGET_MODE" in
  persistent)
    python -B -m harness.scaleway_target power-on
    python -B -m harness.scaleway_target prepare ;;
  disposable) python -B -m harness.scaleway_target provision ;;
  external) ;;
  *) echo "::error::Unknown benchmark target mode"; exit 1 ;;
esac
