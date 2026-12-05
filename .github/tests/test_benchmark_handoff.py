import json
import shutil

import pytest

from harness.benchmark_actions import CONNECTION_FILE
from harness.benchmark_handoff import transfer


@pytest.mark.skipif(shutil.which("gpg") is None, reason="GnuPG is not installed")
def test_target_connection_is_encrypted_and_authentication_precedes_install(tmp_path, capsys):
    settings = {
        "BENCHMARK_ENDPOINT": "http://192.0.2.10:8080",
        "BENCHMARK_SSH_PRIVATE_KEY": "fixture-only-key",
    }
    connection = tmp_path / CONNECTION_FILE
    connection.write_text(json.dumps(settings))
    environment = {"RUNNER_TEMP": str(tmp_path), "BENCHMARK_HANDOFF_KEY": "a" * 64}

    transfer("seal", environment)
    encrypted = tmp_path / "benchmark-handoff/connection.gpg"
    assert not connection.exists()
    ciphertext = encrypted.read_bytes()
    assert b"192.0.2.10" not in ciphertext
    assert b"fixture-only-key" not in ciphertext
    encrypted.write_bytes(ciphertext[:-8])
    with pytest.raises(RuntimeError, match="authenticate"):
        transfer("open", environment)
    assert not connection.exists()

    encrypted.write_bytes(ciphertext)
    transfer("open", environment)
    assert json.loads(connection.read_bytes()) == settings
    assert connection.stat().st_mode & 0o777 == 0o600
    assert not encrypted.exists()
    assert "::add-mask::192.0.2.10" in capsys.readouterr().out
