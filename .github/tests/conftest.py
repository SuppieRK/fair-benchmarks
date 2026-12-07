import pytest


@pytest.fixture
def synthetic_zrk_pins():
    from publication_fixture import measured_fixture_tree

    with measured_fixture_tree():
        yield
