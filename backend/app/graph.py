"""Construcción directa del grafo explicativo de recomendaciones."""

from __future__ import annotations

from collections import Counter

from .recommender import Tags

SIGNAL_LABELS = {
    "songs": "Canciones similares (Last.fm)",
    "versions": "Otra grabación de una canción similar (Last.fm)",
    "listeners": "Artistas similares (Last.fm)",
    "collab": "Colaboraciones",
    "graph": "Relaciones de MusicBrainz",
    "listens": "Sesiones de escucha de ListenBrainz",
}


def build_graph(
    seeds: list[tuple[dict, Tags]],
    recommendations: list[dict],
    seed_results: list[dict],
) -> dict:
    """Construye la topología por razón y calcula el grado de cada nodo en un solo paso."""
    nodes: dict[str, dict] = {}
    edges: set[tuple[str, str]] = set()

    def add_node(node_id: str, node_type: str, label: str, **extra) -> None:
        nodes[node_id] = {"id": node_id, "type": node_type, "label": label, **extra}

    for song, _ in seeds:
        add_node(f"seed:{song['id']}", "seed", song["title"], detail=song["artist"])
    for rec in recommendations:
        song = rec["song"]
        song_node = f"song:{song['id']}"
        add_node(song_node, "song", song["title"], detail=song["artist"], score=rec["score"])
        for reason in rec["reasons"]:
            seed_id = reason["seedId"]
            # Una instancia por resultado evita atribuir a otra canción del mismo artista
            # la señal track.getSimilar que solo corresponde a esta grabación.
            artist_node = f"artist:{seed_id}:{rec['artistId']}:{song['id']}"
            add_node(artist_node, "artist", song["artist"], score=reason["score"])
            edges.add((artist_node, song_node))
            for tag in reason["sharedTags"]:
                tag_node = f"tag:{seed_id}:{tag}"
                add_node(tag_node, "tag", tag)
                edges.update(((f"seed:{seed_id}", tag_node), (tag_node, artist_node)))
            for signal in reason["signals"]:
                signal_node = f"signal:{seed_id}:{signal}"
                add_node(signal_node, "signal", SIGNAL_LABELS[signal])
                edges.update(((f"seed:{seed_id}", signal_node), (signal_node, artist_node)))
    for result in seed_results:
        if result["status"] == "recommended":
            continue
        status_node = f"status:{result['seedId']}"
        add_node(status_node, "status", "Sin resultados en esta tanda", detail=result["message"])
        edges.add((f"seed:{result['seedId']}", status_node))

    sorted_edges = sorted(edges)
    degrees: Counter[str] = Counter()
    for source, target in sorted_edges:
        degrees[source] += 1
        degrees[target] += 1

    return {
        "nodes": [{**attrs, "degree": degrees[node_id]} for node_id, attrs in nodes.items()],
        "edges": [{"from": source, "to": target} for source, target in sorted_edges],
    }
