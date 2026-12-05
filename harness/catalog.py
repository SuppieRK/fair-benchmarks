"""Catalog fixture generation and independent page expectations."""

import json
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from harness.events import wire
from harness.lifecycle import CATALOG


def records_from_words(words):
    categories = [f"cat-{row[0]}-{row[1]}" for row in words[:16]]
    return CATALOG + [
        {
            "id": 1000 + (row[0] % 1048576) * 16384 + i,
            "category": categories[row[1] % 32 if row[1] % 32 < 16 else row[1] % 8],
            "name": f"Item {row[2]} "
            + ("edition", '"special"', "part\\kit", "set\tpack")[row[3] % 4],
            "priceCents": 100 + row[4] % 100000,
        }
        for i, row in enumerate(words[16:])
    ]


def group_catalog(records):
    groups = defaultdict(list)
    for record in records:
        groups[record["category"]].append(record)
    return {
        category: sorted(items, key=lambda row: row["id"]) for category, items in groups.items()
    }


def page_of(groups, category, page, size):
    items = groups.get(category, [])
    start = (page - 1) * size
    return {"page": page, "size": size, "total": len(items), "items": items[start : start + size]}


@contextmanager
def changed_price(fixture, id_):
    original = fixture.read_bytes()
    records = json.loads(original)
    for item in records:
        if item["id"] == id_:
            item["priceCents"] += 1
            break
    with tempfile.TemporaryDirectory(dir=fixture.parent) as scratch:
        replacement = Path(scratch) / fixture.name
        backup = Path(scratch) / "original.json"
        backup.hardlink_to(fixture)
        replacement.write_bytes(wire(records))
        replacement.replace(fixture)
        try:
            yield
        finally:
            backup.replace(fixture)
