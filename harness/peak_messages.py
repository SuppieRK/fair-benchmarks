"""Reconcile continuous signed webhook and WebSocket traffic."""

import base64
import hashlib
import heapq
import json
from collections import Counter

from harness.client_load import IdleLimits
from harness.corpus import CORPUS_FILE, iter_rows, read_rows
from harness.http import assert_json, unique_object
from harness.http_window import TrafficEvidenceError
from harness.measure import latency
from harness.message_templates import (
    RECIPE,
    RECIPE_FILE,
    WEBSOCKET_RECIPE,
    lane_suffix,
    message_lane,
    observed_rows,
    publisher_depths,
)
from harness.window_quality import http_transfer_bytes


def signing_key(seed):
    return hashlib.sha256(f"reliable-benchmarks:webhook:{seed}".encode()).digest()


def message_traffic_warmup(raw, start_ns, seconds, lanes):
    started, admissions, responses, failures = map(int, raw.split())
    if (
        started < 0
        or start_ns - started != seconds * 10**9
        or not 0 <= lanes <= admissions
        or not 0 <= responses <= admissions
        or failures < 0
    ):
        raise TrafficEvidenceError("traffic_warmup_invalid", "Invalid live message warm-up")
    return {
        "start_ns": started,
        "admissions": admissions,
        "responses": responses,
        "connect_failures": failures,
        "connections": lanes,
    }


def latency_distribution(values):
    return {
        "latency_ms": latency(values) if values else {},
        "histogram_ms": sorted(Counter(values).items()),
    }


def measured_group(values, planned):
    return {"planned": planned, "correct": len(values), **latency_distribution(values)}


RECEIVED = "received.tsv"
SENDER_JOURNAL = "sender.tsv"
TRAFFIC_WARMUP = "traffic-warmup.tsv"
WEBHOOK_COUNTS = (
    "issued",
    "correct",
    "incorrect",
    "terminal_failures",
    "outstanding_at_cutoff",
    "late_correct",
    "late_incorrect",
    "late_terminal_failures",
    "unresolved_after_drain",
)
WEBHOOK_CLASSES = {"200": "valid", "403": "invalid"}


def peak_pending(admissions, completions):
    """Replay occupied slots; a terminal at a timestamp frees its slot for reuse."""
    pending = []
    peak = 0
    intervals = ((at, completions.get(id_, float("inf"))) for id_, at in admissions.items())
    for at, until in sorted(intervals):
        while pending and pending[0] <= at:
            heapq.heappop(pending)
        heapq.heappush(pending, until)
        peak = max(peak, len(pending))
    return peak


def webhook_result(status, body, ok, expected):
    if status == "-":
        return "terminal_failures", 0
    try:
        raw = base64.b64decode(body, validate=True)
    except ValueError:
        return "incorrect", 0
    if ok != "true" or status != expected[0]:
        return "incorrect", len(raw)
    try:
        assert_json(raw, expected[1])
    except AssertionError, ValueError:
        return "incorrect", len(raw)
    return "correct", len(raw)


def webhook_terminals(directory, expected, admitted, drained, require_headers):
    terminals = {}
    seen_terminals = set()
    unexpected = duplicate = 0
    for id_, status, body, when, completed, _, ok, *headers in iter_rows(directory / RECEIVED):
        # Counts of all/valid Content-Type, all/valid Cache-Control, and all Content-Encoding.
        if (require_headers or headers) and headers != ["1,1,1,1,0"]:
            ok = "false"
        completed = int(completed)
        if id_ not in admitted:
            unexpected += 1
        elif int(when) != admitted[id_] or not admitted[id_] <= completed <= drained:
            raise ValueError(f"Unreconciled webhook terminal timestamp {id_}")
        elif id_ in seen_terminals:
            terminals.pop(id_, None)
            duplicate += 1
        else:
            seen_terminals.add(id_)
            result, size = webhook_result(status, body, ok, expected[id_])
            terminals[id_] = (completed, result, size)
    return terminals, unexpected, duplicate


def webhook_counts(expected, admitted, terminals, cutoff):
    planned = Counter(status for status, _ in expected.values())
    counts = {code: Counter(dict.fromkeys(WEBHOOK_COUNTS, 0)) for code in WEBHOOK_CLASSES}
    latencies = {code: [] for code in WEBHOOK_CLASSES}
    for id_, admitted_at in admitted.items():
        code, _ = expected[id_]
        group = counts[code]
        group["issued"] += 1
        if id_ not in terminals:
            group["outstanding_at_cutoff"] += 1
            group["unresolved_after_drain"] += 1
            continue
        completed, result, _ = terminals[id_]
        if completed >= cutoff:
            group["outstanding_at_cutoff"] += 1
            group[f"late_{result}"] += 1
        else:
            group[result] += 1
            if result == "correct":
                latencies[code].append(round((completed - admitted_at) / 1e6, 3))

    totals = {metric: sum(group[metric] for group in counts.values()) for metric in WEBHOOK_COUNTS}
    groups = {
        label: {**measured_group(latencies[code], planned[code]), **counts[code]}
        for code, label in WEBHOOK_CLASSES.items()
    }
    pooled = [value for readings in latencies.values() for value in readings]
    return totals, groups, latency(pooled)["p95"] if pooled else None


def verify_webhook_slots(admitted, terminals, start, drained):
    last_terminal = {}
    for id_, at in admitted.items():
        lane = id_[-16:-12]
        if at < last_terminal.get(lane, start):
            raise ValueError("Webhook client reused an occupied slot")
        last_terminal[lane] = terminals[id_][0] if id_ in terminals else drained


def webhook_carry_in(directory, start, cutoff, drained):
    last = {}
    request_bytes = response_bytes = count = 0
    path = directory / "warmup-terminals.tsv"
    if path.is_file():
        for id_, admitted, completed, sent, received in iter_rows(path):
            lane = message_lane(id_)
            admitted, completed, sent, received = map(int, (admitted, completed, sent, received))
            if (
                lane in last
                or int(id_[-12:], 16) < 1 << 47
                or not 0 <= admitted < start <= completed <= drained
                or min(sent, received) < 0
            ):
                raise ValueError("Invalid warm-up response crossing the measurement marker")
            last[lane] = completed
            if completed < cutoff:
                count += 1
                request_bytes += sent
                response_bytes += received
    return last, http_transfer_bytes(count, request_bytes, count, response_bytes)


def webhook_client_load(
    directory, admitted, terminals, start, cutoff, drained, concurrency, limits=IdleLimits()
):
    """Measure gaps in each Gatling client's closed loop on the driver's clock."""
    spans = {}
    for raw_lane, raw_enter, raw_exit in iter_rows(directory / "lanes.tsv"):
        lane, enter, exit_ns = map(int, (raw_lane, raw_enter, raw_exit))
        if lane in spans or not 0 <= lane < concurrency or not 0 <= enter <= exit_ns <= drained:
            raise ValueError("Invalid webhook client lifecycle")
        spans[lane] = (enter, exit_ns)
    last, _ = webhook_carry_in(directory, start, cutoff, drained)
    busy = Counter({lane: min(cutoff, terminal) - start for lane, terminal in last.items()})
    issued_lanes = set()
    longest = 0
    for id_, at in admitted.items():
        lane = int(id_[-16:-12], 16)
        enter, exit_ns = spans[lane]
        terminal = terminals[id_][0] if id_ in terminals else drained
        if not enter <= at <= terminal <= exit_ns:
            raise ValueError("Webhook request outside client lifecycle")
        if at < last.get(lane, start):
            raise ValueError("Webhook client reused an occupied slot")
        longest = max(longest, at - last.get(lane, start))
        issued_lanes.add(lane)
        last[lane] = terminal
        busy[lane] += min(cutoff, terminal) - at
    duration = cutoff - start
    active = spans.keys() if (directory / TRAFFIC_WARMUP).is_file() else range(concurrency)
    for lane in active:
        longest = max(longest, cutoff - last.get(lane, start))
    idle = max((duration - busy[lane] for lane in active), default=duration)
    return {
        "configured": len(active),
        "active": len(issued_lanes),
        "max_idle_gap_ns": longest,
        "max_idle_share": idle / duration,
        "qualified": bool(issued_lanes)
        and len(issued_lanes) == len(active)
        and all(exit_ns >= cutoff for _, exit_ns in spans.values())
        and limits.accepts(idle, longest, duration),
    }


def closed_webhook_report(
    directory, seconds, expected, request_sizes, require_headers, idle_limits
):
    [boundary] = read_rows(directory / "window.tsv")
    start, cutoff, drained = map(int, boundary)
    if cutoff - start != seconds * 1_000_000_000 or drained < cutoff:
        raise ValueError("Webhook driver did not retain the complete measurement interval")
    admitted = {}
    for id_, raw_time in iter_rows(directory / "admitted.tsv"):
        time = int(raw_time)
        if id_ not in expected or id_ in admitted or not start <= time < cutoff:
            raise ValueError(f"Unreconciled webhook admission {id_}")
        admitted[id_] = time
    terminals, unexpected, duplicate = webhook_terminals(
        directory, expected, admitted, drained, require_headers
    )
    client = {}
    if (directory / RECIPE_FILE).is_file():
        recipe, concurrency = (directory / RECIPE_FILE).read_text().splitlines()
        if recipe == RECIPE:
            client["client_load"] = webhook_client_load(
                directory,
                admitted,
                terminals,
                start,
                cutoff,
                drained,
                int(concurrency),
                idle_limits,
            )
        verify_webhook_slots(admitted, terminals, start, drained)

    totals, groups, pooled_p95 = webhook_counts(expected, admitted, terminals, cutoff)
    response_bytes = sum(size for completed, _, size in terminals.values() if completed < cutoff)
    traffic = http_transfer_bytes(
        len(admitted),
        sum(request_sizes[id_] for id_ in admitted),
        totals["correct"] + totals["incorrect"],
        response_bytes,
    )
    _, carry_in = webhook_carry_in(directory, start, cutoff, drained)
    traffic = {direction: traffic[direction] + carry_in[direction] for direction in traffic}
    return {
        **totals,
        **client,
        "peak_pending": peak_pending(admitted, {id_: t for id_, (t, _, _) in terminals.items()}),
        "estimated_transfer_bytes": traffic,
        "groups": groups,
        "measured_seconds": (cutoff - start) / 1e9,
        "goodput_unit": "verified_webhooks/s",
        "latency_scope": "pooled_credited_webhooks",
        "p95_ms": pooled_p95,
        "wrong": totals["incorrect"] + totals["late_incorrect"] + unexpected + duplicate,
        "incomplete_workload_mix": any(group["issued"] == 0 for group in groups.values()),
        "reported_completions": totals["correct"] + totals["incorrect"],
        "correct_completion_share": (
            totals["correct"] / totals["issued"]
            if totals["issued"] and not (unexpected or duplicate)
            else None
        ),
        "window": {"start_ns": start, "cutoff_ns": cutoff, "drain_end_ns": drained},
        "evidence_discrepancies": {
            "terminal_without_admission": unexpected,
            "duplicate_terminal": duplicate,
        },
        "errors": {
            "no_http_result": totals["terminal_failures"] + totals["late_terminal_failures"],
            "unresolved_after_drain": totals["unresolved_after_drain"],
        },
        "corpus_exhausted": totals["issued"] == len(expected),
    }


def verify_lane_signatures(directory, digests):
    verified = set()
    for raw_lane, proof in iter_rows(directory / "signatures.tsv"):
        lane = int(raw_lane)
        if lane not in digests or lane in verified or proof != digests[lane].hexdigest():
            raise TrafficEvidenceError(
                "webhook_signature_mismatch",
                "Webhook signature headers differ from the seeded admissions",
            )
        verified.add(lane)
    if verified != digests.keys():
        raise TrafficEvidenceError("webhook_signature_mismatch", "Missing webhook lane signatures")


def webhook_expectations(fixtures, digests):
    expected, request_sizes = {}, {}
    for id_, status, signature, receipt, *request in fixtures:
        if id_ in expected or status not in WEBHOOK_CLASSES:
            raise ValueError("Invalid webhook fixture IDs or signature classes")
        expected[id_] = status, json.loads(receipt)
        (body,) = request
        request_sizes[id_] = len(body.encode("utf-8"))
        if digests is not None:
            lane = int(id_[-16:-12], 16)
            digests[lane].update(f"{id_}\t{signature}\n".encode())
    return expected, request_sizes


def webhook_report(
    path,
    seconds,
    *,
    require_headers=False,
    verify_signatures=False,
    idle_limits=IdleLimits(),
):
    directory = path / "measurement"
    templated = (directory / RECIPE_FILE).is_file()
    fixtures = (
        observed_rows(directory, "webhook") if templated else iter_rows(directory / CORPUS_FILE)
    )
    digests = None
    if verify_signatures and templated:
        _, concurrency = (directory / RECIPE_FILE).read_text().splitlines()
        lanes = (
            [int(row[0]) for row in iter_rows(directory / "lanes.tsv")]
            if (directory / TRAFFIC_WARMUP).is_file()
            else range(int(concurrency))
        )
        digests = {lane: hashlib.sha256() for lane in lanes}
    expected, request_sizes = webhook_expectations(fixtures, digests)
    if digests is not None:
        verify_lane_signatures(directory, digests)
    result = closed_webhook_report(
        directory, seconds, expected, request_sizes, require_headers, idle_limits
    )
    if templated:
        result["corpus_exhausted"] = False
    return result


def room_window_counts(issued_at, received_at, cutoff, latency_scope):
    recorded = [
        round((time - issued_at[key]) / 1e6, 3)
        for key, time in received_at.items()
        if time < cutoff
    ]
    expected = len(issued_at)
    correct = len(recorded)
    return {
        **latency_distribution(recorded),
        "latency_scope": latency_scope,
        "expected": expected,
        "correct": correct,
        "correct_completion_share": correct / expected if expected else None,
        "outstanding_at_cutoff": expected - correct,
        "late_correct": len(received_at) - correct,
        "missing_after_drain": expected - len(received_at),
    }


def room_send_outcomes(path, issued):
    send_outcomes = {}
    writes = {}
    for id_, raw_time, status, *writing in iter_rows(path / "send-outcomes.tsv"):
        time = int(raw_time)
        if (
            id_ not in issued
            or id_ in send_outcomes
            or time < issued[id_]
            or status not in {"sent", "failed", "timeout"}
        ):
            raise ValueError(f"Unreconciled WebSocket send outcome {id_}")
        send_outcomes[id_] = (time, status)
        if writing:
            [begin] = writing
            writes[id_] = int(begin)
    return send_outcomes, writes


def websocket_frame_bytes(size, *, masked):
    header = 2 + (4 if masked else 0)
    if size >= 126:
        header += 2 if size <= 65_535 else 8
    return size + header


def decode_room_frame(raw):
    try:
        payload = base64.b64decode(raw, validate=True)
    except ValueError:
        return None, None
    try:
        body = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object)
    except AssertionError, ValueError, RecursionError:
        return None, len(payload)
    if not isinstance(body, dict) or any(
        isinstance(value, (dict, list)) for value in body.values()
    ):
        return None, len(payload)
    return body, len(payload)


def record_room_delivery(key, time, body, expected, wanted_deliveries, deliveries, discrepancies):
    if key not in wanted_deliveries:
        discrepancies["wrong_recipient"] += 1
        return
    if body != {**expected[key[0]], "type": "message"}:
        discrepancies["wrong_delivery"] += 1
        return
    if key in deliveries:
        discrepancies["duplicate_delivery"] += 1
    deliveries[key] = min(time, deliveries.get(key, time))


def record_room_ack(id_, time, body, recipients, acknowledgments, discrepancies):
    wanted = {"type": "published", "id": id_, "recipients": recipients}
    if type(body.get("recipients")) is not int or body != wanted:
        discrepancies["wrong_acknowledgment"] += 1
        return
    if id_ in acknowledgments:
        discrepancies["duplicate_acknowledgment"] += 1
    acknowledgments[id_] = min(time, acknowledgments.get(id_, time))


def is_publisher(peer, id_, parallel):
    return peer == (f"publisher-{message_lane(id_)}" if parallel else "publisher")


def room_frame_discrepancy(body, time, issued, writes):
    if body is None:
        return "malformed_frame"
    id_ = body.get("id")
    if not isinstance(id_, str) or id_ not in issued or time <= issued[id_]:
        return "frame_without_admission"
    if writes is not None and time < writes[id_]:
        return "frame_before_write"
    return None


def room_warmup_admissions(path, start):
    admissions = {}
    if not (path / TRAFFIC_WARMUP).is_file():
        return admissions
    for id_, raw_time in iter_rows(path / "warmup-admitted.tsv"):
        at = int(raw_time)
        if id_ in admissions or at >= start or int(id_[-12:], 16) < 1 << 47:
            raise ValueError("Invalid WebSocket warm-up admission")
        admissions[id_] = at
    return admissions


def record_warmup_frame(id_, time, start, admitted, body, peer, rooms, terminals, discrepancies):
    if time <= admitted:
        discrepancies["frame_before_warmup_admission"] += 1
        return
    kind = body.get("type")
    if kind == "published":
        matched_peer = is_publisher(peer, id_, True)
    else:
        matched_peer = kind == "message" and peer in rooms.get(body.get("room"), ())
    if time >= start and matched_peer:
        # A retained frame establishes that the warm-up slot remained occupied.
        terminals[id_] = max(time, terminals.get(id_, start))


def receive_room_frames(
    path, boundary, issued, rooms, expected, wanted_deliveries, *, writes=None, parallel=False
):
    start, cutoff, drain_end = boundary
    download_bytes = 0
    acknowledgments = {}
    deliveries = {}
    discrepancies = Counter()
    warmup = room_warmup_admissions(path, start)
    warmup_terminals = {}
    for peer, raw_time, raw in iter_rows(path / RECEIVED):
        time = int(raw_time)
        if time >= drain_end:
            discrepancies["after_capture"] += 1
            continue
        body, size = decode_room_frame(raw)
        if start <= time < cutoff and size is not None:
            download_bytes += websocket_frame_bytes(size, masked=False)
        id_ = (body or {}).get("id")
        if id_ in warmup:
            record_warmup_frame(
                id_, time, start, warmup[id_], body, peer, rooms, warmup_terminals, discrepancies
            )
            continue
        if problem := room_frame_discrepancy(body, time, issued, writes):
            discrepancies[problem] += 1
            continue
        if body.get("type") == "message":
            record_room_delivery(
                (id_, peer), time, body, expected, wanted_deliveries, deliveries, discrepancies
            )
        elif is_publisher(peer, id_, parallel):
            record_room_ack(
                id_, time, body, len(rooms[expected[id_]["room"]]), acknowledgments, discrepancies
            )
        else:
            discrepancies["unexpected_frame"] += 1
    return acknowledgments, deliveries, discrepancies, download_bytes, warmup_terminals


def completed_publishes(acknowledgments, deliveries, rooms, expected):
    complete = {}
    for id_, when in acknowledgments.items():
        recipients = rooms[expected[id_]["room"]]
        arrivals = [deliveries.get((id_, peer)) for peer in recipients]
        if all(time is not None for time in arrivals):
            complete[id_] = max([when, *arrivals])
    return complete


def room_socket_events(path, rooms, drain_end, publishers):
    peers = {"observer", *publishers}.union(*rooms.values())
    socket_events = []
    for peer, raw_time, kind, detail in iter_rows(path / "socket-events.tsv"):
        time = int(raw_time)
        if peer not in peers or kind not in {"close", "error"} or time >= drain_end:
            raise ValueError("Unreconciled WebSocket socket event")
        socket_events.append({"peer": peer, "time_ns": time, "kind": kind, "detail": detail})
    return socket_events


def release_acknowledged_slots(pending, now):
    while pending and pending[0] <= now:
        heapq.heappop(pending)


def next_sender_slot(pending, completed, concurrency):
    release_acknowledged_slots(pending, completed)
    return max(completed, pending[0]) if len(pending) == concurrency else completed


def websocket_sender_load(
    path,
    issued,
    outcomes,
    writes,
    acks,
    boundary,
    concurrency,
    limits=IdleLimits(),
    *,
    terminal=None,
    carry_in=(),
):
    """Bound idle time whenever the serial sender has both a free slot and a free writer."""
    start, cutoff, drain = boundary
    if terminal is None:
        [terminal] = read_rows(path / "sender-loop.tsv")
    reason, last_operation, exited = terminal
    wait, end = int(last_operation), int(exited)
    if not start <= wait <= end <= drain or concurrency < 1:
        raise ValueError("Invalid WebSocket sender loop bounds")
    pending = list(carry_in)
    if len(pending) > concurrency or any(not start <= at < drain for at in pending):
        raise ValueError("Invalid WebSocket publishes in flight at measurement start")
    heapq.heapify(pending)
    completed = start
    longest = idle = 0

    for id_, admitted in issued.items():
        ready = next_sender_slot(pending, completed, concurrency)
        begin = writes[id_]
        completed = outcomes[id_][0]
        if not ready <= admitted <= begin <= completed <= drain:
            raise ValueError("WebSocket admissions do not follow the serial writer and slots")
        if id_ in acks and acks[id_] < begin:
            raise ValueError("WebSocket acknowledgement precedes the local write")
        gap = min(begin, cutoff) - ready
        idle += gap
        longest = max(longest, gap)
        release_acknowledged_slots(pending, admitted)
        heapq.heappush(pending, acks.get(id_, drain))

    if reason == "cutoff" and (not completed <= wait <= end or end < cutoff):
        raise ValueError("WebSocket sender cutoff contradicts the final operation")
    tail = max(0, cutoff - next_sender_slot(pending, completed, concurrency))
    longest = max(longest, tail)
    idle += tail
    return {
        "exit_reason": reason,
        "max_idle_gap_ns": longest,
        "max_idle_share": idle / (cutoff - start),
        "qualified": bool(issued)
        and reason == "cutoff"
        and limits.accepts(idle, longest, cutoff - start),
    }


def verify_sender_writes(path, start, cutoff, writes, outcomes, *, sample=None):
    if sample is None:
        [sample] = read_rows(path / SENDER_JOURNAL)
    observed_start, observed_cutoff, _, _, write_wait, _ = map(int, sample)
    elapsed = sum(max(0, min(cutoff, outcomes[id_][0]) - begin) for id_, begin in writes.items())
    if (observed_start, observed_cutoff, write_wait) != (start, cutoff, elapsed):
        raise TrafficEvidenceError(
            "websocket_write_wait_mismatch",
            "WebSocket sender write time differs from the measured portions of its writes",
        )


def sender_reading(fields, native):
    try:
        start, cutoff, at, cpu, write, ack = map(int, fields)
    except ValueError:
        return None
    if (
        start != native.get("start_ns")
        or cutoff != native.get("cutoff_ns")
        or not start < cutoff <= at <= native.get("drain_end_ns", -1)
        or not 0 <= cpu <= at - start + 1_000_000
        or min(write, ack) < 0
        or write + ack > cutoff - start
    ):
        return None
    return {
        "cpu_seconds": cpu / 1e9,
        "sample_after_cutoff_ns": at - cutoff,
        "write_wait_seconds": write / 1e9,
        "ack_wait_seconds": ack / 1e9,
        "one_core_share_upper": min(1.0, cpu / (cutoff - start)),
    }


def sender_telemetry(data, native, *, concurrency=None, active_lanes=None):
    rows = [line.split() for line in data.splitlines()]
    if concurrency is None:
        return sender_reading(rows[0], native) if len(rows) == 1 else None
    lanes = range(len(publisher_depths(concurrency))) if active_lanes is None else active_lanes
    if not rows or [row[0] for row in rows if row] != [str(lane).encode() for lane in lanes]:
        return None
    readings = [sender_reading(row[1:], native) for row in rows]
    if None in readings:
        return None
    busiest = max(readings, key=lambda row: row["one_core_share_upper"])
    return {**busiest, "publishers": readings}


def sender_rows(path, name, lanes):
    rows = read_rows(path / name)
    if [row[0] for row in rows] != [str(lane) for lane in lanes]:
        raise ValueError(f"WebSocket sender journal {name} has unexpected lanes")
    return [row[1:] for row in rows]


def socket_lanes(path, concurrency):
    limit = len(publisher_depths(concurrency))
    if not (path / TRAFFIC_WARMUP).is_file():
        return list(range(limit))
    lanes = [int(row[0]) for row in iter_rows(path / SENDER_JOURNAL)]
    if lanes != sorted(set(lanes)) or any(not 0 <= lane < limit for lane in lanes):
        raise ValueError("Invalid active WebSocket senders")
    return lanes


def parallel_sender_load(
    path, boundary, issued, outcomes, writes, acks, concurrency, limits, warmup
):
    depths = publisher_depths(concurrency)
    active_lanes = socket_lanes(path, concurrency)
    samples = sender_rows(path, SENDER_JOURNAL, active_lanes)
    terminals = sender_rows(path, "sender-loop.tsv", active_lanes)
    lanes = {lane: {} for lane in active_lanes}
    for id_, time in issued.items():
        lanes[message_lane(id_)][id_] = time
    carry_in = {lane: [] for lane in active_lanes}
    for id_, time in warmup.items():
        carry_in[message_lane(id_)].append(time)
    result = []
    for lane, sample, terminal in zip(active_lanes, samples, terminals, strict=True):
        admissions = lanes[lane]
        lane_writes = {id_: writes[id_] for id_ in admissions}
        verify_sender_writes(path, *boundary[:2], lane_writes, outcomes, sample=sample)
        result.append(
            websocket_sender_load(
                path,
                admissions,
                outcomes,
                lane_writes,
                acks,
                boundary,
                depths[lane],
                limits,
                terminal=terminal,
                carry_in=carry_in[lane],
            )
        )
    active = sum(bool(admissions) for admissions in lanes.values())
    gap = max((row["max_idle_gap_ns"] for row in result), default=boundary[1] - boundary[0])
    mean_idle = sum(row["max_idle_share"] for row in result) / len(result) if result else 1
    return {
        "configured": len(lanes),
        "active": active,
        "max_idle_gap_ns": gap,
        "max_idle_share": max((row["max_idle_share"] for row in result), default=1),
        "mean_idle_share": mean_idle,
        "qualified": bool(active)
        and active == len(lanes)
        and all(row["exit_reason"] == "cutoff" for row in result)
        and gap <= limits.max_client_idle_gap_ns
        and mean_idle <= limits.max_client_idle_percent / 100,
    }


def checked_sender_load(
    path, boundary, issued, outcomes, writes, completions, concurrency, limits, warmup
):
    recipe = path / RECIPE_FILE
    lines = recipe.read_text().splitlines() if recipe.is_file() else []
    if lines and lines[0] == WEBSOCKET_RECIPE:
        if concurrency is None or lines[1:] != [str(concurrency)]:
            raise ValueError("WebSocket sender lanes do not match the load profile")
        load = parallel_sender_load(
            path, boundary, issued, outcomes, writes, completions, concurrency, limits, warmup
        )
        publishers = [f"publisher-{lane}" for lane in socket_lanes(path, concurrency)]
        return publishers, {"client_load": load}
    if concurrency is None:
        return ["publisher"], {}
    start, cutoff, _ = boundary
    verify_sender_writes(path, start, cutoff, writes, outcomes)
    load = websocket_sender_load(
        path, issued, outcomes, writes, completions, boundary, concurrency, limits
    )
    return ["publisher"], {"client_load": load}


def room_admissions(path, expected, start, cutoff):
    issued = {}
    for id_, raw_time in iter_rows(path):
        time = int(raw_time)
        if id_ not in expected or id_ in issued or not start <= time < cutoff:
            raise ValueError(f"Unreconciled WebSocket admission {id_}")
        issued[id_] = time
    return issued


def closed_room_report(path, seconds, rooms, expected, publish_sizes, concurrency, idle_limits):
    [boundary] = read_rows(path / "window.tsv")
    start, cutoff, drain_end = map(int, boundary)
    if cutoff - start != seconds * 1_000_000_000 or drain_end - cutoff != 1_000_000_000:
        raise ValueError("Invalid WebSocket cutoff or receive drain")

    issued = room_admissions(path / "admitted.tsv", expected, start, cutoff)
    send_outcomes, writes = room_send_outcomes(path, issued)
    recipe = path / RECIPE_FILE
    parallel = recipe.is_file() and recipe.read_text().splitlines()[0] == WEBSOCKET_RECIPE
    if concurrency is not None and (
        writes.keys() != issued.keys() or send_outcomes.keys() != issued.keys()
    ):
        raise ValueError("Missing WebSocket write evidence for admitted publishes")
    boundary = start, cutoff, drain_end

    wanted_deliveries = {
        (id_, peer): time for id_, time in issued.items() for peer in rooms[expected[id_]["room"]]
    }
    acknowledgments, deliveries, discrepancies, download_bytes, warmup = receive_room_frames(
        path,
        boundary,
        issued,
        rooms,
        expected,
        wanted_deliveries,
        writes=writes if concurrency is not None else None,
        parallel=parallel,
    )
    complete = completed_publishes(acknowledgments, deliveries, rooms, expected)
    completions = complete if parallel else acknowledgments
    publishers, load = checked_sender_load(
        path, boundary, issued, send_outcomes, writes, completions, concurrency, idle_limits, warmup
    )
    socket_events = room_socket_events(path, rooms, drain_end, publishers)

    publishes = room_window_counts(issued, complete, cutoff, "publish_admission_to_full_fanout")
    groups = {
        "publishes": publishes,
        "acknowledgments": room_window_counts(
            issued, acknowledgments, cutoff, "publish_admission_to_publisher_acknowledgment"
        ),
        "deliveries": room_window_counts(
            wanted_deliveries, deliveries, cutoff, "publish_admission_to_complete_subscriber_frame"
        ),
    }
    if any(
        discrepancies[field]
        for field in (
            "frame_without_admission",
            "frame_before_write",
            "duplicate_acknowledgment",
            "duplicate_delivery",
        )
    ):
        for group in groups.values():
            group["correct_completion_share"] = None
    delivered = groups["deliveries"]
    local_outcomes = Counter(status for _, status in send_outcomes.values())
    unresolved_sends = len(issued) - len(send_outcomes)
    duration = (cutoff - start) / 1e9
    return {
        "issued": len(issued),
        "peak_pending": peak_pending(issued, completions),
        **load,
        "correct": publishes["correct"],
        "reported_completions": publishes["correct"],
        "correct_completion_share": publishes["correct_completion_share"],
        "outstanding_at_cutoff": publishes["outstanding_at_cutoff"],
        "late_correct": publishes["late_correct"],
        "missing_after_drain": publishes["missing_after_drain"],
        "estimated_transfer_bytes": {
            "upload": sum(
                websocket_frame_bytes(publish_sizes[id_], masked=True)
                for id_, (when, status) in send_outcomes.items()
                if status == "sent" and when < cutoff
            ),
            "download": download_bytes,
        },
        "issued_by_room": dict(Counter(expected[id_]["room"] for id_ in issued)),
        "issued_payload_bytes": sum(len(expected[id_]["payload"]) for id_ in issued),
        "wrong": sum(discrepancies.values()),
        "frame_discrepancies": dict(discrepancies),
        "p95_ms": delivered["latency_ms"].get("p95"),
        "latency_scope": delivered["latency_scope"],
        "measured_seconds": duration,
        "window": {"start_ns": start, "cutoff_ns": cutoff, "drain_end_ns": drain_end},
        "groups": groups,
        "goodput_count": delivered["correct"],
        "goodput_unit": "verified_subscriber_deliveries/s",
        "verified_deliveries_per_second": delivered["correct"] / duration,
        "local_send_outcomes": {
            "sent": local_outcomes["sent"],
            "failed": local_outcomes["failed"],
            "timeout": local_outcomes["timeout"],
            "outstanding_at_cutoff": len(issued)
            - sum(time < cutoff for time, _ in send_outcomes.values()),
            "unresolved": unresolved_sends,
        },
        "socket_events": socket_events,
        "target_overload": any(
            event["kind"] == "close" and event["detail"] == "1013" for event in socket_events
        ),
        "errors": {
            "local_send_failures": local_outcomes["failed"],
            "local_send_timeouts": local_outcomes["timeout"],
            "unresolved_local_sends": unresolved_sends,
            "missing_after_drain": publishes["missing_after_drain"],
            "peer_events": len(socket_events),
        },
        "corpus_exhausted": len(issued) == len(expected),
    }


def subscribed_rooms(path, lanes=1, active_lanes=None):
    [(alpha, beta, empty)] = read_rows(path / "rooms.tsv")
    if len({alpha, beta, empty}) != 3:
        raise ValueError("Expected three distinct WebSocket room names")
    memberships = []
    rooms = {}
    for lane in range(lanes) if active_lanes is None else active_lanes:
        suffix = lane_suffix(lane, lanes)
        for room in (alpha, beta, empty):
            rooms[room + suffix] = set()
        memberships.extend(
            (peer + suffix, room + suffix)
            for peer, room in (("a", alpha), ("b", alpha), ("c", beta))
        )
    for peer, room in memberships:
        rooms[room].add(peer)
    subscriptions = [
        (
            socket,
            json.loads(
                base64.b64decode(raw, validate=True).decode("utf-8"),
                object_pairs_hook=unique_object,
            ),
        )
        for socket, raw in read_rows(path / "subscriptions.tsv")
    ]
    assert subscriptions == [
        (peer, {"type": "subscribed", "room": room}) for peer, room in memberships
    ], "Room subscription acknowledgments differ from the profile"
    return rooms


def expected_room_fixtures(fixtures, rooms, *, templated):
    expected, publish_sizes = {}, {}
    payloads = {}
    for _, id_, room, raw in fixtures:
        body = json.loads(raw, object_pairs_hook=unique_object)
        if (
            id_ in expected
            or not isinstance(body, dict)
            or set(body) != {"type", "id", "room", "payload"}
            or body["type"] != "publish"
            or body["id"] != id_
            or body["room"] != room
            or room not in rooms
            or not isinstance(body["payload"], str)
        ):
            raise ValueError("Invalid WebSocket fixture IDs or rooms")
        publish_sizes[id_] = len(raw.encode("utf-8"))
        if templated:
            # One immutable payload per template; only the identity varies after a wrap.
            body["payload"] = payloads.setdefault(body["payload"], body["payload"])
        expected[id_] = body
    return expected, publish_sizes


def room_report(path, seconds, *, concurrency=None, idle_limits=IdleLimits()):
    templated = (path / RECIPE_FILE).is_file()
    parallel = templated and (path / RECIPE_FILE).read_text().splitlines()[0] == WEBSOCKET_RECIPE
    lanes = len(publisher_depths(concurrency)) if parallel and concurrency else 1
    rooms = subscribed_rooms(path, lanes, socket_lanes(path, concurrency) if parallel else None)
    fixtures = observed_rows(path, "websocket") if templated else iter_rows(path / CORPUS_FILE)
    expected, publish_sizes = expected_room_fixtures(fixtures, rooms, templated=templated)
    result = closed_room_report(
        path, seconds, rooms, expected, publish_sizes, concurrency, idle_limits
    )
    if templated:
        result["corpus_exhausted"] = False
    return result
