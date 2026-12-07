import base64
import copy
import hashlib
import json
from functools import partial
from pathlib import Path
from subprocess import CompletedProcess
from urllib.parse import urlsplit
from uuid import UUID

import pytest

from harness import scaleway_target as target
from harness.scaleway_lifecycle import Instance, ScalewayError

PROJECT = str(UUID(int=1))
LABEL = "fair-benchmarks-11-220-2"


class Provider:
    instances = "/instance/v1/zones/nl-ams-1"
    block = "/block/v1/zones/nl-ams-1"

    def __init__(self):
        self.items = {kind: {} for kind in ("servers", "security_groups", "ips", "volumes")}
        self.deleted = []
        self.requests = []
        self.lost_server_response = False

    def add(self, kind, **fields):
        identity = str(UUID(int=2 + sum(map(len, self.items.values()))))
        item = {"id": identity, "project": PROJECT, **fields}
        self.items[kind][identity] = item
        return item

    def instance(self, identity):
        return target.Scaleway("nl-ams-1", "fixture").instance(identity)

    def request(self, method, url, payload=None):
        self.requests.append((method, url, payload))
        path = urlsplit(url).path
        parts = path.split("/")[5:]
        kind = parts[0]
        items = self.items[kind]
        if method == "POST" and path.endswith("/detach-volume"):
            server = items[parts[1]]
            server["volumes"] = {
                k: v for k, v in server["volumes"].items() if v["id"] != payload["volume_id"]
            }
            return {}
        if method == "POST":
            if kind == "servers":
                assert "name" not in payload["volumes"]["0"]
                volume = self.add(
                    "volumes",
                    project_id=PROJECT,
                    name="provider-assigned",
                    status="available",
                )
                server = self.add(
                    kind,
                    name=payload["name"],
                    tags=payload["tags"],
                    volumes={"0": {**volume, "volume_type": "sbs_volume"}},
                )
                if self.lost_server_response:
                    raise OSError("the response was lost")
                return {"server": server}
            singular = {"security_groups": "security_group", "ips": "ip"}[kind]
            return {singular: self.add(kind, **payload, address="192.0.2.10")}
        if method == "GET" and len(parts) == 1:
            return {kind: copy.deepcopy(list(items.values()))}
        if method == "PUT":
            return {}
        identity = parts[1]
        if identity not in items:
            raise ScalewayError(method, 404)
        if method == "DELETE":
            if kind == "servers":
                assert set(items[identity]["volumes"]) == {"0"}, (
                    "Unsafe removal of an attached disk"
                )
            self.deleted.append(kind)
            del items[identity]
        if method == "PATCH":
            items[identity].update(payload)
        if method == "GET":
            return items[identity] if kind == "volumes" else {kind[:-1]: items[identity]}
        return {}


def test_only_current_runner_can_reach_ssh_and_benchmark(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    group = provider.add("security_groups", name=LABEL, tags=[LABEL])
    provider.add("security_groups", name="another-attempt")
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    lease.authorize_runner()
    method, path, body = provider.requests[-1]
    assert method == "PUT"
    assert path.endswith(f"/security_groups/{group['id']}/rules")
    assert [
        (rule["ip_range"], rule["dest_port_from"], rule["dest_port_to"]) for rule in body["rules"]
    ] == [("1.1.1.1/32", 22, 22), ("1.1.1.1/32", target.PUBLIC_PORT, target.PUBLIC_PORT)]


def test_cleanup_preserves_same_named_resources(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    foreign = provider.add("security_groups", name=LABEL)
    provider.add("security_groups", name=LABEL, tags=[LABEL])
    server = provider.add("servers", name=LABEL, volumes={})
    monkeypatch.setattr(target, "set_power", lambda *args, **kwargs: pytest.fail("foreign VM"))
    with pytest.raises(RuntimeError, match="unverified"):
        lease.teardown()
    assert set(provider.items["security_groups"]) == {foreign["id"]}
    assert set(provider.items["servers"]) == {server["id"]}


def test_teardown_recovers_ambiguous_allocation_without_touching_other_attempts(monkeypatch):
    provider = Provider()
    provider.lost_server_response = True
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    own = target.TargetLease(provider, PROJECT, LABEL)
    with pytest.raises(OSError, match="response was lost"):
        own.create("STANDARD2-A2C-8G")
    other = provider.add("volumes", name="fair-benchmarks-11-220-1", project_id=PROJECT)
    stopped = []
    monkeypatch.setattr(
        target, "set_power", lambda instance, *, running, **kwargs: stopped.append(running)
    )

    for _ in range(2):
        with pytest.raises(RuntimeError, match="ownership unverified"):
            own.teardown()
    assert stopped == [False, False]
    assert provider.deleted == ["ips", "security_groups"]
    assert other["id"] in provider.items["volumes"]
    assert len(provider.items["volumes"]) == 2
    assert (
        sum(method == "POST" and url.endswith("/servers") for method, url, _ in provider.requests)
        == 1
    )


def test_unexpected_attachment_survives_disposable_cleanup(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    monkeypatch.setattr(target, "set_power", lambda *args, **kwargs: None)
    lease.create("STANDARD2-A2C-8G")
    extra = provider.add("volumes", project_id=PROJECT, name="recovery", status="available")
    server = next(iter(provider.items["servers"].values()))

    def attach_during_shutdown(*_args, **_kwargs):
        server["volumes"]["1"] = {**extra, "volume_type": "sbs_volume"}

    monkeypatch.setattr(target, "set_power", attach_during_shutdown)
    with pytest.raises(RuntimeError, match="unrecognized"):
        lease.teardown()
    assert provider.items["volumes"][extra["id"]]["name"] == "recovery"


def test_server_delete_retry_rechecks_attached_volumes(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    monkeypatch.setattr(target, "set_power", lambda *args, **kwargs: None)
    monkeypatch.setattr(target, "sleep", lambda _: None)
    lease.create("STANDARD2-A2C-8G")
    server = next(iter(provider.items["servers"].values()))
    request = provider.request

    def reconnect(method, path, payload=None):
        if method == "DELETE" and path.endswith(server["id"]):
            assert "1" not in server["volumes"]
            disk = provider.add("volumes", project_id=PROJECT, name="recovery", status="in_use")
            server["volumes"]["1"] = {**disk, "volume_type": "sbs_volume"}
            raise OSError("Temporary provider failure")
        return request(method, path, payload)

    monkeypatch.setattr(provider, "request", reconnect)
    with pytest.raises(RuntimeError, match="attached volumes"):
        lease.teardown()
    assert not provider.deleted


def test_recovery_reports_legacy_orphan_without_deleting_it():
    provider = Provider()
    disk = provider.add("volumes", project_id=PROJECT, name=LABEL, status="available")
    lease = target.TargetLease(provider, PROJECT, LABEL)
    with pytest.raises(RuntimeError, match="unrecognized block volume"):
        lease.teardown()
    assert provider.items["volumes"] == {disk["id"]: disk}


def test_cleanup_reports_ambiguous_ip_by_id():
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    ip = provider.add("ips", tags=[LABEL, "fair-benchmarks-11-222-1"])
    with pytest.raises(RuntimeError, match=ip["id"]):
        lease.teardown()
    assert ip["id"] in provider.items["ips"]


@pytest.mark.parametrize("kind", ["ips", "volumes"])
def test_create_waits_for_its_returned_resource(monkeypatch, kind):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    monkeypatch.setattr(target, "sleep", lambda _: None)
    request = provider.request
    replies = iter((False, True))

    def delayed(method, path, payload=None):
        if method == "GET" and f"/{kind}/" in path and not next(replies, True):
            if kind == "ips":
                raise OSError("Temporary Scaleway HTTP 503")
            raise ScalewayError(method, 404)
        return request(method, path, payload)

    monkeypatch.setattr(provider, "request", delayed)
    lease.create("STANDARD2-A2C-8G")
    (disk,) = provider.items["volumes"].values()
    assert f"boot-volume={disk['id']}" in disk["tags"]


def test_teardown_removes_partial_resources_and_retries_a_transient_error(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    provider.add("ips", tags=[LABEL])
    provider.add("security_groups", name=LABEL, tags=[LABEL])
    request = provider.request
    seen = []

    def intermittent(method, path, payload=None):
        if method == "DELETE" and "/ips/" in path and not seen:
            seen.append(path)
            raise OSError("temporary provider error")
        return request(method, path, payload)

    monkeypatch.setattr(provider, "request", intermittent)
    monkeypatch.setattr(target, "sleep", lambda _: None)
    lease.teardown()
    assert seen
    assert provider.deleted == ["ips", "security_groups"]


def test_cleanup_preserves_boot_disk_ownership_before_deleting_server(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    lease.create("STANDARD2-A2C-8G")
    disk = next(iter(provider.items["volumes"].values()))
    assert disk["name"] == LABEL

    provider.requests.clear()
    disk["name"] = "provider-assigned"
    monkeypatch.setattr(target, "set_power", lambda *args, **kwargs: None)

    lease.teardown()

    requests = [method for method, path, _ in provider.requests if path.endswith(disk["id"])]
    assert requests == ["GET", "GET", "DELETE", "GET"]
    assert not provider.items["volumes"]


def test_teardown_waits_for_detachment_even_if_ipv4_deletion_fails(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    provider.add("ips", tags=[LABEL])
    volume = provider.add("volumes", project_id=PROJECT, name=LABEL, status="in_use")
    volume["tags"] = [LABEL, f"boot-volume={volume['id']}"]
    request = provider.request
    reads = []

    def pending(method, path, payload=None):
        if method == "DELETE" and "/ips/" in path:
            raise ScalewayError(method, 403)
        if method == "GET" and path.endswith(volume["id"]):
            reads.append(path)
            if len(reads) == 2:
                volume["status"] = "available"
        return request(method, path, payload)

    monkeypatch.setattr(provider, "request", pending)
    monkeypatch.setattr(target, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        lease.teardown()
    assert provider.deleted == ["volumes"]
    assert len(reads) == 3


def test_unrecognized_volume_blocks_new_allocation_and_cleanup_success():
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    provider.add("volumes", project_id=PROJECT, name="unrecognized")

    with pytest.raises(RuntimeError, match="no existing VM, disk, or reserved IP"):
        lease.create("STANDARD2-A2C-8G")
    with pytest.raises(RuntimeError, match="unrecognized block volume"):
        lease.teardown()
    assert all(method == "GET" for method, *_ in provider.requests)


def test_host_key_must_match_authenticated_scaleway_metadata(monkeypatch):
    public = b"example-ed25519-public-key"
    encoded = base64.b64encode(public).decode()
    fingerprint = base64.b64encode(hashlib.sha256(public).digest()).decode().rstrip("=")
    instance = Provider().instance(str(UUID(int=2)))
    provider_data = base64.b64encode(f"ssh-ed25519 SHA256:{fingerprint}\n".encode()).decode()
    monkeypatch.setattr(
        instance.client,
        "request",
        lambda *_args, **_kwargs: json.dumps({"content": provider_data}).encode(),
    )
    address = "192.0.2.10"
    known_host = f"{address} ssh-ed25519 {encoded}\n"
    stdout = f"{address} ssh-ed25519 eA==\n{known_host}"
    monkeypatch.setattr(
        target.subprocess, "run", lambda *args, **kwargs: CompletedProcess(args, 0, stdout)
    )
    assert target.host_key(instance, address, target.monotonic() + 1) == known_host


def test_host_key_waits_for_scaleway_fingerprints_before_scanning(monkeypatch):
    instance = Provider().instance(str(UUID(int=2)))
    replies = iter((ScalewayError("GET", 404), b"SHA256:" + b"A" * 43))
    scans = []

    def metadata(*args, **kwargs):
        response = next(replies)
        if isinstance(response, ScalewayError):
            raise response
        return response

    def scan(address, fingerprints):
        scans.append(fingerprints)
        return f"{address} verified-key\n"

    monkeypatch.setattr(instance.client, "request", metadata)
    monkeypatch.setattr(target, "scan_host_key", scan)
    monkeypatch.setattr(target, "sleep", lambda _: None)
    assert (
        target.host_key(instance, "192.0.2.10", target.monotonic() + 1)
        == "192.0.2.10 verified-key\n"
    )
    assert scans == [{"SHA256:" + "A" * 43}]


def test_provision_persists_connection_only_after_pinned_ssh_preflight(monkeypatch, tmp_path):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    server = provider.add("servers", tags=[LABEL])
    instance = provider.instance(server["id"])
    calls = []

    def command(argv, **kwargs):
        if argv[0] == "ssh-keygen":
            key = Path(argv[-1])
            key.write_text("test private client key")
            key.with_suffix(".pub").write_text("ssh-ed25519 test-public-key")
            return CompletedProcess(argv, 0)
        assert argv[-1] == "fair-benchmarks-preflight"
        assert "StrictHostKeyChecking=yes" in argv
        assert not (tmp_path / target.CONNECTION_FILE).exists()
        return CompletedProcess(argv, 0, "a" * 40 + "\n")

    def cloud_config(method, path, payload):
        assert method == "PATCH"
        assert path.endswith("/user_data/cloud-init")
        assert "test private client key" not in payload
        assert "test-public-key" in payload
        files = {
            entry["path"]: entry["content"]
            for entry in json.loads(payload.split("\n", 1)[1])["write_files"]
        }
        assert files["/etc/fair-benchmarks/worker-command"].strip() == (
            f"cd {target.CHECKOUT} && exec {target.WORKER} -B -m harness.target_worker"
        )
        calls.append("user_data")

    monkeypatch.setattr(lease, "create", lambda plan: (instance, "192.0.2.10"))
    monkeypatch.setattr(instance.client, "request", cloud_config)
    monkeypatch.setattr(target, "set_power", lambda *args, **kwargs: calls.append("poweron"))
    monkeypatch.setattr(target, "host_key", lambda *args: "checked-host-key\n")
    monkeypatch.setattr(target.subprocess, "run", command)
    target.provision(
        lease,
        {
            "GITHUB_SHA": "a" * 40,
            "GITHUB_REPOSITORY": "example/fair-benchmarks",
            "BENCHMARK_SCALEWAY_ZONE": "nl-ams-1",
        },
        tmp_path,
    )

    path = tmp_path / target.CONNECTION_FILE
    assert calls == ["user_data", "poweron"]
    assert path.stat().st_mode & 0o777 == 0o600
    connection = json.loads(path.read_text())
    assert json.loads(connection["BENCHMARK_TARGET_PROFILE"])["revision"] == "a" * 40
    assert connection["BENCHMARK_SSH_HOST_KEYS"] == "checked-host-key\n"
    assert set(tmp_path.iterdir()) == {path}


def test_recovery_uses_completed_source_attempt_identity(monkeypatch, tmp_path):
    source = {
        "id": 220,
        "run_attempt": 2,
        "event": "workflow_dispatch",
        "path": ".github/workflows/benchmark.yml",
        "head_branch": "main",
        "head_repository": {"full_name": "example/fair-benchmarks"},
        "status": "completed",
        "head_sha": "a" * 40,
    }
    seen = []
    environment = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REPOSITORY": "example/fair-benchmarks",
        "GITHUB_REPOSITORY_ID": "11",
        "GITHUB_RUN_ID": "999",
        "GITHUB_RUN_ATTEMPT": "1",
        "BENCHMARK_SOURCE_RUN_ID": "220",
        "BENCHMARK_SOURCE_ATTEMPT": "2",
        "BENCHMARK_SCALEWAY_ZONE": "nl-ams-1",
        "BENCHMARK_SCALEWAY_PROJECT_ID": PROJECT,
        "BENCHMARK_SCALEWAY_SECRET_KEY": "fixture",
        "RUNNER_TEMP": str(tmp_path),
    }

    def request(command):
        assert command == ["gh", "api", "repos/example/fair-benchmarks/actions/runs/220/attempts/2"]
        return json.dumps(source)

    monkeypatch.setattr(target.subprocess, "check_output", request)
    monkeypatch.setattr(
        target.TargetLease,
        "teardown",
        lambda lease: seen.append((lease.label, lease.client.instances)),
    )
    target.run("verify-recovery", environment)
    assert not seen

    receipt = tmp_path / target.RECEIPT
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({"lease": LABEL, "project": PROJECT, "zone": "nl-ams-2"}))
    target.run("recover", environment)
    assert seen == [(LABEL, "/instance/v1/zones/nl-ams-2")]
    source["status"] = "in_progress"
    with pytest.raises(ValueError, match="completed attempt"):
        target.run("recover", environment)
    source["status"] = "completed"
    source["head_branch"] = "develop"
    with pytest.raises(ValueError, match="completed attempt"):
        target.run("recover", environment)
    with pytest.raises(ValueError, match="cleanup from main"):
        target.run("recover", {**environment, "GITHUB_REF": "refs/heads/develop"})
    assert seen == [(LABEL, "/instance/v1/zones/nl-ams-2")]


def test_cleanup_only_retry_verifies_the_original_lease(tmp_path, monkeypatch):
    context = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REPOSITORY_ID": "11",
        "GITHUB_RUN_ID": "220",
        "GITHUB_RUN_ATTEMPT": "3",
        "BENCHMARK_SOURCE_RUN_ID": "220",
        "BENCHMARK_SOURCE_ATTEMPT": "2",
        "BENCHMARK_SCALEWAY_SECRET_KEY": "fixture",
        "RUNNER_TEMP": str(tmp_path),
    }
    receipt = tmp_path / target.RECEIPT
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({"lease": LABEL, "project": PROJECT, "zone": "nl-ams-2"}))
    cleaned = []
    monkeypatch.setattr(target.TargetLease, "teardown", lambda lease: cleaned.append(lease.label))
    target.run("teardown", context)
    for mismatch in ({"BENCHMARK_SOURCE_RUN_ID": "222"}, {"BENCHMARK_SOURCE_ATTEMPT": "1"}):
        with pytest.raises(ValueError, match="workflow run|different benchmark run attempt"):
            target.run("teardown", {**context, **mismatch})
    assert cleaned == [LABEL]


@pytest.fixture
def persistent_target(monkeypatch, tmp_path):
    provider = Provider()
    server = provider.add(
        "servers",
        state="stopped",
        tags=["retained", "fair-benchmarks-11"],
        commercial_type="STANDARD2-A2C-8G",
        public_ips=[{"address": "192.0.2.10", "family": "inet", "dynamic": False}],
    )
    group = provider.add(
        "security_groups",
        project_default=False,
        inbound_default_policy="drop",
        stateful=True,
        servers=[{"id": server["id"]}],
    )
    server["security_group"] = {"id": group["id"]}
    powers = []
    rules = []

    # Recorded by the Scaleway provider after replacing editable rules with [].
    default_rules = [
        {
            "editable": False,
            "direction": "outbound",
            "action": "drop",
            "protocol": "TCP",
            "ip_range": cidr,
            "dest_port_from": port,
            "dest_port_to": None,
        }
        for cidr in ("0.0.0.0/0", "::/0")
        for port in (25, 465, 587)
    ]

    def request(method, path, payload=None):
        if path.endswith("/action"):
            powers.append(payload["action"])
            server["state"] = {"poweron": "running", "poweroff": "stopped"}[payload["action"]]
        elif path.endswith("/rules"):
            if method == "GET":
                return {"rules": default_rules + (rules[-1] if rules else [])}
            rules.append(payload["rules"])
        elif method == "GET":
            return {"security_group": group} if path.endswith(group["id"]) else {"server": server}
        else:
            assert method == "PATCH"
            assert path.endswith(server["id"])
            server.update(payload)
        return {}

    monkeypatch.setattr(provider, "request", request)
    monkeypatch.setattr(provider, "instance", lambda identity: Instance(provider, identity))
    monkeypatch.setattr(target, "Scaleway", lambda *_: provider)
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    monkeypatch.setattr("harness.scaleway_lifecycle.sleep", lambda _: None)
    revision = "c" * 40

    def ssh(argv, **kwargs):
        assert "StrictHostKeyChecking=yes" in argv
        assert argv[-1] == f"fair-benchmarks-prepare {revision}"
        return CompletedProcess(argv, 0, revision + "\n")

    monkeypatch.setattr(target.subprocess, "run", ssh)
    env = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ID": "220",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_REPOSITORY_ID": "11",
        "GITHUB_REPOSITORY": "example/fair-benchmarks",
        "GITHUB_SHA": revision,
        "RUNNER_TEMP": str(tmp_path),
        "BENCHMARK_TARGET_MODE": "persistent",
        "BENCHMARK_SCALEWAY_PROJECT_ID": PROJECT,
        "BENCHMARK_SCALEWAY_INSTANCE_ID": server["id"],
        "BENCHMARK_SCALEWAY_ZONE": "nl-ams-1",
        "BENCHMARK_SCALEWAY_SECRET_KEY": "fixture",
        "BENCHMARK_SSH_PRIVATE_KEY": "fixture private key",
        "BENCHMARK_SSH_HOST_KEYS": "192.0.2.10 ssh-ed25519 fixture",
    }
    target.run("record", env)
    return env, server, group, powers, rules


def test_persistent_target_rejects_shared_ingress_or_dynamic_ip_before_starting(persistent_target):
    env, server, group, powers, rules = persistent_target
    group["servers"].append({"id": str(UUID(int=999))})
    with pytest.raises(ValueError, match="dedicated"):
        target.run("provision", env)
    assert powers == []
    assert rules == []
    assert LABEL not in server["tags"]
    group["servers"].pop()
    server["public_ips"][0]["dynamic"] = True
    with pytest.raises(ValueError, match="reserved public IPv4"):
        target.run("provision", env)
    assert powers == []
    assert rules == []
    assert LABEL not in server["tags"]


def test_persistent_target_survives_cleanup_and_stale_receipt_cannot_stop_next_attempt(
    persistent_target, tmp_path
):
    env, server, _, powers, rules = persistent_target
    with pytest.raises(ValueError, match="own the running target"):
        target.run("prepare", env)
    target.run("power-on", env)
    assert not (tmp_path / target.CONNECTION_FILE).exists()
    target.run("prepare", env)
    assert powers == ["poweron"]
    assert LABEL in server["tags"]
    assert [r["ip_range"] for r in rules[-1]] == ["1.1.1.1/32"] * 2
    connection = json.loads((tmp_path / target.CONNECTION_FILE).read_text())
    assert json.loads(connection["BENCHMARK_TARGET_PROFILE"])["revision"] == env["GITHUB_SHA"]
    target.run("power-off", env)
    target.run("teardown", env)
    assert powers == ["poweron", "poweroff"]
    assert rules[-1] == []
    assert server["tags"] == ["retained", "fair-benchmarks-11"]
    server["tags"].append("fair-benchmarks-11-221-1")
    server["state"] = "running"
    target.run("teardown", env)
    assert server["state"] == "running"
    assert powers == ["poweron", "poweroff"]


def test_persistent_cleanup_refuses_ambiguous_ownership(persistent_target):
    env, server, _, powers, rules = persistent_target
    server["tags"].extend([LABEL, "fair-benchmarks-11-221-1"])
    with pytest.raises(ValueError, match="conflicting"):
        target.run("teardown", env)
    assert powers == []
    assert rules == []


@pytest.mark.parametrize("change", ["wrong project", "wrong tag", "already running"])
def test_stale_instance_settings_cannot_claim_a_machine(persistent_target, change):
    env, server, _, powers, rules = persistent_target
    if change == "wrong project":
        server["project"] = str(UUID(int=999))
    elif change == "wrong tag":
        server["tags"].remove("fair-benchmarks-11")
    else:
        server["state"] = "running"
    with pytest.raises(ValueError, match="persistent"):
        target.run("provision", env)
    assert powers == []
    assert rules == []
    assert LABEL not in server["tags"]


@pytest.mark.parametrize("running", [True, False])
def test_unowned_persistent_target_is_verified_without_mutation(persistent_target, running):
    env, server, _, powers, rules = persistent_target
    if running:
        server["state"] = "running"
    else:
        rules.append([{"direction": "inbound", "action": "accept"}])
    with pytest.raises(ValueError, match="stopped|ingress"):
        target.run("teardown", env)
    assert powers == []
    assert len(rules) == (0 if running else 1)


def test_cleanup_rechecks_an_ip_after_transient_delete(monkeypatch):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    ip = provider.add("ips", tags=[LABEL])
    request = provider.request
    deletes = []

    def lost_lease(method, path, payload=None):
        if method == "DELETE":
            deletes.append(path)
            ip["tags"] = []
            raise OSError("Temporary provider failure")
        return request(method, path, payload)

    monkeypatch.setattr(target, "sleep", lambda _: None)
    monkeypatch.setattr(provider, "request", lost_lease)
    with pytest.raises(RuntimeError, match="Unverified ownership"):
        lease.teardown()
    assert len(deletes) == 1
    assert ip["id"] in provider.items["ips"]


@pytest.mark.parametrize(
    "operation", ["claim", "allow", "poweron", "poweroff", "revoke", "release"]
)
def test_persistent_retry_preserves_reassigned_lease(persistent_target, monkeypatch, operation):
    env, server, _, powers, _ = persistent_target
    provider = target.Scaleway(None, None)
    if operation in ("poweroff", "revoke", "release"):
        target.run("power-on", env)
    request = provider.request
    attempts = []
    successor = "fair-benchmarks-11-221-1"

    def transition(method, path, payload=None):
        if method == "PATCH":
            action = "claim" if LABEL in payload["tags"] else "release"
        elif method == "PUT":
            action = "allow" if payload["rules"] else "revoke"
        elif method == "POST":
            action = payload["action"]
        else:
            return request(method, path, payload)
        if action == operation:
            attempts.append(action)
            assert len(attempts) == 1
            server["tags"] = ["retained", "fair-benchmarks-11", successor]
            raise OSError("Temporary provider failure")
        return request(method, path, payload)

    monkeypatch.setattr(target, "sleep", lambda _: None)
    monkeypatch.setattr(provider, "request", transition)
    with pytest.raises(ValueError, match="lease changed"):
        target.run("power-off" if powers else "power-on", env)
    assert attempts == [operation]
    assert successor in server["tags"]


@pytest.mark.parametrize("operation", ["claim", "delete server"])
def test_disposable_retry_preserves_reassigned_boot_volume(monkeypatch, operation):
    provider = Provider()
    lease = target.TargetLease(provider, PROJECT, LABEL)
    monkeypatch.setattr(target, "runner_ipv4", lambda: "1.1.1.1")
    monkeypatch.setattr(target, "set_power", lambda *args, **kwargs: None)
    monkeypatch.setattr(target, "sleep", lambda _: None)
    if operation == "delete server":
        lease.create("STANDARD2-A2C-8G")
    request = provider.request
    attempts = []

    def transition(method, path, payload=None):
        if (operation == "claim" and method == "PATCH" and "/volumes/" in path) or (
            operation == "delete server" and method == "DELETE" and "/servers/" in path
        ):
            attempts.append(path)
            assert len(attempts) == 1
            (disk,) = provider.items["volumes"].values()
            disk["tags"] = ["fair-benchmarks-11-221-1"]
            raise OSError("Temporary provider failure")
        return request(method, path, payload)

    monkeypatch.setattr(provider, "request", transition)
    mutate = partial(lease.create, "STANDARD2-A2C-8G") if operation == "claim" else lease.teardown
    with pytest.raises(ValueError, match="ownership"):
        mutate()
    assert len(attempts) == 1
    assert not provider.deleted
