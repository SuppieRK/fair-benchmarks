# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
FROM maven:3.10.0-eclipse-temurin-27-resolute@sha256:a83dca2f65c72ace081f55a63231adbd6d88741caa4fdc68f7d5c9e450d1070c

# The Arm64 Maven image bundles an older Temurin patch than the amd64 image.
ARG TARGETARCH
RUN case "$TARGETARCH" in \
        amd64) ln -s "$JAVA_HOME" /opt/bench-jdk ;; \
        arm64) \
            base=https://github.com/adoptium/temurin27-binaries/releases/download/jdk-27.0.1.1%2B4 \
            && curl --proto '=https' --proto-redir '=https' --fail --location --retry 3 \
                --output /tmp/bench-jdk.tar.gz "$base/OpenJDK27U-jdk_aarch64_linux_hotspot_27.0.1.1_4.tar.gz" \
            && printf '%s  %s\n' \
                fc6986815165fc9506eb6a01ace00942f5c91c993102355ab01cea3e2de9736d /tmp/bench-jdk.tar.gz \
                | sha256sum --check --strict \
            && mkdir /opt/bench-jdk \
            && tar -xzf /tmp/bench-jdk.tar.gz --strip-components=1 -C /opt/bench-jdk \
            && rm /tmp/bench-jdk.tar.gz ;; \
        *) printf 'Unsupported verifier architecture: %s\n' "$TARGETARCH" >&2; exit 1 ;; \
    esac \
    && /opt/bench-jdk/bin/java -version 2>&1 | grep -F 'Temurin-27.0.1.1+4'

ENV JAVA_HOME=/opt/bench-jdk \
    PATH=/opt/bench-jdk/bin:$PATH \
    PILOT_JAVA_HOME=/opt/bench-jdk \
    PILOT_SHELLSPEC=/opt/shellspec/shellspec \
    HOME=/home/benchmark \
    MAVEN_CONFIG=/home/benchmark/.m2

COPY --from=ghcr.io/jqlang/jq:1.8.1@sha256:4f34c6d23f4b1372ac789752cc955dc67c2ae177eb1b5860b75cdc5091ce6f91 /jq /usr/local/bin/jq
RUN --mount=type=bind,source=harness/install-shellspec.sh,target=/tmp/install-shellspec.sh \
    bash /tmp/install-shellspec.sh
RUN --mount=type=bind,source=harness/install-websocat.sh,target=/tmp/install-websocat.sh \
    bash /tmp/install-websocat.sh "$TARGETARCH"

WORKDIR /workspace
RUN apt-get update \
    && apt-get install --yes --no-install-recommends strace=6.19+ds-0ubuntu5 python3=3.14.3-0ubuntu2 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home benchmark \
    && install -d -o benchmark -g benchmark /workspace/benchmark-results
COPY bench ./
COPY harness/ harness/
COPY java/ java/
USER benchmark
ENTRYPOINT ["bash", "bench", "verify", "--language", "java"]
