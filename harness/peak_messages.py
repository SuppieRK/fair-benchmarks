"""Prepare and reconcile paced signed webhooks and room deliveries."""

import base64
import hashlib
import heapq
import json
from collections import Counter

from harness.client_load import IdleLimits
from harness.corpus import CORPUS_FILE, iter_rows, read_rows, webhook_corpus, websocket_corpus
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


def prepare_messages(scenario, path, seed, *, run_seed, rate, seconds):
    if scenario == "webhook":
        webhook_corpus(
            path / "measurement", seed, rate * seconds, 0, signing_key(run_seed), inline=True
        )
    else:
        websocket_corpus(path, seed, rate, warmup=0, seconds=seconds)


def latency_distribution(values):
    return {
        "latency_ms": latency(values) if values else {},
        "histogram_ms": sorted(Counter(values).items()),
    }


def measured_group(values, planned):
    return {"planned": planned, "correct": len(values), **latency_distribution(values)}


def report(groups, correct, wrong, sent, planned, seconds, *, extra=()):
    span = (max(sent) - min(sent)) / 1000 if sent else None
    percentiles = [group["latency_ms"].get("p95") for group in groups.values()]
    return {
        "correct": correct,
        "wrong": wrong,
        "reported_completions": correct,
        "p95_ms": max(percentiles) if None not in percentiles else None,
        "measured_seconds": seconds,
        "groups": groups,
        "dispatched": len(sent),
        "dispatch_span_seconds": span,
        "pacing_failed": len(sent) >= planned * 0.999
        and span is not None
        and abs(span - seconds) > max(0.1, 2 * seconds / planned),
        **dict(extra),
    }


RECEIVED = "received.tsv"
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
    busy = Counter()
    last = {}
    longest = 0
    for id_, at in admitted.items():
        lane = int(id_[-16:-12], 16)
        enter, exit_ns = spans[lane]
        terminal = terminals[id_][0] if id_ in terminals else drained
        if not enter <= at <= terminal <= exit_ns:
            raise ValueError("Webhook request outside client lifecycle")
        longest = max(longest, at - last.get(lane, start))
        last[lane] = terminal
        busy[lane] += min(cutoff, terminal) - at
    duration = cutoff - start
    for lane in range(concurrency):
        longest = max(longest, cutoff - last.get(lane, start))
    idle = max(duration - busy[lane] for lane in range(concurrency))
    return {
        "configured": concurrency,
        "active": len(last),
        "max_idle_gap_ns": longest,
        "max_idle_share": idle / duration,
        "qualified": len(last) == concurrency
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


def webhook_expectations(fixtures, closed, digests):
    expected, request_sizes = {}, {}
    for id_, status, signature, receipt, *request in fixtures:
        if id_ in expected or status not in WEBHOOK_CLASSES:
            raise ValueError("Invalid webhook fixture IDs or signature classes")
        expected[id_] = status, json.loads(receipt)
        if closed:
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
    closed=False,
    require_headers=False,
    verify_signatures=False,
    idle_limits=IdleLimits(),
):
    directory = path / "measurement"
    templated = closed and (directory / RECIPE_FILE).is_file()
    fixtures = (
        observed_rows(directory, "webhook") if templated else iter_rows(directory / CORPUS_FILE)
    )
    digests = None
    if verify_signatures and templated:
        _, concurrency = (directory / RECIPE_FILE).read_text().splitlines()
        digests = {lane: hashlib.sha256() for lane in range(int(concurrency))}
    expected, request_sizes = webhook_expectations(fixtures, closed, digests)
    if digests is not None:
        verify_lane_signatures(directory, digests)
    if closed:
        result = closed_webhook_report(
            directory, seconds, expected, request_sizes, require_headers, idle_limits
        )
        if templated:
            result["corpus_exhausted"] = False
        return result
    return paced_webhook_report(directory, seconds, expected)


def paced_webhook_report(directory, seconds, expected):
    planned = Counter(status for status, _ in expected.values())
    verified = {"200": [], "403": []}
    seen = set()
    starts = []
    wrong = 0
    received = read_rows(directory / RECEIVED)
    missing = 0
    for id_, status, body, start, end, ms, ok in received:
        if id_ in seen or id_ not in expected:
            wrong += 1
            continue
        seen.add(id_)
        starts.append(int(start))
        result, _ = webhook_result(status, body, ok, expected[id_])
        if result == "terminal_failures":
            missing += 1
        elif result == "incorrect":
            wrong += 1
        else:
            verified[status].append(max(int(ms), int(end) - int(start)))
    groups = {
        label: measured_group(verified[code], planned[code])
        for label, code in (("valid", "200"), ("invalid", "403"))
    }
    return report(
        groups,
        sum(map(len, verified.values())),
        wrong,
        starts,
        len(expected),
        seconds,
        extra=(
            ("errors", {"transport": missing}),
            ("corpus_exhausted", False),
        ),
    )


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


def room_frame_discrepancy(body, time, issued, writes):
    if body is None:
        return "malformed_frame"
    id_ = body.get("id")
    if not isinstance(id_, str) or id_ not in issued or time <= issued[id_]:
        return "frame_without_admission"
    if writes is not None and time < writes[id_]:
        return "frame_before_write"
    return None


def receive_room_frames(
    path, boundary, issued, rooms, expected, wanted_deliveries, *, writes=None, parallel=False
):
    start, cutoff, drain_end = boundary
    download_bytes = 0
    acknowledgments = {}
    deliveries = {}
    discrepancies = Counter()
    for peer, raw_time, raw in iter_rows(path / RECEIVED):
        time = int(raw_time)
        if time >= drain_end:
            discrepancies["after_capture"] += 1
            continue
        body, size = decode_room_frame(raw)
        if start <= time < cutoff and size is not None:
            download_bytes += websocket_frame_bytes(size, masked=False)
        if problem := room_frame_discrepancy(body, time, issued, writes):
            discrepancies[problem] += 1
            continue
        id_ = body["id"]
        if body.get("type") == "message":
            record_room_delivery(
                (id_, peer), time, body, expected, wanted_deliveries, deliveries, discrepancies
            )
        elif peer == (f"publisher-{message_lane(id_)}" if parallel else "publisher"):
            record_room_ack(
                id_, time, body, len(rooms[expected[id_]["room"]]), acknowledgments, discrepancies
            )
        else:
            discrepancies["unexpected_frame"] += 1
    return acknowledgments, deliveries, discrepancies, download_bytes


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
):
    """Bound idle time whenever the serial sender has both a free slot and a free writer."""
    start, cutoff, drain = boundary
    if terminal is None:
        [terminal] = read_rows(path / "sender-loop.tsv")
    reason, last_operation, exited = terminal
    wait, end = int(last_operation), int(exited)
    if not start <= wait <= end <= drain or concurrency < 1:
        raise ValueError("Invalid WebSocket sender loop bounds")
    pending = []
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
        [sample] = read_rows(path / "sender.tsv")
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


def sender_telemetry(data, native, *, concurrency=None):
    rows = [line.split() for line in data.splitlines()]
    if concurrency is None:
        return sender_reading(rows[0], native) if len(rows) == 1 else None
    lanes = len(publisher_depths(concurrency))
    if [row[0] for row in rows if row] != [str(lane).encode() for lane in range(lanes)]:
        return None
    readings = [sender_reading(row[1:], native) for row in rows]
    if None in readings:
        return None
    busiest = max(readings, key=lambda row: row["one_core_share_upper"])
    return {**busiest, "publishers": readings}


def sender_rows(path, name, lanes):
    rows = read_rows(path / name)
    if [row[0] for row in rows] != [str(lane) for lane in range(lanes)]:
        raise ValueError(f"WebSocket sender journal {name} has unexpected lanes")
    return [row[1:] for row in rows]


def parallel_sender_load(path, boundary, issued, outcomes, writes, acks, concurrency, limits):
    depths = publisher_depths(concurrency)
    samples = sender_rows(path, "sender.tsv", len(depths))
    terminals = sender_rows(path, "sender-loop.tsv", len(depths))
    lanes = [{} for _ in depths]
    for id_, time in issued.items():
        lanes[message_lane(id_)][id_] = time
    result = []
    for depth, admissions, sample, terminal in zip(depths, lanes, samples, terminals, strict=True):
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
                depth,
                limits,
                terminal=terminal,
            )
        )
    active = sum(bool(lane) for lane in lanes)
    gap = max(row["max_idle_gap_ns"] for row in result)
    mean_idle = sum(row["max_idle_share"] for row in result) / len(result)
    return {
        "configured": len(depths),
        "active": active,
        "max_idle_gap_ns": gap,
        "max_idle_share": max(row["max_idle_share"] for row in result),
        "mean_idle_share": mean_idle,
        "qualified": active == len(depths)
        and all(row["exit_reason"] == "cutoff" for row in result)
        and gap <= limits.max_client_idle_gap_ns
        and mean_idle <= limits.max_client_idle_percent / 100,
    }


def checked_sender_load(path, boundary, issued, outcomes, writes, completions, concurrency, limits):
    recipe = path / RECIPE_FILE
    lines = recipe.read_text().splitlines() if recipe.is_file() else []
    if lines and lines[0] == WEBSOCKET_RECIPE:
        if concurrency is None or lines[1:] != [str(concurrency)]:
            raise ValueError("WebSocket sender lanes do not match the load profile")
        load = parallel_sender_load(
            path, boundary, issued, outcomes, writes, completions, concurrency, limits
        )
        publishers = [f"publisher-{lane}" for lane in range(len(publisher_depths(concurrency)))]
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
    acknowledgments, deliveries, discrepancies, download_bytes = receive_room_frames(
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
        path, boundary, issued, send_outcomes, writes, completions, concurrency, idle_limits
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


def subscribed_rooms(path, lanes=1):
    [(alpha, beta, empty)] = read_rows(path / "rooms.tsv")
    if len({alpha, beta, empty}) != 3:
        raise ValueError("Expected three distinct WebSocket room names")
    memberships = []
    rooms = {}
    for lane in range(lanes):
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


def expected_room_fixtures(fixtures, rooms, *, closed, templated):
    expected, publish_sizes = {}, {}
    payloads = {}
    for _, id_, room, raw in fixtures:
        body = json.loads(raw, object_pairs_hook=unique_object)
        if closed:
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


def room_report(path, seconds, *, closed=False, concurrency=None, idle_limits=IdleLimits()):
    templated = closed and (path / RECIPE_FILE).is_file()
    parallel = templated and (path / RECIPE_FILE).read_text().splitlines()[0] == WEBSOCKET_RECIPE
    lanes = len(publisher_depths(concurrency)) if parallel and concurrency else 1
    rooms = subscribed_rooms(path, lanes)
    fixtures = observed_rows(path, "websocket") if templated else iter_rows(path / CORPUS_FILE)
    expected, publish_sizes = expected_room_fixtures(
        fixtures, rooms, closed=closed, templated=templated
    )
    if closed:
        result = closed_room_report(
            path, seconds, rooms, expected, publish_sizes, concurrency, idle_limits
        )
        if templated:
            result["corpus_exhausted"] = False
        return result
    return paced_room_report(path, seconds, rooms, expected)


def paced_room_frames(path, sent, rooms, expected):
    acknowledged = {}
    deliveries = {}
    wrong = 0
    for socket, time, raw in iter_rows(path / RECEIVED):
        body = json.loads(base64.b64decode(raw))
        id_ = body.get("id")
        if id_ not in sent or id_ not in expected:
            wrong += 1
            continue
        fixture = expected[id_]
        room = fixture["room"]
        received_at = int(time)
        if socket == "publisher":
            wanted = {"type": "published", "id": id_, "recipients": len(rooms[room])}
            if id_ not in acknowledged and type(body.get("recipients")) is int and body == wanted:
                acknowledged[id_] = received_at
                continue
        elif socket in rooms[room]:
            wanted = {**fixture, "type": "message"}
            peer_deliveries = deliveries.setdefault(id_, {})
            if socket not in peer_deliveries and body == wanted:
                peer_deliveries[socket] = received_at
                continue
        wrong += 1
    return acknowledged, deliveries, wrong


def paced_room_report(path, seconds, rooms, expected):
    published = read_rows(path / "published.tsv")
    peer_closes = dict(read_rows(path / "closed.tsv"))
    sent = {id_: int(scheduled) for id_, scheduled, _ in published}
    dispatch_times = [int(actual) / 1e6 for _, _, actual in published]
    dispatch_lag = [
        round(max(0, int(actual) - int(scheduled)) / 1e6, 3) for _, scheduled, actual in published
    ]
    acknowledged, deliveries, wrong = paced_room_frames(path, sent, rooms, expected)
    wrong += len(published) - len(sent) + len(sent.keys() - expected.keys())
    wrong += sum(code not in {"1000", "1001", "1011", "1013"} for code in peer_closes.values())
    complete = {
        id_: max((acknowledged[id_], *deliveries.get(id_, {}).values()))
        for id_, fixture in expected.items()
        if id_ in acknowledged and len(deliveries.get(id_, ())) == len(rooms[fixture["room"]])
    }
    correct = len(complete)
    acks = [round(max(0, arrived - sent[id_]) / 1e6, 3) for id_, arrived in acknowledged.items()]
    received = [
        round(max(0, arrived - sent[id_]) / 1e6, 3)
        for id_, group in deliveries.items()
        for arrived in group.values()
    ]
    planned = sum(len(rooms[fixture["room"]]) for fixture in expected.values())
    groups = {
        "acknowledgments": measured_group(acks, len(expected)),
        "deliveries": measured_group(received, planned),
    }
    return report(
        groups,
        correct,
        wrong,
        dispatch_times,
        len(expected),
        seconds,
        extra=(
            ("goodput_count", len(received)),
            ("verified_deliveries_per_second", len(received) / seconds),
            ("dispatch_lag_ms", latency(dispatch_lag) if dispatch_lag else {}),
            ("peer_close_codes", peer_closes),
            ("target_overload", "1013" in peer_closes.values()),
            ("errors", {"missing_after_drain": len(sent) - len(complete)}),
            ("corpus_exhausted", False),
        ),
    )
