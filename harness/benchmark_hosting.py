"""Connection settings for the external hosting implementation."""

import json

CONNECTION_FILE = "benchmark-connection.json"


def ssh_config(directory, key, host_keys):
    identity = directory / "target.key"
    identity.touch(mode=0o600, exist_ok=False)
    identity.write_text(key.rstrip() + "\n", encoding="utf-8")
    known_hosts = directory / "known_hosts"
    known_hosts.write_text(host_keys.rstrip() + "\n", encoding="utf-8")
    path = directory / "ssh_config"
    path.write_text(
        f"Host *\n"
        f"    IdentityFile {json.dumps(str(identity))}\n"
        f"    UserKnownHostsFile {json.dumps(str(known_hosts))}\n"
        "    IdentitiesOnly yes\n"
        "    GlobalKnownHostsFile none\n",
        encoding="utf-8",
    )
    return path


def connection_secret(environment, name):
    value = environment.pop(name, "")
    if not value.strip():
        raise ValueError(f"Configure {name} in the benchmark-handoff environment")
    return value


def target_settings(environment):
    try:
        settings = json.loads(environment.pop("BENCHMARK_TARGET_PROFILE", ""))
    except json.JSONDecodeError:
        settings = None
    if not isinstance(settings, dict):
        raise ValueError("Set the BENCHMARK_TARGET_PROFILE repository variable to a JSON object")
    return {
        **settings,
        "ssh_destination": connection_secret(environment, "BENCHMARK_SSH_DESTINATION").strip(),
        "benchmark_endpoint": connection_secret(environment, "BENCHMARK_ENDPOINT").strip(),
    }
