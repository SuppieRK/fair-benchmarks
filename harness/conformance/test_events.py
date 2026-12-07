"""Requests and receipt assertions for the typed JSON feature."""

from random import Random
from secrets import randbits

from pytest_bdd import parsers, scenarios, then, when

from harness.events import canonical_events, event, event_receipt, generated_events, wire

scenarios("features/events.feature")


def post_events(target, payload, media="application/json", *, chunked=False):
    if chunked:
        payload = tuple(payload[index : index + 8192] for index in range(0, len(payload), 8192))
    return target.request("POST", "/events", payload, (("Content-Type", media),), chunked=chunked)


@when(parsers.parse('I submit the "{batch}" event batch'), target_fixture="batch_result")
def submit_batch(target, batch):
    events = canonical_events()
    media = "application/json"
    padding = b""
    if batch == "reordered":
        events[-1] = {"note": "end", "durationMs": 80, "kind": "view", "id": 108}
        media += "; charset=utf-8"
    elif batch == "bounds":
        events[0].update(id=2147483647, durationMs=0, note="x" * 2048)
        events[1]["durationMs"] = 60000
    elif batch == "equal-length":
        events[-1].update(id=9, durationMs=9, note="")
        padding = b" " * 4
    elif batch != "canonical":
        events = generated_events(Random(randbits(128)))
        if batch == "permuted-ids":
            events[1]["id"], events[7]["id"] = events[7]["id"], events[1]["id"]
        elif batch == "shared-id-bits":
            base = 100000000 + events[0]["id"] % 100000000
            for index, item in enumerate(events):
                item["id"] = base + 8 * index
    body = wire({"events": events}) + padding
    if batch == "reordered":
        body = body.replace(b'"A"', rb'"\u0041"')
    if batch == "equal-length":
        assert len(body) == len(wire({"events": canonical_events()}))
    return post_events(target, body, media), event_receipt(events)


@then("the receipt counts every event, click, duration, ID, and decoded note byte")
def validate_receipt(batch_result):
    response, expected = batch_result
    response.expect_json(200, expected)


def bad_batch(defect):
    events = canonical_events()
    data = {"events": events}
    body = wire(data)
    assignments = {
        "zero ID": ("id", 0),
        "oversized ID": ("id", 2147483648),
        "case-changed kind": ("kind", "View"),
        "padded kind": ("kind", " view "),
        "ordinal kind": ("kind", 0),
        "negative duration": ("durationMs", -1),
        "oversized duration": ("durationMs", 60001),
        "long note": ("note", "x" * 2049),
        "control note": ("note", "\x1f"),
        "non-ASCII note": ("note", "é"),
        "string ID": ("id", "1"),
        "numeric note": ("note", 123),
        "null field": ("note", None),
    }
    fragments = {
        "floating-point ID": body.replace(b'"id":1', b'"id":1.0', 1),
        "repeated JSON key": body.replace(b'"id":1', b'"id":1,"id":1', 1),
        "escaped repeated key": body.replace(b'"note":"last"', rb'"note":"last","\u0069d":8'),
        "UTF-8 BOM": b"\xef\xbb\xbf" + body,
        "truncated body": b'{"events":[',
        "trailing document": body + b"{}",
    }
    if defect in assignments:
        key, value = assignments[defect]
        events[0][key] = value
    elif defect in fragments:
        return fragments[defect], "application/json"
    elif defect.startswith("UTF-16"):
        bom = b"\xff\xfe" if defect.endswith("BOM") else b""
        media = "application/json; charset=utf-16le" if "declared" in defect else "application/json"
        return bom + body.decode("utf-8").encode("utf-16le"), media
    else:
        match defect:
            case "too few events":
                events.pop()
            case "too many events":
                events.append(event(9, "view", 0, ""))
            case "duplicate ID":
                events[1]["id"] = events[0]["id"]
            case "nonadjacent duplicate":
                events[7]["id"] = events[1]["id"]
            case "late control note":
                events[7]["note"] = "x" * 2047 + "\x1f"
            case "missing field":
                del events[0]["kind"]
            case "null event":
                events[0] = None
            case "unknown root field":
                data["extra"] = False
            case "null root":
                data = None
            case "array root":
                data = events
            case _:
                raise ValueError(defect)
    return wire(data), "application/json"


@when(parsers.parse('I submit an event batch with "{defect}"'), target_fixture="reply")
def invalid_batch(target, defect):
    return post_events(target, *bad_batch(defect))


@when(parsers.parse('event {index:d} has "{defect}"'), target_fixture="reply")
def invalid_event(target, index, defect):
    events = canonical_events()
    if defect == "an unknown field":
        events[index]["extra"] = False
    else:
        events[index]["durationMs"] = 1.5
    return post_events(target, wire({"events": events}))


@then("the service returns 400 invalid_batch")
def reject_batch(reply):
    reply.expect_json(400, {"error": "invalid_batch"})


@when(parsers.parse("I post a {size:d}-byte event body via {framing}"), target_fixture="reply")
def sized_body(target, size, framing):
    body = wire({"events": canonical_events()})
    return post_events(target, body.ljust(size, b" "), chunked=(framing == "chunked"))


@then(parsers.parse("the service returns {status:d} for the body size"))
def compare_size_status(reply, status):
    expected = event_receipt(canonical_events()) if status == 200 else {"error": "body_too_large"}
    reply.expect_json(status, expected)


@when("I send a valid event batch as text/plain", target_fixture="reply")
def invalid_media(target):
    return post_events(target, wire({"events": canonical_events()}), "text/plain")


@then("the service returns 415 unsupported_media_type")
def reject_media(reply):
    reply.expect_json(415, {"error": "unsupported_media_type"})
