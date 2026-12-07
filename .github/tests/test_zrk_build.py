"""Exercise the pinned transport-tool build without downloads or load generation."""

import os
import subprocess
import sys
import tarfile

import pytest

from harness import zrk_build
from harness.runtime import sha256_file


def prepare_source(path, monkeypatch):
    path.mkdir()
    git = ["git", "-C", str(path)]
    environment = {
        **{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    subprocess.run([*git, "init", "--quiet", "--template="], env=environment, check=True)
    package = path / "build.zig.zon"
    package.write_text("fixture dependency manifest\n")
    transport = path / "window.txt"
    transport.write_text("stock transport\n")
    subprocess.run([*git, "add", "."], env=environment, check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Build Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "Unpatched transport fixture",
        ],
        env=environment,
        check=True,
    )
    revision = subprocess.check_output([*git, "rev-parse", "HEAD"], env=environment, text=True)
    transport.write_text("closed-window transport\n")
    patch = path.parent / "closed-window.patch"
    patch.write_bytes(subprocess.check_output([*git, "diff"], env=environment))
    monkeypatch.setattr(zrk_build, "ZRK_SOURCE", str(path))
    monkeypatch.setattr(zrk_build, "ZRK_REVISION", revision.strip())
    monkeypatch.setattr(zrk_build, "ZRK_PATCH", patch)
    monkeypatch.setattr(zrk_build, "DEPENDENCY_MANIFEST_SHA256", sha256_file(package))


def prepare_compiler(path):
    compiler = path / "zig"
    compiler.write_text(
        rf"""#!{sys.executable}
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["version"]:
    print({zrk_build.ZIG_VERSION!r})
else:
    assert Path("window.txt").read_text().strip() == "closed-window transport"
    assert "-Dtarget={zrk_build.TARGET}" in args
    markers = Path("fixtures-checked.txt")
    if "test" in args:
        with markers.open("a") as log:
            log.write(args[-1] + "\n")
    else:
        assert set(markers.read_text().splitlines()) == {{
            "-Dtest-filter=" + name for name in {zrk_build.TEST_FILTERS!r}
        }}
        assert "-Dstrip=true" in args
        binary = Path(args[args.index("--prefix") + 1]) / "bin/zrk"
        binary.parent.mkdir(parents=True)
        binary.write_text({f"#!{sys.executable}\nimport sys\nprint('zrk {zrk_build.ZRK_VERSION}' if sys.argv[1] == '--version' else '--closed-window')\n"!r})
        binary.chmod(0o700)
"""
    )
    compiler.chmod(0o700)


def test_build_verifies_and_packages_the_patched_tool(tmp_path, monkeypatch):
    prepare_source(tmp_path / "upstream", monkeypatch)
    compiler_directory = tmp_path / zrk_build.ZIG_DISTRIBUTION
    compiler_directory.mkdir()
    prepare_compiler(compiler_directory)

    def download_fixture(url, digest, destination):
        assert url.endswith(f"/{zrk_build.ZIG_DISTRIBUTION}.tar.xz")
        assert digest == zrk_build.ZIG_SHA256
        with tarfile.open(destination, "w:xz") as archive:
            archive.add(compiler_directory, arcname=compiler_directory.name)

    mock_binary = f"#!{sys.executable}\nimport sys\nprint('zrk {zrk_build.ZRK_VERSION}' if sys.argv[1] == '--version' else '--closed-window')\n"
    import hashlib

    monkeypatch.setattr(
        zrk_build, "BINARY_SHA256", hashlib.sha256(mock_binary.encode()).hexdigest()
    )
    monkeypatch.setattr(zrk_build, "release_asset", download_fixture)
    output = tmp_path / "packaged"
    executable = zrk_build.build_zrk(output, run_tests=True)
    binary, manifest = zrk_build.checked_zrk(executable)
    assert binary == output / "zrk"
    assert manifest["test_filters"] == list(zrk_build.TEST_FILTERS)

    binary.write_text("changed after packaging")
    from harness.runtime import write_json

    write_json(binary.parent / "build.json", zrk_build.build_identity(binary))
    with pytest.raises(ValueError, match="binary checksum"):
        zrk_build.checked_zrk(binary)
