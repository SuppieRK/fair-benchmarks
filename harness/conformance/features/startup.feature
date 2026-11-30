Feature: Startup readiness
  The complete application is usable as soon as the health route responds.

  Scenario: All workload routes work on the fresh launch
    Then every route responds correctly with the catalog index and signing key loaded at startup
