"""Bounded, deterministic graph primitives for recording recommendations.

Node identifiers are typed (``recording:<uuid>`` or ``artist:<uuid>``).
Edges represent observed artist credits and their explicitly modelled inverse;
they are not a decomposition of a PageRank score.
"""
from collections import deque

import networkx as nx

GRAPH_VERSION = "musicbrainz-relations-pagerank-v1"
GRAPH_CONFIG = {
    "max_depth": 3,
    "max_nodes": 300,
    "max_edges": 800,
    "neighbor_limit": 100,
    "weights": {"credited_artist": 1.0, "artist_recording": 1.0,
                "collaboration": 0.7, "collaboration_reverse": 0.7,
                "member_of_band": 0.7, "member_of_band_reverse": 0.7},
    "alpha": 0.85,
    "max_iter": 100,
    "tol": 1e-6,
    "deadline_seconds": 35.0,
}


def bounded_graph(seeds, neighbors, *, max_depth, max_nodes, max_edges):
    """Build a BFS subgraph with deterministic admission and hard size limits.

    ``neighbors`` returns (target, relation type, weight) tuples. Truncation is
    conservative: the provider must signal any omitted neighbours separately.
    """
    roots = sorted(set(seeds))
    if max_depth < 0 or max_nodes < len(roots) or max_edges < 0:
        raise ValueError("invalid graph limits")
    graph = nx.DiGraph()
    graph.add_nodes_from(roots)
    queue = deque((node, 0) for node in roots)
    truncated = False
    edge_count = 0
    while queue:
        source, depth = queue.popleft()
        for target, relation, weight in sorted(neighbors(source), key=lambda e: (e[0], e[1], e[2])):
            existing = graph.get_edge_data(source, target)
            if existing is not None and any(kind == relation for kind, _ in existing["relations"]):
                continue
            if depth >= max_depth or edge_count >= max_edges:
                truncated = True
                continue
            if target not in graph:
                if graph.number_of_nodes() >= max_nodes:
                    truncated = True
                    continue
                graph.add_node(target)
                queue.append((target, depth + 1))
            if existing is None:
                graph.add_edge(source, target, type=relation, weight=weight, relations=[(relation, weight)])
            else:
                existing["weight"] += weight
                existing["relations"].append((relation, weight))
            edge_count += 1
    return graph, truncated


def rank_graph(graph, seeds, *, alpha=0.85, max_iter=100, tol=1e-6):
    """Uniformly personalize on distinct present seeds, including dangling mass."""
    roots = sorted(set(seeds) & set(graph))
    if not roots:
        return {}
    personalization = {node: (1.0 / len(roots) if node in roots else 0.0) for node in graph}
    return nx.pagerank(graph, alpha=alpha, personalization=personalization,
                       dangling=personalization, max_iter=max_iter, tol=tol, weight="weight")
