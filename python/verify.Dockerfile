# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
FROM python:3.15.2-bookworm@sha256:2bf848386eab766326ae3fc2f061788ae858d7945aefce74967d4a861ebdad12

ENV HOME=/home/benchmark
WORKDIR /workspace
COPY .python-version requirements-test.txt ./
COPY harness/__init__.py harness/automation.py harness/download_asset.py harness/tracer_install.py harness/jdk.py harness/runtime.py harness/submission.py harness/
RUN ["python", "-m", "harness.automation", "setup-docker"]
COPY harness/ harness/
COPY python/ python/

USER benchmark
ENTRYPOINT ["python", "-m", "harness", "verify", "--language", "python"]
