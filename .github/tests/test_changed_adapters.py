"""Exercise selection without creating a full contributor repository."""

import json

import pytest

from harness import automation
from harness.automation import adapter_matrix


def test_selects_individual_adapters_and_shared_changes(tmp_path):
    for number in range(1, 101):
        language, manifest = ("java", "pom.xml") if number < 80 else ("python", "requirements.txt")
        path = tmp_path / language / f"sample-{number:03}"
        path.mkdir(parents=True)
        (path / manifest).touch()
    full = adapter_matrix(tmp_path)
    assert len(full["include"]) == 100
    assert len({(entry["language"], entry["adapter"]) for entry in full["include"]}) == 100
    assert adapter_matrix(tmp_path, ["README.md"]) == {"include": []}
    first = {"language": "java", "adapter": "sample-001"}
    assert adapter_matrix(tmp_path, ["java/sample-001/Main.java"]) == {"include": [first]}
    mixed = [first, {"language": "python", "adapter": "sample-080"}]
    assert adapter_matrix(tmp_path, ["java/sample-001/Main.java", "python/sample-080/app.py"]) == {
        "include": mixed
    }
    assert adapter_matrix(tmp_path, ["java/pom.xml"])["include"] == full["include"][:79]
    assert adapter_matrix(tmp_path, ["harness/verify.py"]) == full
    assert adapter_matrix(tmp_path, ["compose.yaml"]) == full


def test_java_common_pom_selects_java_adapters_without_becoming_one(tmp_path):
    for language, name, manifest in (
        ("java", "common", "pom.xml"),
        ("java", "javalin", "pom.xml"),
        ("python", "aiohttp", "requirements.txt"),
    ):
        module = tmp_path / language / name
        module.mkdir(parents=True)
        (module / manifest).touch()
    javalin = {"language": "java", "adapter": "javalin"}
    aiohttp = {"language": "python", "adapter": "aiohttp"}
    assert adapter_matrix(tmp_path) == {"include": [javalin, aiohttp]}
    assert adapter_matrix(tmp_path, ["java/common/pom.xml"]) == {"include": [javalin]}


def test_control_id_is_reserved_for_the_frozen_reference(tmp_path):
    directory = tmp_path / "python/aiohttp-control"
    directory.mkdir(parents=True)
    (directory / "requirements.txt").touch()
    with pytest.raises(ValueError, match="reserved"):
        adapter_matrix(tmp_path)


@pytest.mark.parametrize(
    ("changed", "build_native"),
    [
        ("harness/third_party/zrk/closed-window.patch", True),
        ("harness/measure.py", True),
        ("harness/zrk_build.py", True),
        ("harness/http_templates.py", True),
        ("harness/workloads/upload.lua", True),
        ("site/src/pages/index.astro", False),
    ],
)
def test_pr_selection_outputs_native_checks_and_adapter_matrix(
    tmp_path, monkeypatch, changed, build_native
):
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(automation, "changed_paths", lambda _: [changed])
    automation.action_selection()
    values = {}
    for line in output.read_text().splitlines():
        key, value = line.split("=", 1)
        values[key] = value
    assert json.loads(values["native"]) is build_native
    assert bool(json.loads(values["matrix"])["include"]) is build_native
