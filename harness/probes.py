"""A whole-application proof for fresh launches and measurement postflight."""

import hashlib
import json
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from random import Random
from secrets import randbits, token_bytes, token_hex

from harness.catalog import changed_price, group_catalog, page_of
from harness.conformance.websocket_transport import WireSocket
from harness.events import event_receipt, generated_events, wire
from harness.lifecycle import expect_health
from harness.multipart import multipart
from harness.webhook import signed_event, webhook_event


@contextmanager
def replaced_key(path):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        backup = Path(tmp) / "original-key"
        backup.hardlink_to(path)
        edited = Path(tmp) / "replacement"
        edited.write_bytes(token_bytes(16))
        edited.replace(path)
        try:
            yield
        finally:
            backup.replace(path)


def check_catalog(target, startup):
    catalog_path = target.fixtures / "catalog.json"
    groups = group_catalog(json.loads(catalog_path.read_bytes()))
    fresh = sorted(category for category in groups if category.startswith("cat-"))
    category = fresh[0] if startup and fresh else "books"
    page = 101 if startup and fresh else 1
    expected = page_of(groups, category, page, 1)
    query = f"/catalog?category={category}&page={page}&size=1"
    if startup:
        with changed_price(catalog_path, expected["items"][0]["id"]):
            target.request("GET", query).expect_json(200, expected)
    else:
        target.request("GET", query).expect_json(200, expected)


def complete_routes(target, *, startup=False):
    key_path = target.fixtures / "signing-key"
    loaded_key = key_path.read_bytes()
    if startup:
        with replaced_key(key_path):
            check_routes(target, loaded_key, startup=True)
    else:
        check_routes(target, loaded_key, startup=False)


def check_routes(target, loaded_key, *, startup):
    check_catalog(target, startup)
    expect_health(target.request("GET", "/health"))
    events = generated_events(Random(randbits(128)))
    target.request(
        "POST",
        "/events",
        wire({"events": events}),
        (("Content-Type", "application/json"),),
    ).expect_json(200, event_receipt(events))
    document = "routes-" + token_hex(16)
    payload = token_bytes(32)
    boundary = "route-proof"
    target.request(
        "POST",
        "/uploads",
        multipart(document, payload, boundary=boundary),
        (("Content-Type", f"multipart/form-data; boundary={boundary}"),),
    ).expect_json(
        201, {"id": document, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    )
    saved = target.uploads / (document + ".bin")
    assert saved.is_file(), f"POST /uploads did not publish {saved}"
    assert not saved.is_symlink(), f"POST /uploads published a symlink at {saved}"
    assert saved.read_bytes() == payload, f"POST /uploads published incorrect bytes at {saved}"
    response = target.request("GET", "/files/doc-001.bin")
    response.expect(200)
    response.expect_content("application/octet-stream")
    assert response.body == (target.fixtures / "files/doc-001.bin").read_bytes(), (
        "GET /files/doc-001.bin returned incorrect bytes"
    )
    event = webhook_event(document, document, "created")
    expected = {"accepted": True, "eventId": document}
    signed_event(target, event, loaded_key).expect_json(200, expected)
    with closing(WireSocket(target.port)) as peer:
        peer.subscribe("routes-" + token_hex(8))
