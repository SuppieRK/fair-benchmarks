Feature: WebSocket room fan-out
  Each publish reaches the current members of its own room exactly once.

  Scenario Outline: Room membership and validation remain correct on live sockets
    Then the "<session>" session follows the room contract without extra frames

    Examples:
      | session        |
      | fan-out        |
      | join snapshot  |
      | normal close   |
      | TCP disconnect |
      | invalid JSON   |
      | payload limits |
      | escaped delivery |
      | empty room     |
      | publisher IDs  |
      | binary         |
      | single frame   |
      | fragmented     |
      | multibyte      |
      | backpressure   |
