import pytest
from publication_fixture import RUN, SERVER, WINDOW, qualify_snapshot
from test_cycle_publication import publish_cycle

from harness.message_templates import RECIPE as MESSAGE_RECIPE
from harness.message_templates import WEBSOCKET_RECIPE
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
    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=4)
    for key in ("webhook", "websocket"):
        scenario = snapshot["scenarios"][key]
        assert scenario["load_profile"]["fixture_recipe"] == (
            WEBSOCKET_RECIPE if key == "websocket" else MESSAGE_RECIPE
        )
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

    monkeypatch.setitem(RUN, "target_contract_version", 6)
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


def test_webhook_warmup_terminals_account_for_bytes_inside_the_measured_window(tmp_path):
    from harness.peak_messages import webhook_carry_in
    from harness.window_quality import http_transfer_bytes

    start, cutoff, drained = 100, 200, 300
    ids = [f"{lane:04x}{1 << 47:012x}" for lane in (0, 1)]
    rows = f"{ids[0]}\t90\t125\t21\t13\n{ids[1]}\t95\t250\t31\t17\n"
    evidence = tmp_path / "warmup-terminals.tsv"
    evidence.write_text(rows)

    lanes, traffic = webhook_carry_in(tmp_path, start, cutoff, drained)
    assert lanes == {0: 125, 1: 250}
    assert traffic == http_transfer_bytes(1, 21, 1, 13)

    evidence.write_text(rows + f"{ids[0]}\t90\t126\t21\t13\n")
    with pytest.raises(ValueError, match="crossing the measurement marker"):
        webhook_carry_in(tmp_path, start, cutoff, drained)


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
        path = prefix + "windows/measurement-1/"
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
        "silent_lane": "http_occupancy_mismatch",
        "worker_without_admissions": "worker_admissions_mismatch",
        "request_bytes": "request_framing_missing",
        "response_bytes": "response_framing_missing",
    }
    assert health["launches"][1]["status"] == expected[change]
    assert health["launches"][1]["window_failure"] == {
        "window": "measurement-1",
        "reason": expected[change],
    }
    assert health["windows"][1]["verdict"] == expected[change]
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


def test_warmup_publish_holds_its_slot_at_the_measurement_marker(tmp_path):
    from harness.peak_messages import websocket_sender_load

    start, cutoff, drain = 0, 10_000_000_000, 11_000_000_000
    ready = 335_000_000
    args = (
        tmp_path,
        {"measured": ready},
        {"measured": (ready + 10, "sent")},
        {"measured": ready},
        {"measured": cutoff + 1},
        (start, cutoff, drain),
        1,
    )
    terminal = ("cutoff", ready + 10, cutoff)
    assert websocket_sender_load(*args, terminal=terminal)["max_idle_gap_ns"] == ready
    replay = websocket_sender_load(*args, terminal=terminal, carry_in=(ready,))
    assert replay["max_idle_gap_ns"] == 0
    assert replay["qualified"]


def test_publisher_requires_websocket_sender_and_receipts_through_cutoff(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if i != 2 or key != "websocket":
            return
        path = prefix + "windows/measurement-1/"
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
        writes = entries[path + "send-outcomes.tsv"].splitlines()
        sample = entries[path + "sender.tsv"].decode().split()
        sample[5] = str(sum(int(row.split()[1]) - int(row.split()[3]) for row in writes))
        entries[path + "sender.tsv"] = ("\t".join(sample) + "\n").encode()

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


def test_http_occupancy_requires_each_lane_through_cutoff_with_exact_limits():
    from harness.client_load import IdleLimits
    from harness.http_window import http_client_load

    duration = 2_500_000_000
    limits = IdleLimits()
    busy = {"idle_ns": 0, "longest_gap_ns": 0, "through_cutoff": True}
    lane = {**busy, "idle_ns": duration // 5, "longest_gap_ns": 250_000_000}
    report = {
        "schema": 4,
        "issued_by_connection": [3, 1000],
        "start_ns": 9,
        "cutoff_ns": 9 + duration,
        "occupancy_by_connection": [lane, busy],
    }
    assert http_client_load(report, limits)["qualified"]
    for field in ("idle_ns", "longest_gap_ns"):
        lane[field] += 1
        assert not http_client_load(report, limits)["qualified"]
        lane[field] -= 1
    lane["through_cutoff"] = False
    assert not http_client_load(report, limits)["qualified"]
    report["issued_by_connection"][0] = 0
    with pytest.raises(ValueError, match="Inactive"):
        http_client_load(report, limits)


def test_websocket_replay_measures_continuous_and_accumulated_sender_idle(tmp_path):
    from harness.client_load import IdleLimits
    from harness.peak_messages import websocket_sender_load

    # Ten independent writes with ACKs arriving during writes. A 20ms refill gap
    # per iteration is exactly 20% of the window, even with depth greater than one.
    interval = 100_000_000
    cutoff = 10 * interval
    timeline = (0, cutoff, cutoff + interval)
    issued = {n: n * interval + interval // 10 for n in range(10)}
    writes = {n: at + interval // 10 for n, at in issued.items()}
    outcomes = {n: ((n + 1) * interval, "sent") for n in issued}
    acks = {n: begin + 1 for n, begin in writes.items()}
    (tmp_path / "sender-loop.tsv").write_text(f"cutoff\t{cutoff}\t{cutoff}\n")

    def replay(limits=IdleLimits()):
        return websocket_sender_load(tmp_path, issued, outcomes, writes, acks, timeline, 2, limits)

    eligible = replay()
    assert eligible["qualified"]
    assert eligible["max_idle_share"] == 0.2
    assert eligible["max_idle_gap_ns"] == 20_000_000
    writes[0] += 1
    acks[0] += 1
    assert not replay()["qualified"]
    assert not replay(IdleLimits(21, 20_000_000))["qualified"]
    writes[0] -= 1
    # The last write crosses cutoff and blocks the sole writer until drain.
    outcomes[9] = (cutoff + 1, "sent")
    (tmp_path / "sender-loop.tsv").write_text(f"cutoff\t{cutoff + 1}\t{cutoff + 1}\n")
    assert replay()["qualified"]


@pytest.mark.parametrize(
    ("scenario", "file", "expected"),
    [
        ("download", "zrk.json", "http_occupancy_mismatch"),
        ("json", "zrk.json", "missing_http_occupancy"),
        ("webhook", "measurement/signatures.tsv", "webhook_signature_mismatch"),
        ("websocket", "sender.tsv", "websocket_write_wait_mismatch"),
    ],
)
def test_current_publisher_replays_occupancy_and_webhook_signatures(
    tmp_path, monkeypatch, scenario, file, expected
):
    def edit(i, key, entries, prefix):
        if i != 2 or key != scenario:
            return
        path = prefix + "windows/measurement-1/" + file
        if key == "download":
            # Other lanes and the optimistic summary still claim full participation.
            lane = entries[path]["closed_window"]["occupancy_by_connection"][0]
            lane.update(idle_ns=250_000_001, longest_gap_ns=250_000_001)
        elif key == "json":
            del entries[path]["closed_window"]["occupancy_by_connection"]
        elif key == "websocket":
            sample = entries[path].decode().split()
            sample[5] = "0"
            entries[path] = ("\t".join(sample) + "\n").encode()
        else:
            body = entries[path].decode().splitlines()
            first_lane = body[0].split("\t")[0]
            body[0] = first_lane + "\t" + "0" * 64
            entries[path] = ("\n".join(body) + "\n").encode()

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, contract=6)
    adapter = snapshot["scenarios"][scenario]["adapters"][SERVER]
    assert adapter["launches"][1]["status"] == expected
    assert not adapter["eligible_windows"]
    assert snapshot["scenarios"]["health"]["adapters"][SERVER]["eligible_windows"]


@pytest.mark.parametrize("peer", ["publisher", "subscriber"])
@pytest.mark.parametrize("when", [99, 101])
def test_websocket_frame_cannot_precede_its_write_in_measurement_or_drain(tmp_path, peer, when):
    import base64
    import json

    from harness.peak_messages import receive_room_frames

    fixture = {"room": "r", "id": "p", "payload": "event"}
    rooms = {"r": ["subscriber"]}
    frame = (
        {"type": "published", "id": "p", "recipients": 1}
        if peer == "publisher"
        else {**fixture, "type": "message"}
    )
    raw = base64.b64encode(json.dumps(frame).encode()).decode()
    (tmp_path / "received.tsv").write_text(f"{peer}\t{when}\t{raw}\n")
    acks, deliveries, discrepancies, _, _ = receive_room_frames(
        tmp_path,
        (0, 100, 200),
        {"p": 70},
        rooms,
        {"p": fixture},
        {("p", "subscriber"): 70},
        writes={"p": when + 1},
    )
    assert not acks
    assert not deliveries
    assert discrepancies == {"frame_before_write": 1}


def test_websocket_replay_accounts_for_warmup_frames_without_measuring_them(tmp_path):
    import base64
    import json

    from harness.peak_messages import receive_room_frames, websocket_frame_bytes

    id_ = f"0000{1 << 47:012x}"
    (tmp_path / "traffic-warmup.tsv").touch()
    admissions = tmp_path / "warmup-admitted.tsv"
    admissions.write_text(f"{id_}\t90\n")
    ack = json.dumps({"type": "published", "id": id_, "recipients": 1}).encode()
    delivery = json.dumps({"type": "message", "id": id_, "room": "r", "payload": "event"}).encode()
    replies = [(89, "publisher-0", ack), (130, "publisher-0", ack), (140, "a", delivery)]
    (tmp_path / "received.tsv").write_text(
        "".join(
            f"{peer}\t{at}\t{base64.b64encode(frame).decode()}\n" for at, peer, frame in replies
        )
    )
    acks, deliveries, discrepancies, transferred, carry = receive_room_frames(
        tmp_path,
        (100, 200, 300),
        {},
        {"r": ["a"]},
        {},
        {},
        parallel=True,
    )
    assert not acks
    assert not deliveries
    assert discrepancies == {"frame_before_warmup_admission": 1}
    assert transferred == sum(
        websocket_frame_bytes(len(frame), masked=False) for frame in (ack, delivery)
    )
    assert carry == {id_: 140}

    admissions.write_text(f"{id_}\t100\n")
    with pytest.raises(ValueError, match="Invalid WebSocket warm-up admission"):
        receive_room_frames(tmp_path, (100, 200, 300), {}, {"r": ["a"]}, {}, {}, parallel=True)


@pytest.mark.parametrize("bucket", [100_000, 1])
def test_http_latency_must_fit_the_worker_connection_time(tmp_path, monkeypatch, bucket):
    def edit(i, key, entries, prefix):
        if i != 2 or key != "health":
            return
        path = prefix + "windows/measurement-1/"
        total = 0
        for worker in (1, 2):
            name = path + f"worker-{worker}.window.tsv"
            rows = entries[name].decode().splitlines()
            raw = rows[0].split("\t")
            total += int(raw[2])
            raw[7] = f"{bucket}={raw[2]}"
            entries[name] = ("\t".join(raw) + "\n" + "\n".join(rows[1:]) + "\n").encode()
        arm = entries[path + "window.json"]
        arm["groups"]["measured"].update(
            latency_histogram_us=[[bucket * 10, total]], p95_ms=bucket / 100
        )
        arm["p95_ms"] = bucket / 100

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=6, edit=edit)
    health = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert health["launches"][1]["status"] == "http_connection_time_mismatch"
    assert not health["eligible_windows"]


def test_deferred_latency_cannot_move_busy_time_between_lanes(tmp_path):
    from harness.http_window import TrafficEvidenceError, keyed_receipts

    transport = {
        "schema": 4,
        "cutoff_ns": 10_000,
        "start_ns": 0,
        "drain_end_ns": 11_000,
        "issued_by_connection": [1, 1],
        "occupancy_by_connection": [{"idle_ns": 100}, {"idle_ns": 900}],
    }
    receipts = tmp_path / "worker-1.receipts"
    limits = {"measured": 10_000, "drain": 11_000}

    def check():
        return list(
            keyed_receipts(
                tmp_path, 1, 1, [1, 1], {"measured": 1, "drain": 1}, limits, transport=transport
            )
        )

    receipts.write_bytes(b"0\t0\tmeasured\t9900\tx\x001\t0\tdrain\t9200\tx\0")
    assert len(check()) == 2
    receipts.write_bytes(b"0\t0\tmeasured\t9200\tx\x001\t0\tdrain\t9900\tx\0")
    with pytest.raises(TrafficEvidenceError, match="occupied connection time"):
        check()


def test_each_workload_freezes_both_idle_limits_into_qualified_board_identity(
    tmp_path, monkeypatch
):
    from harness.scoring import comparison_identity

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    monkeypatch.setitem(RUN, "outcomes", {"measurement": "success", "cleanup": "success"})
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=6, manifest=True)
    qualify_snapshot(snapshot)
    policy = snapshot["scoring"]
    policy["qualification"]["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"]["control"][
        "wheelhouse_sha256"
    ]
    original = comparison_identity(snapshot, policy)
    assert original
    frozen = policy["qualification"]["load_profiles"]["websocket"]
    recorded = snapshot["scenarios"]["websocket"]["load_profile"]
    for field in ("max_client_idle_percent", "max_client_idle_gap_ns"):
        frozen[field] += 1
        assert comparison_identity(snapshot, policy) is None
        recorded[field] += 1
        updated = comparison_identity(snapshot, policy)
        assert updated
        assert updated != original
        original = updated


@pytest.mark.parametrize("feasible", [False, True])
def test_each_serial_http_connection_must_fit_its_occupied_time(tmp_path, monkeypatch, feasible):
    from publication_fixture import time_http_fixture

    def edit(i, key, entries, prefix):
        if not i or key != "health":
            return
        path = prefix + "windows/measurement-1/"
        assigned = [200, 200, 300, 300] if feasible else [499, 499, 1, 1]
        entries[path + "zrk.json"]["closed_window"]["issued_by_connection"] = assigned
        if feasible:
            files = {k[len(path) :]: v for k, v in entries.items() if k.startswith(path)}
            time_http_fixture(files, files["window.json"], key, 0, assigned)
            entries.update({path + k: v for k, v in files.items()})

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    monkeypatch.setitem(RUN, "outcomes", {"measurement": "success", "cleanup": "success"})
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=6, manifest=True, edit=edit)
    health = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert health["eligible_windows"] is feasible
    qualify_snapshot(snapshot)
    snapshot["scoring"]["qualification"]["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"][
        "control"
    ]["wheelhouse_sha256"]
    assert bool(snapshot_scores(snapshot)) is feasible
    if not feasible:
        assert health["launches"][0]["status"] == "http_connection_time_mismatch"


@pytest.mark.parametrize("change", ["start_clock", "end_clock", "ticks", "malformed_marker"])
def test_boundary_sample_must_match_exchange_and_journal(tmp_path, monkeypatch, change):
    side = "end" if change == "end_clock" else "start"

    def edit(i, key, entries, prefix):
        if i != 2 or key != "health":
            return
        sample = entries[prefix + "windows/measurement-1/window.json"][
            "target_after" if side == "end" else "target_before"
        ]
        if change == "malformed_marker":
            import json

            from publication_fixture import packed, unpack

            target = unpack(entries["remote-target.tar.gz"])
            name = "target/target-resources.ndjson"
            rows = [json.loads(line) for line in target[name].splitlines()]
            (marker,) = [
                r
                for r in rows
                if r.get("kind") == "phase"
                and sample["resource_read_started_ns"]
                <= r["clock"]["monotonic_ns"]
                <= sample["monotonic_ns"]
            ]
            marker["values"]["host_cpu_ticks"] = ["invalid"]
            target[name] = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
            entries["remote-target.tar.gz"] = packed(target)
        elif change == "ticks":
            sample["host_cpu_ticks"]["cpu0"][0] += 1
        else:
            for field in ("monotonic_ns", "monotonic_after_ns", "resource_read_started_ns"):
                sample[field] += 700_000_000

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=6, edit=edit)
    health = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert health["launches"][1]["window_failure"] == {
        "window": "measurement-1",
        "reason": f"target_{side}_sample_mismatch",
    }
    assert not health["eligible_windows"]
    assert health["windows"][1]["target_steal_bounds"] is None


@pytest.mark.parametrize("shifted", [False, True])
def test_measurement_cannot_hide_steal_by_substituting_a_later_sample(
    tmp_path, monkeypatch, shifted
):
    import json

    from publication_fixture import packed, unpack

    from harness.resource_timeline import JournalCpuTicks

    def edit(i, key, entries, prefix):
        if i != 2 or key != "health":
            return
        probe = entries[prefix + "windows/measurement-1/window.json"]
        start = probe["window"]["start_ns"]
        target = unpack(entries["remote-target.tar.gz"])
        name = "target/target-resources.ndjson"
        rows = []
        compact = JournalCpuTicks([0, 1])

        def with_steal(counters):
            cpu = counters["cpu0"]
            stolen = min(60, max(0, cpu[0] - start // 10_000_000))
            cpu[0] -= stolen
            cpu[7] += stolen

        for line in target[name].splitlines():
            row = json.loads(line)
            # The first and last interior readings are nine seconds apart.
            if row["clock"]["monotonic_ns"] - start in (250_000_000, 9_750_000_000):
                continue
            values = row["values"]
            counters = values.pop("host_cpu_ticks")
            with_steal(counters)
            values["allocated_cpu_ticks"] = compact.encode(counters)
            rows.append(json.dumps(row).encode() + b"\n")
        target[name] = b"".join(rows)
        entries["remote-target.tar.gz"] = packed(target)
        for path, window in entries.items():
            if path.endswith("/window.json"):
                for side in ("target_before", "target_after"):
                    with_steal(window[side]["host_cpu_ticks"])
        if shifted:
            before = probe["target_before"]
            for field in (
                "monotonic_ns",
                "monotonic_after_ns",
                "resource_read_started_ns",
                "utc_ns",
            ):
                before[field] += 700_000_000
            before["host_cpu_ticks"]["cpu0"][0] += 10
            before["host_cpu_ticks"]["cpu0"][7] += 60
            before["host_cpu_ticks"]["cpu1"][0] += 70

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=6, edit=edit)
    health = snapshot["scenarios"]["health"]["adapters"][SERVER]
    window = health["windows"][1]
    if shifted:
        assert window["verdict"] == "target_start_sample_mismatch"
        assert window["target_steal_bounds"] is None
    else:
        assert window["target_steal_bounds"]["upper"] == pytest.approx(60 / 900)
    assert health["eligible_windows"] is not shifted


def test_single_response_must_match_an_observed_histogram_bucket():
    from collections import Counter

    from harness.http_window import TrafficEvidenceError, Verification
    from harness.receipt_replay import verify_connection_times

    transport = {
        "start_ns": 0,
        "cutoff_ns": 10_000_000_000,
        "drain_end_ns": 11_000_000_000,
        "issued_by_connection": [1, 1],
        "occupancy_by_connection": [{"idle_ns": 200_000_000}] * 2,
    }
    evidence = {
        ("measured", 0): Verification(correct=2, latency=Counter({970000: 1, 990000: 1})),
        ("drain", 0): Verification(),
    }
    with pytest.raises(TrafficEvidenceError, match="occupied time"):
        verify_connection_times(evidence, transport, 1, 1, None)
    transport["occupancy_by_connection"] = [{"idle_ns": 300_000_000}, {"idle_ns": 100_000_000}]
    verify_connection_times(evidence, transport, 1, 1, None)
