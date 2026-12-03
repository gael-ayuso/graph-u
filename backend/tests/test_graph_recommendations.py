"""Personalized PageRank and bounded expansion on a synthetic catalog."""

import networkx as nx
import pytest
from conftest import uid

from app.graph_recommendations import bounded_graph, rank_graph


def recording(number: int) -> str:
    return f"recording:{uid(number)}"


def test_pagerank_follows_direction_and_weights_outgoing_edges():
    seed, heavy, light, upstream = map(recording, range(1, 5))
    artist = f"artist:{uid(1)}"
    graph = nx.DiGraph()
    graph.add_weighted_edges_from(
        [(upstream, seed, 9), (seed, artist, 1), (artist, heavy, 3), (artist, light, 1)]
    )

    alpha = 0.85
    scores = rank_graph(graph, [seed], alpha=alpha, max_iter=300, tol=1e-10)

    # Candidate scores reach dangling nodes in two steps, then restart at the seed.
    seed_score = 1 / (1 + alpha + alpha**2)
    assert scores == pytest.approx(
        {
            seed: seed_score,
            artist: alpha * seed_score,
            heavy: alpha**2 * seed_score * 0.75,
            light: alpha**2 * seed_score * 0.25,
            upstream: 0,
        }
    )


def test_pagerank_uses_both_seeds_and_rewards_shared_connections():
    left, right, shared, left_only, right_only = map(recording, range(1, 6))
    graph = nx.DiGraph(
        [(left, shared), (left, left_only), (right, shared), (right, right_only)]
    )

    alpha = 0.85
    scores = rank_graph(graph, [left, right], alpha=alpha, max_iter=300, tol=1e-10)
    seed_score = 1 / (2 * (1 + alpha))
    assert scores == pytest.approx(
        {
            left: seed_score,
            right: seed_score,
            shared: alpha * seed_score,
            left_only: alpha * seed_score / 2,
            right_only: alpha * seed_score / 2,
        }
    )


def test_isolated_seed_keeps_its_mass_outside_disconnected_components():
    seed, isolated, disconnected_a, disconnected_b = map(recording, range(1, 5))
    relations = {disconnected_a: [(disconnected_b, "performance", 1)]}
    expansion, truncated = bounded_graph(
        [seed, isolated],
        lambda node: relations.get(node, ()),
        max_depth=2,
        max_nodes=4,
        max_edges=4,
    )
    assert set(expansion) == {seed, isolated}
    assert expansion.number_of_edges() == 0
    assert truncated is False

    expansion.add_edges_from(
        [(disconnected_a, disconnected_b), (disconnected_b, disconnected_a)]
    )
    scores = rank_graph(expansion, [seed, isolated], max_iter=300, tol=1e-10)
    assert scores == pytest.approx(
        {seed: 0.5, isolated: 0.5, disconnected_a: 0, disconnected_b: 0}, abs=1e-9
    )


def test_bounded_graph_reports_omitted_depth_and_preserves_observed_direction():
    seed, candidate = map(recording, range(1, 3))
    artist = f"artist:{uid(1)}"
    relations = {
        seed: [(artist, "credit", 2)],
        artist: [(candidate, "credited_recording", 3)],
    }

    shallow, shallow_truncated = bounded_graph(
        [seed],
        lambda node: relations.get(node, ()),
        max_depth=1,
        max_nodes=10,
        max_edges=10,
    )
    complete, complete_truncated = bounded_graph(
        [seed],
        lambda node: relations.get(node, ()),
        max_depth=2,
        max_nodes=10,
        max_edges=10,
    )

    assert set(shallow) == {seed, artist}
    assert set(shallow.edges) == {(seed, artist)}
    assert shallow_truncated is True
    assert set(complete) == {seed, artist, candidate}
    assert set(complete.edges) == {(seed, artist), (artist, candidate)}
    assert complete[seed][artist]["weight"] == 2
    assert complete[artist][candidate]["weight"] == 3
    assert complete_truncated is False


@pytest.mark.parametrize(
    ("max_nodes", "max_edges", "binding_limit"), [(4, 50, "nodes"), (8, 5, "edges")]
)
def test_dense_graph_limits_are_deterministic_with_unordered_catalog_rows(
    max_nodes, max_edges, binding_limit
):
    nodes = [recording(number) for number in range(1, 9)]

    def neighbors(node):
        return [
            (target, "performance", weight)
            for weight, target in enumerate(nodes, 1)
            if target != node
        ]

    seeds = nodes[:2]
    limits = {"max_depth": 3, "max_nodes": max_nodes, "max_edges": max_edges}
    forward, truncated = bounded_graph(seeds, neighbors, **limits)
    backward, backward_truncated = bounded_graph(
        seeds, lambda node: reversed(neighbors(node)), **limits
    )

    assert truncated is backward_truncated is True
    assert set(seeds) <= set(forward)
    assert forward.number_of_nodes() <= max_nodes
    assert forward.number_of_edges() <= max_edges
    if binding_limit == "nodes":
        assert forward.number_of_nodes() == max_nodes
    else:
        assert forward.number_of_edges() == max_edges
    assert set(forward) == set(backward)
    assert nx.utils.graphs_equal(forward, backward)


def test_pagerank_surfaces_nonconvergence_with_one_iteration():
    seed, candidate = map(recording, range(1, 3))
    graph = nx.DiGraph([(seed, candidate)])

    with pytest.raises(nx.PowerIterationFailedConvergence):
        rank_graph(graph, [seed], max_iter=1, tol=1e-12)


def test_distinct_parallel_relations_add_transition_weight_and_each_count_toward_edge_limit():
    seed = recording(1)
    hub, preferred, alternate = (f"artist:{uid(i)}" for i in range(1, 4))
    adjacency = {
        seed: [(hub, "credited_artist", 1.0)],
        hub: [
            (alternate, "collaboration", 0.7),
            (preferred, "member_of_band", 0.7),
            (preferred, "collaboration", 0.7),
            (preferred, "collaboration", 0.7),
        ],
    }

    def neighbors(node):
        return adjacency.get(node, ())

    full, full_truncated = bounded_graph(
        [seed], neighbors, max_depth=2, max_nodes=4, max_edges=4
    )
    capped, capped_truncated = bounded_graph(
        [seed], neighbors, max_depth=2, max_nodes=4, max_edges=3
    )

    assert full_truncated is False
    assert full[hub][preferred]["relations"] == [
        ("collaboration", 0.7),
        ("member_of_band", 0.7),
    ]
    scores = rank_graph(full, [seed])
    assert scores[preferred] == pytest.approx(2 * scores[alternate])
    assert capped_truncated is True
    assert set(capped) == {seed, hub, preferred}
    assert capped[hub][preferred]["relations"] == full[hub][preferred]["relations"]
