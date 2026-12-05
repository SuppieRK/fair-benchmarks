"""Pass the disposable target connection between runners as authenticated ciphertext."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from harness.benchmark_actions import CONNECTION_FILE
from harness.runtime import require_python


def handoff_key(environment):
    key = environment.get("BENCHMARK_HANDOFF_KEY", "")
    if not re.fullmatch(r"[a-f0-9]{64}", key, flags=re.ASCII):
        raise ValueError("Set BENCHMARK_HANDOFF_KEY to 32 random bytes encoded as lowercase hex")
    return key.encode() + b"\n"


def transfer(action, environment):
    runner = Path(environment["RUNNER_TEMP"])
    connection = runner / CONNECTION_FILE
    handoff = runner / "benchmark-handoff/connection.gpg"
    key = handoff_key(environment)
    if action == "seal":
        source, destination = connection, handoff
        args = ["--symmetric", "--cipher-algo", "AES256"]
    elif action == "open":
        source, destination = handoff, connection
        args = ["--decrypt"]
    else:
        raise ValueError("Expected seal or open")
    with TemporaryDirectory(dir=runner, prefix="benchmark-gpg-") as home:
        result = subprocess.run(
            [
                "gpg",
                "--homedir",
                home,
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--no-symkey-cache",
                "--passphrase-fd",
                "0",
                "--output",
                "-",
                *args,
                source,
            ],
            input=key,
            capture_output=True,
            timeout=30,
            check=False,
        )
    if result.returncode or not result.stdout:
        raise RuntimeError("Could not encrypt or authenticate the benchmark target connection")
    if action == "open":
        settings = json.loads(result.stdout)
        host = urlsplit(settings["BENCHMARK_ENDPOINT"]).hostname
        if not host or any(character in host for character in "\r\n"):
            raise ValueError("Invalid host in the authenticated target connection")
        print(f"::add-mask::{host}", flush=True)
        for line in settings["BENCHMARK_SSH_PRIVATE_KEY"].splitlines():
            if line:
                print(f"::add-mask::{line}", flush=True)
    destination.parent.mkdir(exist_ok=True)
    destination.touch(mode=0o600, exist_ok=False)
    destination.write_bytes(result.stdout)
    source.unlink()


if __name__ == "__main__":
    require_python()
    transfer(sys.argv[1], os.environ)
