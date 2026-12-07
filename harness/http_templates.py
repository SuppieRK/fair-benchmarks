"""The finite templates and fixed-width substitutions used by closed-window HTTP clients."""

import hashlib
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import islice

from harness.corpus import CORPUS_FILE, EVENTS, FILES, event_payload, plan, write_rows
from harness.events import wire
from harness.http_window import cyclic_slot
from harness.multipart import part

LEGACY_RECIPE = "seeded-http-v1"
RECIPE = "seeded-http-v2"
RECIPES = (LEGACY_RECIPE, RECIPE)
TEMPLATES = 128
TOKEN_BYTES = 12  # Four hex digits for the connection and eight for its sequence.
MAX_CONNECTIONS = 2**16
MAX_SEQUENCE = 2**32 - 1


def capacity(issued, exhausted, recipe=RECIPE):
    if len(issued) > MAX_CONNECTIONS or max(issued) > MAX_SEQUENCE + 1:
        raise ValueError("HTTP admissions exceed the recipe identity range")
    return {
        "recipe": recipe,
        "templates": TEMPLATES,
        "busiest_connection_rows": max(issued),
        "exhausted_connections": exhausted,
    }


def staged_http_bytes(scenario):
    centers = EVENTS if scenario == "json" else FILES
    # The complete balanced pool has exactly the band mean. Allow one filesystem
    # block per payload plus framing, manifests and the small replay records.
    return TEMPLATES * (sum(centers) // len(centers) + 8192) + 65536


def json_templates(directory, seed):
    directory.mkdir(parents=True)
    with (directory / CORPUS_FILE).open("wb") as file:
        for row in islice(plan(seed, TEMPLATES, TEMPLATES, 32, EVENTS, 2), TEMPLATES):
            # Two ten-digit IDs use different residues modulo eight from the six
            # untouched IDs. The five-digit duration can vary without resizing JSON.
            random = list(row.random)
            random[0] = random[3] = 125000000
            random[2] = 10000
            body, answer = event_payload(replace(row, random=tuple(random)))
            file.write(body + b"\t" + wire(answer) + b"\n")


@lru_cache(maxsize=32)
def json_body_sizes(seed):
    return tuple(
        row.size for row in islice(plan(seed, TEMPLATES, TEMPLATES, 32, EVENTS, 2), TEMPLATES)
    )


@lru_cache(maxsize=32)
def json_length_prefix(seed):
    sizes = json_body_sizes(seed)
    prefix = [0]
    for size in sizes * 2:
        prefix.append(prefix[-1] + size)
    return prefix


def admitted_json_bytes(seed, issued):
    prefix = json_length_prefix(seed)
    total = 0
    for connection, count in enumerate(issued):
        start = cyclic_slot(connection, 0, TEMPLATES)
        cycles, tail = divmod(count, TEMPLATES)
        total += cycles * prefix[TEMPLATES] + prefix[start + tail] - prefix[start]
    return total


@dataclass(frozen=True)
class UploadTemplate:
    body: bytes
    media: str
    size: int
    offsets: tuple[int, int]
    file_offset: int


def upload_template(seed, row, recipe):
    identity = hashlib.sha256(f"{seed}:{row.slot}".encode()).hexdigest()
    marker = b"0" * TOKEN_BYTES
    document = b"up-" + seed.encode() + marker
    # The document ID grows by 24 bytes versus the original corpus. Shorten each
    # of the three multipart delimiters by eight to preserve total request size.
    boundary = "bench-" + identity[20:44]
    fixed = hashlib.shake_128(f"{seed}:{row.slot}".encode()).digest(row.size - TOKEN_BYTES)
    file = part(
        "file",
        fixed + marker if recipe == LEGACY_RECIPE else marker + fixed,
        "sample-" + "x" * (24 + row.envelope) + ".bin",
        "application/octet-stream",
    )
    fields = [part("documentId", document), file]
    if int(identity[52:54], 16) % 2:
        fields.reverse()
    delimiter = b"--" + boundary.encode()
    body = bytearray()
    offsets = []
    for field in fields:
        body.extend(delimiter + b"\r\n" + field)
        if field is file:
            file_offset = len(body) - row.size
        offsets.append(
            file_offset if field is file and recipe == RECIPE else len(body) - TOKEN_BYTES
        )
        body.extend(b"\r\n")
    body.extend(delimiter + b"--\r\n")
    return UploadTemplate(
        bytes(body),
        f"multipart/form-data; boundary={boundary}",
        row.size,
        tuple(offsets),
        file_offset,
    )


@lru_cache(maxsize=1)
def upload_templates(seed, recipe=RECIPE):
    rows = islice(plan(seed, TEMPLATES, TEMPLATES, 0, FILES, 64), TEMPLATES)
    return tuple(upload_template(seed, row, recipe) for row in rows)


def write_upload_templates(directory, seed):
    directory.mkdir(parents=True)
    rows = []
    for index, template in enumerate(upload_templates(seed)):
        name = f"{index}.multipart"
        (directory / name).write_bytes(template.body)
        rows.append((name, template.media, template.size, *template.offsets))
    write_rows(directory / CORPUS_FILE, rows)


def expected_upload(seed, connection, sequence, recipe=RECIPE):
    if not (0 <= connection < MAX_CONNECTIONS and 0 <= sequence <= MAX_SEQUENCE):
        raise ValueError("Upload identity outside the recipe range")
    template = upload_templates(seed, recipe)[cyclic_slot(connection, sequence, TEMPLATES)]
    token = f"{connection:04x}{sequence:08x}"
    file = memoryview(template.body)[template.file_offset : template.file_offset + template.size]
    if recipe == LEGACY_RECIPE:
        digest = hashlib.sha256(file[:-TOKEN_BYTES])
        digest.update(token.encode())
    else:
        digest = hashlib.sha256(token.encode())
        digest.update(file[TOKEN_BYTES:])
    return f"up-{seed}{token}", template.size, digest.hexdigest(), len(template.body)
