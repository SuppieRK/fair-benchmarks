"""The fixed message pool serves longer prefixes without staging additional requests."""

import json

import pytest

from harness.corpus import CORPUS_FILE, read_rows
from harness.message_templates import observed_rows, prepare_templates, request_id


@pytest.mark.parametrize("workload", ["webhook", "websocket"])
def test_message_pool_wraps_with_distinct_replayable_ids(tmp_path, workload):
    directory = prepare_templates(workload, tmp_path, "ab" * 16, b"test-key", 4)
    templates = read_rows(directory / CORPUS_FILE)
    column = 0 if workload == "webhook" else 1
    ids = [
        request_id(templates[i % len(templates)][column], 0, i) for i in range(len(templates) + 1)
    ]
    (directory / "admitted.tsv").write_text("".join(f"{key}\t{i}\n" for i, key in enumerate(ids)))
    rows = list(observed_rows(directory, workload))
    assert len(set(ids)) == len(rows)
    assert rows[-1][column] == ids[-1] != ids[0]
    assert len(rows[0][-1]) == len(rows[-1][-1])
    assert json.loads(rows[-1][-1])["eventId" if workload == "webhook" else "id"] == ids[-1]
    ids[0] = ids[-1]
    (directory / "admitted.tsv").write_text("".join(f"{key}\t{i}\n" for i, key in enumerate(ids)))
    with pytest.raises(ValueError, match="sequence"):
        list(observed_rows(directory, workload))
