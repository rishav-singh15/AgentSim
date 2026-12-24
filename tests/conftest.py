"""Shared fixtures. Tests that need the pinned bridge are blocked, not passed, without it."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from agentsim.config import MissingEnvironment, Paths
from agentsim.evidence.replay import Lab


@pytest.fixture(scope="session")
def paths() -> Paths:
    return Paths.discover()


@pytest.fixture(scope="session")
def catalog(paths: Paths) -> dict:
    return paths.catalog()


@pytest.fixture(scope="session")
def lab(paths: Paths) -> Iterator[Lab]:
    """One warm worker for the whole session."""
    try:
        paths.require_target()
    except MissingEnvironment as error:
        message = f"BLOCKED: {error}"
        if os.environ.get("AGENTSIM_REQUIRE_UPSTREAM"):
            pytest.fail(message)
        pytest.skip(message)
    with Lab(paths) as shared:
        yield shared


@pytest.fixture
def cold(paths: Paths, lab: Lab) -> Iterator[Lab]:
    """A worker of its own, for tests about fresh processes."""
    with Lab(paths) as own:
        yield own


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if {"lab", "cold"} & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.upstream)
