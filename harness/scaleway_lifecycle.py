"""Call the Scaleway API and wait for an instance power transition."""

import json
import re
from http.client import HTTPSConnection
from time import monotonic, sleep
from uuid import UUID

STOPPED = {"stopped", "stopped in place"}
DEADLINE_SECONDS = 300


class ScalewayError(ValueError):
    def __init__(self, method, status):
        super().__init__(f"Scaleway rejected the {method} request with HTTP {status}")
        self.status = status


class Scaleway:
    def __init__(self, zone, token):
        if not re.fullmatch(r"[a-z]{2}-[a-z]{3}-\d+", zone, flags=re.ASCII):
            raise ValueError("Set BENCHMARK_SCALEWAY_ZONE to a Scaleway availability zone")
        if not token.strip():
            raise ValueError("Set the BENCHMARK_SCALEWAY_SECRET_KEY secret")
        self.instances = f"/instance/v1/zones/{zone}"
        self.block = f"/block/v1/zones/{zone}"
        self.token = token.strip()

    def request(self, method, path, payload=None, *, raw=False):
        if isinstance(payload, str):
            body, content_type = payload, "text/plain"
        else:
            body = json.dumps(payload) if payload is not None else None
            content_type = "application/json"
        connection = HTTPSConnection("api.scaleway.com", timeout=10)
        try:
            connection.request(
                method,
                path,
                body=body,
                headers={
                    "X-Auth-Token": self.token,
                    "Content-Type": content_type,
                },
            )
            response = connection.getresponse()
            body = response.read()
            if response.status in {409, 429} or response.status >= 500:
                raise OSError(f"Temporary Scaleway HTTP {response.status}")
            if not 200 <= response.status < 300:
                raise ScalewayError(method, response.status)
            if raw:
                return body
            return json.loads(body) if body else {}
        finally:
            connection.close()

    def instance(self, instance_id):
        return Instance(self, instance_id)


class Instance:
    def __init__(self, client, instance_id):
        self.client = client
        self.path = f"{client.instances}/servers/{UUID(instance_id)}"

    def state(self):
        return self.client.request("GET", self.path)["server"]["state"]

    def action(self, action):
        self.client.request("POST", f"{self.path}/action", {"action": action})


def request_power_action(instance, action, before_action):
    try:
        if before_action:
            before_action()
        instance.action(action)
        return True
    except OSError:
        # The provider may have accepted the action. Read power state before retrying.
        return False


def set_power(instance, *, running, before_action=None):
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
            requested = request_power_action(instance, action, before_action)
        elif state not in eligible | {"starting", "stopping"}:
            raise ValueError(f"Scaleway instance is in unexpected state {state!r}")
        sleep(5)
    raise TimeoutError(
        f"Scaleway instance did not complete {action} within {DEADLINE_SECONDS} seconds"
    )
