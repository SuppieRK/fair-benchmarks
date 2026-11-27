import asyncio
import hmac
import json
import os
import re
import signal
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from aiohttp import web


MAX_BATCH_BYTES = 128 * 1024
MAX_WEBHOOK_BYTES = 32 * 1024
WEBHOOK_SIGNATURE = "X-Benchmark-Signature"
NO_STORE = {"Cache-Control": "no-store"}
NOTE = re.compile(r"[ -~]{0,2048}")
CATALOG_CATEGORY = re.compile(r"[a-z][a-z0-9-]{0,31}")
CATALOG_PAGE = re.compile(r"[1-9][0-9]{0,6}")
CATALOG_SIZE = re.compile(r"[1-9][0-9]{0,2}")
WEBHOOK_ID = re.compile(r"[a-z0-9-]{1,64}")
WEBHOOK_DETAIL = re.compile(r"[ -~]{0,4096}")
SIGNATURE_FORMAT = re.compile(r"sha256=[0-9a-f]{64}")


@dataclass(frozen=True)
class Event:
    id: int
    kind: str
    duration_ms: int
    note: str

    @classmethod
    def from_json(cls, value: object) -> "Event":
        if not isinstance(value, dict) or value.keys() != {"id", "kind", "durationMs", "note"}:
            raise ValueError("Invalid event fields")
        event_id, kind, duration, note = value["id"], value["kind"], value["durationMs"], value["note"]
        if (
            type(event_id) is not int
            or not 1 <= event_id <= 2_147_483_647
            or kind not in ("view", "click")
            or type(duration) is not int
            or not 0 <= duration <= 60_000
            or not isinstance(note, str)
            or not NOTE.fullmatch(note)
        ):
            raise ValueError("Invalid event values")
        return cls(event_id, kind, duration, note)


@dataclass(frozen=True)
class CatalogItem:
    id: int
    category: str
    name: str
    price_cents: int


@dataclass(frozen=True)
class WebhookEvent:
    event_id: str
    kind: str
    document_id: str
    detail: str

    @classmethod
    def from_json(cls, value: object) -> "WebhookEvent":
        if not isinstance(value, dict) or value.keys() != {"eventId", "kind", "documentId", "detail"}:
            raise ValueError("Invalid webhook fields")
        event_id, kind, document_id, detail = value["eventId"], value["kind"], value["documentId"], value["detail"]
        if (
            not isinstance(event_id, str) or not WEBHOOK_ID.fullmatch(event_id)
            or kind not in ("document.uploaded", "document.deleted")
            or not isinstance(document_id, str) or not WEBHOOK_ID.fullmatch(document_id)
            or not isinstance(detail, str) or not WEBHOOK_DETAIL.fullmatch(detail)
        ):
            raise ValueError("Invalid webhook values")
        return cls(event_id, kind, document_id, detail)


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def decode_batch(body: bytes) -> tuple[Event, ...]:
    batch = json.loads(body.decode("utf-8-sig"), object_pairs_hook=unique_object)
    if not isinstance(batch, dict) or batch.keys() != {"events"}:
        raise ValueError("Invalid batch fields")
    events = batch["events"]
    if not isinstance(events, list) or len(events) != 8:
        raise ValueError("Invalid event count")
    return tuple(Event.from_json(event) for event in events)


def load_catalog() -> tuple[CatalogItem, ...]:
    fixture = Path(os.environ["BENCH_FIXTURE_DIR"]) / "catalog.json"
    with fixture.open(encoding="utf-8") as source:
        rows = json.load(source, object_pairs_hook=unique_object)
    items = (CatalogItem(row["id"], row["category"], row["name"], row["priceCents"]) for row in rows)
    return tuple(sorted(items, key=lambda item: item.id))


async def health(_request: web.Request) -> web.Response:
    return web.Response(text="ok\n", headers=NO_STORE)


async def ingest(request: web.Request) -> web.Response:
    if request.content_type != "application/json":
        return web.json_response({"error": "unsupported_media_type"}, status=415, headers=NO_STORE)
    try:
        batch = decode_batch(await request.read())
        if len({event.id for event in batch}) != len(batch):
            raise ValueError("Duplicate event ID")
    except web.HTTPRequestEntityTooLarge:
        return web.json_response({"error": "body_too_large"}, status=413, headers=NO_STORE)
    except (ValueError, RecursionError):
        return web.json_response({"error": "invalid_batch"}, status=400, headers=NO_STORE)
    return web.json_response(
        {
            "accepted": len(batch),
            "clicks": sum(event.kind == "click" for event in batch),
            "durationMsTotal": sum(event.duration_ms for event in batch),
            "idSum": sum(event.id for event in batch),
            "noteBytes": sum(len(event.note) for event in batch),
        },
        headers=NO_STORE,
    )


async def catalog_page(catalog: tuple[CatalogItem, ...], request: web.Request) -> web.Response:
    query = request.query
    category = query.get("category", "")
    page_text = query.get("page", "")
    size_text = query.get("size", "")
    if (
        len(query) != 3
        or not CATALOG_CATEGORY.fullmatch(category)
        or not CATALOG_PAGE.fullmatch(page_text)
        or not CATALOG_SIZE.fullmatch(size_text)
    ):
        return web.json_response({"error": "invalid_query"}, status=400, headers=NO_STORE)
    page, size = int(page_text), int(size_text)
    if page > 1_000_000 or size > 100:
        return web.json_response({"error": "invalid_query"}, status=400, headers=NO_STORE)

    offset = (page - 1) * size
    total = 0
    items = []
    for item in catalog:
        if item.category == category:
            if total >= offset and len(items) < size:
                items.append(item)
            total += 1

    return web.json_response(
        {
            "page": page,
            "size": size,
            "total": total,
            "items": [
                {"id": item.id, "category": item.category, "name": item.name, "priceCents": item.price_cents}
                for item in items
            ],
        },
        headers=NO_STORE,
    )


async def webhook(key: bytes, request: web.Request) -> web.Response:
    if request.content_type != "application/json":
        return web.json_response({"error": "unsupported_media_type"}, status=415, headers=NO_STORE)
    try:
        await request.content.readexactly(MAX_WEBHOOK_BYTES + 1)
    except asyncio.IncompleteReadError as complete:
        body = complete.partial
    else:
        return web.json_response({"error": "body_too_large"}, status=413, headers=NO_STORE)

    signatures = request.headers.getall(WEBHOOK_SIGNATURE, ())
    if len(signatures) != 1 or not SIGNATURE_FORMAT.fullmatch(signatures[0]):
        return web.json_response({"error": "invalid_signature"}, status=403, headers=NO_STORE)
    signature = bytes.fromhex(signatures[0][7:])
    if not hmac.compare_digest(hmac.digest(key, body, "sha256"), signature):
        return web.json_response({"error": "invalid_signature"}, status=403, headers=NO_STORE)

    try:
        event = WebhookEvent.from_json(json.loads(body.decode("utf-8-sig"), object_pairs_hook=unique_object))
    except (ValueError, RecursionError):
        return web.json_response({"error": "invalid_event"}, status=400, headers=NO_STORE)
    return web.json_response({"accepted": True, "eventId": event.event_id}, headers=NO_STORE)


async def serve() -> None:
    catalog = load_catalog()
    webhook_key = Path(os.environ["BENCH_SIGNING_KEY_FILE"]).read_bytes()
    # aiohttp rejects at its configured size. The contract accepts exactly 128 KiB.
    # Keep the request bytes unchanged for webhook signature verification.
    app = web.Application(client_max_size=MAX_BATCH_BYTES + 1, handler_args={"auto_decompress": False})
    app.router.add_get("/health", health)
    app.router.add_post("/events", ingest)
    app.router.add_get("/catalog", partial(catalog_page, catalog))
    app.router.add_post("/webhooks", partial(webhook, webhook_key))
    runner = web.AppRunner(app)
    stopped = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        Path(os.environ["BENCH_PORT_FILE"]).write_text(f"{runner.addresses[0][1]}\n", encoding="ascii")
        await stopped.wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(serve())
