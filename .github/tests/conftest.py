import pytest


@pytest.fixture
def synthetic_zrk_pins(monkeypatch):
    from publication_fixture import REVISION, ZRK_BUILD

    from harness import publication

    read = publication.measured_zrk_pins
    monkeypatch.setattr(
        publication,
        "measured_zrk_pins",
        lambda revision: ZRK_BUILD if revision == REVISION else read(revision),
    )
