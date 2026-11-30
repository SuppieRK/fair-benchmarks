"""Canonical and generated typed event batches."""

import json
from random import Random


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def event(id_, kind, duration, note):
    return {"id": id_, "kind": kind, "durationMs": duration, "note": note}


def canonical_events():
    notes = ("A", "bb", "C C", "", "dddd", "x-1", "UP", "last")
    return [event(i, "click" if i % 2 == 0 else "view", i, note) for i, note in enumerate(notes, 1)]


def generated_events(random: Random):
    ids = random.sample(range(1, 2**31), 8)
    return [
        event(
            id_,
            random.choice(("click", "view")),
            random.randrange(60001),
            random.choice(("plain-", 'quoted"-', "slash\\-")) * random.randrange(100),
        )
        for id_ in ids
    ]


def event_receipt(events):
    return {
        "accepted": len(events),
        "clicks": sum(item["kind"] == "click" for item in events),
        "durationMsTotal": sum(item["durationMs"] for item in events),
        "idSum": sum(item["id"] for item in events),
        "noteBytes": sum(len(item["note"].encode("utf-8")) for item in events),
    }
