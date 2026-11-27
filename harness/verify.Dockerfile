# syntax=docker/dockerfile:1
FROM ghcr.io/jqlang/jq:1.8.1@sha256:4f34c6d23f4b1372ac789752cc955dc67c2ae177eb1b5860b75cdc5091ce6f91 AS jq
FROM maven:3.10.0-eclipse-temurin-27-resolute@sha256:a83dca2f65c72ace081f55a63231adbd6d88741caa4fdc68f7d5c9e450d1070c

# The Arm64 Maven image bundles an older Temurin patch than the amd64 image.
ARG TARGETARCH
RUN case "$TARGETARCH" in \
        amd64) ln -s "$JAVA_HOME" /opt/bench-jdk ;; \
        arm64) \
            curl --fail --location --retry 3 --output /tmp/bench-jdk.tar.gz \
                https://github.com/adoptium/temurin27-binaries/releases/download/jdk-27.0.1.1%2B4/OpenJDK27U-jdk_aarch64_linux_hotspot_27.0.1.1_4.tar.gz \
            && printf '%s  %s\n' fc6986815165fc9506eb6a01ace00942f5c91c993102355ab01cea3e2de9736d /tmp/bench-jdk.tar.gz | sha256sum --check --strict \
            && mkdir /opt/bench-jdk \
            && tar -xzf /tmp/bench-jdk.tar.gz --strip-components=1 -C /opt/bench-jdk \
            && rm /tmp/bench-jdk.tar.gz ;; \
        *) printf 'Unsupported verifier architecture: %s\n' "$TARGETARCH" >&2; exit 1 ;; \
    esac \
    && /opt/bench-jdk/bin/java -version 2>&1 | grep -F 'Temurin-27.0.1.1+4'

COPY --from=jq /jq /usr/local/bin/jq
ADD --checksum=sha256:350d3de04ba61505c54eda31a3c2ee912700f1758b1a80a284bc08fd8b6c5992 \
    https://github.com/shellspec/shellspec/releases/download/0.28.1/shellspec-dist.tar.gz /tmp/shellspec.tar.gz
RUN mkdir /opt/shellspec \
    && tar -xzf /tmp/shellspec.tar.gz --strip-components=1 -C /opt/shellspec \
    && rm /tmp/shellspec.tar.gz

ENV JAVA_HOME=/opt/bench-jdk \
    PATH=/opt/bench-jdk/bin:$PATH \
    PILOT_JAVA_HOME=/opt/bench-jdk \
    PILOT_SHELLSPEC=/opt/shellspec/shellspec

WORKDIR /workspace
COPY bench ./
COPY harness/ harness/
COPY java/ java/
ENTRYPOINT ["bash", "bench", "verify", "--language", "java"]
