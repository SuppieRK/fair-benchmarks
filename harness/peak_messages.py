"""Prepare and reconcile paced signed webhooks and room deliveries."""

import base64
import hashlib
import json
from collections import Counter

from harness.corpus import CORPUS_FILE, read_rows, webhook_corpus, websocket_corpus
from harness.http import assert_json
from harness.measure import latency


def signing_key(seed):
    return hashlib.sha256(f"reliable-benchmarks:webhook:{seed}".encode()).digest()


def prepare_messages(scenario, path, seed, *, run_seed, rate, seconds):
    if scenario == "webhook":
        webhook_corpus(
            path / "measurement", seed, rate * seconds, 0, signing_key(run_seed), inline=True
        )
    else:
        websocket_corpus(path, seed, rate, warmup=0, seconds=seconds)


def measured_group(values, planned):
    return {
        "planned": planned,
        "correct": len(values),
        "latency_ms": latency(values) if values else {},
        "histogram_ms": sorted(Counter(values).items()),
    }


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


def webhook_result(status, body, ok, expected):
    if status == "-":
        return "terminal_failures"
    if ok != "true" or status != expected[0]:
        return "incorrect"
    try:
        assert_json(base64.b64decode(body, validate=True), expected[1])
    except AssertionError, ValueError:
        return "incorrect"
    return "correct"


def closed_webhook_report(directory, seconds, expected):
    [boundary] = read_rows(directory / "window.tsv")
    start, cutoff, drained = map(int, boundary)
    if cutoff - start != seconds * 1_000_000_000 or drained < cutoff:
        raise ValueError("Webhook driver did not retain the complete measurement interval")
    admitted = {}
    for id_, raw_time in read_rows(directory / "admitted.tsv"):
        time = int(raw_time)
        if id_ not in expected or id_ in admitted or not start <= time < cutoff:
            raise ValueError(f"Unreconciled webhook admission {id_}")
        admitted[id_] = time
    terminals = {}
    seen_terminals = set()
    unexpected = duplicate = 0
    for id_, status, body, when, completed, _, ok in read_rows(directory / "received.tsv"):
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
            terminals[id_] = (completed, webhook_result(status, body, ok, expected[id_]))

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
        completed, result = terminals[id_]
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
    p95s = [group["latency_ms"].get("p95") for group in groups.values()]
    return {
        **totals,
        "groups": groups,
        "measured_seconds": (cutoff - start) / 1e9,
        "goodput_unit": "verified_webhooks/s",
        "latency_scope": "logical_admission_to_verifier",
        "p95_ms": max(p95s) if None not in p95s else None,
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


def webhook_report(path, seconds, *, closed=False):
    directory = path / "measurement"
    fixtures = read_rows(directory / CORPUS_FILE)
    expected = {id_: (status, json.loads(body)) for id_, status, _, body, _ in fixtures}
    if len(expected) != len(fixtures) or any(
        status not in WEBHOOK_CLASSES for status, _ in expected.values()
    ):
        raise ValueError("Invalid webhook fixture IDs or signature classes")
    if closed:
        return closed_webhook_report(directory, seconds, expected)
    planned = Counter(status for status, _ in expected.values())
    verified = {"200": [], "403": []}
    seen = set()
    starts = []
    wrong = 0
    received = read_rows(directory / "received.tsv")
    missing = 0
    for id_, status, body, start, end, ms, ok in received:
        if id_ in seen or id_ not in expected:
            wrong += 1
            continue
        seen.add(id_)
        starts.append(int(start))
        result = webhook_result(status, body, ok, expected[id_])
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


def room_report(path, seconds, *, closed=False):
    alpha, beta, empty = read_rows(path / "rooms.tsv")[0]
    rooms = {alpha: {"a", "b"}, beta: {"c"}, empty: set()}
    subscriptions = [
        (socket, json.loads(base64.b64decode(raw)))
        for socket, raw in read_rows(path / "subscriptions.tsv")
    ]
    assert subscriptions == [
        (peer, {"type": "subscribed", "room": room})
        for peer, room in (("a", alpha), ("b", alpha), ("c", beta))
    ], "Room subscription acknowledgments differ from the profile"
    expected = {id_: json.loads(body) for _, id_, _, body in read_rows(path / CORPUS_FILE)}
    published = read_rows(path / "published.tsv")
    peer_closes = dict(read_rows(path / "closed.tsv"))
    deadline = int((path / "deadline-ns").read_text()) if closed else None
    sent = {id_: int(scheduled) for id_, scheduled, _ in published}
    dispatch_times = [int(actual) / 1e6 for _, _, actual in published]
    dispatch_lag = [
        round(max(0, int(actual) - int(scheduled)) / 1e6, 3) for _, scheduled, actual in published
    ]
    acknowledged = {}
    deliveries = {}
    wrong = len(published) - len(sent) + len(sent.keys() - expected.keys())
    wrong += sum(code not in {"1000", "1001", "1011", "1013"} for code in peer_closes.values())
    for socket, time, raw in read_rows(path / "received.tsv"):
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
            valid = id_ not in acknowledged and type(body.get("recipients")) is int
            if valid and body == wanted:
                acknowledged[id_] = received_at
                continue
        elif socket in rooms[room]:
            wanted = {**fixture, "type": "message"}
            peer_deliveries = deliveries.setdefault(id_, {})
            if socket not in peer_deliveries and body == wanted:
                peer_deliveries[socket] = received_at
                continue
        wrong += 1
    complete = {
        id_: max((acknowledged[id_], *deliveries.get(id_, {}).values()))
        for id_, fixture in expected.items()
        if id_ in acknowledged and len(deliveries.get(id_, ())) == len(rooms[fixture["room"]])
    }
    correct = sum(deadline is None or received_at <= deadline for received_at in complete.values())
    acks = [
        round(max(0, arrived - sent[id_]) / 1e6, 3)
        for id_, arrived in acknowledged.items()
        if deadline is None or arrived <= deadline
    ]
    received = [
        round(max(0, arrived - sent[id_]) / 1e6, 3)
        for id_, group in deliveries.items()
        for arrived in group.values()
        if deadline is None or arrived <= deadline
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
            ("verified_deliveries_per_second", len(received) / seconds),
            ("dispatch_lag_ms", latency(dispatch_lag) if dispatch_lag else {}),
            ("peer_close_codes", peer_closes),
            ("target_overload", "1013" in peer_closes.values()),
            ("errors", {"missing_after_drain": len(sent) - len(complete)}),
            ("corpus_exhausted", closed and len(sent) >= len(expected)),
        ),
    )
