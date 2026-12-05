"""Build the pinned zrk binary with exact closed-window transport accounting."""

import argparse
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from harness.automation import release_asset
from harness.measure import ZRK_VERSION
from harness.runtime import ROOT, require_python, sha256_file, write_json

ZRK_SOURCE = "https://github.com/zoxy-io/zrk.git"
ZRK_REVISION = "e4c529665a58c340f5020a02730ff66e0ed81e0f"
ZRK_PATCH = ROOT / "harness/third_party/zrk/closed-window.patch"
ZIG_VERSION = "0.17.1"
ZIG_DISTRIBUTION = f"zig-x86_64-linux-{ZIG_VERSION}"
ZIG_SHA256 = "3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a"
TARGET = "x86_64-linux-musl"
OPTIMIZATION = "ReleaseFast"
TEST_FILTERS = ("closed window", "the README's usage block")


def build_zrk(destination, *, run_tests=False):
    """Write the binary and build manifest together into a new directory."""
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ValueError("The instrumented zrk build requires x86-64 Linux")
    destination = destination.resolve()
    if destination.exists():
        raise ValueError(f"Choose a new zrk output directory: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="zrk-build.") as temporary:
        workspace = Path(temporary)
        archive = workspace / "zig.tar.xz"
        release_asset(
            f"https://ziglang.org/download/{ZIG_VERSION}/{ZIG_DISTRIBUTION}.tar.xz",
            ZIG_SHA256,
            archive,
        )
        with tarfile.open(archive, "r:xz") as distribution:
            distribution.extractall(workspace, filter="data")
        compiler = workspace / ZIG_DISTRIBUTION / "zig"
        compiler_version = subprocess.check_output([compiler, "version"], text=True).strip()
        if compiler_version != ZIG_VERSION:
            raise ValueError(f"Expected Zig {ZIG_VERSION}, found {compiler_version}")

        source = workspace / "source"
        git_environment = {
            **{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        subprocess.run(
            ["git", "init", "--quiet", "--template=", source], env=git_environment, check=True
        )
        git = ["git", "-C", str(source)]
        subprocess.run(
            [*git, "fetch", "--quiet", "--depth=1", ZRK_SOURCE, ZRK_REVISION],
            env=git_environment,
            check=True,
        )
        subprocess.run(
            [*git, "checkout", "--quiet", "--detach", "FETCH_HEAD"],
            env=git_environment,
            check=True,
        )
        revision = subprocess.check_output(
            [*git, "rev-parse", "HEAD"], env=git_environment, text=True
        ).strip()
        if revision != ZRK_REVISION:
            raise ValueError(f"Expected zrk revision {ZRK_REVISION}, found {revision}")
        subprocess.run(
            [*git, "apply", "--whitespace=error", ZRK_PATCH], env=git_environment, check=True
        )

        build_environment = {
            **os.environ,
            "ZIG_LOCAL_CACHE_DIR": str(workspace / "local-cache"),
            "ZIG_GLOBAL_CACHE_DIR": str(workspace / "global-cache"),
        }
        build = [compiler, "build", f"-Dtarget={TARGET}"]
        if run_tests:
            for test_filter in TEST_FILTERS:
                subprocess.run(
                    [*build, "test", f"-Dtest-filter={test_filter}"],
                    cwd=source,
                    env=build_environment,
                    check=True,
                )
        prefix = workspace / "compiled"
        subprocess.run(
            [*build, f"-Doptimize={OPTIMIZATION}", "-Dstrip=true", "--prefix", prefix],
            cwd=source,
            env=build_environment,
            check=True,
        )
        result = workspace / "result"
        result.mkdir()
        executable = result / "zrk"
        shutil.copy2(prefix / "bin/zrk", executable)
        version = subprocess.check_output([executable, "--version"], text=True).strip()
        help_text = subprocess.check_output([executable, "--help"], text=True)
        if version != f"zrk {ZRK_VERSION}" or "--closed-window" not in help_text:
            raise ValueError("The built executable lacks the pinned zrk closed-window interface")

        write_json(
            result / "build.json",
            {
                "zrk": version,
                "source": ZRK_SOURCE,
                "revision": revision,
                "dependency_manifest_sha256": sha256_file(source / "build.zig.zon"),
                "patch_sha256": sha256_file(ZRK_PATCH),
                "zig_version": compiler_version,
                "zig_archive_sha256": ZIG_SHA256,
                "target": TARGET,
                "optimization": OPTIMIZATION,
                "binary_sha256": sha256_file(executable),
                "strip": True,
                "test_filters": list(TEST_FILTERS) if run_tests else [],
            },
        )
        result.rename(destination)
    return destination / "zrk"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", required=True, type=Path, help="New directory for zrk and build.json"
    )
    parser.add_argument("--test", action="store_true", help="Run the accounting and usage fixtures")
    args = parser.parse_args()
    require_python()
    print(build_zrk(args.out, run_tests=args.test))


if __name__ == "__main__":
    main()
