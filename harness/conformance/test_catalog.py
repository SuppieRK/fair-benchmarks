"""Filtering, indexing, pagination and wire-level query validation."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from pytest_bdd import parsers, scenarios, then, when

from harness.catalog import changed_price, group_catalog, page_of

scenarios("features/catalog.feature")


@pytest.fixture(scope="module")
def catalog(target):
    return group_catalog(json.loads((target.fixtures / "catalog.json").read_bytes()))


def categories(groups):
    choices = sorted(
        (len(rows), category) for category, rows in groups.items() if category.startswith("cat-")
    )
    assert choices[0][0] > 100
    assert choices[0][0] != choices[-1][0], "Need different generated category totals"
    return choices[0][1], choices[-1][1]


def verify_page(target, catalog, category, page, size, query=""):
    query = query or f"size={size}&category={category}&page={page}"
    target.request("GET", f"/catalog?{query}").expect_json(
        200, page_of(catalog, category, page, size)
    )


@then(parsers.parse("the {name} page returns its expected records and total"))
def compare_page(target, catalog, name):
    primary, secondary = categories(catalog)
    total = len(catalog[primary])
    size = next(size for size in range(100, 1, -1) if total % size)
    last = (total + size - 1) // size
    pages = {
        "books-first": ("books", 1, 2),
        "books-second": ("books", 2, 2),
        "books-after": ("books", 3, 2),
        "games": ("games", 1, 2),
        "tools-encoded": ("tools", 2, 1, "size=%31&pa%67e=2&categor%79=to%6fls"),
        "maximum-category": ("abcdefghijklmnopqrstuvwxyzabcdef", 1, 1),
        "fresh-first": (primary, 1, 1),
        "fresh-middle": (primary, 3, 17),
        "fresh-alternate": (secondary, 2, 100),
        "fresh-final": (primary, last, size),
        "fresh-after": (primary, last + 1, size),
        "fresh-boundary": (secondary, 1000000, 100),
        "absent-later": (f"absent-{primary[4:]}", 7, 3),
    }
    verify_page(target, catalog, *pages[name])


@then("the page of a fresh category reflects the price loaded at startup")
def remains_indexed(target, catalog):
    category, _ = categories(catalog)
    with changed_price(target.fixtures / "catalog.json", catalog[category][100]["id"]):
        verify_page(target, catalog, category, 101, 1)


@then("concurrent requests for two categories return their own complete pages")
def concurrent_pages(target, catalog):
    with ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(verify_page, target, catalog, category, 1, 100)
            for category in categories(catalog)
        ]
        for future in futures:
            future.result()


@when(parsers.parse('I request the catalog with "{query}"'), target_fixture="response")
def invalid_query(target, query):
    return target.request("GET", f"/catalog?{query}")


@then("the catalog returns 400 invalid_query")
def rejected_query(response):
    response.expect_json(400, {"error": "invalid_query"})
