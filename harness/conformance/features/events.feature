Feature: Typed JSON ingestion
  Every batch is decoded and validated in full, including the final event.

  Scenario Outline: The receipt describes the complete decoded batch
    When I submit the "<batch>" event batch
    Then the receipt counts every event, click, duration, ID, and decoded note byte

    Examples:
      | batch          |
      | canonical      |
      | reordered      |
      | fresh-1        |
      | fresh-2        |
      | fresh-3        |
      | fresh-4        |
      | fresh-5        |
      | fresh-6        |
      | fresh-7        |
      | fresh-8        |
      | permuted-ids   |
      | shared-id-bits |
      | equal-length   |
      | bounds         |

  Scenario Outline: Invalid batches are rejected even when the remaining events are valid
    When I submit an event batch with "<defect>"
    Then the service returns 400 invalid_batch

    Examples:
      | defect                 |
      | too few events         |
      | too many events        |
      | duplicate ID           |
      | nonadjacent duplicate  |
      | zero ID                |
      | oversized ID           |
      | case-changed kind      |
      | padded kind            |
      | ordinal kind           |
      | negative duration      |
      | oversized duration     |
      | long note              |
      | control note           |
      | late control note      |
      | non-ASCII note         |
      | string ID              |
      | numeric note           |
      | missing field          |
      | null field             |
      | null event             |
      | unknown root field     |
      | null root              |
      | array root             |
      | floating-point ID      |
      | repeated JSON key      |
      | escaped repeated key   |
      | truncated body         |
      | trailing document      |
      | UTF-8 BOM              |
      | UTF-16 BOM             |
      | UTF-16 declared BOM    |
      | UTF-16 declared        |

  Scenario Outline: Each event undergoes the same validation
    When event <index> has "<defect>"
    Then the service returns 400 invalid_batch

    Examples:
      | index | defect              |
      | 0     | an unknown field    |
      | 1     | an unknown field    |
      | 2     | an unknown field    |
      | 3     | an unknown field    |
      | 4     | an unknown field    |
      | 5     | an unknown field    |
      | 6     | an unknown field    |
      | 7     | an unknown field    |
      | 0     | fractional duration |
      | 1     | fractional duration |
      | 2     | fractional duration |
      | 3     | fractional duration |
      | 4     | fractional duration |
      | 5     | fractional duration |
      | 6     | fractional duration |
      | 7     | fractional duration |

  Scenario Outline: The raw body limit applies to both HTTP framings
    When I post a <size>-byte event body via <framing>
    Then the service returns <status> for the body size

    Examples:
      | size   | framing        | status |
      | 131072 | Content-Length | 200    |
      | 131073 | Content-Length | 413    |
      | 131072 | chunked        | 200    |
      | 131073 | chunked        | 413    |

  Scenario: Only the expected media type is accepted
    When I send a valid event batch as text/plain
    Then the service returns 415 unsupported_media_type
