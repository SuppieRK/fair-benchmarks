Feature: Signed webhook
  Authenticate the exact bytes before decoding any event fields.

  Scenario Outline: A valid signature authenticates the exact request
    Then a signed "<body>" webhook is acknowledged with its own event ID

    Examples:
      | body           |
      | canonical      |
      | newline        |
      | reformatted    |
      | detail-3072    |
      | detail-4096    |

  Scenario: The documented reference signature is bound to the fixture key
    Then the reference signature is accepted only with the documented signing key

  Scenario Outline: Modifying any digest digit invalidates the signature
    Then changing digest digit <position> of a fresh large event returns 403

    Examples:
      | position |
      | 0 |
      | 1 |
      | 2 |
      | 3 |
      | 4 |
      | 5 |
      | 6 |
      | 7 |
      | 8 |
      | 9 |
      | 10 |
      | 11 |
      | 12 |
      | 13 |
      | 14 |
      | 15 |
      | 16 |
      | 17 |
      | 18 |
      | 19 |
      | 20 |
      | 21 |
      | 22 |
      | 23 |
      | 24 |
      | 25 |
      | 26 |
      | 27 |
      | 28 |
      | 29 |
      | 30 |
      | 31 |
      | 32 |
      | 33 |
      | 34 |
      | 35 |
      | 36 |
      | 37 |
      | 38 |
      | 39 |
      | 40 |
      | 41 |
      | 42 |
      | 43 |
      | 44 |
      | 45 |
      | 46 |
      | 47 |
      | 48 |
      | 49 |
      | 50 |
      | 51 |
      | 52 |
      | 53 |
      | 54 |
      | 55 |
      | 56 |
      | 57 |
      | 58 |
      | 59 |
      | 60 |
      | 61 |
      | 62 |
      | 63 |

  Scenario Outline: A signature must authenticate the complete wire body
    When I submit the "<body>" webhook using the "<signature>" signature
    Then the webhook returns 403 invalid_signature

    Examples:
      | problem | body | signature |
      | the first hex digit differs | canonical | wrong-first |
      | an interior hex digit differs | canonical | wrong-middle |
      | the final hex digit differs | canonical | wrong-last |
      | a fresh large event has a one-digit mismatch | detail-3072 | wrong-last |
      | the same bytes were signed with an unrelated key | canonical | other-key |
      | an unsigned UTF-8 byte order mark changes the bytes | utf8-bom | signed-canonical |
      | an unsigned trailing newline changes the bytes | newline | signed-canonical |
      | reordered fields and escapes change the signed bytes | reformatted | signed-canonical |
      | the signature is missing | canonical | missing |
      | the supplied digest uses uppercase hex | canonical | upper-hex |
      | the correct digest has a wrong prefix | canonical | wrong-prefix |
      | a non-hex character occurs in an otherwise correctly shaped header | canonical | bad-hex |
      | the signature has the wrong length | canonical | literal:sha256=abcd |
      | the valid signature precedes an invalid duplicate | canonical | repeated-first |
      | the valid signature follows an invalid duplicate | canonical | repeated-last |
      | the same valid signature appears twice | canonical | repeated-same |
      | one header contains a comma-separated list | canonical | comma-list |
      | malformed JSON also has an incorrect signature | malformed | wrong-last |
      | the last detail character is invalid and the signature is incorrect | invalid-detail-tail | wrong-last |

  Scenario Outline: Authentication does not bypass typed body validation
    Then correctly signing "<body>" returns 400 invalid_event

    Examples:
      | problem | body |
      | malformed JSON | malformed |
      | an empty body | empty |
      | a duplicate JSON field | duplicate-key |
      | a nonadjacent escaped duplicate of eventId | nonadjacent-key |
      | a second JSON value | trailing-value |
      | UTF-8 JSON with a leading byte order mark | utf8-bom |
      | UTF-16LE JSON | utf16 |
      | UTF-16LE JSON with a byte order mark | utf16-bom |
      | an unsupported event kind | wrong-kind |
      | an invalid event ID | invalid-event-id |
      | an invalid document ID | invalid-document-id |
      | an uppercase character after a valid document ID prefix | invalid-document-suffix |
      | an unexpected extra field | extra-field |
      | a missing required field | missing-field |
      | a null required field | null-field |
      | a numeric detail | numeric-detail |
      | a decoded control character | invalid-detail |
      | an escaped control at the end of a 4,096-character detail | invalid-detail-tail |
      | 4,097 decoded detail characters | detail-4097 |

  Scenario: Compressed wire bytes are authenticated before JSON parsing
    Then a plaintext digest fails authentication and a compressed-byte digest fails parsing

  Scenario: Wrong media or charset cannot bypass validation
    Then absent or wrong media is rejected before authentication and UTF-16 bytes fail decoding

  Scenario Outline: Body limits apply before signature checks
    Then a <size>-byte webhook using <framing> returns <status>

    Examples:
      | size  | framing        | status |
      | 32768 | Content-Length | 200    |
      | 32769 | Content-Length | 413    |
      | 32768 | chunked        | 200    |
      | 32769 | chunked        | 413    |

  Scenario: Receiving a deletion event has no storage side effects
    Then valid and invalid signatures leave the existing upload untouched
