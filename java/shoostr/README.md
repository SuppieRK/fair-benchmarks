# Shoostr submission

Build the pinned Shoostr dependency before running this submission locally. The installer checks out the upstream revision, applies the multipart content-type patch used by CI, and publishes the artifacts to the local Maven repository.

```bash
JAVA_HOME=/path/to/jdk-21 bash java/shoostr/install-local-dependency.sh
```

Run the [shared commands](../../README.md#check-dependencies-locally) with the benchmark JDK after the build. For Docker, [build the Java verifier](../../CONTRIBUTING.md#verifying-locally), then mount the patched artifacts and copy them into the container's Maven repository. Run the commands in the Bash environment where you built the dependency.

```bash
artifacts="$HOME/.m2/repository/io/github/suppierk"
docker run --rm --init --mount "type=bind,source=$artifacts,target=/shoostr-artifacts,readonly" \
  --entrypoint bash fair-benchmarks-java-verify -c '
    mkdir -p "$HOME/.m2/repository/io/github/suppierk" &&
    cp -R /shoostr-artifacts/. "$HOME/.m2/repository/io/github/suppierk/" &&
    exec bash bench verify --adapter shoostr --scenario upload'
```
