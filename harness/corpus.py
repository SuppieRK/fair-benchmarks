"""Seeded load corpora with the existing byte-size and request-order profiles."""

import hashlib
import re
import struct
import subprocess
from dataclasses import dataclass
from secrets import token_hex

from harness.catalog import group_catalog, page_of, records_from_words
from harness.events import event, event_receipt, wire
from harness.multipart import part
from harness.webhook import signature

FILES = (5120, 15360, 66560, 263168)
EVENTS = (1100, 2350, 6000, 12510)
WEBHOOK = (512, 1024, 2048, 3584)
ROOMS = (128, 512, 2048, 4096)
CORPUS_FILE = "corpus.tsv"


def fixed_seed(name, value=None):
    if not value:
        return token_hex(16)
    if name == "json" and re.fullmatch(r"0|[1-9]\d{0,9}", value) and int(value) <= 4294967295:
        return f"{int(value):032x}"
    if not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError(f"BENCH_{name.upper()}_SEED must contain 32 lowercase hexadecimal digits")
    return value


def aes_bytes(seed, stream, size):
    return subprocess.run(
        ["openssl", "enc", "-aes-128-ctr", "-K", seed, "-iv", f"{stream:016x}{0:016x}"],
        input=bytes(size),
        stdout=subprocess.PIPE,
        check=True,
    ).stdout


def words(seed, stream, rows, width):
    return list(struct.iter_unpack(f"={width}I", aes_bytes(seed, stream, rows * 4 * width)))


@dataclass(frozen=True)
class Payload:
    size: int
    slot: int
    envelope: int
    random: tuple


def plan(seed, count, planned, offset, centers, stride):
    assert count % 8 == planned % 8 == 0 and planned <= count
    random = words(seed, offset + 65536, count + 1, 32)
    for start in range(0, count + 1, 8):
        if start == planned:
            yield Payload(
                sum(centers) // len(centers) + (offset == 0), 1000000 + offset, 0, random[count]
            )
        block = offset + start // 8
        entries = []
        for i in range(start, min(start + 8, count)):
            pair = random[i - i % 2]
            direction = 1 if i % 2 == pair[1] % 2 else -1
            delta = stride * block + (1 + pair[0] % 2 if stride == 2 else 16 + pair[0] % 32)
            entries.append(
                Payload(
                    centers[(i % 8) // 2] + direction * delta,
                    offset * 8 + i,
                    direction * (pair[2] % 16),
                    random[i],
                )
            )
        yield from sorted(entries, key=lambda row: row.random[30])


def repeat(text, size):
    return (text * ((size + len(text) - 1) // len(text)))[:size]


def event_payload(row):
    r = row.random
    events = [
        event(
            (r[3 * i] % 268435455) * 8 + i + 1,
            "click" if r[3 * i + 1] % 2 == 0 else "view",
            r[3 * i + 2] % 60001,
            "",
        )
        for i in range(8)
    ]
    body = {"events": events}
    room = row.size - len(wire(body)) - 8 - r[25] % 96
    base = room // 8
    for i, item in enumerate(events):
        jitter = r[26 + i // 2] % (base // 4 + 1)
        size = base + (i < room % 8) + (jitter if i % 2 == 0 else -jitter)
        note = repeat(f"note-{r[3 * i]}-{r[3 * i + 2]} ", size)
        if r[3 * i + 1] % 4 < 2:
            note = '"' + note[1:]
        assert len(note) <= 2048
        item["note"] = note
    payload = wire(body)
    assert len(payload) <= row.size
    return payload.ljust(row.size, b" "), event_receipt(events)


def event_corpus(path, seed, count, planned, offset):
    with path.open("wb") as file:
        for row in plan(seed, count, planned, offset, EVENTS, 2):
            payload, expected = event_payload(row)
            file.write(payload + b"\t" + wire(expected) + b"\n")


def write_rows(path, rows):
    with path.open("w", encoding="utf-8", newline="\n") as file:
        for row in rows:
            file.write("\t".join(str(value) for value in row) + "\n")


def iter_rows(path):
    with path.open(encoding="utf-8") as file:
        for line in file:
            yield line.rstrip("\r\n").split("\t")


def read_rows(path):
    return list(iter_rows(path))


def file_corpus(directory, seed, count, planned, offset, *, served=None, payload_bytes=aes_bytes):
    directory.mkdir(parents=True, exist_ok=True)
    records, sizes = [], []
    for row in plan(seed, count, planned, offset, FILES, 64):
        name_hash = hashlib.sha256(f"{seed}:{row.slot}".encode()).hexdigest()
        payload = payload_bytes(seed, row.slot, row.size)
        digest = hashlib.sha256(payload).hexdigest()
        if served is not None:
            name = f"dl-{name_hash[:20]}.bin"
            saved = directory / "files" / name
            saved.parent.mkdir(exist_ok=True)
            saved.write_bytes(payload)
            target = served / name
            target.write_bytes(payload)
            target.chmod(0o444)
            records.append((name, row.size, digest))
            sizes.append((row.size,))
        else:
            document = f"up-{name_hash[:20]}"
            boundary = f"bench-{name_hash[20:52]}"
            name = document + ".multipart"
            filename = "sample-" + "x" * (24 + row.envelope) + ".bin"
            form = [
                part("documentId", document.encode()),
                part("file", payload, filename, "application/octet-stream"),
            ]
            if int(name_hash[52:54], 16) % 2:
                form.reverse()
            delimiter = f"--{boundary}".encode()
            request = (
                b"".join(delimiter + b"\r\n" + item + b"\r\n" for item in form)
                + delimiter
                + b"--\r\n"
            )
            (directory / name).write_bytes(request)
            records.append(
                (name, f"multipart/form-data; boundary={boundary}", document, row.size, digest)
            )
            sizes.append((len(request), row.size))
    write_rows(directory / CORPUS_FILE, records)
    write_rows(directory / "payload-sizes.tsv", sizes)


def catalog_fixture(seed):
    return records_from_words(words(seed, 1, 16400, 8))


def catalog_corpus(directory, seed, records):
    groups = {
        name: items for name, items in group_catalog(records).items() if name.startswith("cat-")
    }
    categories = sorted(groups)
    assert len(categories) == 16 and all(len(items) > 300 for items in groups.values())
    random = words(seed, 2, 2880, 8)
    pairs = sorted(range(1600), key=lambda index: random[index][0])
    rows = []
    kinds = ("first", "first", "middle", "middle", "last", "last", "past_end", "absent")
    orders = ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))
    for start in range(0, 1280, 8):
        block = []
        for index in range(start, start + 8):
            pair, r, kind = pairs[index], random[1600 + index], kinds[index - start]
            size = pair % 100 + 1
            category = categories[pair // 100] if kind != "absent" else f"cat-{r[1]}-{r[2]}"
            total = len(groups.get(category, []))
            last = (total + size - 1) // size
            if kind in {"first", "absent"}:
                page = 1
            elif kind == "middle":
                page = 2 + r[3] % (last - 2)
            elif kind == "last":
                page = last
            else:
                page = last + 1 + r[3] % 3
            parameters = (f"category={category}", f"page={page}", f"size={size}")
            query = "&".join(parameters[part] for part in orders[r[4] % len(orders)])
            block.append(
                (
                    r[0],
                    f"/catalog?{query}",
                    wire(page_of(groups, category, page, size)).decode(),
                    kind,
                )
            )
        rows.extend(item[1:] for item in sorted(block, key=lambda item: item[0]))
    for name, subset in (("warmup", rows[:256]), ("measurement", rows[256:])):
        path = directory / name
        path.mkdir()
        write_rows(path / CORPUS_FILE, subset)
        write_rows(path / "requests.txt", ((path_,) for path_, _, _ in subset))
        write_rows(path / "expected.ndjson", ((expected,) for _, expected, _ in subset))


def bounded_rows(seed, count, centers):
    """Keep the per-band spread bounded when high rates require large corpora."""
    for start in range(0, count, 128):
        stream = hashlib.sha256(f"{seed}:{start}".encode()).hexdigest()[:32]
        size = min(128, count - start)
        padded = (size + 7) // 8 * 8
        yield from list(plan(stream, padded, padded, 0, centers, 2))[:size]


def rejected_webhook_indices(rows, count, inline):
    if inline:
        return {
            min(range(start, start + 5), key=lambda index: rows[index].random[29])
            for start in range(0, count - 4, 5)
        }
    return set(sorted(range(count), key=lambda index: rows[index].random[29])[: count // 5])


def webhook_body(row, event_id_first):
    r = row.random
    event_id = f"wh-{r[0]}-{r[1]}-{r[2]}"
    event = {
        "eventId": event_id,
        "documentId": f"doc-{r[3]}",
        "kind": "document.uploaded" if r[4] % 2 == 0 else "document.deleted",
        "detail": "",
    }
    detail = repeat(f"note-{r[6]}-{r[7]} ", row.size - len(wire(event)) - 3 - r[5] % 32)
    event["detail"] = '"' + detail[1:] if r[8] % 2 == 0 else detail
    if r[9] % 2 == 0:
        event = dict(reversed(list(event.items())))
        if event_id_first:
            event = {"eventId": event_id, **event}
    return event_id, wire(event).ljust(row.size, b" ")


def webhook_corpus(directory, seed, count, offset, key, *, inline=False, event_id_first=False):
    requests = directory / "requests"
    directory.mkdir(parents=True, exist_ok=True)
    if not inline:
        requests.mkdir()
    rows = (
        list(bounded_rows(seed, count, WEBHOOK))
        if inline
        else list(plan(seed, count, count, offset, WEBHOOK, 2))[:count]
    )
    rejected = rejected_webhook_indices(rows, count, inline)
    records = []
    for index, row in enumerate(rows):
        r = row.random
        event_id, body = webhook_body(row, event_id_first)
        if not inline:
            (requests / f"{event_id}.json").write_bytes(body)
        digest = signature(key, body)
        status, expected = 200, {"accepted": True, "eventId": event_id}
        if index in rejected:
            index = 7 + r[10] % 64
            digit = (int(digest[index], 16) + r[11] % 15 + 1) % 16
            digest = digest[:index] + f"{digit:x}" + digest[index + 1 :]
            status, expected = 403, {"error": "invalid_signature"}
        record = (event_id, status, digest, wire(expected).decode())
        records.append((*record, body.decode()) if inline else record)
    write_rows(directory / CORPUS_FILE, records)


def websocket_corpus(directory, seed, rate, *, warmup=2, seconds=8):
    names_hash = hashlib.sha256(f"reliable-benchmarks:rooms:{seed}".encode()).hexdigest()
    alpha, beta, empty = tuple(f"room-{names_hash[index : index + 20]}" for index in (0, 20, 40))
    write_rows(directory / "rooms.tsv", [(alpha, beta, empty)])
    records = []
    for phase, count, offset in (
        ("warmup", rate * warmup, 0),
        ("measured", rate * seconds, rate * warmup // 8),
    ):
        rows = (
            list(bounded_rows(seed, count, ROOMS))
            if not warmup
            else list(plan(seed, count, count, offset, ROOMS, 2))[:count]
        )
        for start in range(0, count, 8):
            ranked = sorted(rows[start : start + 8], key=lambda row: row.random[24])
            assigned = zip(
                ranked, (alpha, alpha, alpha, alpha, alpha, beta, beta, empty), strict=True
            )
            for row, room in sorted(assigned, key=lambda item: item[0].random[30]):
                r = row.random
                id_ = f"msg-{r[0]}-{r[1]}-{r[2]}"
                payload = repeat(f'content-{r[3]}-{r[4]} " ', row.size)
                records.append(
                    (
                        phase,
                        id_,
                        room,
                        wire(
                            {"type": "publish", "id": id_, "room": room, "payload": payload}
                        ).decode(),
                    )
                )
    write_rows(directory / CORPUS_FILE, records)


def payload_sizes(rows, planned, completed, wire_mean, file_mean=0):
    assert completed in {planned, planned + 1} and len(rows) >= completed
    selected = rows[:completed]
    sizes = [int(row[0]) for row in selected]
    assert len(set(sizes)) == completed and min(sizes) > 0 and sum(sizes) == completed * wire_mean
    result = {
        "requests": completed,
        "distinct_sizes": completed,
        "wire_bytes": {
            "min": min(sizes),
            "max": max(sizes),
            "mean": wire_mean,
            "total": sum(sizes),
        },
    }
    if file_mean:
        files = [int(row[1]) for row in selected]
        assert (
            len(set(files)) == completed and min(files) > 0 and sum(files) == completed * file_mean
        )
        result["file_bytes"] = {"mean": file_mean, "total": sum(files)}
    return result
