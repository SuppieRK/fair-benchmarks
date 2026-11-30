Feature: Health routing
  The normal router serves an exact health response and rejects unrelated paths.

  Scenario: Real keep-alive requests keep their own routing and response semantics
    When I send health requests without Accept, with wildcard Accept, and with a fresh query
    Then each request gets the health response on the original connection
    And a missing path gets 404 and the next health request still succeeds on that connection
    And an empty POST is rejected on the original connection

  Scenario Outline: An unregistered path cannot satisfy the health check
    When I request the path "<path>" with fresh path components
    Then the response status is 404

    Examples:
      | path                |
      | /health-NONCE       |
      | /health/NONCE       |
      | /health/NONCE/CHILD |
      | /NONCE/health       |
      | /HEaltH             |

  Scenario Outline: An unsupported method cannot satisfy the health check
    When I send an empty <method> request to /health
    Then the response status is one of "<statuses>"

    Examples:
      | method | statuses    |
      | POST   | 404,405     |
      | PUT    | 404,405,501 |
      | PATCH  | 404,405,501 |
      | DELETE | 404,405,501 |
