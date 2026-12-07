# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
FROM maven:3-eclipse-temurin-27-resolute@sha256:6cf6dbf7adbc1b36134edad7a1f0f0b3c1b2426f0ad9d1816e8aced6cee814c8 AS maven
FROM python:3.15.2-bookworm@sha256:2bf848386eab766326ae3fc2f061788ae858d7945aefce74967d4a861ebdad12

COPY --from=maven /opt/java/openjdk /opt/container-jdk
COPY --from=maven /usr/share/maven /usr/share/maven
ENV JAVA_HOME=/opt/bench-jdk \
    PATH=/opt/bench-jdk/bin:/usr/share/maven/bin:$PATH \
    HOME=/home/benchmark \
    MAVEN_CONFIG=/home/benchmark/.m2

WORKDIR /workspace
COPY .python-version requirements-test.txt ./
COPY harness/__init__.py harness/automation.py harness/download_asset.py harness/tracer_install.py harness/jdk.py harness/runtime.py harness/submission.py harness/
RUN ["python", "-m", "harness.automation", "docker-java"]
COPY harness/ harness/
COPY java/ java/

USER benchmark
ENTRYPOINT ["python", "-m", "harness", "verify", "--language", "java"]
