Feature: Catalog pagination
  The adapter indexes the catalog at startup and returns the full total for the selected category.

  Scenario: Replacing the fixture cannot change the startup index
    Then the page of a fresh category reflects the price loaded at startup

  Scenario Outline: Filtering comes before pagination and items are ordered by ID
    Then the <page> page returns its expected records and total

    Examples:
      | page            |
      | books-first     |
      | books-second    |
      | books-after     |
      | games           |
      | tools-encoded   |
      | maximum-category|
      | fresh-first     |
      | fresh-middle    |
      | fresh-alternate |
      | fresh-final     |
      | fresh-after     |
      | fresh-boundary  |
      | absent-later    |

  Scenario: Parallel pages keep separate responses
    Then concurrent requests for two categories return their own complete pages

  Scenario Outline: A query with invalid parameters fails even for absent categories
    When I request the catalog with "<query>"
    Then the catalog returns 400 invalid_query

    Examples:
      | defect | query |
      | a missing category | page=1&size=2 |
      | a missing page | category=books&size=2 |
      | a missing size | category=books&page=1 |
      | an extra option with a value | category=books&page=1&size=2&extra=1 |
      | an extra bare option | category=books&page=1&size=2&extra |
      | an uppercase option name | Category=books&page=1&size=2 |
      | a repeated category with different values | category=books&category=tools&page=1&size=2 |
      | a repeated category with the same value | category=books&category=books&page=1&size=2 |
      | a bare category followed by a value | category&category=books&page=1&size=2 |
      | a value followed by a bare category | category=books&category&page=1&size=2 |
      | a repeated page with an encoded key | category=books&page=1&p%61ge=2&size=2 |
      | a repeated size | category=books&page=1&size=2&size=1 |
      | an empty category | category=&page=1&size=2 |
      | a category without a value | category&page=1&size=2 |
      | an uppercase category | category=Books&page=1&size=2 |
      | a category starting with a digit | category=0books&page=1&size=2 |
      | a category with an underscore | category=book_s&page=1&size=2 |
      | a category longer than 32 characters | category=abcdefghijklmnopqrstuvwxyzabcdefg&page=1&size=2 |
      | a zero page | category=books&page=0&size=2 |
      | a page without a value | category=books&page&size=2 |
      | a negative page | category=books&page=-1&size=2 |
      | a plus-signed page | category=books&page=%2B1&size=2 |
      | a page with a leading zero | category=books&page=01&size=2 |
      | a fractional page | category=books&page=1.5&size=2 |
      | an out-of-range page | category=books&page=1000001&size=2 |
      | a page exceeding the integer range | category=books&page=2147483648&size=2 |
      | a zero size | category=books&page=1&size=0 |
      | a size without a value | category=books&page=1&size |
      | a negative size | category=books&page=1&size=-2 |
      | a positive sign on an otherwise valid size | category=books&page=1&size=%2B2 |
      | a size with a leading zero | category=books&page=1&size=02 |
      | an out-of-range size | category=books&page=1&size=101 |
      | an out-of-range size for an absent category | category=games&page=1&size=101 |
      | an out-of-range page for an absent category | category=games&page=1000001&size=2 |
      | literal parent traversal | /files/../OUTSIDE |
      | encoded parent segment | /files/%2e%2e/OUTSIDE |
      | encoded separator | /files/..%2fOUTSIDE |
      | encoded backslash | /files/..%5cOUTSIDE |
      | direct root access | /OUTSIDE |
