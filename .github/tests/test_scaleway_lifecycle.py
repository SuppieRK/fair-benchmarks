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


def test_scaleway_power_requests_use_only_the_configured_instance(monkeypatch):
    connection = Mock()
    transport = Mock(return_value=connection)
    monkeypatch.setattr(lifecycle, "HTTPSConnection", transport)
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"server":{"state":"running"}}'
    instance_id = "00000000-0000-4000-8000-000000000001"
    instance = lifecycle.Scaleway("nl-ams-1", "fixture").instance(instance_id)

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
