"""Read-only, bounded MusicBrainz adjacency for the relationship strategy."""
from uuid import UUID

from .graph_recommendations import GRAPH_CONFIG
from .musicbrainz_db import _connection


def neighbors(dsn: str, node: str, *, limit: int = GRAPH_CONFIG["neighbor_limit"]):
    """Return (rows, truncated) for a typed canonical node, ordered by MBID.

    A reverse credit is derived from the very same artist_credit_name row as
    its forward edge. Artist links retain the observed MusicBrainz link type;
    reverse traversal is an explicit modelled direction, not another assertion.
    """
    kind, raw_id = node.split(":", 1)
    mbid = str(UUID(raw_id))
    if kind == "recording":
        sql = """
            SELECT a.gid::text, a.name, 'credited_artist'
            FROM musicbrainz.recording r
            JOIN musicbrainz.artist_credit_name acn ON acn.artist_credit = r.artist_credit
            JOIN musicbrainz.artist a ON a.id = acn.artist
            WHERE r.gid = %s::uuid
            GROUP BY a.gid, a.name ORDER BY a.gid LIMIT %s
        """
    elif kind == "artist":
        sql = """
            SELECT gid, name, relation FROM (
                SELECT r.gid::text AS gid, r.name AS name, 'artist_recording' AS relation
                FROM musicbrainz.artist a
                JOIN musicbrainz.artist_credit_name acn ON acn.artist = a.id
                JOIN musicbrainz.recording r ON r.artist_credit = acn.artist_credit
                WHERE a.gid = %s::uuid
                UNION
                SELECT other.gid::text, other.name,
                       (CASE lt.name WHEN 'member of band' THEN 'member_of_band' ELSE 'collaboration' END)
                         || CASE WHEN la.entity0 = a.id THEN '' ELSE '_reverse' END
                FROM musicbrainz.artist a
                JOIN musicbrainz.l_artist_artist la ON la.entity0 = a.id OR la.entity1 = a.id
                JOIN musicbrainz.link l ON l.id = la.link
                JOIN musicbrainz.link_type lt ON lt.id = l.link_type
                JOIN musicbrainz.artist other ON other.id = CASE WHEN la.entity0 = a.id THEN la.entity1 ELSE la.entity0 END
                WHERE a.gid = %s::uuid AND lt.name IN ('member of band', 'collaboration')
            ) links ORDER BY row_number() OVER (PARTITION BY relation ORDER BY gid), relation, gid LIMIT %s
        """
    else:
        raise ValueError("unsupported node type")
    with _connection(dsn).cursor() as cur:
        cur.execute(sql, (mbid, limit + 1) if kind == "recording" else (mbid, mbid, limit + 1))
        rows = cur.fetchall()
    truncated = len(rows) > limit
    output = []
    for gid, label, relation in rows[:limit]:
        target_kind = "recording" if relation == "artist_recording" else "artist"
        output.append((f"{target_kind}:{gid}", relation, GRAPH_CONFIG["weights"][relation], label))
    return output, truncated
