"""Finite seeded message shapes and an independently replayable per-client sequence."""

import hmac

from harness.corpus import CORPUS_FILE, iter_rows, read_rows, webhook_corpus, websocket_corpus

LEGACY_RECIPE = "seeded-messages-v1"
RECIPE = "seeded-messages-v2"
WEBSOCKET_RECIPE = "seeded-websocket-v3"
RECIPES = (LEGACY_RECIPE, RECIPE, WEBSOCKET_RECIPE)
RECIPE_FILE = "message-recipe.txt"
# Eight-row size blocks and five-request signature groups both fit in 120 rows.
TEMPLATE_COUNT = 120
PUBLISHES_PER_SOCKET = 8


def publisher_depths(concurrency):
    lanes = (concurrency + PUBLISHES_PER_SOCKET - 1) // PUBLISHES_PER_SOCKET
    depth, extra = divmod(concurrency, lanes)
    return [depth + (lane < extra) for lane in range(lanes)]


def message_lane(id_):
    return int(id_[-16:-12], 16)


def lane_suffix(lane, lanes):
    return f"-{lane}" if lanes > 1 else ""


def prepare_templates(workload, root, seed, key, concurrency, recipe=RECIPE):
    if not 1 <= concurrency <= 65536:
        raise ValueError("Message concurrency exceeds the recipe's client ID space")
    if workload == "webhook":
        directory = root / "measurement"
        webhook_corpus(
            directory, seed, TEMPLATE_COUNT, 0, key, inline=True, event_id_first=recipe == RECIPE
        )
        (directory / "signing-key.txt").write_text(key.hex())
    else:
        directory = root
        websocket_corpus(directory, seed, TEMPLATE_COUNT, warmup=0, seconds=1)
    (directory / RECIPE_FILE).write_text(f"{recipe}\n{concurrency}\n")
    return directory


def request_id(base, lane, sequence):
    if len(base) < 20 or not 0 <= lane < 2**16 or not 0 <= sequence < 2**48:
        raise ValueError("Invalid message template identity")
    return f"{base[:-16]}{lane:04x}{sequence:012x}"


def webhook_signature(key, body, expected_status):
    digest = bytearray(hmac.digest(key, body.encode("utf-8"), "sha256"))
    if expected_status == "403":
        digest[0] ^= 1
    return "sha256=" + digest.hex()


def materialize_row(row, id_, lane, sequence, lane_count, key):
    row = row.copy()
    column = 0 if key is not None else 1
    original = row[column]
    if id_ != request_id(original, lane, sequence):
        raise ValueError("Message sequence differs from the seeded template")
    row[column] = id_
    row[-1] = row[-1].replace(original, id_)
    if key is not None:
        row[2] = webhook_signature(key, row[-1], row[1])
        row[3] = row[3].replace(original, id_)
    elif suffix := lane_suffix(lane, lane_count):
        room = row[2]
        row[2] += suffix
        row[-1] = row[-1].replace(f'"room":"{room}"', f'"room":"{row[2]}"')
    return row


def observed_rows(directory, workload):
    """Expand only admitted records and reject skipped, repeated or cross-client IDs."""
    recipe, concurrency = (directory / RECIPE_FILE).read_text().splitlines()
    templates = read_rows(directory / CORPUS_FILE)
    if recipe not in RECIPES or len(templates) != TEMPLATE_COUNT:
        raise ValueError("Unexpected message recipe")
    next_sequence = {}
    webhook = workload == "webhook"
    key = bytes.fromhex((directory / "signing-key.txt").read_text()) if webhook else None
    lane_count = int(concurrency) if webhook else 1
    if not webhook and recipe == WEBSOCKET_RECIPE:
        lane_count = len(publisher_depths(int(concurrency)))
    for id_, _ in iter_rows(directory / "admitted.tsv"):
        lane, sequence = message_lane(id_), int(id_[-12:], 16)
        if lane >= lane_count or sequence != next_sequence.get(lane, 0):
            raise ValueError("Unexpected message sequence in admission log")
        next_sequence[lane] = sequence + 1
        row = templates[(lane * 8 + sequence) % TEMPLATE_COUNT]
        yield materialize_row(row, id_, lane, sequence, lane_count, key)
