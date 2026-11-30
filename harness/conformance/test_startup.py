"""Fresh-launch checks run before scenario traffic."""

from pytest_bdd import scenarios, then

from harness.probes import complete_routes

scenarios("features/startup.feature")


@then("every route responds correctly with the catalog index and signing key loaded at startup")
def fresh_routes(target):
    complete_routes(target, startup=True)
