Feature: Uploaded files survive an application restart

  Scenario: An acknowledged upload survives a restart
    Given a ready benchmark adapter and a fresh upload directory
    When I upload the canonical binary fixture
    Then the response is 201 with the fixture ID, size, and SHA-256
    When I restart the adapter on the same upload directory
    Then the stored file has the exact fixture bytes
