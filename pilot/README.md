# Shoostr pilot

This throwaway prototype tests the benchmark lifecycle with Shoostr 2026.11.21.0 and the version 1 contract. It verifies readiness with a generated typed JSON batch, checks the same binary upload and application restart in Cucumber-JVM and ShellSpec, and measures one unranked `GET /health` window with zrk.

Run on Linux with Bash, curl, jq, Maven, and GNU coreutils. Install Temurin HotSpot 27.0.1.1+4 for the machine architecture, zrk 3.0.5, and ShellSpec 0.28.1. Maven resolves the pinned application and test dependencies. [Temurin downloads](https://github.com/adoptium/temurin27-binaries/releases/tag/jdk-27.0.1.1%2B4) · [zrk downloads](https://github.com/zoxy-io/zrk/releases/tag/v3.0.5) · [ShellSpec download](https://github.com/shellspec/shellspec/releases/tag/0.28.1)

```bash
PILOT_JAVA_HOME=/path/to/jdk-27.0.1.1+4 \
PILOT_ZRK=/path/to/zrk \
PILOT_SHELLSPEC=/path/to/shellspec \
bash pilot/bench run --adapter shoostr --scenario health
```

The wrapper creates a new directory under `pilot/out/`. Use `--out DIRECTORY` to select a different parent. It uses a loopback listener on an OS-assigned port, fresh temporary directories, and bounded shutdown. Both conformance runners call the same Bash lifecycle and HTTP helpers. The dependency tree and hashes are captured for inspection. The prototype checks for unexpected JSON engines and Cucumber on the application classpath. Full dependency lock enforcement belongs to qualification.

On success the run directory contains `evidence.tar.gz` and its SHA-256. The evidence includes the manifest, conformance reports, runtime dependencies, startup measurements, process and host samples, zrk JSON, interval records, and latency histogram.

```bash
cd pilot/out/<run-directory>
sha256sum -c evidence.tar.gz.sha256
tar -xzf evidence.tar.gz
(cd evidence && sha256sum -c SHA256SUMS)
jq '.window' evidence/manifest.json
```

The local profile uses a shared Linux host, and reports process RSS and peak RSS as its memory measurements. It leaves exact dispatch counts unset because stock zrk reports completed responses. The manifest marks all prototype results ineligible for ranking. Qualification still needs the full seven-case contract, process-tree accounting, and the Scaleway and GitHub-hosted topology.
