import base64
import json
from pathlib import Path

import pytest

from harness import publish_results

TAG = "benchmark-128-2"
RECORD = {"tag": TAG, "revision": "a" * 40, "digest": "sha256:" + "b" * 64}
OTHER = {**RECORD, "tag": "benchmark-9-1"}
REASON = "Control hardware changed during the run."
DATE = "2024-02-29"
DISPATCH = {
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REF": "refs/heads/develop",
    "GITHUB_REPOSITORY": "org/project",
    "BENCHMARK_RELEASE_TAG": TAG,
    "BENCHMARK_WITHDRAWAL_REASON": " " + REASON + " ",
    "BENCHMARK_WITHDRAWAL_DATE": DATE,
}
ENDPOINT = "repos/org/project/contents/benchmark-releases.json"


@pytest.mark.parametrize(
    ("immutable", "writer", "history", "protect_deletion", "error"),
    [
        (True, "always", "never", True, None),
        (False, "always", "never", True, "immutable"),
        (True, "never", "never", True, "creation"),
        (True, "pull_requests_only", "never", True, "creation"),
        (True, "always", "always", True, "non_fast_forward"),
        (True, "always", "never", False, "deletion"),
        (True, "always", "never", True, "pull_request"),
    ],
)
def test_publisher_setup_checks_access_without_writing(
    monkeypatch, immutable, writer, history, protect_deletion, error
):
    protections = [{"type": "non_fast_forward", "ruleset_id": 2}]
    if protect_deletion:
        protections.append({"type": "deletion", "ruleset_id": 2})
    responses = {
        ("api", "repos/org/project/immutable-releases"): {"enabled": immutable},
        ("api", "repos/org/project/rulesets/1"): {"current_user_can_bypass": writer},
        ("api", "repos/org/project/rulesets/2"): {"current_user_can_bypass": history},
    }

    def github(*args):
        if args == (
            "api",
            "--paginate",
            "repos/org/project/rules/branches/benchmark-release-index",
            "--jq",
            ".[] | @json",
        ):
            rules = [{"type": kind, "ruleset_id": 1} for kind in ("creation", "update")]
            if error == "pull_request":
                rules.append({"type": "pull_request", "ruleset_id": 2})
            return "\n".join(map(json.dumps, rules + protections))
        return json.dumps(responses[args])

    monkeypatch.setattr(publish_results, "github", github)
    if error:
        with pytest.raises(ValueError, match=error):
            publish_results.main(DISPATCH, "check-access")
    else:
        publish_results.main(DISPATCH, "check-access")


@pytest.fixture
def index(monkeypatch):
    state = {"records": [OTHER, RECORD], "commits": []}

    def github(*args):
        if args == ("api", "repos/org/project/git/matching-refs/heads/benchmark-release-index"):
            return b'[{"ref":"refs/heads/benchmark-release-index"}]'
        if args[:2] == ("api", ENDPOINT + "?ref=benchmark-release-index"):
            if state.get("large"):
                return json.dumps({"encoding": "none", "sha": "current-blob", "content": ""})
            content = base64.b64encode(json.dumps(state["records"]).encode()).decode()
            return json.dumps({"content": content, "sha": "current-blob"})
        if args[:2] == ("api", "repos/org/project/git/blobs/current-blob"):
            return json.dumps(state["records"]).encode()
        assert args[:4] == ("api", "--method", "PUT", ENDPOINT)
        assert args[4] == "--input"
        fields = json.loads(Path(args[5]).read_bytes())
        assert fields["sha"] == "current-blob"
        assert fields["branch"] == "benchmark-release-index"
        state["records"] = json.loads(base64.b64decode(fields["content"]))
        state["commits"].append(fields["message"])
        return b"{}"

    monkeypatch.setattr(publish_results, "github", github)
    return state


def test_withdrawal_appends_one_reviewed_decision_to_the_selected_record(index):
    publish_results.main(DISPATCH, "withdraw")
    assert index["records"] == [OTHER, {**RECORD, "withdrawal": {"date": DATE, "reason": REASON}}]
    assert len(index["commits"]) == 1
    assert all(value in index["commits"][0] for value in (TAG, DATE, REASON))


def test_withdrawal_retry_accepts_only_the_original_decision(index):
    publish_results.main(DISPATCH, "withdraw")
    publish_results.main({**DISPATCH, "BENCHMARK_WITHDRAWAL_REASON": REASON}, "withdraw")
    for field, change in (
        ("BENCHMARK_WITHDRAWAL_DATE", "2024-03-01"),
        ("BENCHMARK_WITHDRAWAL_REASON", "Different decision."),
    ):
        with pytest.raises(ValueError, match="already withdrawn"):
            publish_results.main({**DISPATCH, field: change}, "withdraw")
    assert len(index["commits"]) == 1
    assert index["records"][1]["withdrawal"] == {"reason": REASON, "date": DATE}


def test_withdrawal_updates_an_index_larger_than_one_megabyte(index):
    history = [{**RECORD, "tag": f"benchmark-{i}-1"} for i in range(1, 7001)]
    index.update(records=[*history, RECORD], large=True)
    publish_results.main(DISPATCH, "withdraw")
    assert index["records"][:-1] == history
    assert index["records"][-1]["withdrawal"] == {"date": DATE, "reason": REASON}


def test_republishing_preserves_withdrawal_and_rejects_replaced_evidence(index):
    publish_results.main(DISPATCH, "withdraw")
    run = {"head_sha": RECORD["revision"]}
    asset = {"name": "snapshot.json", "state": "uploaded", "digest": RECORD["digest"]}
    release = {"assets": [asset]}
    publish_results.record_release("org/project", TAG, run, release)
    with pytest.raises(ValueError, match="differs"):
        publish_results.record_release("org/project", TAG, {"head_sha": "f" * 40}, release)
    with pytest.raises(ValueError, match="differs"):
        publish_results.record_release(
            "org/project", TAG, run, {"assets": [{**asset, "digest": "sha256:" + "d" * 64}]}
        )
    assert len(index["commits"]) == 1
    assert index["records"][1] == {**RECORD, "withdrawal": {"date": DATE, "reason": REASON}}
    publish_results.record_release("org/project", "benchmark-129-1", run, release)
    assert index["records"] == [
        {**RECORD, "withdrawal": {"date": DATE, "reason": REASON}},
        {**RECORD, "tag": "benchmark-129-1"},
        OTHER,
    ]


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("BENCHMARK_RELEASE_TAG", "benchmark-0-1", "tag"),
        ("BENCHMARK_RELEASE_TAG", "benchmark-999-1", "indexed"),
        ("BENCHMARK_WITHDRAWAL_REASON", "    ", "reason"),
        ("BENCHMARK_WITHDRAWAL_REASON", "a" * 501, "reason"),
        ("BENCHMARK_WITHDRAWAL_REASON", "good\nreason", "reason"),
        ("BENCHMARK_WITHDRAWAL_REASON", "good\r", "reason"),
        ("BENCHMARK_WITHDRAWAL_REASON", "\x1breason", "reason"),
        ("BENCHMARK_WITHDRAWAL_REASON", "reason\u2029change", "reason"),
        ("BENCHMARK_WITHDRAWAL_REASON", "\u00a0reason", "reason"),
        ("BENCHMARK_WITHDRAWAL_REASON", "\ufeffreason", "reason"),
        ("BENCHMARK_WITHDRAWAL_DATE", "2025-02-29", "date"),
        ("BENCHMARK_WITHDRAWAL_DATE", "20240229", "date"),
        ("BENCHMARK_WITHDRAWAL_DATE", "0000-01-01", "date"),
        ("GITHUB_EVENT_NAME", "push", "develop"),
        ("GITHUB_REF", "refs/heads/main", "develop"),
    ],
)
def test_invalid_dispatch_preserves_the_index(index, field, value, error):
    with pytest.raises(ValueError, match=error):
        publish_results.main({**DISPATCH, field: value}, "withdraw")
    assert index["commits"] == []


@pytest.mark.parametrize(
    "extra",
    [
        RECORD,
        {**OTHER, "tag": "bad-tag"},
        {**OTHER, "revision": "no revision"},
        {**OTHER, "digest": "broken"},
        {**OTHER, "withdrawal": None},
        {**OTHER, "withdrawal": {"date": DATE}},
        {**OTHER, "withdrawal": {"date": DATE, "reason": REASON, "changed": True}},
        {**OTHER, "withdrawal": {"date": DATE, "reason": None}},
        {**OTHER, "withdrawal": {"date": DATE, "reason": " trailing "}},
        {**OTHER, "withdrawal": {"date": "2025-02-29", "reason": REASON}},
    ],
)
def test_ambiguous_or_malformed_history_blocks_new_decisions(index, extra):
    index["records"] = [RECORD, extra]
    with pytest.raises(ValueError):
        publish_results.main(DISPATCH, "withdraw")
    assert index["commits"] == []
