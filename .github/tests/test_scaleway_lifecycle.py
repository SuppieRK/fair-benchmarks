from unittest.mock import Mock

import pytest

from harness import scaleway_lifecycle as lifecycle


@pytest.mark.parametrize(
    ("running", "states", "action"),
    [
        (True, ["stopped", "stopped", "starting", "running"], "poweron"),
        (False, ["starting", "running", "stopping", "stopped"], "poweroff"),
        (False, ["stopped in place", "stopped"], "poweroff"),
    ],
)
def test_power_waits_for_the_requested_state_without_repeating_the_action(
    monkeypatch, running, states, action
):
    monkeypatch.setattr(lifecycle, "sleep", lambda _: None)
    instance = Mock()
    instance.state.side_effect = states

    lifecycle.set_power(instance, running=running)

    instance.action.assert_called_once_with(action)


def test_power_is_idempotent_when_already_stopped():
    instance = Mock()
    instance.state.return_value = "stopped"

    lifecycle.set_power(instance, running=False)

    instance.action.assert_not_called()


def test_slow_target_times_out(monkeypatch):
    times = iter((0, 0, lifecycle.DEADLINE_SECONDS))
    monkeypatch.setattr(lifecycle, "monotonic", lambda: next(times))
    monkeypatch.setattr(lifecycle, "sleep", lambda _: None)
    instance = Mock()
    instance.state.return_value = "starting"

    with pytest.raises(TimeoutError, match="poweron"):
        lifecycle.set_power(instance, running=True)

    instance.action.assert_not_called()


def test_cleanup_retries_transient_reads_and_reconciles_an_ambiguous_request(monkeypatch):
    monkeypatch.setattr(lifecycle, "sleep", lambda _: None)
    instance = Mock()
    instance.state.side_effect = [OSError("read timed out"), "running", "stopping", "stopped"]
    instance.action.side_effect = OSError("the response was lost")

    lifecycle.set_power(instance, running=False)

    instance.action.assert_called_once_with("poweroff")


def test_ssh_readiness_retries_before_accepting_a_banner(monkeypatch):
    monkeypatch.setattr(lifecycle, "sleep", lambda _: None)
    socket = Mock()
    socket.__enter__ = Mock(return_value=socket)
    socket.__exit__ = Mock(return_value=False)
    stream = socket.makefile.return_value
    stream.__enter__ = Mock(return_value=stream)
    stream.__exit__ = Mock(return_value=False)
    stream.read.return_value = b"SSH-"
    connect = Mock(side_effect=[OSError("not listening yet"), socket])
    monkeypatch.setattr(lifecycle, "create_connection", connect)

    lifecycle.wait_for_ssh("benchmark@example.com")

    assert connect.call_count == 2
    connect.assert_called_with(("example.com", 22), timeout=5)


def test_scaleway_power_requests_use_only_the_configured_instance(monkeypatch):
    connection = Mock()
    transport = Mock(return_value=connection)
    monkeypatch.setattr(lifecycle, "HTTPSConnection", transport)
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"server":{"state":"running"}}'
    instance_id = "00000000-0000-4000-8000-000000000001"
    instance = lifecycle.Instance("nl-ams-1", instance_id, "fixture")

    assert instance.state() == "running"
    assert connection.request.call_args.args == (
        "GET",
        f"/instance/v1/zones/nl-ams-1/servers/{instance_id}",
    )
    response.status = 202
    response.read.return_value = b""
    instance.action("poweroff")
    assert connection.request.call_args.args[1].endswith(f"/{instance_id}/action")
    assert connection.request.call_args.kwargs["body"] == '{"action": "poweroff"}'
    assert connection.close.call_count == 2
    transport.assert_called_with("api.scaleway.com", timeout=10)

    response.status = 403
    response.read.return_value = b"private provider response"
    with pytest.raises(ValueError, match="GET request with HTTP 403") as error:
        instance.state()
    assert "private provider response" not in str(error.value)


def test_start_records_cleanup_target_even_if_power_on_fails(monkeypatch, tmp_path):
    output = tmp_path / "output"
    instance_id = "00000000-0000-4000-8000-000000000001"
    environment = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_OUTPUT": str(output),
        "BENCHMARK_SCALEWAY_ZONE": "nl-ams-1",
        "BENCHMARK_SCALEWAY_INSTANCE_ID": instance_id,
        "BENCHMARK_SCALEWAY_SECRET_KEY": "fixture",
        "BENCHMARK_SSH_DESTINATION": "benchmark@example.com",
        "BENCHMARK_TARGET_PROFILE": '{"revision":"' + "a" * 40 + '"}',
    }
    monkeypatch.setattr(lifecycle, "set_power", Mock(side_effect=TimeoutError("fixture")))

    with pytest.raises(TimeoutError, match="fixture"):
        lifecycle.run("start", environment)

    assert output.read_text() == f"zone=nl-ams-1\ninstance_id={instance_id}\nattempt=2\n"
    output.unlink()
    environment["GITHUB_SHA"] = "b" * 40

    with pytest.raises(ValueError, match="exact main revision"):
        lifecycle.run("start", environment)

    assert not output.exists()
