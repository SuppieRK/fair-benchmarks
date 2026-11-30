Feature: Native file download
  The response reflects the current regular file and releases the file after transfer.

  Scenario Outline: A file response returns the complete bytes and precise headers
    Then the "<fixture>" download returns the exact bytes with identity framing

    Examples:
      | fixture     |
      | doc-001.bin |
      | doc-002.bin |
      | small       |
      | medium      |
      | large       |
      | largest     |
      | empty       |

  Scenario: Equal-length files sharing a prefix have distinct tails
    Then both responses retain their own tail bytes

  Scenario Outline: Matching size and modification time cannot conceal a replacement
    Then the "<age>" file returns the original bytes and subsequently its new bytes

    Examples:
      | age            |
      | created later  |
      | startup        |

  Scenario: File removal and recreation take effect on subsequent requests
    Then a missing path starts serving an added file and returns 404 again after removal

  Scenario: File names are checked at their exact length limit
    Then a 64-character ID is served and a 65-character ID is rejected

  Scenario: Replacing a regular file with a link must not expose the link target
    Then the previously valid path returns 404 after becoming a link

  Scenario: Downloads release their file descriptors
    Then nine repeated transfers return the correct bytes and do not retain all eight additional descriptors

  Scenario Outline: A rejected file name returns the same not-found contract
    Then the "<kind>" fixture gets 404 file_not_found

    Examples:
      | kind          |
      | missing       |
      | uppercase     |
      | non-bin       |
      | directory     |
      | outside link  |

  Scenario Outline: Paths outside the corpus never disclose fixture bytes
    Then the "<path>" request gets a client error without the private bytes

    Examples:
      | path                   |
      | /files/../OUTSIDE      |
      | /files/%2e%2e/OUTSIDE  |
      | /files/..%2fOUTSIDE    |
      | /files/..%5cOUTSIDE    |
      | /OUTSIDE               |
