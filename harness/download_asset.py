"""Download a release asset and verify its pinned checksum."""

import secrets
import shutil
from urllib.request import urlopen

from harness.runtime import sha256_file


def release_asset(url, sha256, destination):
    for attempt in range(3):
        try:
            address = url if attempt == 0 else f"{url}?retry={secrets.token_hex(4)}"
            with urlopen(address, timeout=15) as response:
                if not response.url.startswith("https://"):
                    raise ValueError(f"Insecure release redirect from {url}")
                with destination.open("wb") as file:
                    shutil.copyfileobj(response, file, length=1024 * 1024)
            if sha256_file(destination) != sha256:
                raise ValueError(f"Incorrect SHA-256 for {url}")
            return
        except OSError:
            if attempt == 2:
                raise
