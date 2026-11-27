import asyncio
import json
import os
import re
import signal
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web


MAX_BATCH_BYTES = 128 * 1024
NO_STORE = {"Cache-Control": "no-store"}
NOTE = re.compile(r"[ -~]{0,2048}")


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


async def serve() -> None:
    # aiohttp rejects at its configured size. The contract accepts exactly 128 KiB.
    app = web.Application(client_max_size=MAX_BATCH_BYTES + 1)
    app.router.add_get("/health", health)
    app.router.add_post("/events", ingest)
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
