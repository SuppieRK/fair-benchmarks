"""Signed webhook messages, independent of the adapter."""

import hmac
from hashlib import sha256

from harness.events import wire

SIGNATURE = "X-Benchmark-Signature"


def signature(key, body):
    return "sha256=" + hmac.new(key, body, sha256).hexdigest()


def webhook_event(event_id, document, detail, *, kind="document.uploaded"):
    return {"eventId": event_id, "kind": kind, "documentId": document, "detail": detail}


def send_webhook(target, body, signatures, media="application/json", headers=(), *, chunked=False):
    fields = [("Content-Type", media)] if media else []
    fields.extend((SIGNATURE, value) for value in signatures)
    fields.extend(headers)
    if chunked:
        body = tuple(body[index : index + 4096] for index in range(0, len(body), 4096))
    return target.request("POST", "/webhooks", body, fields, chunked=chunked)


def signed_event(target, event, key):
    body = wire(event)
    return send_webhook(target, body, [signature(key, body)])
