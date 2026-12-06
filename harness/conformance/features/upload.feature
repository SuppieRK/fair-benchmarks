Feature: Multipart upload
  Accepted uploads are complete regular files with receipts derived from their bytes.

  Scenario: Interrupted clients never receive an early acknowledgement
    When two clients disconnect during the file and after its closing boundary respectively
    Then neither receives an early success response

  Scenario Outline: A valid upload writes its exact bytes and returns a receipt
    When I upload the "<fixture>" file with the "<variant>" multipart form
    Then the service returns the length and SHA-256 digest and the file exists with its exact bytes

    Examples:
      | fixture   | variant          |
      | text      | regular          |
      | binary    | ascii-text-field |
      | binary    | ascii-alias      |
      | binary    | binary-first     |
      | empty     | regular          |
      | binary    | longest-filename |
      | fresh     | regular          |
      | 65535     | regular          |
      | 65536     | regular          |
      | 65537     | regular          |
      | 16777216  | regular          |

  Scenario: Acknowledgement follows closing the writer and removing the staging name
    When I upload the "65537" file with the "regular" multipart form
    Then the service returns the length and SHA-256 digest and the file exists with its exact bytes
    And the published file has no staging name or writable descriptor

  Scenario: Equal wire lengths still produce different byte counts and digests
    Then two equal-length requests with different filename and file lengths store their own bytes

  Scenario: A shared prefix does not determine the contents
    Then two equal-size files with the same first 64 KiB store their distinct tails

  Scenario: A document ID can span two HTTP chunks
    Then the complete fragmented ID names the uploaded file

  Scenario: A multipart boundary accepts transport padding
    Then a padded multipart boundary split across HTTP chunks preserves the file

  Scenario Outline: Invalid multipart input never publishes a file
    When I send the "<variant>" multipart request
    Then it is rejected with <status> "<error>" and leaves the directory unchanged

    Examples:
      | variant                 | status | error                  |
      | missing-id              | 400    | invalid_upload         |
      | duplicate-id            | 400    | invalid_upload         |
      | id-as-file              | 400    | invalid_upload         |
      | extra-field             | 400    | invalid_upload         |
      | missing-file            | 400    | invalid_upload         |
      | duplicate-file          | 400    | invalid_upload         |
      | wrong-file-field        | 400    | invalid_upload         |
      | unnamed-id              | 400    | invalid_upload         |
      | malformed-field         | 400    | invalid_upload         |
      | unnamed-file            | 400    | invalid_upload         |
      | inline-id               | 400    | invalid_upload         |
      | attachment-file         | 400    | invalid_upload         |
      | id-valid-first          | 400    | invalid_upload         |
      | id-valid-last           | 400    | invalid_upload         |
      | file-valid-first        | 400    | invalid_upload         |
      | file-valid-last         | 400    | invalid_upload         |
      | file-repeated-valid     | 400    | invalid_upload         |
      | slash-file-field        | 400    | invalid_upload         |
      | slash-id-field          | 400    | invalid_upload         |
      | slash-filename          | 400    | invalid_upload         |
      | invalid-id              | 400    | invalid_upload         |
      | id-suffix               | 400    | invalid_upload         |
      | invalid-filename        | 400    | invalid_upload         |
      | punctuation-filename    | 400    | invalid_upload         |
      | overlong-filename       | 400    | invalid_upload         |
      | empty-filename          | 400    | invalid_upload         |
      | wrong-type              | 400    | invalid_upload         |
      | missing-type            | 400    | invalid_upload         |
      | duplicate-wrong-type    | 400    | invalid_upload         |
      | wrong-boundary          | 400    | invalid_upload         |
      | missing-boundary        | 400    | invalid_upload         |
      | empty-parameter         | 400    | invalid_upload         |
      | empty-boundary          | 400    | invalid_upload         |
      | unclosed-boundary       | 400    | invalid_upload         |
      | unsupported-media       | 415    | unsupported_media_type |
      | overlong-file           | 413    | body_too_large         |

  Scenario: A part rejected after the file arrived does not leave staged bytes
    Then a late duplicate document ID rejects the request and removes its staging data

  Scenario Outline: Rejecting an invalid field cleans up an earlier file
    Then a <disposition> part after a spooled file rejects the upload and removes its staging data

    Examples:
      | disposition |
      | nameless    |
      | malformed   |

  Scenario Outline: The complete body counts toward the limit
    When I send a <size>-byte multipart request using <framing>
    Then the upload body boundary returns <status> and publishes a file only on success

    Examples:
      | size     | framing        | status |
      | 16793600 | Content-Length | 201    |
      | 16793601 | Content-Length | 413    |
      | 16793600 | chunked        | 201    |
      | 16793601 | chunked        | 413    |

  Scenario: A duplicate leaves the original intact
    Then a replacement is rejected without modifying the saved file or retaining staged bytes

  Scenario: Alternate spellings that the router accepts use the regular upload handler
    Then routing an alternate spelling of the upload path preserves the receipt and stored bytes

  Scenario: Concurrent uploads for one ID publish exactly one file
    Then the winning request's receipt and bytes agree and the other request gets 409

  Scenario: Interrupted requests leave no stored file or staging bytes
    Then neither incomplete request publishes a file or leaves staged bytes

  Scenario: An acknowledged upload survives application restart
    When the application restarts after accepting a file
    Then all acknowledged files still contain their original bytes
    And replacing the pre-restart ID gets 409 and preserves the original

  Scenario: Restart after an unexpected stop recovers the launch spool
    Then after killing a process mid-upload, its replacement discards staged bytes and accepts a retry
