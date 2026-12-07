import asyncio
import hashlib
import hmac
import json
import os
import re
import signal
import stat
import tempfile
from collections import defaultdict, deque
from dataclasses import dataclass
from email import policy
from email.message import Message
from functools import partial
from pathlib import Path
from typing import BinaryIO

from aiohttp import BodyPartReader, WSMsgType, web
from aiohttp.http_exceptions import BadHttpMessage

MAX_BATCH_BYTES = 128 * 1024
COPY_BUFFER_BYTES = 64 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_MULTIPART_BYTES = MAX_FILE_BYTES + 16 * 1024
MAX_WEBHOOK_BYTES = 32 * 1024
MAX_WEB_SOCKET_BYTES = 32 * 1024
WEBHOOK_SIGNATURE = "X-Benchmark-Signature"
NO_STORE = {"Cache-Control": "no-store"}
NOTE = re.compile(r"[ -~]{0,2048}")
CATALOG_CATEGORY = re.compile(r"[a-z][a-z0-9-]{0,31}")
CATALOG_PAGE = re.compile(r"[1-9]\d{0,6}", re.ASCII)
CATALOG_SIZE = re.compile(r"[1-9]\d{0,2}", re.ASCII)
IDENTIFIER = re.compile(r"[a-z0-9-]{1,64}")
WEBHOOK_DETAIL = re.compile(r"[ -~]{0,4096}")
SIGNATURE_FORMAT = re.compile(r"sha256=[0-9a-f]{64}")
ROOM_PAYLOAD = re.compile(r"[ -~]{0,16384}")
UPLOAD_FILENAME = re.compile(r"[A-Za-z0-9._-]{1,128}")
DOWNLOAD_FILENAME = re.compile(r"[a-z0-9-]{1,64}\.bin")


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
        event_id, kind, duration, note = (
            value["id"],
            value["kind"],
            value["durationMs"],
            value["note"],
        )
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
        if not isinstance(value, dict) or value.keys() != {
            "eventId",
            "kind",
            "documentId",
            "detail",
        }:
            raise ValueError("Invalid webhook fields")
        event_id, kind, document_id, detail = (
            value["eventId"],
            value["kind"],
            value["documentId"],
            value["detail"],
        )
        if (
            not isinstance(event_id, str)
            or not IDENTIFIER.fullmatch(event_id)
            or kind not in ("document.uploaded", "document.deleted")
            or not isinstance(document_id, str)
            or not IDENTIFIER.fullmatch(document_id)
            or not isinstance(detail, str)
            or not WEBHOOK_DETAIL.fullmatch(detail)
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
    batch = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
    if not isinstance(batch, dict) or batch.keys() != {"events"}:
        raise ValueError("Invalid batch fields")
    events = batch["events"]
    if not isinstance(events, list) or len(events) != 8:
        raise ValueError("Invalid event count")
    return tuple(Event.from_json(event) for event in events)


def load_catalog() -> dict[str, list[CatalogItem]]:
    fixture = Path(os.environ["BENCH_FIXTURE_DIR"]) / "catalog.json"
    with fixture.open(encoding="utf-8") as source:
        rows = json.load(source, object_pairs_hook=unique_object)
    items = (
        CatalogItem(row["id"], row["category"], row["name"], row["priceCents"]) for row in rows
    )
    categories = defaultdict(list)
    for item in sorted(items, key=lambda item: item.id):
        categories[item.category].append(item)
    return categories


routes = web.RouteTableDef()
CATALOG = web.AppKey("catalog", dict[str, list[CatalogItem]])
FILES = web.AppKey("files", Path)


@routes.get("/health")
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
    except ValueError, RecursionError:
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


@routes.get("/catalog")
async def catalog_page(request: web.Request) -> web.Response:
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
    matches = request.app[CATALOG].get(category, ())

    return web.json_response(
        {
            "page": page,
            "size": size,
            "total": len(matches),
            "items": [
                {
                    "id": item.id,
                    "category": item.category,
                    "name": item.name,
                    "priceCents": item.price_cents,
                }
                for item in matches[offset : offset + size]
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
        event = WebhookEvent.from_json(
            json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
        )
    except ValueError, RecursionError:
        return web.json_response({"error": "invalid_event"}, status=400, headers=NO_STORE)
    return web.json_response({"accepted": True, "eventId": event.event_id}, headers=NO_STORE)


def check_upload_length(length: int) -> None:
    if length > MAX_MULTIPART_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_MULTIPART_BYTES, actual_size=length)


def upload_field(part) -> str:
    if not isinstance(part, BodyPartReader):
        raise ValueError("Expected a form part")
    # aiohttp strips leading path separators from quoted disposition parameters.
    dispositions = part.headers.getall("Content-Disposition", ())
    if len(dispositions) != 1:
        raise ValueError("Expected one multipart disposition")
    disposition = Message()
    disposition["Content-Disposition"] = dispositions[0]
    field = disposition.get_param("name", header="Content-Disposition")
    filename = disposition.get_param("filename", header="Content-Disposition")
    if (
        disposition.get_content_disposition() != "form-data"
        or field != part.name
        or filename != part.filename
    ):
        raise ValueError("Unexpected multipart disposition")
    return field


async def read_upload(request: web.Request, staged: BinaryIO) -> tuple[str, int, str]:
    content_type = request.headers["Content-Type"]
    # aiohttp strips unmatched quotes when extracting a multipart boundary.
    if '"' in content_type and policy.default.header_factory("Content-Type", content_type).defects:
        raise ValueError("Malformed quoted multipart boundary")
    reader = await request.multipart()
    document_id = None
    file = None
    async for part in reader:
        check_upload_length(request.content.total_raw_bytes)
        field = upload_field(part)
        if field == "documentId" and document_id is None and part.filename is None:
            document_id = await read_document_id(request, part)
        elif (
            field == "file"
            and file is None
            and part.filename is not None
            and UPLOAD_FILENAME.fullmatch(part.filename)
            and part.headers.get("Content-Type", "").lower() == "application/octet-stream"
        ):
            file = await stage_file_part(request, part, staged)
        else:
            raise ValueError("Unexpected form part")
    # Multipart can finish before the HTTP body does. Charge legal epilogue bytes to the raw limit.
    while await request.content.read(COPY_BUFFER_BYTES):
        check_upload_length(request.content.total_raw_bytes)
    check_upload_length(request.content.total_raw_bytes)
    if document_id is None or file is None:
        raise ValueError("Missing form part")
    return document_id, *file


async def read_document_id(request: web.Request, part: BodyPartReader) -> str:
    identifier = bytearray()
    while not part.at_eof():
        chunk = await part.read_chunk(COPY_BUFFER_BYTES)
        check_upload_length(request.content.total_raw_bytes)
        identifier.extend(chunk)
        if len(identifier) > 64:
            raise ValueError("Invalid document ID")
    document_id = identifier.decode("ascii")
    if not IDENTIFIER.fullmatch(document_id):
        raise ValueError("Invalid document ID")
    return document_id


async def stage_file_part(
    request: web.Request, part: BodyPartReader, staged: BinaryIO
) -> tuple[int, str]:
    size = 0
    digest = hashlib.sha256()
    while not part.at_eof():
        chunk = await part.read_chunk(COPY_BUFFER_BYTES)
        size += len(chunk)
        check_upload_length(request.content.total_raw_bytes)
        if size > MAX_FILE_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_FILE_BYTES, actual_size=size)
        if chunk:
            await asyncio.to_thread(staged.write, chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


async def upload(uploads: Path, spool: Path, request: web.Request) -> web.Response:
    if request.content_type != "multipart/form-data":
        return web.json_response({"error": "unsupported_media_type"}, status=415, headers=NO_STORE)
    opening = asyncio.create_task(
        asyncio.to_thread(tempfile.NamedTemporaryFile, mode="wb", dir=spool, delete=False)
    )
    try:
        staged = await asyncio.shield(opening)
        try:
            if request.content_length is not None:
                check_upload_length(request.content_length)
            document_id, size, digest = await read_upload(request, staged)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "body_too_large"}, status=413, headers=NO_STORE)
        except ValueError, AssertionError, ConnectionError, web.HTTPBadRequest, BadHttpMessage:
            return web.json_response({"error": "invalid_upload"}, status=400, headers=NO_STORE)
        try:
            await asyncio.to_thread(publish_upload, staged, uploads / f"{document_id}.bin")
        except FileExistsError:
            return web.json_response({"error": "document_exists"}, status=409, headers=NO_STORE)
    finally:
        # Wait for creation even if the request was cancelled while the worker was opening the file.
        await asyncio.to_thread(discard_staged_upload, await opening)
    return web.json_response(
        {"id": document_id, "bytes": size, "sha256": digest}, status=201, headers=NO_STORE
    )


def publish_upload(staged, destination: Path) -> None:
    staged.close()
    # Both directories are on one volume. Linking preserves a document already at this path.
    os.link(staged.name, destination)


def discard_staged_upload(staged) -> None:
    try:
        staged.close()
    finally:
        os.unlink(staged.name)


@routes.get("/files/{name}", allow_head=False)
async def download(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if DOWNLOAD_FILENAME.fullmatch(name):
        path = request.app[FILES] / name
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                return web.FileResponse(
                    path, headers={**NO_STORE, "Content-Type": "application/octet-stream"}
                )
        except FileNotFoundError:
            pass
    return web.json_response({"error": "file_not_found"}, status=404, headers=NO_STORE)


class RoomPeer:
    def __init__(self, socket: web.WebSocketResponse) -> None:
        self.socket = socket
        self.room: str | None = None
        self.queue: deque[str] = deque()
        self.pending = 0
        self.closed = False
        self.writer: asyncio.Task | None = None
        self.closing: asyncio.Task | None = None

    def offer(self, message: str) -> None:
        if self.closed:
            return
        if self.pending == 64:
            self.close(1013)
            return
        self.pending += 1
        self.queue.append(message)
        if self.writer is None:
            self.writer = asyncio.create_task(self.drain())

    async def drain(self) -> None:
        try:
            while self.queue and not self.closed:
                await self.socket.send_str(self.queue.popleft())
                self.pending -= 1
        except ConnectionError, RuntimeError:
            self.close(1011)
        finally:
            self.writer = None

    def discard(self) -> None:
        self.closed = True
        self.queue.clear()
        if self.writer is not None and self.writer is not asyncio.current_task():
            self.writer.cancel()

    def close(self, code: int) -> None:
        if not self.closed:
            self.discard()
            self.closing = asyncio.create_task(self.socket.close(code=code, drain=False))


def room_message(rooms: dict[str, set[RoomPeer]], sender: RoomPeer, text: str) -> dict:
    try:
        message = json.loads(text, object_pairs_hook=unique_object)
    except ValueError, RecursionError:
        message = None
    invalid = {"type": "error", "code": "invalid_message"}
    if not isinstance(message, dict):
        return invalid
    room = message.get("room")
    if not isinstance(room, str) or not IDENTIFIER.fullmatch(room):
        return invalid
    match message.get("type"):
        case "subscribe" if message.keys() == {"type", "room"}:
            return subscribe(rooms, sender, room)
        case "publish" if message.keys() == {"type", "room", "id", "payload"}:
            event_id, payload = message["id"], message["payload"]
            if (
                not isinstance(event_id, str)
                or not IDENTIFIER.fullmatch(event_id)
                or not isinstance(payload, str)
                or not ROOM_PAYLOAD.fullmatch(payload)
            ):
                return invalid
            if sender.room is not None:
                return {"type": "error", "code": "publisher_must_be_unsubscribed"}
            recipients = [peer for peer in rooms.get(room, ()) if not peer.closed]
            delivery = json.dumps(
                {"type": "message", "room": room, "id": event_id, "payload": payload}
            )
            for peer in recipients:
                peer.offer(delivery)
            return {"type": "published", "id": event_id, "recipients": len(recipients)}
        case _:
            return invalid


def subscribe(rooms: dict[str, set[RoomPeer]], sender: RoomPeer, room: str) -> dict:
    if sender.room is not None and sender.room != room:
        return {"type": "error", "code": "already_subscribed"}
    if sender.room is None:
        sender.room = room
        rooms.setdefault(room, set()).add(sender)
    return {"type": "subscribed", "room": room}


async def websocket(rooms: dict[str, set[RoomPeer]], request: web.Request) -> web.WebSocketResponse:
    socket = web.WebSocketResponse(max_msg_size=MAX_WEB_SOCKET_BYTES + 1, compress=False)
    await socket.prepare(request)
    peer = RoomPeer(socket)
    try:
        async for message in socket:
            if message.type == WSMsgType.BINARY:
                peer.close(1003)
            elif message.type == WSMsgType.TEXT:
                if len(message.data.encode("utf-8")) > MAX_WEB_SOCKET_BYTES:
                    peer.close(1009)
                elif not peer.closed:
                    peer.offer(json.dumps(room_message(rooms, peer, message.data)))
    finally:
        if peer.room is not None:
            members = rooms[peer.room]
            members.remove(peer)
            if not members:
                del rooms[peer.room]
        peer.discard()
        if peer.closing is not None:
            await peer.closing
    return socket


async def serve() -> None:
    port = int(os.environ["PORT"])
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be between 1 and 65535")
    catalog = load_catalog()
    webhook_key = Path(os.environ["BENCH_SIGNING_KEY_FILE"]).read_bytes()
    # Keep the request bytes unchanged for webhook signature verification.
    app = web.Application(client_max_size=MAX_BATCH_BYTES, handler_args={"auto_decompress": False})
    app[CATALOG] = catalog
    app[FILES] = Path(os.environ["BENCH_FIXTURE_DIR"]) / "files"
    app.add_routes(routes)
    app.router.add_post("/events", ingest)
    app.router.add_post(
        "/uploads",
        partial(upload, Path(os.environ["BENCH_UPLOAD_DIR"]), Path(os.environ["BENCH_SPOOL_DIR"])),
    )
    app.router.add_post("/webhooks", partial(webhook, webhook_key))
    app.router.add_get("/ws", partial(websocket, {}), allow_head=False)
    runner = web.AppRunner(app)
    stopped = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", port).start()
        await stopped.wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(serve())
