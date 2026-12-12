import hashlib
import io
import json
import shutil
import tarfile
from pathlib import Path

import pytest
from publication_fixture import REPO, REVISION, RUN, WINDOW, cycle_artifacts, evidence_tree, packed

from harness import publish_results
from harness.evidence_audit import audit_evidence, secret_markers
from harness.peak import record_window_input
from harness.publication import (
    build_snapshot,
    check_target_consistency,
    checked_median,
    latency_groups,
)
from harness.runtime import read_json, sha256_file, write_json

pytestmark = pytest.mark.usefixtures("synthetic_zrk_pins")


@pytest.fixture
def evidence(tmp_path):
    return evidence_tree(tmp_path)


def test_snapshot_keeps_attempts_and_missing_adapters_separate(tmp_path, evidence):
    _directory, archive, _checksum = evidence
    release = tmp_path / "release"
    build_snapshot(tmp_path, release, RUN)
    snapshot = read_json(release / "snapshot.json")
    assert snapshot["conclusion"] == "failure"
    assert snapshot["scoring"] is None
    assert snapshot["scenarios"]["json"] is None
    adapters = snapshot["scenarios"]["health"]["adapters"]
    assert adapters["python/aiohttp"] == {"status": "missing", "exit_code": None}
    result = adapters["java/javalin"]
    assert result["asset"] == "health--java--javalin.tar.gz"
    assert result["startup"][0]["peak_rss_kib"] == 9
    assert result["windows"][0]["correct"] == 24
    assert result["deployment"]["declared_machine"]["plan"] == "fixture"
    assert result["target"]["memory_limit_bytes"] == 4 * 2**30
    assert "interfaces" not in result["generator_host"]
    assert result["source_sha256"] == sha256_file(archive)
    assert result["sha256"] == sha256_file(release / result["asset"]) != result["source_sha256"]
    with tarfile.open(release / result["asset"]) as public:
        assert set(public.getnames()) == {
            "measurement.json",
            "profile.json",
            "windows.json",
            "target.json",
            "generator.json",
            "startup.json",
            "telemetry.json",
            "runtime.json",
            "deployment.json",
            "launches.json",
        }
        assert "interfaces" not in json.load(public.extractfile("target.json"))


@pytest.mark.parametrize(
    "secret", [b"private.example", b"account@host.example", b"unexpected-key-material"]
)
def test_secret_audit_reads_nested_archives(tmp_path, secret):
    markers = secret_markers(
        {
            "BENCHMARK_ENDPOINT": "http://private.example:8080",
            "BENCHMARK_SSH_DESTINATION": "account@host.example",
            "BENCHMARK_SSH_PRIVATE_KEY": "unexpected-key-material",
        }
    )
    (tmp_path / "outer.tar.gz").write_bytes(
        packed({"target.tar.gz": packed({"private.log": b"safe"})})
    )
    audit_evidence(tmp_path, markers)
    (tmp_path / "outer.tar.gz").write_bytes(
        packed({"target.tar.gz": packed({"private.log": secret})})
    )
    with pytest.raises(ValueError, match="private connection"):
        audit_evidence(tmp_path, markers)


@pytest.mark.parametrize("destination", ["benchmark@target", "target"])
def test_audit_distinguishes_ssh_alias_from_public_jar_vocabulary(tmp_path, destination):
    markers = secret_markers(
        {
            "BENCHMARK_ENDPOINT": "http://192.0.2.7:8080",
            "BENCHMARK_SSH_DESTINATION": destination,
            "BENCHMARK_SSH_PRIVATE_KEY": "synthetic-private-key-material",
        }
    )
    path = tmp_path / "outer.tar.gz"
    path.write_bytes(packed({"target/host.json": b'{"role":"target"}'}))
    audit_evidence(path, markers)
    for private in (b"benchmark@target", b"192.0.2.7", b"synthetic-private-key-material"):
        path.write_bytes(packed({"nested.tar.gz": packed({"log": private})}))
        with pytest.raises(ValueError, match="private connection"):
            audit_evidence(path, markers)


def test_http_host_alias_in_connection_context(tmp_path):
    markers = secret_markers(
        {
            "BENCHMARK_ENDPOINT": "http://target:8080",
            "BENCHMARK_SSH_DESTINATION": "user@private.example",
            "BENCHMARK_SSH_PRIVATE_KEY": "synthetic-private-material",
        }
    )
    path = tmp_path / "outer.tar.gz"
    path.write_bytes(packed({"remote-target.json": b'{"role":"target"}'}))
    audit_evidence(path, markers)
    for private in (b"http://target:8080", b"HOST:\tTarget", b'{"hostname": "target"}'):
        path.write_bytes(packed({"nested.tar.gz": packed({"log": private})}))
        with pytest.raises(ValueError, match="private connection"):
            audit_evidence(path, markers)


def test_evidence_accepts_public_pem_labels_and_detects_private_payload(tmp_path):
    payload = "synthetic-material-for-nested-archive"
    begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
    markers = secret_markers(
        {
            "BENCHMARK_ENDPOINT": "http://target.invalid",
            "BENCHMARK_SSH_DESTINATION": "user@target.invalid",
            "BENCHMARK_SSH_PRIVATE_KEY": "\n".join((begin, payload, end)),
        }
    )
    archive = tmp_path / "outer.tar.gz"
    archive.write_bytes(packed({"inner.tar.gz": packed({"parser": begin.encode()})}))
    audit_evidence(archive, markers)
    archive.write_bytes(packed({"inner.tar.gz": packed({"log": payload.encode()})}))
    with pytest.raises(ValueError, match="private connection"):
        audit_evidence(archive, markers)


def test_rejects_another_attempt_or_unverified_archive(tmp_path, evidence):
    directory, _archive, checksum = evidence
    cohort = directory / "cohort.json"
    data = read_json(cohort)
    write_json(cohort, {**data, "github_run_attempt": "1"})
    with pytest.raises(ValueError, match="identity"):
        build_snapshot(tmp_path, tmp_path / "wrong-attempt", RUN)
    write_json(cohort, {**data, "seed": "different-seed"})
    with pytest.raises(ValueError, match="load or seed"):
        build_snapshot(tmp_path, tmp_path / "wrong-seed", RUN)
    write_json(cohort, data)
    checksum.write_text("0" * 64 + "  evidence.tar.gz")
    with pytest.raises(ValueError, match="checksum"):
        build_snapshot(tmp_path, tmp_path / "wrong-hash", RUN)


def test_rejects_short_profiles_and_disagreement_with_the_measured_median(tmp_path, evidence):
    directory, _, _ = evidence
    data = read_json(directory / "cohort.json")
    data["load_profile"]["warmup_seconds"] = 3
    write_json(directory / "cohort.json", data)
    with pytest.raises(ValueError, match="15 seconds"):
        build_snapshot(tmp_path, tmp_path / "short-profile", RUN)
    windows = [{"verdict": "pass", "goodput": 80}, {"verdict": "pass", "goodput": 120}]
    assert checked_median(windows, 100) == 100
    with pytest.raises(ValueError, match="does not match"):
        checked_median(windows, 80)


@pytest.mark.parametrize("change", [{"cpu_capacity": 3}, {"kernel": "updated kernel"}])
def test_rejects_mismatched_target_even_inside_one_scenario(change):
    base = {
        "target": {
            "kernel": "Linux",
            "cpu_capacity": 2,
            "memory_limit_bytes": 1,
            "cpu_models": {"0": {"model name": "CPU"}},
        },
        "deployment": {},
        "target_boot_sha256": "a" * 64,
        "status": "measured",
    }
    scenario = {
        "adapters": {
            "java/javalin": {
                "launches": [
                    base,
                    {**base, "target": {**base["target"], **change}},
                ]
            }
        }
    }
    with pytest.raises(ValueError, match="different target machines"):
        check_target_consistency({"health": scenario})


def test_replacement_vm_preserves_capability_across_boots():
    deployment = {
        "declared_machine": {"provider": "Scaleway", "plan": "DEV1", "zone": "fr-par-1"},
        "traffic_path": "route-v1",
    }
    first = {
        "architecture": "x86_64",
        "cpu_capacity": 2,
        "kernel": "old",
        "cpu_models": {"0": "EPYC"},
        "memory_limit_bytes": 4 * 2**30,
    }

    def identity(target, boot, deployment):
        launch = {
            "status": "measured",
            "deployment": deployment,
            "target": target,
            "target_boot_sha256": boot,
        }
        return check_target_consistency(
            {"health": {"adapters": {"server": {"launches": [launch]}}}}
        )

    strict, capability = identity(first, "old-boot", deployment)
    replacement = {
        **first,
        "kernel": "new",
        "cpu_models": {"0": "Xeon"},
        "memory_limit_bytes": first["memory_limit_bytes"] - 4096,
    }
    new_strict, new_capability = identity(replacement, "new-boot", deployment)
    assert strict != new_strict
    assert capability is not None
    assert capability == new_capability
    assert identity({**replacement, "cpu_capacity": 4}, "new-boot", deployment)[1] != capability
    assert (
        identity(replacement, "new-boot", {**deployment, "traffic_path": "route-v2"})[1]
        != capability
    )
    capped = {**replacement, "memory_limit_bytes": 2 * 2**30}
    assert identity(capped, "new-boot", deployment)[1] != capability
    for missing in (None, "", "   "):
        assert identity(first, "old-boot", {**deployment, "traffic_path": missing})[1] is None
    manual = {"declared_machine": {"allocation": "dedicated lab host"}, "traffic_path": "lab LAN"}
    _, manual_capability = identity(first, "old-boot", manual)
    assert manual_capability
    assert (
        identity({**replacement, "cpu_capacity": 2.0}, "new-boot", manual)[1] == manual_capability
    )
    assert identity(replacement, "new-boot", manual)[1] != capability
    assert identity({**replacement, "architecture": None}, "new-boot", deployment)[1] is None


def test_exports_observed_latency_at_matching_scope_and_units():
    distribution = {"measured": {"latency_histogram_us": [[200, 50], [400, 48], [1000, 2]]}}
    expected = {"p50": 0.2, "p95": 0.4, "p99": 1, "p99.9": 1, "max": 1}
    assert latency_groups(distribution) == {"verified HTTP responses": expected}
    for label in ("deliveries", "valid webhook"):
        values = {label: {"histogram_ms": [[0.2, 50], [0.4, 48], [1, 2]]}}
        assert next(iter(latency_groups(values).values())) == expected


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("head_branch", "develop"),
        ("event", "pull_request"),
        ("status", "in_progress"),
        ("path", ".github/workflows/ci.yml"),
    ],
)
def test_publication_requires_completed_main_dispatch(monkeypatch, field, value):
    monkeypatch.setattr(publish_results, "github", lambda *_: json.dumps({**RUN, field: value}))
    with pytest.raises(ValueError, match="Benchmark workflow on main"):
        publish_results.run_attempt(REPO, "128", "2")


def test_rejects_bad_attempt_identifier_and_wrong_dispatch_ref():
    with pytest.raises(ValueError, match="numeric"):
        publish_results.run_attempt(REPO, "128", "two")
    with pytest.raises(ValueError, match="develop"):
        publish_results.main(
            {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main"}
        )


@pytest.mark.parametrize(("draft", "cycle"), [(None, True), (True, True), (False, False)])
def test_release_retry_reuses_draft_or_completed_release(
    monkeypatch, tmp_path, evidence, draft, cycle
):
    monkeypatch.setattr(
        publish_results, "measured_target_contract", lambda revision: 6 if cycle else 2
    )
    seen = []
    _, archive, _ = evidence
    cycle_paths = []
    if cycle:
        root = tmp_path / "source"
        cycle_artifacts(root)
        cycle_paths = sorted(root.glob("benchmark-*"))
        monkeypatch.setattr(publish_results, "main_sequence", lambda revision: 5)
        monkeypatch.setattr(publish_results, "measurement_revision", lambda revision: "b" * 64)
        monkeypatch.setattr(
            publish_results,
            "attempt_outcomes",
            lambda *args: {"measurement": "failure", "cleanup": "success"},
        )
    tag = "benchmark-128-2"
    release = None
    snapshot = None
    if draft is not None:
        release = {"draft": draft, "tag_name": tag, "assets": [], "immutable": not draft}
    if draft:
        release["assets"] = [
            {"name": "stale.json", "id": 9, "digest": "stale", "state": "uploaded"}
        ]
    if draft is False:
        output = tmp_path / "existing"
        build_snapshot(tmp_path, output, RUN)
        snapshot = (output / "snapshot.json").read_bytes()
        release["assets"] = [
            {
                "name": file.name,
                "id": 1,
                "digest": f"sha256:{sha256_file(file)}",
                "state": "uploaded",
            }
            for file in output.iterdir()
        ]

    def gh(*args):
        nonlocal release, snapshot
        seen.append(args[:2])
        if args[:2] == ("api", "repos/org/project/actions/runs/128/attempts/2"):
            return json.dumps(RUN)
        if args[:2] == ("api", "--paginate"):
            if "/actions/runs/" in args[2]:
                if cycle:
                    return "\n".join(
                        json.dumps({"name": path.name, "expired": False}) for path in cycle_paths
                    )
                return (
                    b'{"name":"benchmark-health-2","expired":false}\n'
                    b'{"name":"benchmark-connection-2","expired":true}\n'
                    b'{"name":"benchmark-lease-2","expired":false}'
                )
            return json.dumps(release).encode() if release else b""
        if args[:2] == ("api", "repos/org/project/releases/assets/1"):
            return snapshot
        if args[:2] == ("api", "repos/org/project/immutable-releases"):
            return b'{"enabled":true}'
        if args[:2] == ("api", "graphql"):
            query = args[args.index("-f") + 1]
            if "release(tagName:" in query:
                return json.dumps({"databaseId": 75} if release else None)
            assert "ref(qualifiedName:" in query
            assert f"value=refs/tags/{tag}" in args
            return json.dumps(
                {"target": {"__typename": "Commit", "oid": REVISION}}
                if release and not release["draft"]
                else None
            )
        if args[:2] == ("api", "repos/org/project/releases/75"):
            return json.dumps(release)
        if args[:2] == ("api", "repos/org/project/git/matching-refs/heads/benchmark-release-index"):
            return b"[]" if draft is None else b'[{"ref":"refs/heads/benchmark-release-index"}]'
        if args[:3] == ("api", "--method", "POST"):
            if args[3].endswith("/trees"):
                assert "tree[][path]=benchmark-releases.json" in args
                assert not any(arg.startswith("base_tree") for arg in args)
                return b"tree"
            if args[3].endswith("/commits"):
                assert "tree=tree" in args
                return b"root"
            assert args[3:] == (
                "repos/org/project/git/refs",
                "-f",
                "ref=refs/heads/benchmark-release-index",
                "-f",
                "sha=root",
            )
        if args[:2] == (
            "api",
            "repos/org/project/contents/benchmark-releases.json?ref=benchmark-release-index",
        ):
            return b'{"content":"W10K","sha":"index"}'
        if args[:3] == ("api", "--method", "DELETE"):
            release["assets"] = []
        if args[:2] == ("run", "download"):
            from shutil import copytree

            output = Path(args[args.index("--dir") + 1])
            if cycle:
                assert args[args.index("--pattern") + 1 :: 2] == tuple(
                    path.name for path in cycle_paths
                )
                for path in cycle_paths:
                    copytree(path, output / path.name)
            else:
                assert args[args.index("--pattern") :] == ("--pattern", "benchmark-health-2")
                copytree(archive.parents[2], output / "benchmark-health-2")
        if args[:2] == ("release", "create"):
            assert args[args.index("--target") + 1] == REVISION
            release = {"draft": True, "tag_name": tag, "assets": [], "immutable": False}
        if args[:2] == ("release", "upload"):
            file = Path(args[3])
            release["assets"].append(
                {
                    "name": file.name,
                    "id": 1,
                    "digest": f"sha256:{sha256_file(file)}",
                    "state": "uploaded",
                }
            )
            if file.name == "snapshot.json":
                snapshot = file.read_bytes()
        if args[:2] == ("release", "edit"):
            assert args[args.index("--target") + 1] == REVISION
            release.update(draft=False, immutable=True)
        return b"ok"

    monkeypatch.setattr(publish_results, "github", gh)
    monkeypatch.chdir(tmp_path)
    publish_results.main(
        {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/develop",
            "GITHUB_REPOSITORY": REPO,
            "BENCHMARK_RUN_ID": "128",
            "BENCHMARK_RUN_ATTEMPT": "2",
            "GITHUB_SHA": "b" * 40,
        }
    )
    assert (("release", "create") in seen) == (draft is None)
    if draft is not False:
        assert ("release", "edit") in seen
        assert seen.count(("release", "upload")) == (17 if cycle else 2)
        if cycle:
            assert json.loads(snapshot)["methodology_version"] == 1
    else:
        assert ("run", "download") not in seen


def test_replay_preserves_arguments_and_omits_the_network_origin(tmp_path):
    endpoint = "http://private.example:8080"
    command = ["tool", f"-Dtarget={endpoint}", "ws://private.example:8080/ws", f"{endpoint}/health"]
    record_window_input(tmp_path, command, "seed", endpoint)
    assert command[1].endswith(endpoint)
    assert read_json(tmp_path / "input.json") == {
        "seed": "seed",
        "command": [
            "tool",
            "-Dtarget=${BENCHMARK_HTTP_ORIGIN}",
            "${BENCHMARK_WS_ORIGIN}/ws",
            "${BENCHMARK_HTTP_ORIGIN}/health",
        ],
    }


def test_publishes_versioned_checkpoint_and_keeps_raw_histogram_in_evidence(tmp_path, monkeypatch):
    cohort, _, _ = evidence_tree(tmp_path, versioned=True)
    checkpoint = tmp_path / "benchmark-health-2-launch-1"
    cohort.rename(checkpoint)
    monkeypatch.setattr(publish_results, "main_sequence", lambda _revision: 5)
    monkeypatch.setattr(publish_results, "measurement_revision", lambda _revision: "b" * 64)
    release = tmp_path / "release"
    publish_results.prepare_release(tmp_path, release, RUN, None, REVISION, "2")

    snapshot = read_json(release / "snapshot.json")
    assert snapshot["schema"] == 2
    assert json.loads(snapshot["target_capability"]) == [
        "x86_64",
        2,
        4,
        {"provider": "fixture", "plan": "fixture", "zone": "zone"},
        "fixture route",
    ]
    assert snapshot["server"]["id"] == "java/javalin"
    assert snapshot["server"]["version"] == "7.0.0"
    assert snapshot["main_sequence"] == 5
    window = snapshot["scenarios"]["health"]["adapters"]["java/javalin"]["windows"][0]
    assert window["latency_ms"]["verified HTTP responses"]["p95"] == 0.05
    assert "latency_histograms" not in window
    with tarfile.open(release / "health--java--javalin.tar.gz") as archive:
        assert json.load(archive.extractfile("windows.json"))[0]["latency_histograms"] == {
            "measured": {"latency_histogram_us": [[50, 24]]}
        }
        telemetry = json.load(archive.extractfile("telemetry.json"))[0]
        assert telemetry["target_timeline"][0]["process"]["peak_rss_kib"] == 15
        assert (
            telemetry["runner_timelines"]["windows/measurement-1/generator-resources.ndjson"][0][
                "process"
            ]["rss_kib"]
            == 7
        )

    monkeypatch.setattr(publish_results, "measurement_revision", lambda _revision: "c" * 64)
    shutil.rmtree(checkpoint)
    mismatch = tmp_path / "mismatch"
    with pytest.raises(ValueError, match="harness revision"):
        publish_results.prepare_release(tmp_path, mismatch, RUN, None, REVISION, "2")


def test_failed_versioned_attempt_keeps_unknown_build_out_of_scores(tmp_path):
    directory, archive, _ = evidence_tree(tmp_path, versioned=True)
    archive.unlink()
    build_snapshot(tmp_path, tmp_path / "release", RUN, main_sequence=5)
    result = read_json(tmp_path / "release/snapshot.json")
    assert result["server"] == {
        "id": "java/javalin",
        "version": None,
        "dependencies_sha256": None,
        "build_sha256": None,
    }
    assert result["scenarios"]["health"]["adapters"]["java/javalin"]["status"] == "missing"
    assert result["scores"] == {}


def test_publisher_verifies_control_build_boot_and_workload_from_evidence(tmp_path):
    directory, archive, _ = evidence_tree(tmp_path, versioned=True)
    manifest = directory / "cohort.json"
    cohort = read_json(manifest)
    write_json(manifest, {**cohort, "anchor_exit_codes": {"before": 0, "after": 0}})
    for phase in ("before", "after"):
        dest = directory / f"anchor-{phase}" / "control"
        dest.mkdir(parents=True)
        with tarfile.open(archive, "r:gz") as source:
            entries = {
                item.name.removeprefix("evidence/"): source.extractfile(item).read()
                for item in source
            }
        profile = json.loads(entries["profile.json"])
        entries["profile.json"] = {
            **profile,
            "adapter": "python/aiohttp-control" if phase == "before" else "java/javalin",
        }
        control = dest / archive.name
        control.write_bytes(packed(entries))
        control.with_suffix(".gz.sha256").write_text(f"{sha256_file(control)}  {control.name}")
    build_snapshot(tmp_path, tmp_path / "release", RUN, main_sequence=5)
    snapshot = read_json(tmp_path / "release/snapshot.json")
    controls = snapshot["scenarios"]["health"]["anchor"]
    assert controls["after"]["status"] == "wrong_anchor"
    assert controls["before"]["status"] == "measured"
    for phase, control in controls.items():
        asset = tmp_path / "release" / f"anchor-{phase}--health.tar.gz"
        assert control["asset"] == asset.name
        assert control["sha256"] == sha256_file(asset)
        with tarfile.open(asset) as public:
            assert "unused.log" not in public.getnames()
            assert "remote-target.tar.gz" not in public.getnames()
            assert "interfaces" not in json.load(public.extractfile("target.json"))
            assert json.load(public.extractfile("control.json"))["status"] == control["status"]
            assert json.load(public.extractfile("windows.json"))[0]["goodput"] == 12
    assert controls["before"]["goodput"] == 12
    assert controls["before"]["build_sha256"] == snapshot["server"]["build_sha256"]


def test_recovered_checkpoint_requires_identical_fallback_evidence(tmp_path):
    cohort, archive, _ = evidence_tree(tmp_path, versioned=True)
    checkpoint = tmp_path / "benchmark-health-2-launch-1"
    shutil.copytree(cohort, checkpoint)
    publish_results.restore_checkpoints(tmp_path, "2")
    archive.write_bytes(b"conflicting evidence")
    with pytest.raises(ValueError, match="Conflicting evidence for benchmark-health-2/launch-1"):
        publish_results.restore_checkpoints(tmp_path, "2")


@pytest.mark.parametrize(
    ("scenario", "direction"),
    [
        ("upload", "upload"),
        ("download", "download"),
        ("catalog", "download"),
        ("json", "upload"),
        ("json", "download"),
    ],
)
@pytest.mark.parametrize("version", (3, 4))
def test_window_at_directional_path_limit_is_excluded(scenario, direction, version):
    from harness.window_quality import qualify_window

    field = "estimated_transfer_bytes" if version == 4 else "verified_body_bytes"
    duration = 15 if version == 4 else 30
    reference = {
        phase: {
            "transfer": {
                key: {
                    "streams": 4,
                    "verified_bytes": rate * duration,
                    "elapsed_ns": duration * 10**9,
                }
                for key in ("upload", "download")
            }
        }
        for phase, rate in (("before", 4 * 1024**2), ("after", 2 * 1024**2))
    }
    window = {
        "verdict": "pass",
        "measured_seconds": 10,
        "target_steal_share": 0.0,
        field: {"upload": 10, "download": 20},
    }
    window[field][direction] = 16 * 1024**2 - 1
    qualify_window(window, scenario, reference, version)
    assert window["verdict"] == "pass"
    window[field][direction] = 16 * 1024**2
    qualify_window(window, scenario, reference, version)
    assert window["verdict"] == "network_limited"
    assert window["network_share"][direction] == 0.8
    window["verdict"] = "verification_failed"
    qualify_window(window, scenario, reference, version)
    assert window["verdict"] == "verification_failed"
    window["verdict"] = "pass"
    qualify_window(window, scenario, {"before": reference["before"]}, version)
    assert window["verdict"] == "network_evidence_missing"


@pytest.mark.parametrize("scenario", ("webhook", "websocket", "health"))
@pytest.mark.parametrize("direction", ("upload", "download"))
def test_message_and_health_path_limits_apply_only_to_new_runs(scenario, direction):
    from harness.window_quality import qualify_window

    sample = {"streams": 4, "verified_bytes": 30 * 1024**2, "elapsed_ns": 15_000_000_000}
    phase = {"transfer": dict.fromkeys(("upload", "download"), sample)}
    refs = dict.fromkeys(("before", "after"), phase)
    window = {"verdict": "pass", "measured_seconds": 1, "target_steal_share": 0.0}
    qualify_window(window, scenario, refs, 3)
    assert window["verdict"] == "pass"
    qualify_window(window, scenario, refs, 4)
    assert window["verdict"] == "network_evidence_missing"
    window.update(verdict="pass", estimated_transfer_bytes={"upload": 1, "download": 1})
    window["estimated_transfer_bytes"][direction] = 2 * 1024**2
    qualify_window(window, scenario, refs, 4)
    assert window["verdict"] == "network_limited"
    sample["elapsed_ns"] -= 1
    window["verdict"] = "pass"
    qualify_window(window, scenario, refs, 4)
    assert window["verdict"] == "network_evidence_missing"


@pytest.mark.parametrize(
    ("scenario", "cycles", "busy", "expected"),
    [
        ("health", 2559, 0.7, "pass"),
        ("json", 2560, 0.7, "rtt_limited"),
        ("catalog", 2559, 0.699, "target_not_saturated"),
        ("websocket", 2559, 0.8, "pass"),
        ("websocket", 2560, 0.8, "rtt_limited"),
    ],
)
def test_candidate_must_demonstrate_rtt_headroom_and_target_load(scenario, cycles, busy, expected):
    from harness.window_quality import qualify_window

    sample = {"streams": 4, "verified_bytes": 240 * 1024**2, "elapsed_ns": 15_000_000_000}
    refs = {
        phase: {"small": [ms * 1_000_000] * 5, "transfer": {"upload": sample, "download": sample}}
        for phase, ms in (("before", 60), ("after", 100))
    }
    profile = {"concurrency": 256, "minimum_target_busy": 0.7}
    traffic = {"upload": 100, "download": 100}
    window = {
        "verdict": "pass",
        "http_message_bytes": traffic,
        "estimated_transfer_bytes": traffic,
        "measured_target_cpu": {"lower": busy, "upper": busy},
        "target_steal_share": 0.0,
        "measured_seconds": 10,
        "goodput": cycles if scenario != "websocket" else 4500,
        "publisher_acknowledgments": 10 * cycles,
    }
    qualify_window(window, scenario, refs, 5, profile=profile)
    assert window["verdict"] == expected
    assert window["rtt_ceiling_per_second"] == pytest.approx(3200)
    assert window["rtt_share"] == pytest.approx(cycles / 3200)


def test_candidate_cpu_floor_is_frozen_per_workload_and_controls_still_require_rtt_headroom():
    from harness.window_quality import qualify_window

    sample = {"streams": 4, "verified_bytes": 240 * 1024**2, "elapsed_ns": 15_000_000_000}
    refs = dict.fromkeys(
        ("before", "after"),
        {"small": [80_000_000] * 5, "transfer": dict.fromkeys(("upload", "download"), sample)},
    )
    profile = {"concurrency": 256, "minimum_target_busy": 0.45}
    initial = {
        "verdict": "pass",
        "http_message_bytes": {"upload": 100, "download": 100},
        "measured_target_cpu": {"lower": 0.45, "upper": 0.45},
        "target_steal_share": 0.0,
        "measured_seconds": 10,
        "goodput": 2500,
    }
    candidate = dict(initial)
    qualify_window(candidate, "catalog", refs, 5, profile=profile)
    assert candidate["capacity_flags"] == []
    profile["minimum_target_busy"] = 0.7
    control = dict(initial)
    qualify_window(control, "catalog", refs, 5, profile=profile, control=True)
    assert control["verdict"] == "pass"
    for is_control in (False, True):
        limited = dict(initial, goodput=2560)
        qualify_window(limited, "catalog", refs, 5, profile=profile, control=is_control)
        assert limited["capacity_flags"] == (
            ["rtt_limited"] if is_control else ["rtt_limited", "target_not_saturated"]
        )
    missing = dict(
        initial, http_message_bytes=None, estimated_transfer_bytes={"upload": 100, "download": 100}
    )
    qualify_window(missing, "catalog", refs, 5, profile=profile)
    assert missing["capacity_flags"] == ["network_evidence_missing", "target_not_saturated"]

    stolen = dict(initial, verdict="target_cpu_steal", target_steal_share=0.1, goodput=2560)
    qualify_window(stolen, "catalog", refs, 5, profile=profile)
    assert stolen["capacity_flags"] == ["target_cpu_steal", "rtt_limited", "target_not_saturated"]


def test_cpu_quota_can_be_consumed_on_two_cores_at_the_edges():
    from harness.window_cpu import measured_cpu_share

    ns = 10**9
    native = {"start_ns": 0, "cutoff_ns": 10 * ns}
    invocation = {
        "start": {"monotonic_ns": 0},
        "end": {"monotonic_ns": 10 * ns},
        "target_roundtrips": dict.fromkeys(
            ("start", "end"), {"target_minus_controller_monotonic_bounds_ns": [0, 0]}
        ),
    }
    timeline = [
        {
            "clock": {"monotonic_ns": at},
            "sample_finished_monotonic_ns": at,
            "phase": "measurement-start",
            "process": {"cpu_seconds": cpu},
            "clock_ticks_per_second": 100,
        }
        for at, cpu in ((25_000_000, 0), (10 * ns - 25_000_000, 6.92))
    ]
    bounds = measured_cpu_share(
        native, invocation, timeline, {"cpu_capacity": 1, "cpu_ids": [0, 1]}, 10
    )
    assert bounds["lower"] == pytest.approx(0.69)
    assert bounds["upper"] == pytest.approx(0.704)


def test_one_stolen_vcpu_fails_a_window_even_when_the_other_is_idle():
    from harness.window_quality import qualify_window, steal_shares

    before = {
        "cpus": [0],
        "allocated_cpus": [0, 2],
        "host_cpu_ticks": {"cpu0": [0] * 10, "cpu2": [0] * 10},
    }
    after = {
        "cpus": [0],
        "allocated_cpus": [0, 2],
        "host_cpu_ticks": {
            "cpu0": [0, 0, 0, 100, 0, 0, 0, 0, 0, 0],
            "cpu2": [90, 0, 0, 5, 0, 0, 0, 5, 85, 0],
        },
    }
    shares = steal_shares(before, after)
    assert shares == {"cpu0": 0.0, "cpu2": 0.05}
    window = {"verdict": "pass", "target_steal_share": max(shares.values())}
    qualify_window(window, "health", {}, 3)
    assert window["verdict"] == "target_cpu_steal"
    del after["host_cpu_ticks"]["cpu2"]
    assert steal_shares(before, after) is None


@pytest.mark.parametrize(
    ("version", "excluded"),
    [
        (3, "network_limited"),
        (4, "network_limited"),
        (5, "network_limited"),
        (5, "rtt_limited"),
        (5, "target_not_saturated"),
        (5, "rtt_evidence_missing"),
        (5, "target_cpu_evidence_missing"),
        (5, "target_cpu_inconclusive"),
    ],
)
def test_snapshot_excludes_a_saturated_launch_from_the_published_median(
    tmp_path, version, excluded
):
    health, original, _ = evidence_tree(tmp_path, versioned=True)
    with tarfile.open(original, "r:gz") as source:
        entries = {
            item.name.removeprefix("evidence/"): source.extractfile(item).read() for item in source
        }
    directory = health.rename(tmp_path / "benchmark-json-2")
    cohort = read_json(directory / "cohort.json")
    transfer = {
        direction: {"streams": 4, "verified_bytes": 30 * 1024**2, "elapsed_ns": 30_000_000_000}
        for direction in ("upload", "download")
    }
    cohort.update(
        scenario="json",
        methodology_version=version,
        reference_path={phase: {"transfer": transfer} for phase in ("before", "after")},
    )
    if version == 5:
        cohort["load_profile"]["minimum_target_busy"] = 0.7
        for phase in cohort["reference_path"].values():
            phase["small"] = [100_000_000 if excluded == "rtt_limited" else 10_000_000] * 5
        if excluded == "rtt_evidence_missing":
            del cohort["reference_path"]["after"]["small"]
    cohort["outcomes"].append({**cohort["outcomes"][0], "launch": 2})
    write_json(directory / "cohort.json", cohort)
    entries["profile.json"] = {**json.loads(entries["profile.json"]), "scenario": "json"}
    original_result = json.loads(entries["result.json"])
    original_window = json.loads(entries[WINDOW])
    for number, (goodput, size) in enumerate(((12, 4 * 1024**2), (32, 9 * 1024**2)), 1):
        archive = directory / f"launch-{number}" / original.parent.name / original.name
        archive.parent.mkdir(parents=True, exist_ok=True)
        entries["result.json"] = {
            **original_result,
            "median_goodput": goodput,
            "windows": [{"evidence": WINDOW, "verdict": "pass", "goodput": goodput}],
        }
        entries[WINDOW] = {
            **original_window,
            "goodput": goodput,
            "measured_seconds": 10,
            "verified_body_bytes": {"upload": size if version == 3 else 1, "download": 20},
            "estimated_transfer_bytes": {"upload": size, "download": 20, "note": "private"},
        }
        if version == 5:
            entries[WINDOW]["http_message_bytes"] = {
                "upload": size if excluded == "network_limited" else 10,
                "download": 20,
            }
            # Generator spends 5s setting up before a 10s window. A low invocation
            # average cannot disqualify an adapter busy throughout the measured work.
            entries[WINDOW]["target_busy"] = 0.4
            ns = 10**9
            entries[WINDOW]["window"] = {"start_ns": 5 * ns, "cutoff_ns": 15 * ns}
            entries[WINDOW.replace("window.json", "generator-invocation.json")] = {
                "start": {"monotonic_ns": 0},
                "end": {"monotonic_ns": 16 * ns},
                "target_roundtrips": {
                    phase: {"target_minus_controller_monotonic_bounds_ns": [1, 2]}
                    for phase in ("start", "end")
                },
            }
            with tarfile.open(fileobj=io.BytesIO(entries["remote-target.tar.gz"])) as source:
                target_docs = {
                    item.name.removeprefix("evidence/"): source.extractfile(item).read()
                    for item in source
                }
            busy = 0.4 if number == 2 and excluded == "target_not_saturated" else 0.95
            if number == 2 and excluded == "target_cpu_inconclusive":
                busy = 0.70
            target_docs["target/target-resources.ndjson"] = b"".join(
                (
                    json.dumps(
                        {
                            "phase": "measurement-start",
                            "clock_ticks_per_second": 100,
                            "clock": {"monotonic_ns": n * ns},
                            "sample_finished_monotonic_ns": n * ns + 1000,
                            "values": {"workload_process": {"cpu_seconds": 2 * busy * (n - 5)}},
                        }
                    )
                    + "\n"
                ).encode()
                for n in range(6, 16)
            )
            if number == 2 and excluded == "target_cpu_evidence_missing":
                del target_docs["target/target-resources.ndjson"]
            entries["remote-target.tar.gz"] = packed(target_docs)
        for name, ticks in (("target_before", 0), ("target_after", 100)):
            entries[WINDOW][name] = {
                "allocated_cpus": [0, 1],
                "host_cpu_ticks": {key: [0, 0, 0, ticks, 0, 0, 0, 0] for key in ("cpu0", "cpu1")},
            }
        archive.write_bytes(packed(entries))
        archive.with_suffix(".gz.sha256").write_text(f"{sha256_file(archive)}  {archive.name}")
    release = tmp_path / "release"
    build_snapshot(tmp_path, release, RUN, main_sequence=5)
    result = read_json(release / "snapshot.json")["scenarios"]["json"]["adapters"]["java/javalin"]
    all_missing = excluded == "rtt_evidence_missing"
    assert result["median_goodput"] == (None if all_missing else 12)
    assert result["eligible_windows"] is False
    assert [w["verdict"] for w in result["windows"]] == [
        excluded if all_missing else "pass",
        excluded,
    ]
    with tarfile.open(release / result["asset"]) as asset:
        second = json.load(asset.extractfile("windows.json"))[1]
    assert second["measurement_verdict"] == "pass"
    if version == 5 and not all_missing:
        assert result["windows"][0]["target_busy"] == 0.4
    if excluded == "network_limited":
        assert second["network_share"]["upload"] == 0.9
    if version == 5:
        assert second["capacity_flags"] == [excluded]
    assert second["estimated_transfer_bytes"] == {"upload": 9 * 1024**2, "download": 20}


def test_control_exit_before_archive_still_has_public_failure_evidence(tmp_path):
    directory, _, _ = evidence_tree(tmp_path, versioned=True)
    cohort = read_json(directory / "cohort.json")
    write_json(directory / "cohort.json", {**cohort, "anchor_exit_codes": {"before": 1}})
    phase = directory / "anchor-before"
    phase.mkdir()
    log = phase / "python-aiohttp-control.log"
    log.write_text(
        "private diagnostic on private.example\nBenchmark controller exception: ValueError\n"
    )
    release = tmp_path / "release"
    build_snapshot(tmp_path, release, RUN, main_sequence=5)
    control = read_json(release / "snapshot.json")["scenarios"]["health"]["anchor"]["before"]
    assert control["status"] == "missing"
    with tarfile.open(release / control["asset"]) as asset:
        assert set(asset.getnames()) == {"control.json", "profile.json"}
        contents = asset.extractfile("control.json").read()
    assert b"private" not in contents
    report = json.loads(contents)
    assert report["exit_code"] == 1
    assert report["controller_exception"] == "ValueError"
    assert report["log_sha256"] == sha256_file(log)


@pytest.mark.parametrize(
    ("probe_count", "probe_verdict", "expected"),
    [
        (66021, "pass", "pass"),
        (66022, "pass", "target_not_saturated"),
        (54018, "pass", "pass"),
        (54017, "pass", "throughput_regressed"),
        (60020, "generator_limited", "concurrency_probe_inconclusive"),
    ],
)
def test_plateau_qualifies_by_goodput_independently_of_cpu(probe_count, probe_verdict, expected):
    from harness.window_quality import qualify_window

    sample = {"streams": 4, "verified_bytes": 240 * 1024**2, "elapsed_ns": 15_000_000_000}
    refs = dict.fromkeys(
        ("before", "after"),
        {"small": [1_000_000] * 5, "transfer": dict.fromkeys(("upload", "download"), sample)},
    )
    window = {
        "verdict": "pass",
        "target_steal_share": 0.0,
        "measured_seconds": 30,
        "concurrency": 32,
        "goodput_count": 60020,
        "warmup_verdict": "pass",
        "goodput": 60020 / 30,
        "http_message_bytes": {"upload": 50, "download": 100},
        "measured_target_cpu": {"lower": 0.30, "upper": 0.36},
    }
    window["concurrency_probe"] = dict(
        window,
        concurrency=64,
        goodput=probe_count / 30,
        goodput_count=probe_count,
        verdict=probe_verdict,
        warmup_verdict="pass",
    )
    qualify_window(window, "health", refs, 6, profile={"concurrency": 32, "seconds": 30})
    assert window["verdict"] == expected
    assert window["goodput"] == 60020 / 30


@pytest.mark.parametrize(
    ("probe_goodput", "primary_warmed", "expected"),
    [
        (105, True, "pass"),
        (105, False, "warmup_unverified"),
        (115, True, "target_not_saturated"),
        (None, True, "concurrency_probe_inconclusive"),
    ],
)
def test_publisher_pairs_probe_evidence_and_only_credits_primary_rate(
    tmp_path, probe_goodput, primary_warmed, expected
):
    from harness.publication import read_evidence

    directory, archive, _ = evidence_tree(tmp_path, versioned=True)
    cohort = read_json(directory / "cohort.json")
    cohort["methodology_version"] = 6
    cohort["load_profile"]["seconds"] = 30
    transfer = {"streams": 4, "verified_bytes": 240 * 1024**2, "elapsed_ns": 15_000_000_000}
    cohort["reference_path"] = dict.fromkeys(
        ("before", "after"),
        {"small": [1_000_000] * 5, "transfer": dict.fromkeys(("upload", "download"), transfer)},
    )
    with tarfile.open(archive, "r:gz") as source:
        entries = {
            item.name.removeprefix("evidence/"): source.extractfile(item).read() for item in source
        }
    entries["profile.json"] = dict(json.loads(entries["profile.json"]), seconds=30)
    raw = json.loads(entries["result.json"])
    raw["windows"][0]["goodput"] = raw["median_goodput"] = 100
    entries["result.json"] = raw
    sample = {
        "concurrency": 4,
        "verdict": "pass",
        "measured_seconds": 30,
        "goodput": 100,
        "goodput_count": 3000,
        "http_message_bytes": {"upload": 50, "download": 100},
    }
    for field, ticks in [("target_before", 0), ("target_after", 100)]:
        sample[field] = {
            "allocated_cpus": [0, 1],
            "host_cpu_ticks": {cpu: [ticks, 0, 0, 0, 0, 0, 0, 0] for cpu in ("cpu0", "cpu1")},
        }
    if primary_warmed:
        entries["windows/warmup-1/window.json"] = dict(sample, measured_seconds=15)
    entries[WINDOW] = sample
    if probe_goodput is not None:
        entries["windows/probe-1/window.json"] = dict(
            sample, concurrency=8, goodput=probe_goodput, goodput_count=probe_goodput * 30
        )
        entries["windows/warmup-probe-1/window.json"] = dict(
            sample, concurrency=8, measured_seconds=15
        )
    archive.write_bytes(packed(entries))
    archive.with_suffix(".gz.sha256").write_text(f"{sha256_file(archive)}  {archive.name}\n")
    _, result = read_evidence(archive, cohort)
    assert result["windows"][0]["verdict"] == expected
    assert result["median_goodput"] == (100 if expected == "pass" else None)


@pytest.mark.parametrize(
    ("benchmark", "cycle", "teardown", "retry", "audit", "expected"),
    [
        ("failure", "success", "failure", "success", "success", ("success", "failure")),
        ("success", "success", "success", "failure", "success", ("success", "failure")),
        ("success", "success", "success", "cancelled", "success", ("success", "cancelled")),
        ("success", "success", "success", "timed_out", "success", ("success", "timed_out")),
        ("failure", "success", "timed_out", "success", "success", ("success", "timed_out")),
        ("failure", "failure", "success", "success", "success", ("failure", "success")),
        ("success", "success", "skipped", "skipped", "success", ("success", "skipped")),
        ("failure", "success", "failure", "failure", "failure", ("failure", "failure")),
        ("cancelled", "success", "failure", "success", "success", ("cancelled", "failure")),
        ("timed_out", "success", "failure", "success", "success", ("timed_out", "failure")),
        ("failure", "success", "failure", "success", "skipped", ("skipped", "failure")),
    ],
)
def test_attempt_outcomes_distinguish_measurement_from_cleanup(
    monkeypatch, benchmark, cycle, teardown, retry, audit, expected
):
    jobs = [
        {
            "name": "Benchmark one server",
            "conclusion": benchmark,
            "steps": [
                {"name": "Measure and checkpoint all seven workloads", "conclusion": cycle},
                {
                    "name": "Power off the persistent target or delete disposable resources",
                    "conclusion": teardown,
                },
                {"name": "Audit the manifest after an interrupted controller", "conclusion": audit},
            ],
        },
        {"name": "Verify the benchmark target is released", "conclusion": retry},
    ]

    def request(*args):
        assert args[2] == "repos/org/project/actions/runs/128/attempts/2/jobs?per_page=100"
        return "\n".join(map(json.dumps, jobs))

    monkeypatch.setattr(publish_results, "github", request)
    assert publish_results.attempt_outcomes(REPO, "128", "2") == dict(
        zip(("measurement", "cleanup", "cycle_step"), (*expected, cycle), strict=True)
    )


def test_immutable_release_retry_rechecks_candidate_and_control_assets(monkeypatch):
    snapshot = {
        "schema": 2,
        "run_id": RUN["id"],
        "attempt": RUN["run_attempt"],
        "revision": REVISION,
        "cycle": {"target_contract_version": 3},
        "scenarios": {"health": {"adapters": {"java/javalin": {"status": "measured"}}}},
        "bundles": {
            name: {"asset": f"{name}.tar.gz", "sha256": digit * 64}
            for name, digit in (("candidate", "0"), ("control", "1"))
        },
    }
    manifest = json.dumps(snapshot).encode()
    assets = [
        {
            "id": 8,
            "name": "snapshot.json",
            "state": "uploaded",
            "digest": "sha256:" + hashlib.sha256(manifest).hexdigest(),
        },
        *(
            {"name": v["asset"], "state": "uploaded", "digest": "sha256:" + v["sha256"]}
            for v in snapshot["bundles"].values()
        ),
    ]
    release = {"tag_name": "benchmark-128-2", "immutable": True, "assets": assets}

    def request(*args):
        return (
            manifest
            if "/releases/assets/" in args[1]
            else json.dumps({"target": {"__typename": "Commit", "oid": REVISION}})
        )

    monkeypatch.setattr(publish_results, "github", request)
    run = {**RUN, "target_contract_version": 3}
    publish_results.verify_published(REPO, release, run)
    assets.pop()
    with pytest.raises(ValueError, match="evidence digests"):
        publish_results.verify_published(REPO, release, run)
    del snapshot["bundles"]["control"]
    manifest = json.dumps(snapshot).encode()
    assets[0]["digest"] = "sha256:" + hashlib.sha256(manifest).hexdigest()
    with pytest.raises(ValueError, match="bundle"):
        publish_results.verify_published(REPO, release, run)


def test_cleanup_only_rerun_cannot_publish_an_earlier_attempts_evidence(monkeypatch):
    from harness import publish_results

    assets = [
        {"name": "benchmark-cycle-1-manifest", "expired": False},
        {"name": "benchmark-inputs-1", "expired": False},
    ]
    monkeypatch.setattr(
        publish_results, "github", lambda *_: b"\n".join(json.dumps(a).encode() for a in assets)
    )
    with pytest.raises(ValueError, match="No usable evidence"):
        publish_results.evidence_artifacts(REPO, "70", 2)
    checkpoint = {"name": "benchmark-cycle-2-launch-1", "expired": False}
    assets.append(checkpoint)
    assert publish_results.evidence_artifacts(REPO, "70", 2) == [checkpoint]
    checkpoint["expired"] = True
    with pytest.raises(ValueError, match="expire"):
        publish_results.evidence_artifacts(REPO, "70", 2)


def test_resolves_exact_release_tag_through_nested_annotated_tags(monkeypatch):
    def gh(*args):
        if args[:2] == ("api", "graphql"):
            assert "value=refs/tags/benchmark-128-2" in args
            return json.dumps({"target": {"__typename": "Tag", "oid": "a" * 40}})
        if args[1].endswith("a" * 40):
            return json.dumps({"object": {"type": "tag", "sha": "b" * 40}})
        assert args[1] == f"repos/{REPO}/git/tags/{'b' * 40}"
        return json.dumps({"object": {"type": "commit", "sha": REVISION}})

    monkeypatch.setattr(publish_results, "github", gh)
    publish_results.verify_tag_if_present(REPO, "benchmark-128-2", REVISION)
    with pytest.raises(ValueError, match="another revision"):
        publish_results.verify_tag_if_present(REPO, "benchmark-128-2", "0" * 40)
