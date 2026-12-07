"""Install the approved syscall tracer on a Linux target."""

import platform
import subprocess

from harness.download_asset import release_asset

STRACE = "https://snapshot.debian.org/archive/debian/20240211T000000Z/pool/main/s/strace/"
STRACE_PACKAGES = {
    "x86_64": ("amd64", "1942d086a6244a1a9643489d3b0aa604ac44b88991d6c69217a63a193671bd4f"),
    "aarch64": ("arm64", "751817724af91cb95df566a21a154f9a7dcdd938e700e5cb9a5a47eb19752ea2"),
}


def install_strace(runner):
    arch, digest = STRACE_PACKAGES[platform.machine()]
    deb = runner / "strace.deb"
    home = runner / "strace"
    release_asset(f"{STRACE}strace_6.1-0.1_{arch}.deb", digest, deb)
    subprocess.run(["dpkg-deb", "--extract", deb, home], check=True)
    binary = home / "usr/bin/strace"
    subprocess.run([binary, "--version"], check=True)
    deb.unlink()
    return binary
