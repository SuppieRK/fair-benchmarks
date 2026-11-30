"""HTTP/1.1 routing checks shared by each adapter."""

from contextlib import closing
from http.client import HTTPConnection
from secrets import token_hex

from pytest_bdd import parsers, scenarios, then, when

from harness.http import exchange
from harness.lifecycle import expect_health

scenarios("features/health.feature")


@when(
    "I send health requests without Accept, with wildcard Accept, and with a fresh query",
    target_fixture="connection_results",
)
def health_requests(target):
    nonce = token_hex(8)
    requests = (
        ("GET", "/health", ()),
        ("GET", "/health", (("Accept", "*/*"),)),
        ("GET", f"/health?{nonce}={token_hex(8)}", (("Accept", "text/plain"),)),
        ("GET", f"/health-{nonce}", ()),
        ("GET", "/health", ()),
        ("POST", "/health", ()),
    )
    with closing(HTTPConnection("127.0.0.1", target.port, timeout=3)) as connection:
        connection.connect()
        original = connection.sock
        results = []
        for method, path, headers in requests:
            assert connection.sock is original, f"Connection closed before {method} {path}"
            results.append(exchange(connection, method, path, headers=headers))
    return results


@then("each request gets the health response on the original connection")
def health_responses(connection_results):
    for response in connection_results[:3]:
        expect_health(response)


@then("a missing path gets 404 and the next health request still succeeds on that connection")
def recover_after_missing_path(connection_results):
    connection_results[3].expect(404)
    expect_health(connection_results[4])


@then("an empty POST is rejected on the original connection")
def reused_post(connection_results):
    assert connection_results[5].status in {404, 405}


@when(
    parsers.parse('I request the path "{path}" with fresh path components'),
    target_fixture="response",
)
def unknown_path(target, path):
    return target.request("GET", path.replace("NONCE", token_hex(8)).replace("CHILD", token_hex(8)))


@when(parsers.parse("I send an empty {method} request to /health"), target_fixture="response")
def unsupported_method(target, method):
    return target.request(method, "/health")


@then(parsers.parse("the response status is {status:d}"))
def exact_status(response, status):
    response.expect(status)


@then(parsers.parse('the response status is one of "{statuses}"'))
def allowed_status(response, statuses):
    assert response.status in {int(status) for status in statuses.split(",")}, response
