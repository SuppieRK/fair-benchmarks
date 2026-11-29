# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
FROM python:3.15.2-bookworm@sha256:2bf848386eab766326ae3fc2f061788ae858d7945aefce74967d4a861ebdad12

ARG TARGETARCH
ENV PILOT_SHELLSPEC=/opt/shellspec/shellspec \
    HOME=/home/benchmark

COPY --from=ghcr.io/jqlang/jq:1.8.1@sha256:4f34c6d23f4b1372ac789752cc955dc67c2ae177eb1b5860b75cdc5091ce6f91 /jq /usr/local/bin/jq
RUN --mount=type=bind,source=harness/install-shellspec.sh,target=/tmp/install-shellspec.sh \
    bash /tmp/install-shellspec.sh
RUN --mount=type=bind,source=harness/install-websocat.sh,target=/tmp/install-websocat.sh \
    bash /tmp/install-websocat.sh "$TARGETARCH"
RUN apt-get update \
    && apt-get install --yes --no-install-recommends strace=6.1-0.1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home benchmark \
    && install -d -o benchmark -g benchmark /workspace/benchmark-results

WORKDIR /workspace
COPY bench ./
COPY harness/ harness/
COPY python/ python/
USER benchmark
ENTRYPOINT ["bash", "bench", "verify", "--language", "python"]
