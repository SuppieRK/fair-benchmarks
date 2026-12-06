import pytest
from publication_fixture import RUN, SERVER, WINDOW, qualify_snapshot
from test_cycle_publication import publish_cycle

from harness.message_templates import RECIPE as MESSAGE_RECIPE
from harness.scoring import snapshot_scores


@pytest.mark.parametrize("scenario", ["webhook", "websocket"])
def test_excess_simultaneous_admissions_invalidate_native_evidence(tmp_path, monkeypatch, scenario):
    def edit(i, key, entries, prefix):
        if i != 1 or key != scenario:
            return
        start = entries[prefix + WINDOW]["window"]["start_ns"]
        path = prefix + "windows/measurement-1/"
        if key == "webhook":
            path += "measurement/"
        columns = {"admitted.tsv": {1: start}}
        if key == "webhook":
            columns["received.tsv"] = {3: start, 4: start + 1000}
        else:
            columns["send-outcomes.tsv"] = {1: start + 10}
            columns["received.tsv"] = {1: start + 1000}
        for name, changes in columns.items():
            lines = []
            for line in entries[path + name].decode().splitlines():
                fields = line.split("\t")
                for index, value in changes.items():
                    fields[index] = str(value)
                lines.append("\t".join(fields))
            entries[path + name] = ("\n".join(lines) + "\n").encode()

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    assert not snapshot["scenarios"][scenario]["adapters"][SERVER]["eligible_windows"]
    qualify_snapshot(snapshot)
    assert not snapshot_scores(snapshot)


@pytest.mark.parametrize("change", ["underreported_wire", "misplaced_drain", "wrong_size_band"])
def test_native_download_bytes_and_completions_must_match_seeded_files(
    tmp_path, monkeypatch, change
):
    def edit(i, key, entries, prefix):
        if i != 1 or key != "download":
            return
        path = prefix + "windows/measurement-1/"
        if change == "underreported_wire":
            entries[prefix + WINDOW]["http_message_bytes"]["download"] = 3000
            entries[path + "zrk.json"]["closed_window"]["measured_response_bytes"] = 3000
        elif change == "misplaced_drain":
            entries[path + "worker-1.drain.tsv"] = b"0\t0\n"
        else:
            worker = path + "worker-1.window.tsv"
            entries[worker] = entries[worker].replace(b"measured\t1\t", b"measured\t4\t", 1)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    assert not snapshot["scenarios"]["download"]["adapters"][SERVER]["eligible_windows"]


def test_published_message_workloads_identify_the_recipe_used_for_replay(tmp_path, monkeypatch):
    monkeypatch.setitem(RUN, "target_contract_version", 4)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=4)
    for key in ("webhook", "websocket"):
        scenario = snapshot["scenarios"][key]
        assert scenario["load_profile"]["fixture_recipe"] == MESSAGE_RECIPE
        assert scenario["adapters"][SERVER]["eligible_windows"]
