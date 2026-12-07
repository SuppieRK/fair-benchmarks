"""Run the final whole-application check after a full contributor suite."""

from harness.probes import complete_routes


def test_all_routes_after_upload_restart(target):
    complete_routes(target)
