"""Exercise selection without creating a full contributor repository."""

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
