"""Power a preprovisioned Scaleway target on or off from GitHub Actions."""

import argparse
import json
import os
import re
from http.client import HTTPSConnection
from pathlib import Path
from socket import create_connection
from time import monotonic, sleep
from uuid import UUID

from harness.runtime import require_python

STOPPED = {"stopped", "stopped in place"}
DEADLINE_SECONDS = 300


class Instance:
    def __init__(self, zone, instance_id, token):
        if not re.fullmatch(r"[a-z]{2}-[a-z]{3}-\d+", zone, flags=re.ASCII):
            raise ValueError("Set BENCHMARK_SCALEWAY_ZONE to a Scaleway availability zone")
        try:
            identity = str(UUID(instance_id))
        except ValueError:
            raise ValueError(
                "Set BENCHMARK_SCALEWAY_INSTANCE_ID to the target instance UUID"
            ) from None
        if not token.strip():
            raise ValueError("Set the BENCHMARK_SCALEWAY_SECRET_KEY secret")
        self.path = f"/instance/v1/zones/{zone}/servers/{identity}"
        self.token = token.strip()

    def request(self, method, suffix="", payload=None):
        connection = HTTPSConnection("api.scaleway.com", timeout=10)
        try:
            connection.request(
                method,
                self.path + suffix,
                body=json.dumps(payload) if payload else None,
                headers={"X-Auth-Token": self.token, "Content-Type": "application/json"},
            )
            response = connection.getresponse()
            body = response.read()
            if response.status in {409, 429} or response.status >= 500:
                raise OSError(f"Temporary Scaleway HTTP {response.status}")
            if not 200 <= response.status < 300:
                raise ValueError(
                    f"Scaleway rejected the {method} request with HTTP {response.status}"
                )
            return json.loads(body) if body else {}
        finally:
            connection.close()

    def state(self):
        return self.request("GET")["server"]["state"]

    def action(self, action):
        self.request("POST", "/action", {"action": action})


def set_power(instance, *, running):
    desired = {"running"} if running else {"stopped"}
    eligible = STOPPED if running else {"running", "stopped in place"}
    action = "poweron" if running else "poweroff"
    requested = False
    deadline = monotonic() + DEADLINE_SECONDS
    while monotonic() < deadline:
        try:
            state = instance.state()
        except OSError:
            sleep(5)
            continue
        if state in desired:
            return
        if state in eligible and not requested:
            requested = True
            try:
                instance.action(action)
            except OSError:
                # The action may have succeeded. Check the instance state before retrying.
                requested = False
        elif state not in eligible | {"starting", "stopping"}:
            raise ValueError(f"Scaleway instance is in unexpected state {state!r}")
        sleep(5)
    raise TimeoutError(
        f"Scaleway instance did not complete {action} within {DEADLINE_SECONDS} seconds"
    )


def wait_for_ssh(destination):
    host = destination.rpartition("@")[2]
    deadline = monotonic() + 90
    while monotonic() < deadline:
        try:
            with (
                create_connection((host, 22), timeout=5) as connection,
                connection.makefile("rb") as stream,
            ):
                if stream.read(4) == b"SSH-":
                    return
        except OSError:
            pass
        sleep(5)
    raise TimeoutError(
        "The benchmark target did not present an SSH banner within 90 seconds of boot"
    )


def run(action, environment):
    if (environment.get("GITHUB_EVENT_NAME"), environment.get("GITHUB_REF")) != (
        "workflow_dispatch",
        "refs/heads/main",
    ):
        raise ValueError("Scaleway power control requires a manual workflow from main")
    zone = environment.get("BENCHMARK_SCALEWAY_ZONE", "")
    instance_id = environment.get("BENCHMARK_SCALEWAY_INSTANCE_ID", "")
    instance = Instance(zone, instance_id, environment.get("BENCHMARK_SCALEWAY_SECRET_KEY", ""))
    if action == "start":
        ssh_destination = environment.get("BENCHMARK_SSH_DESTINATION", "").strip()
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9_.-]*", ssh_destination
        ):
            raise ValueError("Set BENCHMARK_SSH_DESTINATION in user@host form for a managed target")
        profile = json.loads(environment.get("BENCHMARK_TARGET_PROFILE", "{}"))
        if not isinstance(profile, dict) or profile.get("revision") != environment["GITHUB_SHA"]:
            raise ValueError("The benchmark target profile must use the exact main revision")
        # Record ownership before the API request in case the response or readiness check fails.
        with Path(environment["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write(
                f"zone={zone}\ninstance_id={instance_id}\nattempt={environment['GITHUB_RUN_ATTEMPT']}\n"
            )
    set_power(instance, running=action == "start")
    if action == "start":
        wait_for_ssh(ssh_destination)
    print("Scaleway target is running." if action == "start" else "Scaleway target is stopped.")


if __name__ == "__main__":
    require_python()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop"))
    try:
        run(parser.parse_args().action, os.environ)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
