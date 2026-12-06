"""The finite templates and fixed-width substitutions used by closed-window HTTP clients."""

import hashlib
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import islice

from harness.corpus import CORPUS_FILE, EVENTS, FILES, event_payload, plan, write_rows
from harness.events import wire
from harness.http_window import cyclic_slot
from harness.multipart import part

RECIPE = "seeded-http-v1"
TEMPLATES = 128
TOKEN_BYTES = 12  # Four hex digits for the connection and eight for its sequence.
MAX_CONNECTIONS = 2**16
MAX_SEQUENCE = 2**32 - 1


def capacity(issued, exhausted):
    if len(issued) > MAX_CONNECTIONS or max(issued) > MAX_SEQUENCE + 1:
        raise ValueError("HTTP admissions exceed the recipe identity range")
    return {
        "recipe": RECIPE,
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


@dataclass(frozen=True)
class UploadTemplate:
    body: bytes
    media: str
    size: int
    offsets: tuple[int, int]
    file_prefix_hash: object


def upload_template(seed, row):
    identity = hashlib.sha256(f"{seed}:{row.slot}".encode()).hexdigest()
    marker = b"0" * TOKEN_BYTES
    document = b"up-" + seed.encode() + marker
    # The document ID grows by 24 bytes versus the original corpus. Shorten each
    # of the three multipart delimiters by eight to preserve total request size.
    boundary = "bench-" + identity[20:44]
    prefix = hashlib.shake_128(f"{seed}:{row.slot}".encode()).digest(row.size - TOKEN_BYTES)
    file = part(
        "file",
        prefix + marker,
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
        offsets.append(len(body) - TOKEN_BYTES)
        body.extend(b"\r\n")
    body.extend(delimiter + b"--\r\n")
    return UploadTemplate(
        bytes(body),
        f"multipart/form-data; boundary={boundary}",
        row.size,
        tuple(offsets),
        hashlib.sha256(prefix),
    )


@lru_cache(maxsize=1)
def upload_templates(seed):
    rows = islice(plan(seed, TEMPLATES, TEMPLATES, 0, FILES, 64), TEMPLATES)
    return tuple(upload_template(seed, row) for row in rows)


def write_upload_templates(directory, seed):
    directory.mkdir(parents=True)
    rows = []
    for index, template in enumerate(upload_templates(seed)):
        name = f"{index}.multipart"
        (directory / name).write_bytes(template.body)
        rows.append((name, template.media, template.size, *template.offsets))
    write_rows(directory / CORPUS_FILE, rows)


def expected_upload(seed, connection, sequence):
    if not (0 <= connection < MAX_CONNECTIONS and 0 <= sequence <= MAX_SEQUENCE):
        raise ValueError("Upload identity outside the recipe range")
    template = upload_templates(seed)[cyclic_slot(connection, sequence, TEMPLATES)]
    token = f"{connection:04x}{sequence:08x}"
    digest = template.file_prefix_hash.copy()
    digest.update(token.encode())
    return f"up-{seed}{token}", template.size, digest.hexdigest(), len(template.body)
