adapter_id=shoostr
adapter_version=2026.11.21.0

launch_adapter() {
    exec "$JAVA_HOME/bin/java" -XX:+UseG1GC -cp "$BENCH_RUNTIME_CLASSPATH" bench.pilot.ShoostrPilot
}
