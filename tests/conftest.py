"""Shared fixtures. Data-backed tests skip when `make build` has not produced the graph."""

import pytest

from quietloops.config import load_lts_rules, load_settings


@pytest.fixture(scope="session")
def settings():
    return load_settings()


@pytest.fixture(scope="session")
def graph(settings):
    from quietloops.ingest import load_graph

    if not settings.graph_path.exists():
        pytest.skip("no built graph (run `make build`)")
    return load_graph(settings)


@pytest.fixture(scope="session")
def rg(graph, settings):
    from quietloops.graph import RoutingGraph

    return RoutingGraph(graph, settings, load_lts_rules(settings.root))
