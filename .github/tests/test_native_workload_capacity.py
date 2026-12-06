import pytest
from publication_fixture import RUN, SERVER, WINDOW, qualify_snapshot
from test_cycle_publication import publish_cycle

from harness.message_templates import LEGACY_RECIPE as MESSAGE_RECIPE
from harness.scoring import snapshot_scores

pytestmark = pytest.mark.usefixtures("synthetic_zrk_pins")


@pytest.mark.parametrize("scenario", ["webhook", "websocket"])
def test_excess_simultaneous_admissions_invalidate_native_evidence(tmp_path, monkeypatch, scenario):
    def edit(i, key, entries, prefix):
        if i != 1 or key != scenario:
            return
        start = entries[prefix + WINDOW]["window"]["start_ns"]
        path = prefix + "windows/measurement-1/"
        if key == "webhook":
            path += "measurement/"
        columns = {"admitted.tsv": {1: start}}
        if key == "webhook":
            columns["received.tsv"] = {3: start, 4: start + 1000}
        else:
            columns["send-outcomes.tsv"] = {1: start + 10}
            columns["received.tsv"] = {1: start + 1000}
        for name, changes in columns.items():
            lines = []
            for line in entries[path + name].decode().splitlines():
                fields = line.split("\t")
                for index, value in changes.items():
                    fields[index] = str(value)
                lines.append("\t".join(fields))
            entries[path + name] = ("\n".join(lines) + "\n").encode()

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    assert not snapshot["scenarios"][scenario]["adapters"][SERVER]["eligible_windows"]
    qualify_snapshot(snapshot)
    assert not snapshot_scores(snapshot)


@pytest.mark.parametrize("change", ["underreported_wire", "misplaced_drain", "wrong_size_band"])
def test_native_download_bytes_and_completions_must_match_seeded_files(
    tmp_path, monkeypatch, change
):
    def edit(i, key, entries, prefix):
        if i != 1 or key != "download":
            return
        path = prefix + "windows/measurement-1/"
        if change == "underreported_wire":
            entries[prefix + WINDOW]["http_message_bytes"]["download"] = 3000
            entries[path + "zrk.json"]["closed_window"]["measured_response_bytes"] = 3000
        elif change == "misplaced_drain":
            entries[path + "worker-1.drain.tsv"] = b"0\t0\n"
        else:
            worker = path + "worker-1.window.tsv"
            entries[worker] = entries[worker].replace(b"measured\t1\t", b"measured\t4\t", 1)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    assert not snapshot["scenarios"]["download"]["adapters"][SERVER]["eligible_windows"]


def test_published_message_workloads_identify_the_recipe_used_for_replay(tmp_path, monkeypatch):
    monkeypatch.setitem(RUN, "target_contract_version", 4)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=4)
    for key in ("webhook", "websocket"):
        scenario = snapshot["scenarios"][key]
        assert scenario["load_profile"]["fixture_recipe"] == MESSAGE_RECIPE
        assert scenario["adapters"][SERVER]["eligible_windows"]


@pytest.mark.parametrize("body_only", [False, True])
def test_understated_json_bytes_leave_no_scored_window(tmp_path, monkeypatch, body_only):
    def edit(i, key, entries, prefix):
        if i == 1 and key == "json":
            path = prefix + "windows/measurement-1/"
            transport = entries[path + "zrk.json"]["closed_window"]
            # The fixture includes exactly 100 framing bytes per admission.
            value = (
                transport["admitted_request_bytes"] - 100 * transport["issued"]
                if body_only
                else 2000
            )
            transport["admitted_request_bytes"] = value
            entries[prefix + WINDOW]["http_message_bytes"]["upload"] = value

    monkeypatch.setitem(RUN, "target_contract_version", 5)
    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, contract=5)
    assert not snapshot["scenarios"]["json"]["adapters"][SERVER]["eligible_windows"]
    assert snapshot["scenarios"]["webhook"]["adapters"][SERVER]["eligible_windows"]


def test_window_fully_occupied_at_cutoff_and_underdriven_webhook_lanes(tmp_path):
    from harness.peak_messages import webhook_client_load

    start, cutoff, drained = 0, 10_000_000_000, 11_000_000_000
    (tmp_path / "lanes.tsv").write_text(f"0\t0\t{drained}\n1\t0\t{drained}\n")
    admissions = {f"{lane:04x}{0:012x}": 0 for lane in (0, 1)}
    terminals = {id_: (drained, "correct", 100) for id_ in admissions}

    def replay():
        return webhook_client_load(tmp_path, admissions, terminals, start, cutoff, drained, 2)

    assert replay()["qualified"]
    id_ = next(iter(admissions))
    terminals[id_] = (20_000, "correct", 100)
    assert replay()["max_idle_gap_ns"] == cutoff - 20_000
    assert not replay()["qualified"]
    del admissions[id_]
    assert replay()["active"] == 1
    assert not replay()["qualified"]


def test_json_admitted_bytes_match_serialized_corpus_across_wraps(tmp_path):
    from harness.corpus import CORPUS_FILE
    from harness.http_templates import admitted_json_bytes, json_templates

    seed = "ac" * 16
    fixtures = tmp_path / "pool"
    json_templates(fixtures, seed)
    sizes = [len(row.split(b"\t")[0]) for row in (fixtures / CORPUS_FILE).read_bytes().splitlines()]
    issued = [0, 3, 128, 257, 99]
    expected = sum(
        sizes[(8 * lane + i) % len(sizes)]
        for lane, count in enumerate(issued)
        for i in range(count)
    )
    assert admitted_json_bytes(seed, issued) == expected


@pytest.mark.parametrize(
    "change", ["silent_lane", "worker_without_admissions", "request_bytes", "response_bytes"]
)
def test_claimed_health_capacity_requires_participation_and_framing(tmp_path, monkeypatch, change):
    def edit(i, key, entries, prefix):
        if i != 2 or key != "health":
            return
        path = prefix + "windows/probe-1/"
        transport = entries[path + "zrk.json"]["closed_window"]
        arm = entries[path + "window.json"]
        if change == "silent_lane":
            counts = transport["issued_by_connection"]
            counts[0] += counts[2]
            counts[2] = 0
        elif change == "worker_without_admissions":
            counts = transport["issued_by_connection"]
            counts[0] += counts[1] - 1
            counts[1] = 1
        elif change == "request_bytes":
            arm["http_message_bytes"]["upload"] = transport["admitted_request_bytes"] = (
                len(b"GET / HTTP/1.1\r\nHost:x\r\nAccept-Encoding:identity\r\n\r\n")
                * transport["issued"]
            )
        else:
            arm["http_message_bytes"]["download"] = transport["measured_response_bytes"] = (
                len(b"HTTP/1.1 200 \r\nContent-Type:a/b\r\nCache-Control:no-store\r\n\r\nok\n")
                * transport["issued"]
            )

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, contract=6)
    health = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert not health["eligible_windows"]
    expected = {
        "silent_lane": "inactive_http_connection",
        "worker_without_admissions": "worker_admissions_mismatch",
        "request_bytes": "request_framing_missing",
        "response_bytes": "response_framing_missing",
    }
    assert health["launches"][1]["status"] == expected[change]
    assert health["launches"][1]["window_failure"] == {"window": "probe-1", "reason": expected[change]}
    assert health["windows"][1]["verdict"] == "pass"
    assert health["windows"][1]["concurrency_probe"]["verdict"] == expected[change]
    assert health["qualification"]["probe_ratio"] is None
    assert snapshot["scenarios"]["json"]["adapters"][SERVER]["eligible_windows"]


@pytest.mark.parametrize("scenario", ["health", "json", "catalog", "upload", "download"])
def test_http_request_floor_matches_serialized_workload(scenario):
    from harness.http_templates import json_body_sizes, upload_templates
    from harness.peak_http import verify_request_bytes

    seed = "ca" * 16
    queries = ["/catalog?category=cat-a&page=1&size=10", "/catalog?size=9&page=2&category=cat-b"]
    headers = (
        b"Host: x\r\nUser-Agent: zrk\r\nConnection: keep-alive\r\nAccept-Encoding: identity\r\n"
    )
    total = 0
    for index in range(2):
        body = b""
        fields = headers
        method = "GET"
        if scenario == "upload":
            template = upload_templates(seed)[index]
            method, path, body, media = "POST", "/uploads", template.body, template.media
        elif scenario == "json":
            method, path, media = "POST", "/events", "application/json"
            body = bytes(json_body_sizes(seed)[index])
        elif scenario == "download":
            path = "/files/dl-01234567890123456789.bin"
        elif scenario == "health":
            path = "/health"
        else:
            path = queries[index]
        if body:
            fields += f"Content-Type: {media}\r\nContent-Length: {len(body)}\r\n".encode()
        total += len(f"{method} {path} HTTP/1.1\r\n".encode() + fields + b"\r\n" + body)
    verify_request_bytes(scenario, [2], total, seed=seed, queries=queries)
    with pytest.raises(ValueError, match="admitted HTTP request bytes"):
        verify_request_bytes(scenario, [2], total - 1, seed=seed, queries=queries)


def test_historical_json_and_download_keep_their_contract_framing(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if i != 1 or key not in {"json", "download"}:
            return
        path = prefix + "windows/measurement-1/"
        transport = entries[path + "zrk.json"]["closed_window"]
        wire = entries[path + "window.json"]["http_message_bytes"]
        if key == "json":
            count = transport["issued"]
            transport["admitted_request_bytes"] -= count * (100 - len(b"GET / HTTP/1.1\r\n\r\n"))
            wire["upload"] = transport["admitted_request_bytes"]
        else:
            count = transport["measured"]["responses"]
            wire["download"] = transport["measured_response_bytes"] = (
                transport["measured_response_body_bytes"] + count
            )

    monkeypatch.setitem(RUN, "target_contract_version", 5)
    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, contract=5)
    for key in ("json", "download"):
        assert snapshot["scenarios"][key]["adapters"][SERVER]["eligible_windows"]


@pytest.mark.parametrize(
    ("scenario", "media", "size"),
    [
        ("health", "text/plain;charset=utf-8", 3),
        ("catalog", "application/json", 100),
        ("json", "application/json", 100),
        ("upload", "application/json", 100),
        ("download", "application/octet-stream", 5000),
    ],
)
def test_response_floor_includes_all_required_headers(scenario, media, size):
    from harness.http_window import verify_response_bytes

    fields = f"Content-Type:{media}\r\nCache-Control:no-store\r\n"
    digits = 0
    if scenario == "download":
        fields += f"Content-Length:{size}\r\n"
        digits = len(str(size))
    wire = len(f"HTTP/1.1 200 \r\n{fields}\r\n") + size
    transport = {
        "drain": {"responses": 1},
        "drain_response_body_bytes": size,
        "drain_response_bytes": wire,
    }
    verify_response_bytes(transport, "drain", size, 1, scenario, length_digits=digits)
    transport["drain_response_bytes"] -= 1
    with pytest.raises(ValueError, match="HTTP message bytes"):
        verify_response_bytes(transport, "drain", size, 1, scenario, length_digits=digits)


def test_sender_requires_activity_until_cutoff(tmp_path):
    from harness.peak_messages import websocket_sender_load

    cutoff = 10_000_000_000
    trace = tmp_path / "sender-loop.tsv"
    trace.write_text(f"cutoff\t4000\t{cutoff}\n")
    issued = {"a": 0}
    outcomes = {"a": (4000, "sent")}
    writes = {"a": 20}

    def replay(ack, depth):
        return websocket_sender_load(
            tmp_path, issued, outcomes, writes, {"a": ack}, (0, cutoff, cutoff + 10**9), depth
        )

    assert not replay(4000, 1)["qualified"]
    assert replay(cutoff + 1, 1)["qualified"]
    assert not replay(cutoff + 1, 2)["qualified"]
    trace.write_text("exhausted\t20\t4000\n")
    assert not replay(cutoff + 1, 1)["qualified"]


def test_publisher_requires_websocket_sender_and_receipts_through_cutoff(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if i != 2 or key != "websocket":
            return
        path = prefix + "windows/probe-1/"
        start = entries[path + "window.json"]["window"]["start_ns"]
        for file, indexes in (
            ("admitted.tsv", (1,)),
            ("send-outcomes.tsv", (1, 3)),
            ("received.tsv", (1,)),
        ):
            rows = []
            for line in entries[path + file].decode().splitlines():
                fields = line.split("\t")
                for index in indexes:
                    fields[index] = str(start + (int(fields[index]) - start) // 1_000_000)
                rows.append("\t".join(fields))
            entries[path + file] = ("\n".join(rows) + "\n").encode()

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, contract=6)
    result = snapshot["scenarios"]["websocket"]["adapters"][SERVER]
    assert not result["eligible_windows"]
    assert result["launches"][1]["status"] == "insufficient_client_load"
    assert snapshot["scenarios"]["health"]["adapters"][SERVER]["eligible_windows"]


def test_json_receipts_must_fit_the_required_fields(tmp_path, monkeypatch):
    def edit(number, scenario, entries, prefix):
        if number == 1 and scenario == "json":
            path = prefix + "windows/measurement-1/"
            for worker in (1, 2):
                key = path + f"worker-{worker}.window.tsv"
                fields = entries[key].split(b"\t")
                fields[5] = fields[6] = str(int(fields[2]) * 3).encode()
                entries[key] = b"\t".join(fields)
            native = entries[path + "zrk.json"]["closed_window"]
            native["measured_response_body_bytes"] = native["measured"]["responses"] * 3

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, contract=6)
    result = snapshot["scenarios"]["json"]["adapters"][SERVER]
    assert result["launches"][0]["status"] == "response_body_mismatch"
    assert not result["eligible_windows"]
