from pathlib import Path

import pytest

from harness.process_policy import allowed_system_library


@pytest.mark.parametrize(
    "name",
    ["/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2", "/usr/lib64/libc.so.6", "/lib/libutil.so.1"],
)
def test_accepts_system_library_in_supported_linux_layout(name):
    assert allowed_system_library(Path(name).resolve())


@pytest.mark.parametrize("name", ["/tmp/libutil.so.1", "/lib/libextra.so.1", "/libcopy/libc.so.6"])
def test_unapproved_location_or_library_stays_forbidden(name):
    assert not allowed_system_library(Path(name).resolve())
