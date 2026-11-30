"""Run contributor checks as an unprivileged user and export diagnostic files."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from harness.runtime import ROOT


def main():
    language, *arguments = sys.argv[1:]
    out = Path("/output")
    owner = Path("/checkout-owner").stat()
    if owner.st_uid != 0 and out.stat().st_uid == 0 and not any(out.iterdir()):
        os.chown(out, owner.st_uid, owner.st_gid)
    workspace = ROOT / "benchmark-results"
    with tempfile.TemporaryDirectory(dir=workspace) as work:
        os.chown(work, 10001, 10001)
        result = subprocess.run(
            [sys.executable, "-m", "harness", "verify", "--language", language, *arguments, "--out", work],
            env={**os.environ, "HOME": "/home/benchmark"}, user="benchmark", group="benchmark", extra_groups=[],
            check=False,
        )
        exported = Path(tempfile.mkdtemp(dir=out, prefix=f"conformance-{language}."))
        for evidence in Path(work).glob("*/evidence"):
            destination = exported / evidence.parent.name / "evidence"
            destination.parent.mkdir()

            def ignored(directory, names):
                if result.returncode == 0 and Path(directory).name == "conformance":
                    return {"uploads", "spool"}.intersection(names)
                return set()

            shutil.copytree(evidence, destination, symlinks=True, ignore=ignored)
        for file in [*exported.rglob("*"), exported]:
            os.chown(file, owner.st_uid, owner.st_gid, follow_symlinks=False)
        print(f"Host diagnostics: benchmark-results/{exported.name}")
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
