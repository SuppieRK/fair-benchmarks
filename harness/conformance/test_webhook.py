"""Exercise HMAC bytes, validation precedence, and absence of upload side effects."""

import gzip
from secrets import token_bytes, token_hex

import pytest
from pytest_bdd import parsers, scenarios, then, when

from harness.events import wire
from harness.lifecycle import SIGNING_KEY
from harness.webhook import send_webhook, signature, webhook_event

scenarios("features/webhook.feature")

CANONICAL = wire(webhook_event("wh-001", "doc-001", "created"))
REFERENCE = "sha256=f060f5e7b067abeca687b805804ce0ebc2058daa1d9bcc5120cd12adc63e820d"
INVALID_SIGNATURE = {"error": "invalid_signature"}
INVALID_EVENT = {"error": "invalid_event"}


@pytest.fixture(scope="module")
def webhook(target):
    nonce = token_hex(10)
    event = webhook_event(f"evt-{nonce}", f"doc-{nonce}", "x" * 3072, kind="document.deleted")
    base = webhook_event("wh-001", "doc-001", "created")
    malformed = b'{"eventId":"wh-001",'
    utf16 = CANONICAL.decode().encode("utf-16le")
    bodies = {
        "canonical": CANONICAL,
        "newline": CANONICAL + b"\n",
        "reformatted": rb'{"kind":"document.uploaded", "detail":"creat\u0065d", "documentId":"doc-001", "eventId":"wh-001"}',
        "malformed": malformed,
        "empty": b"",
        "duplicate-key": CANONICAL.replace(b'"eventId":', b'"eventId":"wh-001","eventId":'),
        "nonadjacent-key": CANONICAL.replace(b'"detail":', rb'"\u0065ventId":"wh-001","detail":'),
        "trailing-value": CANONICAL + b" {}",
        "utf8-bom": b"\xef\xbb\xbf" + CANONICAL,
        "utf16": utf16,
        "utf16-bom": b"\xff\xfe" + utf16,
        "wrong-kind": wire({**base, "kind": "document.updated"}),
        "invalid-event-id": wire({**base, "eventId": "WH-001"}),
        "invalid-document-id": wire({**base, "documentId": "../doc-001"}),
        "invalid-document-suffix": wire({**base, "documentId": "doc-ID"}),
        "extra-field": wire({**base, "extra": True}),
        "missing-field": wire({key: value for key, value in base.items() if key != "detail"}),
        "null-field": wire({**base, "detail": None}),
        "numeric-detail": wire({**base, "detail": 23}),
        "invalid-detail": wire({**base, "detail": "line\nbreak"}),
        "invalid-detail-tail": wire({**event, "detail": "x" * 4095 + "\x1f"}),
        **{f"detail-{size}": wire({**event, "detail": "x" * size}) for size in (3072, 4096, 4097)},
    }
    return bodies, (target.fixtures / "signing-key").read_bytes(), event


def change_digit(value, position):
    index = 7 + position
    digit = "1" if value[index] == "0" else "0"
    return value[:index] + digit + value[index + 1 :]


@then(parsers.parse('a signed "{name}" webhook is acknowledged with its own event ID'))
def valid_webhook(target, webhook, name):
    bodies, key, fresh = webhook
    body = bodies[name]
    media = "Application/JSON; charset=UTF-8" if name == "reformatted" else "application/json"
    response = send_webhook(target, body, [signature(key, body)], media)
    response.expect_json(
        200,
        {"accepted": True, "eventId": fresh["eventId"] if name.startswith("detail-") else "wh-001"},
    )


@then("the reference signature is accepted only with the documented signing key")
def reference_signature(target, webhook):
    assert signature(SIGNING_KEY, CANONICAL) == REFERENCE
    response = send_webhook(target, CANONICAL, [REFERENCE])
    if webhook[1] == SIGNING_KEY:
        response.expect_json(200, {"accepted": True, "eventId": "wh-001"})
    else:
        response.expect_json(403, INVALID_SIGNATURE)


@then(parsers.parse("changing digest digit {position:d} of a fresh large event returns 403"))
def all_digest_positions(target, webhook, position):
    bodies, key, _ = webhook
    body = bodies["detail-3072"]
    send_webhook(target, body, [change_digit(signature(key, body), position)]).expect_json(
        403, INVALID_SIGNATURE
    )


@when(
    parsers.parse('I submit the "{name}" webhook using the "{kind}" signature'),
    target_fixture="reply",
)
def invalid_signature(target, webhook, name, kind):
    bodies, key, _ = webhook
    body = bodies[name]
    valid = signature(key, body)
    wrong = change_digit(valid, 63)
    possibilities = {
        "wrong-first": [change_digit(valid, 0)],
        "wrong-middle": [change_digit(valid, 31)],
        "wrong-last": [wrong],
        "other-key": [signature(token_bytes(32), body)],
        "signed-canonical": [signature(key, CANONICAL)],
        "missing": [],
        "upper-hex": ["sha256=" + valid[7:].upper()],
        "wrong-prefix": ["sha512=" + valid[7:]],
        "bad-hex": ["sha256=g" + valid[8:]],
        "literal:sha256=abcd": ["sha256=abcd"],
        "repeated-first": [valid, wrong],
        "repeated-last": [wrong, valid],
        "repeated-same": [valid, valid],
        "comma-list": [f"{valid}, {wrong}"],
    }
    return send_webhook(target, body, possibilities[kind])


@then("the webhook returns 403 invalid_signature")
def reject_signature(reply):
    reply.expect_json(403, INVALID_SIGNATURE)


@then(parsers.parse('correctly signing "{name}" returns 400 invalid_event'))
def reject_event(target, webhook, name):
    bodies, key, _ = webhook
    body = bodies[name]
    send_webhook(target, body, [signature(key, body)]).expect_json(400, INVALID_EVENT)


@then("a plaintext digest fails authentication and a compressed-byte digest fails parsing")
def compressed_bytes(target, webhook):
    key = webhook[1]
    body = gzip.compress(CANONICAL, mtime=0)
    headers = (("Content-Encoding", "gzip"),)
    send_webhook(target, body, [signature(key, CANONICAL)], headers=headers).expect_json(
        403, INVALID_SIGNATURE
    )
    send_webhook(target, body, [signature(key, body)], headers=headers).expect_json(
        400, INVALID_EVENT
    )


@then("absent or wrong media is rejected before authentication and UTF-16 bytes fail decoding")
def media_and_charset(target, webhook):
    key = webhook[1]
    unsupported = {"error": "unsupported_media_type"}
    send_webhook(target, CANONICAL, [], "text/plain").expect_json(415, unsupported)
    send_webhook(target, CANONICAL, [signature(key, CANONICAL)], "").expect_json(415, unsupported)
    body = webhook[0]["utf16"]
    send_webhook(
        target, body, [signature(key, body)], "application/json; charset=UTF-16LE"
    ).expect_json(400, INVALID_EVENT)


@then(parsers.parse("a {size:d}-byte webhook using {framing} returns {status:d}"))
def body_limit(target, webhook, size, framing, status):
    body = CANONICAL.ljust(size, b" ")
    signatures = [signature(webhook[1], body)] if status == 200 else []
    response = send_webhook(target, body, signatures, chunked=(framing == "chunked"))
    response.expect_json(
        status,
        {"accepted": True, "eventId": "wh-001"} if status == 200 else {"error": "body_too_large"},
    )


@then("valid and invalid signatures leave the existing upload untouched")
def no_upload_side_effect(target, webhook):
    bodies, key, event = webhook
    path = target.uploads / (event["documentId"] + ".bin")
    data = b"independent upload fixture\n"
    path.write_bytes(data)
    before = set(target.uploads.rglob("*"))
    try:
        body = bodies["detail-3072"]
        valid = signature(key, body)
        send_webhook(target, body, [valid]).expect_json(
            200, {"accepted": True, "eventId": event["eventId"]}
        )
        send_webhook(target, body, [change_digit(valid, 63)]).expect_json(403, INVALID_SIGNATURE)
        assert before == set(target.uploads.rglob("*"))
        assert path.read_bytes() == data
    finally:
        path.unlink(missing_ok=True)
