"""Run contributor checks as an unprivileged user and export diagnostic files."""

import os
import pwd
import shutil
import sys
import tempfile
from pathlib import Path

from harness.runtime import ROOT


def run_as_benchmark(language, arguments, workspace):
    from harness.__main__ import main as verify

    account = pwd.getpwnam("benchmark")
    child = os.fork()
    if child == 0:
        os.setgroups([])
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
        os.environ["HOME"] = account.pw_dir
        code = verify(["verify", "--language", language, *arguments, "--out", workspace])
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)
    _, status = os.waitpid(child, 0)
    return os.waitstatus_to_exitcode(status)


def main():
    language, *arguments = sys.argv[1:]
    out = Path("/output")
    owner = Path("/checkout-owner").stat()
    if owner.st_uid != 0 and out.stat().st_uid == 0 and not any(out.iterdir()):
        os.chown(out, owner.st_uid, owner.st_gid)
    workspace = ROOT / "benchmark-results"
    with tempfile.TemporaryDirectory(dir=workspace) as work:
        os.chown(work, 10001, 10001)
        result = run_as_benchmark(language, arguments, work)
        exported = Path(tempfile.mkdtemp(dir=out, prefix=f"conformance-{language}."))
        for evidence in Path(work).glob("*/evidence"):
            destination = exported / evidence.parent.name / "evidence"
            destination.parent.mkdir()

            def ignored(directory, names):
                if result == 0 and Path(directory).name == "conformance":
                    return {"uploads", "spool"}.intersection(names)
                return set()

            shutil.copytree(evidence, destination, symlinks=True, ignore=ignored)
        for file in [*exported.rglob("*"), exported]:
            os.chown(file, owner.st_uid, owner.st_gid, follow_symlinks=False)
        print(f"Host diagnostics: benchmark-results/{exported.name}")
        return result


if __name__ == "__main__":
    sys.exit(main())
