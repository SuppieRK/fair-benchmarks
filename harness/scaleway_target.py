"""Lease a persistent or disposable Scaleway target for one GitHub Actions attempt."""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlencode
from uuid import UUID

from harness.benchmark_hosting import CONNECTION_FILE, ssh_config
from harness.benchmark_run import completed_attempt
from harness.runtime import ROOT, read_json, require_python, sha256_file, write_json
from harness.scaleway_lifecycle import Scaleway, ScalewayError, set_power
from harness.ssh_transport import worker_command

CHECKOUT = "/opt/fair-benchmarks"
WORKER = "/opt/fair-benchmarks-tools/benchmark-python"
WORKSPACE = "/home/benchmark/.local/state/fair-benchmarks"
PUBLIC_PORT = 8080
BACKEND_PORT = 18080
SESSION_LEASE = 900
BOOTSTRAP = ROOT / ".github/scripts/bootstrap-benchmark-target.sh"
MARKER = "/etc/fair-benchmarks/ready"
BOOT_DISK_BYTES = 20_000_000_000
API_TIMEOUT = 180
BOOTSTRAP_TIMEOUT = 900
RECEIPT = "benchmark-lease/lease.json"
ATTEMPT_TAG = re.compile(r"fair-benchmarks-\d+-\d+-\d+", re.ASCII)


def retry(operation, *args, **kwargs):
    deadline = monotonic() + API_TIMEOUT
    while True:
        try:
            return operation(*args, **kwargs)
        except OSError:
            if monotonic() >= deadline:
                raise
            sleep(3)


def runner_ipv4():
    address = IPv4Address(
        subprocess.check_output(
            [
                "curl",
                "--ipv4",
                "--fail",
                "--silent",
                "--show-error",
                "--max-time",
                "10",
                "https://checkip.amazonaws.com",
            ],
            timeout=15,
            text=True,
        ).strip()
    )
    if not address.is_global:
        raise ValueError("Expected a publicly routed runner IPv4 address")
    return str(address)


def run_label(repository_id, run_id, attempt):
    ids = (repository_id, run_id, attempt)
    if any(not re.fullmatch(r"[1-9]\d{0,19}", str(value), flags=re.ASCII) for value in ids):
        raise ValueError("Expected numeric GitHub repository, run, and attempt IDs")
    return f"fair-benchmarks-{repository_id}-{run_id}-{attempt}"


class TargetLease:
    def __init__(self, client, project, label):
        self.client = client
        self.project = str(UUID(project))
        self.label = label

    def owns(self, kind, item):
        tags = item.get("tags", ())
        return {tag for tag in tags if ATTEMPT_TAG.fullmatch(tag)} == {self.label} and (
            kind != "volumes" or f"boot-volume={item['id']}" in tags
        )

    def owned_resource(self, kind, path):
        response = self.client.request("GET", path)
        item = response if kind == "volumes" else response[kind[:-1]]
        project = "project_id" if kind == "volumes" else "project"
        if (
            item["id"] != path.rsplit("/", 1)[1]
            or item.get(project) != self.project
            or not self.owns(kind, item)
        ):
            raise ValueError(f"Unverified ownership of Scaleway {kind}")
        return item

    def inventory(self, kind, *, owned_only=True):
        storage = kind == "volumes"
        root = self.client.block if storage else self.client.instances
        filters = (
            {"project_id": self.project, "page_size": 100}
            if storage
            else {
                "project": self.project,
                "per_page": 100,
            }
        )
        project_key = "project_id" if storage else "project"
        page = 1
        while True:
            query = urlencode({**filters, "page": page})
            items = retry(self.client.request, "GET", f"{root}/{kind}?{query}")[kind]
            for item in items:
                if item.get(project_key) == self.project and (
                    not owned_only or self.owns(kind, item)
                ):
                    yield item
            if len(items) < 100:
                break
            page += 1

    def authorize_runner(self):
        groups = list(self.inventory("security_groups"))
        if len(groups) != 1:
            raise ValueError("Expected one security group for this benchmark attempt")
        self.allow_runner(groups[0]["id"])

    def allow_runner(self, group, *, verify=None):
        address = runner_ipv4()
        rules = [
            {
                "action": "accept",
                "direction": "inbound",
                "protocol": "TCP",
                "ip_range": f"{address}/32",
                "dest_port_from": port,
                "dest_port_to": port,
                "position": position,
            }
            for position, port in enumerate((22, PUBLIC_PORT), 1)
        ]
        path = f"{self.client.instances}/security_groups/{UUID(group)}"

        def update_rules():
            if verify:
                verify()
            else:
                self.owned_resource("security_groups", path)
            self.client.request("PUT", path + "/rules", {"rules": rules})

        retry(update_rules)

    def create(self, plan):
        # A lost create response may still have allocated resources. Cleanup discovers
        # them by the lease label, so do not repeat non-idempotent allocation requests.
        root = self.client.instances
        if any(
            any(self.inventory(kind, owned_only=False)) for kind in ("servers", "ips", "volumes")
        ):
            raise RuntimeError(
                "The dedicated benchmark project must have no existing VM, disk, or reserved IP in the selected zone"
            )
        group = self.client.request(
            "POST",
            f"{root}/security_groups",
            {
                "project": self.project,
                "name": self.label,
                "tags": [self.label],
                "stateful": True,
                "inbound_default_policy": "drop",
                "outbound_default_policy": "accept",
            },
        )["security_group"]["id"]
        self.allow_runner(group)
        ip = self.client.request(
            "POST",
            f"{root}/ips",
            {
                "project": self.project,
                "type": "routed_ipv4",
                "tags": [self.label],
            },
        )["ip"]
        retry(self.owned_resource, "ips", f"{root}/ips/{UUID(ip['id'])}")
        retry(self.owned_resource, "security_groups", f"{root}/security_groups/{UUID(group)}")
        server = self.client.request(
            "POST",
            f"{root}/servers",
            {
                "project": self.project,
                "name": self.label,
                "tags": [self.label],
                "commercial_type": plan,
                "image": "ubuntu_noble",
                "dynamic_ip_required": False,
                "volumes": {
                    "0": {
                        "volume_type": "sbs_volume",
                        "size": BOOT_DISK_BYTES,
                        "boot": True,
                    }
                },
                "public_ips": [ip["id"]],
                "security_group": group,
            },
        )["server"]
        # Scaleway assigns the name when creating a boot disk from a Marketplace image.
        self.record_boot_volume(server["id"], server["volumes"]["0"])
        return self.client.instance(server["id"]), str(IPv4Address(ip["address"]))

    @staticmethod
    def verify_only_boot_attached(server, boot):
        attachments = server["volumes"]
        if not boot or {slot: volume["id"] for slot, volume in attachments.items()} != {"0": boot}:
            raise RuntimeError("Unexpected attached volumes remain after detachment")

    def verify_boot_ownership(self, item, identity, boot):
        self.verify_only_boot_attached(item, boot)
        try:
            disk = self.owned_resource("volumes", f"{self.client.block}/volumes/{UUID(boot)}")
        except ScalewayError as error:
            if error.status == 404:
                raise ValueError("Attached boot volume ownership unverified") from error
            raise
        if f"boot-server={identity}" not in disk["tags"]:
            raise ValueError("Attached boot volume ownership unverified")

    def delete(self, root, kind, identity, *, boot=None):
        path = f"{root}/{kind}/{UUID(identity)}"
        deadline = monotonic() + API_TIMEOUT
        while monotonic() < deadline:
            try:
                item = self.owned_resource(kind, path)
                if kind == "volumes" and item["status"] != "available":
                    sleep(3)
                    continue
                if kind == "servers":
                    self.verify_boot_ownership(item, identity, boot)
                self.client.request("DELETE", path)
                self.client.request("GET", path)
            except ScalewayError as error:
                if error.status == 404:
                    return
                raise
            except OSError:
                pass
            sleep(3)
        raise TimeoutError(f"Scaleway {kind} deletion could not be verified")

    def record_boot_volume(self, server_id, volume):
        if volume["volume_type"] != "sbs_volume":
            raise ValueError("Unexpected storage attached to the disposable target")
        path = f"{self.client.block}/volumes/{UUID(volume['id'])}"

        tags = [self.label, f"boot-volume={volume['id']}", f"boot-server={UUID(server_id)}"]

        def claim_boot_volume():
            server = self.owned_resource(
                "servers", f"{self.client.instances}/servers/{UUID(server_id)}"
            )
            if server["volumes"].get("0", {}).get("id") != volume["id"]:
                raise ValueError("Created server boot volume changed")
            try:
                info = self.client.request("GET", path)
            except ScalewayError as error:
                if error.status == 404:
                    raise OSError("Boot volume is not visible yet") from error
                raise

            if info["id"] != volume["id"] or info["project_id"] != self.project:
                raise ValueError("The boot volume does not match the created ID and project")
            current = info.get("tags", [])
            if any(
                tag not in tags
                and (ATTEMPT_TAG.fullmatch(tag) or tag.startswith(("boot-volume=", "boot-server=")))
                for tag in current
            ):
                raise ValueError("Conflicting ownership of the created boot volume")
            self.client.request(
                "PATCH", path, {"name": self.label, "tags": list(dict.fromkeys([*current, *tags]))}
            )

        retry(claim_boot_volume)

    def delete_servers(self):
        owned = {v["id"]: v for v in self.inventory("volumes")}
        unresolved = []
        # Snapshot the paginated results before removing any entries.
        servers = tuple(self.inventory("servers"))
        for server in servers:
            instance = self.client.instance(server["id"])
            path = f"{self.client.instances}/servers/{UUID(server['id'])}"
            try:
                self.owned_resource("servers", path)
                set_power(
                    instance,
                    running=False,
                    before_action=lambda path=path: self.owned_resource("servers", path),
                )
                server = self.owned_resource("servers", path)
            except ScalewayError as error:
                if error.status != 404:
                    raise
                continue
            boot = server["volumes"].get("0", {}).get("id")
            if f"boot-server={server['id']}" not in owned.get(boot, {}).get("tags", ()):
                unresolved.append(server["id"])
                continue
            data_disks = [v["id"] for slot, v in server["volumes"].items() if slot != "0"]
            for disk in data_disks:
                self.owned_resource("servers", path)
                self.client.request("POST", path + "/detach-volume", {"volume_id": str(UUID(disk))})
            self.delete(self.client.instances, "servers", server["id"], boot=boot)
        return unresolved

    def delete_remaining(self):
        root = self.client.instances
        failures = []
        for kind, location in (
            ("ips", root),
            ("volumes", self.client.block),
            ("security_groups", root),
        ):
            try:
                identities = {item["id"] for item in self.inventory(kind)}
            except (OSError, ValueError) as error:
                failures.append(error)
                identities = set()
            for identity in sorted(identities):
                try:
                    self.delete(location, kind, identity)
                except (OSError, ValueError) as error:
                    failures.append(error)
        return failures

    def teardown(self):
        unresolved = self.delete_servers()
        failures = self.delete_remaining()
        if unresolved:
            raise RuntimeError(
                f"Boot disk ownership unverified for stopped servers {unresolved}; inspect retained resources"
            )
        if failures:
            raise RuntimeError(
                "Could not delete all benchmark resources. " + " ".join(map(str, failures))
            )
        if any(
            any(self.inventory(kind)) for kind in ("servers", "ips", "volumes", "security_groups")
        ):
            raise RuntimeError("Scaleway still reports resources for this benchmark attempt")
        if any(
            item.get("name") == self.label
            for kind in ("servers", "security_groups")
            for item in self.inventory(kind, owned_only=False)
        ):
            raise RuntimeError("Resource ownership unverified; inspect same-named resources")
        for address in self.inventory("ips", owned_only=False):
            if self.label in address.get("tags", ()) or not any(
                ATTEMPT_TAG.fullmatch(tag) for tag in address.get("tags", ())
            ):
                raise RuntimeError(f"Reserved IPv4 ownership unverified; inspect {address['id']}")
        for volume in self.inventory("volumes", owned_only=False):
            if volume["name"] == self.label or not re.fullmatch(
                r"fair-benchmarks-\d+-\d+-\d+", volume["name"], flags=re.ASCII
            ):
                raise RuntimeError(
                    "The dedicated benchmark project contains an unrecognized block volume"
                )
        print("Verified that the benchmark VM, boot disk, IPv4, and security group are absent.")


def cloud_init(repository, revision, address, public_key):
    settings = {
        "disable_root": True,
        "ssh_pwauth": False,
        "allow_public_ssh_keys": False,
        "users": [{"name": "benchmark", "shell": "/bin/bash", "lock_passwd": True}],
        "write_files": [
            {
                "path": "/root/bootstrap-benchmark-target.sh",
                "permissions": "0700",
                "content": BOOTSTRAP.read_text(encoding="utf-8"),
            },
            {
                "path": "/etc/fair-benchmarks/worker-command",
                "permissions": "0644",
                "content": worker_command(CHECKOUT, WORKER) + "\n",
            },
        ],
        "runcmd": [
            [
                "bash",
                "/root/bootstrap-benchmark-target.sh",
                repository,
                revision,
                address,
                public_key,
                CHECKOUT,
                str(PUBLIC_PORT),
                str(BACKEND_PORT),
                str(SESSION_LEASE),
                WORKSPACE,
            ]
        ],
    }
    return "#cloud-config\n" + json.dumps(settings) + "\n"


def provider_fingerprints(instance):
    path = f"{instance.path}/user_data/ssh-host-fingerprints"
    try:
        metadata = instance.client.request("GET", path, raw=True).decode()
    except ScalewayError as error:
        if error.status == 404:
            return set()
        raise
    if metadata.startswith("{"):
        metadata = base64.b64decode(json.loads(metadata)["content"], validate=True).decode()
    return set(re.findall(r"SHA256:[a-zA-Z0-9+/]{43}(?![a-zA-Z0-9+/])", metadata))


def scan_host_key(address, fingerprints):
    scan = subprocess.run(
        ["ssh-keyscan", "-T", "5", "-t", "ed25519", address],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    for line in scan.stdout.splitlines():
        fields = line.split()
        if len(fields) != 3 or fields[:2] != [address, "ssh-ed25519"]:
            continue
        digest = hashlib.sha256(base64.b64decode(fields[2], validate=True)).digest()
        fingerprint = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
        if fingerprint in fingerprints:
            return line + "\n"
    return None


def host_key(instance, address, deadline):
    while monotonic() < deadline:
        try:
            fingerprints = provider_fingerprints(instance)
            if fingerprints and (known_host := scan_host_key(address, fingerprints)):
                return known_host
        except OSError:
            pass
        sleep(5)
    raise TimeoutError("Scaleway did not confirm the new SSH host key")


def reviewed_revision(environment):
    revision = environment["GITHUB_SHA"]
    repository = environment["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or not re.fullmatch(
        r"[\w.-]+/[\w.-]+", repository
    ):
        raise ValueError("Expected the GitHub repository and exact reviewed revision")
    return revision, repository


def verify_connection(
    runner, root, address, private_key, known_hosts, zone, plan, revision, command, deadline
):
    destination = f"benchmark@{address}"
    settings = {
        # The workload contract measures plain HTTP to the isolated benchmark target.
        "BENCHMARK_ENDPOINT": f"http://{address}:{PUBLIC_PORT}",  # NOSONAR(S5332)
        "BENCHMARK_SSH_DESTINATION": destination,
        "BENCHMARK_SSH_PRIVATE_KEY": private_key,
        "BENCHMARK_SSH_HOST_KEYS": known_hosts,
        "BENCHMARK_TARGET_PROFILE": json.dumps(
            {
                "checkout": CHECKOUT,
                "python": WORKER,
                "managed_worker": True,
                "workspace_dir": WORKSPACE,
                "revision": revision,
                "backend_port": BACKEND_PORT,
                "traffic_path": "Scaleway IPv4 to target loopback via nftables "
                + sha256_file(BOOTSTRAP.with_name("install-benchmark-route.sh")),
                "lease_seconds": SESSION_LEASE,
                "machine": {
                    "provider": "Scaleway",
                    "plan": plan,
                    "zone": zone,
                },
            }
        ),
    }
    ssh = ssh_config(root, private_key, known_hosts)
    while monotonic() < deadline:
        ready = subprocess.run(
            [
                "ssh",
                "-T",
                "-F",
                ssh,
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ConnectTimeout=5",
                "--",
                destination,
                command,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if ready.returncode == 0 and ready.stdout.strip() == revision:
            path = runner / CONNECTION_FILE
            path.touch(mode=0o600, exist_ok=False)
            write_json(path, settings)
            print("Verified the reviewed target checkout over pinned SSH.")
            return
        if command.startswith("fair-benchmarks-prepare ") and ready.returncode not in {0, 255}:
            raise RuntimeError("The target rejected preparation of the reviewed checkout")
        sleep(5)
    raise TimeoutError("Pinned SSH did not confirm the reviewed revision")


def provision(lease, environment, runner):
    revision, repository = reviewed_revision(environment)
    plan = environment.get("BENCHMARK_SCALEWAY_INSTANCE_TYPE") or "STANDARD2-A2C-8G"
    with TemporaryDirectory(dir=runner, prefix="benchmark-bootstrap-") as directory:
        root = Path(directory)
        key = root / "client"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key],
            check=True,
            timeout=15,
            capture_output=True,
        )
        instance, address = lease.create(plan)
        print(f"::add-mask::{address}", flush=True)
        print(f"::add-mask::benchmark@{address}", flush=True)
        config = cloud_init(
            repository, revision, address, key.with_suffix(".pub").read_text().strip()
        )

        def configure_instance():
            lease.owned_resource("servers", instance.path)
            instance.client.request("PATCH", f"{instance.path}/user_data/cloud-init", config)

        retry(configure_instance)
        set_power(
            instance,
            running=True,
            before_action=lambda: lease.owned_resource("servers", instance.path),
        )
        deadline = monotonic() + BOOTSTRAP_TIMEOUT
        known_hosts = host_key(instance, address, deadline)
        verify_connection(
            runner,
            root,
            address,
            key.read_text(),
            known_hosts,
            environment["BENCHMARK_SCALEWAY_ZONE"],
            plan,
            revision,
            "fair-benchmarks-preflight",
            deadline,
        )


class PersistentTarget:
    def __init__(self, lease, instance_id, repository_id):
        self.lease = lease
        self.client = lease.client
        self.instance_id = str(UUID(instance_id))
        self.instance = self.client.instance(self.instance_id)
        self.repository_tag = f"fair-benchmarks-{repository_id}"

    def server(self):
        server = retry(self.client.request, "GET", self.instance.path)["server"]
        if (
            server["id"] != self.instance_id
            or server["project"] != self.lease.project
            or self.repository_tag not in server["tags"]
        ):
            raise ValueError(
                "The persistent instance must belong to this benchmark repository and project"
            )
        return server

    def group(self, server):
        group_id = str(UUID(server["security_group"]["id"]))
        group = retry(
            self.client.request, "GET", f"{self.client.instances}/security_groups/{group_id}"
        )["security_group"]
        if (
            group["id"] != group_id
            or group["project"] != self.lease.project
            or group["project_default"]
            or not group["stateful"]
            or group["inbound_default_policy"] != "drop"
            or [entry["id"] for entry in group["servers"]] != [self.instance_id]
        ):
            raise ValueError(
                "The persistent target needs a dedicated stateful, default-deny security group"
            )
        return group_id

    def verify_group(self, expected):
        if self.group(self.owned_server()) != expected:
            raise ValueError("Persistent target security group changed")

    def owned_server(self):
        server = self.server()
        if self.owners(server) != [self.lease.label]:
            raise ValueError("Persistent target attempt lease changed")
        return server

    def update_lease(self, *, claim):
        server = self.server()
        owners = self.owners(server)
        if server["state"] != "stopped" or owners not in ([], [self.lease.label]):
            raise ValueError("Persistent target state or attempt lease changed")
        if not claim:
            self.verify_off(server)
        if bool(owners) == claim:
            return
        tags = (
            [*server["tags"], self.lease.label]
            if claim
            else [tag for tag in server["tags"] if tag != self.lease.label]
        )
        self.client.request("PATCH", self.instance.path, {"tags": tags})

    @staticmethod
    def credentials(environment):
        private_key = environment["BENCHMARK_SSH_PRIVATE_KEY"].strip()
        known_hosts = environment["BENCHMARK_SSH_HOST_KEYS"].strip()
        if not private_key or not known_hosts:
            raise ValueError(
                "Configure the persistent benchmark SSH key and pinned known_hosts entry"
            )
        return private_key, known_hosts

    @staticmethod
    def address(server):
        addresses = [ip for ip in server["public_ips"] if ip["family"] == "inet"]
        if len(addresses) != 1 or addresses[0]["dynamic"]:
            raise ValueError("Configure one reserved public IPv4 on the persistent target")
        return str(IPv4Address(addresses[0]["address"]))

    def owners(self, server):
        return [tag for tag in server["tags"] if ATTEMPT_TAG.fullmatch(tag)]

    def power_on(self, environment):
        reviewed_revision(environment)
        self.credentials(environment)
        server = self.server()
        if server["state"] != "stopped" or self.owners(server):
            raise ValueError(
                "The persistent target must be powered off and free of any attempt lease"
            )
        group = self.group(server)
        self.address(server)
        retry(self.update_lease, claim=True)
        self.lease.allow_runner(group, verify=lambda: self.verify_group(group))
        set_power(self.instance, running=True, before_action=self.owned_server)

    def prepare(self, environment, runner):
        revision, _ = reviewed_revision(environment)
        private_key, known_hosts = self.credentials(environment)
        server = self.server()
        if server["state"] != "running" or self.owners(server) != [self.lease.label]:
            raise ValueError("The attempt must own the running target before preparation")
        address = self.address(server)
        print(f"::add-mask::{address}", flush=True)
        with TemporaryDirectory(dir=runner, prefix="benchmark-prepare-") as directory:
            verify_connection(
                runner,
                Path(directory),
                address,
                private_key,
                known_hosts,
                environment["BENCHMARK_SCALEWAY_ZONE"],
                server["commercial_type"],
                revision,
                f"fair-benchmarks-prepare {revision}",
                monotonic() + API_TIMEOUT,
            )

    @staticmethod
    def managed_mail_denial(rule):
        return (
            rule.get("editable") is False
            and rule.get("direction") == "outbound"
            and rule.get("action") == "drop"
            and rule.get("protocol") == "TCP"
            and rule.get("ip_range") in ("0.0.0.0/0", "::/0")
            and rule.get("dest_port_from") in (25, 465, 587)
            and "dest_port_to" in rule
            and rule["dest_port_to"] is None
        )

    def verify_off(self, server):
        if server["state"] != "stopped":
            raise ValueError("The persistent instance has not stopped")
        rules = f"{self.client.instances}/security_groups/{self.group(server)}/rules"
        if any(
            not self.managed_mail_denial(rule)
            for rule in retry(self.client.request, "GET", rules)["rules"]
        ):
            raise ValueError("The persistent target still has custom ingress rules")

    def teardown(self):
        server = self.server()
        owners = self.owners(server)
        if not owners:
            self.verify_off(server)
            return
        if self.lease.label not in owners:
            print("A different attempt owns this persistent target.")
            return
        if owners != [self.lease.label]:
            raise ValueError("The persistent target has conflicting attempt leases")
        set_power(self.instance, running=False, before_action=self.owned_server)
        group = self.group(server)

        def revoke_ingress():
            self.verify_group(group)
            self.client.request(
                "PUT", f"{self.client.instances}/security_groups/{group}/rules", {"rules": []}
            )

        retry(revoke_ingress)
        retry(self.update_lease, claim=False)
        print("Verified the persistent instance is stopped and revoked runner ingress.")

    def run(self, action, settings, runner):
        if action == "provision":
            self.power_on(settings)
            self.prepare(settings, runner)
        elif action == "power-on":
            self.power_on(settings)
        elif action == "prepare":
            self.prepare(settings, runner)
        elif action in {"power-off", "teardown", "recover"}:
            self.teardown()
        else:
            raise ValueError("Invalid persistent target operation")


def record_receipt(environment, receipt, label):
    mode = environment["BENCHMARK_TARGET_MODE"]
    if mode not in {"persistent", "disposable"}:
        raise ValueError("Choose a managed target mode")
    identity = (
        {"instance": str(UUID(environment["BENCHMARK_SCALEWAY_INSTANCE_ID"]))}
        if mode == "persistent"
        else {}
    )
    receipt.parent.mkdir(exist_ok=True)
    write_json(
        receipt,
        {
            **identity,
            "mode": mode,
            "lease": label,
            "zone": environment["BENCHMARK_SCALEWAY_ZONE"],
            "project": str(UUID(environment["BENCHMARK_SCALEWAY_PROJECT_ID"])),
        },
    )


def receipt_label(action, environment):
    run_id = environment["GITHUB_RUN_ID"]
    attempt = environment["GITHUB_RUN_ATTEMPT"]
    if action in {"verify-recovery", "recover"}:
        run_id = environment["BENCHMARK_SOURCE_RUN_ID"]
        attempt = environment["BENCHMARK_SOURCE_ATTEMPT"]
        completed_attempt(environment["GITHUB_REPOSITORY"], run_id, attempt)
    elif action == "teardown" and environment.get("BENCHMARK_SOURCE_ATTEMPT"):
        if environment.get("BENCHMARK_SOURCE_RUN_ID") != run_id:
            raise ValueError("Cleanup must verify a lease from this workflow run")
        attempt = environment["BENCHMARK_SOURCE_ATTEMPT"]
    return run_label(environment["GITHUB_REPOSITORY_ID"], run_id, attempt)


def run(action, environment):
    if (environment["GITHUB_EVENT_NAME"], environment["GITHUB_REF"]) != (
        "workflow_dispatch",
        "refs/heads/main",
    ):
        raise ValueError("Dispatch benchmark provisioning and cleanup from main")
    label = receipt_label(action, environment)
    if action == "verify-recovery":
        return
    runner = Path(environment["RUNNER_TEMP"])
    receipt = runner / RECEIPT
    if action == "record":
        record_receipt(environment, receipt, label)
        return
    scope = read_json(receipt)
    if scope["lease"] != label:
        raise ValueError("The allocation receipt belongs to a different benchmark run attempt")
    client = Scaleway(scope["zone"], environment["BENCHMARK_SCALEWAY_SECRET_KEY"])
    lease = TargetLease(client, scope["project"], label)
    mode = scope.get("mode", "disposable")  # Receipts from disposable-only workflow versions.
    if mode not in {"persistent", "disposable"}:
        raise ValueError("Unrecognized target mode in the cleanup receipt")
    if mode == "persistent":
        target = PersistentTarget(lease, scope["instance"], environment["GITHUB_REPOSITORY_ID"])
        settings = {**environment, "BENCHMARK_SCALEWAY_ZONE": scope["zone"]}
        target.run(action, settings, runner)
    elif action == "provision":
        provision(lease, {**environment, "BENCHMARK_SCALEWAY_ZONE": scope["zone"]}, runner)
    elif action == "authorize-runner":
        lease.authorize_runner()
    elif action in {"teardown", "recover"}:
        lease.teardown()
    else:
        raise ValueError("Invalid disposable target operation")


if __name__ == "__main__":
    require_python()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "record",
            "provision",
            "power-on",
            "prepare",
            "power-off",
            "authorize-runner",
            "teardown",
            "verify-recovery",
            "recover",
        ),
    )
    try:
        run(parser.parse_args().action, os.environ)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.SubprocessError):
            parser.exit(1, "The benchmark target setup command failed or timed out.\n")
        parser.exit(1, f"{error}\n")
