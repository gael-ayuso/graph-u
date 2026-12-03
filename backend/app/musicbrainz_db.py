"""Consultas SQL de solo lectura al catálogo local de MusicBrainz en PostgreSQL."""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from uuid import UUID

import psycopg

from .config import get_settings
from .music_search import (
    CANDIDATE_LIMIT,
    TITLE_ONLY_SIMILARITY_THRESHOLD,
    WORD_SIMILARITY_THRESHOLD,
    can_fuzz,
    field_score,
    rank_candidates,
    words,
)

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 2
_STATEMENT_TIMEOUT_MS = 8000
_CATALOG_CANDIDATE_WINDOW = 400
_thread_local = threading.local()

# release_status: 1 = Official
# release_group_primary_type: 1 = Album, 2 = Single, 3 = EP
# Sin tipos secundarios: fuera recopilatorios, directos, bandas sonoras, remixes, demos, DJ-mix…
_NO_SECONDARY_TYPE = "NOT EXISTS (SELECT 1 FROM musicbrainz.release_group_secondary_type_join st WHERE st.release_group = rg.id)"
_OFFICIAL_RELEASE_EXISTS = f"""
    EXISTS (
        SELECT 1
        FROM musicbrainz.track tr
        JOIN musicbrainz.medium m ON m.id = tr.medium
        JOIN musicbrainz.release rel ON rel.id = m.release
        JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
        WHERE tr.recording = r.id
          AND rel.status = 1
          AND rg.type IN (1, 2, 3)
          AND {_NO_SECONDARY_TYPE}
    )
""".strip()


def _format_partial_date(year: int | None, month: int | None, day: int | None) -> str | None:
    if year is None:
        return None
    if month is None:
        return f"{year:04d}"
    if day is None:
        return f"{year:04d}-{month:02d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


def _connection(dsn: str) -> psycopg.Connection:
    conn: psycopg.Connection | None = getattr(_thread_local, "conn", None)
    cached_dsn: str | None = getattr(_thread_local, "dsn", None)
    if conn is not None and not conn.closed and cached_dsn == dsn:
        return conn
    if conn is not None and not conn.closed:
        conn.close()
    settings = get_settings()
    connect_timeout = settings.db_connect_timeout_seconds or _CONNECT_TIMEOUT
    statement_timeout = settings.db_statement_timeout_ms or _STATEMENT_TIMEOUT_MS
    conn = psycopg.connect(
        dsn,
        autocommit=True,
        connect_timeout=connect_timeout,
        options=f"-c default_transaction_read_only=on -c statement_timeout={statement_timeout} -c synchronize_seqscans=off",
    )
    _thread_local.conn = conn
    _thread_local.dsn = dsn
    _thread_local.fuzzy_capabilities = {}
    return conn


def reset_connection() -> None:
    conn: psycopg.Connection | None = getattr(_thread_local, "conn", None)
    if conn is not None and not conn.closed:
        try:
            conn.close()
        except psycopg.Error:
            pass
    _thread_local.conn = None
    _thread_local.dsn = None
    _thread_local.fuzzy_capabilities = {}


def resolve_recording_ids(dsn: str, ids: set[str]) -> dict[str, str]:
    """Resolve existing and redirected recording MBIDs in one read-only query."""
    if not ids:
        return {}
    query = """
        SELECT requested.gid, COALESCE(rec.gid, redirected.gid, requested.gid)
        FROM unnest(%s::uuid[]) AS requested(gid)
        LEFT JOIN musicbrainz.recording rec ON rec.gid = requested.gid
        LEFT JOIN musicbrainz.recording_gid_redirect red ON red.gid = requested.gid
        LEFT JOIN musicbrainz.recording redirected ON redirected.id = red.new_id
    """
    with _connection(dsn).cursor() as cur:
        cur.execute(query, ([UUID(value) for value in ids],))
        return {str(source): str(target) for source, target in cur.fetchall()}


def resolve_artist_ids(dsn: str, ids: set[str]) -> dict[str, str]:
    """Resolve existing and redirected artist MBIDs in one read-only query."""
    if not ids:
        return {}
    query = """
        SELECT requested.gid, COALESCE(artist.gid, redirected.gid, requested.gid)
        FROM unnest(%s::uuid[]) AS requested(gid)
        LEFT JOIN musicbrainz.artist ON artist.gid = requested.gid
        LEFT JOIN musicbrainz.artist_gid_redirect red ON red.gid = requested.gid
        LEFT JOIN musicbrainz.artist redirected ON redirected.id = red.new_id
    """
    with _connection(dsn).cursor() as cur:
        cur.execute(query, ([UUID(value) for value in ids],))
        return {str(source): str(target) for source, target in cur.fetchall()}


def is_active(dsn: str) -> bool:
    """Comprueba rápidamente que PostgreSQL responda y tenga el esquema musicbrainz."""
    if not dsn:
        return False
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM musicbrainz.recording LIMIT 1")
            cur.fetchone()
        return True
    except psycopg.Error:
        reset_connection()
        return False


def _song_row(
    gid: UUID,
    title: str,
    artist: str,
    release: str | None,
    duration: int | None,
    comment: str | None,
    release_mbid: UUID | str | None = None,
    release_group_mbid: UUID | str | None = None,
) -> dict:
    song = {
        "id": str(gid),
        "title": title,
        "artist": artist,
        "release": release,
        "duration": duration,
        "comment": comment or None,
    }
    if release_mbid is not None:
        song["releaseMbid"] = str(release_mbid)
    if release_group_mbid is not None:
        song["releaseGroupMbid"] = str(release_group_mbid)
    return song


def search(dsn: str, title: str, artist: str) -> list[dict]:
    clauses: list[str] = []
    params: list[str] = []
    if title:
        clauses.append(
            "musicbrainz.mb_simple_tsvector(r.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
        )
        params.append(title)
    if artist:
        clauses.append(
            "musicbrainz.mb_simple_tsvector(ac.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
        )
        params.append(artist)
    if not clauses:
        return []
    clauses.append(_OFFICIAL_RELEASE_EXISTS)

    order_parts: list[str] = []
    if title:
        order_parts.append("(lower(name) = lower(%s)) DESC")
        params.append(title)
    if artist:
        order_parts.append("(lower(artist) = lower(%s)) DESC")
        params.append(artist)
    order_parts.extend(["(comment IS NULL) DESC", "video ASC", "id ASC"])

    sql = f"""
        WITH matches AS (
            SELECT
                r.id,
                r.gid,
                r.name,
                ac.name AS artist,
                r.length,
                NULLIF(r.comment, '') AS comment,
                r.video
            FROM musicbrainz.recording r
            JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
            WHERE {" AND ".join(clauses)}
            LIMIT 400
        ),
        ranked AS (
            SELECT id, gid, name, artist, length, comment
            FROM matches
            ORDER BY {", ".join(order_parts)}
            LIMIT 20
        )
        SELECT
            rk.gid,
            rk.name,
            rk.artist,
            rel_pick.release_name,
            rk.length,
            rk.comment,
            rel_pick.release_gid,
            rel_pick.rg_gid
        FROM ranked rk
        LEFT JOIN LATERAL (
            SELECT
                rel.name AS release_name,
                CASE WHEN cat.id IS NOT NULL THEN rel.gid ELSE NULL END AS release_gid,
                CASE WHEN cat.id IS NOT NULL THEN rg.gid ELSE NULL END AS rg_gid
            FROM musicbrainz.track tr
            JOIN musicbrainz.medium m ON m.id = tr.medium
            JOIN musicbrainz.release rel ON rel.id = m.release
            JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
            LEFT JOIN cover_art_archive.cover_art ca ON ca.release = rel.id
            LEFT JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
            WHERE tr.recording = rk.id
              AND rel.status = 1
              AND rg.type IN (1, 2, 3)
              AND {_NO_SECONDARY_TYPE}
            ORDER BY (cat.id IS NOT NULL) DESC, (rg.type = 1) DESC, ca.ordering ASC NULLS LAST, rel.id ASC
            LIMIT 1
        ) rel_pick ON true
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        if rows:
            return [_song_row(*row) for row in rows]
        return _search_fuzzy(conn, title, artist)
    except psycopg.Error:
        reset_connection()
        raise


def _fuzzy_indexes_ready(conn: psycopg.Connection, indexes: tuple[str, ...]) -> bool:
    if not indexes:
        return False
    cache = getattr(_thread_local, "fuzzy_capabilities", {})
    active, expires = cache.get(indexes, (False, 0.0))
    if time.monotonic() < expires:
        return active
    with conn.cursor() as cur:
        cur.execute("""
            SELECT EXISTS (
                SELECT 1 FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
                WHERE e.extname = 'pg_trgm' AND n.nspname = 'public'
            ) AND NOT EXISTS (
                SELECT 1 FROM unnest(%s::text[]) AS required(name)
                WHERE NOT EXISTS (
                    SELECT 1 FROM pg_index i
                    WHERE i.indexrelid = to_regclass(required.name)
                      AND i.indisvalid AND i.indisready
                )
            )
        """, (list(indexes),))
        active = bool(cur.fetchone()[0])
    cache[indexes] = (active, time.monotonic() + 15)
    _thread_local.fuzzy_capabilities = cache
    if not active:
        logger.warning(
            "Búsqueda aproximada local no preparada para %s; ejecuta backend/sql/enable_fuzzy_search.sql. "
            "La búsqueda normal sigue activa.",
            ", ".join(indexes),
        )
    return active


def _fuzzy_ready(conn: psycopg.Connection, title: str, artist: str) -> bool:
    indexes = tuple(name for value, name in (
        (title, "musicbrainz.graphu_recording_name_trgm"),
        (artist, "musicbrainz.graphu_artist_credit_name_trgm"),
    ) if value)
    return _fuzzy_indexes_ready(conn, indexes)


def _search_fuzzy(conn: psycopg.Connection, title: str, artist: str) -> list[dict]:
    if not can_fuzz(title, artist) or any(value and not words(value) for value in (title, artist)):
        return []
    if not _fuzzy_ready(conn, title, artist):
        return []
    clauses, scores = [], []
    params = {"title": title, "artist": artist, "limit": CANDIDATE_LIMIT}
    for key, column in (("title", "r.name"), ("artist", "ac.name")):
        value = params[key]
        if not value:
            continue
        if key == "artist":
            # Validate a bounded set of credits BEFORE joining the 40M-row
            # recording catalog. Broad trigram matches otherwise fan out to
            # hundreds of thousands of recordings, even in artist-only search.
            clauses.append("r.artist_credit = ANY(%(artist_ids)s::integer[])")
            scores.append("public.word_similarity(lower(%(artist)s), lower(ac.name::text))")
        elif any(len(word) >= 4 for word in words(value)):
            # Query on the left of <% matches a continuous extent of the name;
            # the commuted operator can use the GIN index on lower(name::text).
            clauses.append(f"lower(%({key})s) OPERATOR(public.<%%) lower({column}::text)")
            scores.append(f"public.word_similarity(lower(%({key})s), lower({column}::text))")
        else:
            clauses.append(
                f"musicbrainz.mb_simple_tsvector({column}::text) @@ "
                f"plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%({key})s))"
            )
            scores.append("1.0")
    clauses.append(_OFFICIAL_RELEASE_EXISTS)
    sql = f"""
        SELECT r.gid, r.name, ac.name, NULL, r.length, NULLIF(r.comment, '')
        FROM musicbrainz.recording r
        JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
        WHERE {" AND ".join(clauses)}
        ORDER BY LEAST({", ".join(scores)}) DESC,
                 ({" + ".join(scores)}) DESC, r.gid
        LIMIT %(limit)s
    """
    if not artist:
        # Rank at most 400 recordings before looking up artist credits. At
        # catalog scale, joining every loose title match first is too costly.
        sql = f"""
            WITH fuzzy_recordings AS MATERIALIZED (
                SELECT r.gid, r.name, r.artist_credit, r.length, r.comment
                FROM musicbrainz.recording r
                WHERE {" AND ".join(clauses)}
                ORDER BY {scores[0]} DESC, r.gid
                LIMIT %(limit)s
            )
            SELECT r.gid, r.name, ac.name, NULL, r.length, NULLIF(r.comment, '')
            FROM fuzzy_recordings r
            JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
        """
    # This connection is reused in autocommit mode. SET LOCAL must live in an
    # explicit transaction so the retrieval threshold never leaks to later work.
    with conn.transaction(), conn.cursor() as cur:
        threshold = WORD_SIMILARITY_THRESHOLD if artist else TITLE_ONLY_SIMILARITY_THRESHOLD
        cur.execute("SELECT set_config('pg_trgm.word_similarity_threshold', %s, true)", (str(threshold),))
        if artist:
            params["artist_ids"] = _fuzzy_artist_ids(cur, artist)
            if not params["artist_ids"]:
                return []
        cur.execute(sql, params)
        candidates = [_song_row(*row) for row in cur.fetchall()]
    selected = rank_candidates(candidates, title, artist)
    if not selected:
        return []
    # Look up release metadata only for accepted results, never for all 400
    # fuzzy candidates. Preserve the Python ranking when the rows come back.
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT
                r.gid,
                r.name,
                ac.name,
                rel_pick.release_name,
                r.length,
                NULLIF(r.comment, ''),
                rel_pick.release_gid,
                rel_pick.rg_gid
            FROM musicbrainz.recording r
            JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
            LEFT JOIN LATERAL (
                SELECT
                    rel.name AS release_name,
                    CASE WHEN cat.id IS NOT NULL THEN rel.gid ELSE NULL END AS release_gid,
                    CASE WHEN cat.id IS NOT NULL THEN rg.gid ELSE NULL END AS rg_gid
                FROM musicbrainz.track tr
                JOIN musicbrainz.medium m ON m.id = tr.medium
                JOIN musicbrainz.release rel ON rel.id = m.release
                JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
                LEFT JOIN cover_art_archive.cover_art ca ON ca.release = rel.id
                LEFT JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
                WHERE tr.recording = r.id
                  AND rel.status = 1
                  AND rg.type IN (1, 2, 3)
                  AND {_NO_SECONDARY_TYPE}
                ORDER BY (cat.id IS NOT NULL) DESC, (rg.type = 1) DESC, ca.ordering ASC NULLS LAST, rel.id ASC
                LIMIT 1
            ) rel_pick ON true
            WHERE r.gid = ANY(%s::uuid[])
        """, ([song["id"] for song in selected],))
        enriched = {song["id"]: song for song in (_song_row(*row) for row in cur.fetchall())}
    return [enriched[song["id"]] for song in selected if song["id"] in enriched]


def _fuzzy_artist_ids(cur: psycopg.Cursor, artist: str) -> list[int]:
    if any(len(word) >= 4 for word in words(artist)):
        condition = "lower(%(artist)s) OPERATOR(public.<%%) lower(ac.name::text)"
    else:
        condition = (
            "musicbrainz.mb_simple_tsvector(ac.name::text) @@ "
            "plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%(artist)s))"
        )
    cur.execute(f"""
        SELECT ac.id, ac.name
        FROM musicbrainz.artist_credit ac
        WHERE {condition}
        ORDER BY public.word_similarity(lower(%(artist)s), lower(ac.name::text)) DESC, ac.id
        LIMIT %(limit)s
    """, {"artist": artist, "limit": CANDIDATE_LIMIT})
    return [credit_id for credit_id, name in cur.fetchall() if field_score(artist, name) > 0]


# ---------------------------------------------------------------------------
# Catálogo unificado T02: búsqueda paginada, fichas detalladas y portadas
# ---------------------------------------------------------------------------

_EXACT_CANDIDATE_WINDOW = 200

_FRONT_COVER_EXISTS_REL = """
    EXISTS (
        SELECT 1
        FROM cover_art_archive.cover_art ca
        JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
        WHERE ca.release = rel.id
    )
""".strip()

_FRONT_COVER_EXISTS_RC = """
    EXISTS (
        SELECT 1
        FROM cover_art_archive.cover_art ca
        JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
        WHERE ca.release = rc.id
    )
""".strip()

_FRONT_COVER_EXISTS_RR = """
    EXISTS (
        SELECT 1
        FROM cover_art_archive.cover_art ca
        JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
        WHERE ca.release = rr.id
    )
""".strip()


def _exact_case_variants(text: str) -> list[str]:
    """Variantes de capitalización para consultar índices B-tree por igualdad exacta sin escaneos globales."""
    cleaned = text.strip()
    if not cleaned:
        return []
    variants: list[str] = []
    for candidate in (cleaned, cleaned.lower(), cleaned.capitalize(), cleaned.title(), cleaned.upper()):
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


def _recording_summary_row(
    gid: UUID | str,
    title: str,
    artist_name: str,
    artist_gid: UUID | str | None,
    duration_ms: int | None,
    comment: str | None,
    release_title: str | None,
    release_gid: UUID | str | None,
    release_group_gid: UUID | str | None,
    cover_release_gid: UUID | str | None,
    cover_rg_gid: UUID | str | None,
) -> dict:
    return {
        "entityType": "recording",
        "recordingMbid": str(gid).lower(),
        "title": title,
        "artistName": artist_name,
        "artistMbid": str(artist_gid).lower() if artist_gid else None,
        "durationMs": duration_ms,
        "comment": comment or None,
        "releaseTitle": release_title or None,
        "releaseMbid": str(release_gid).lower() if release_gid else None,
        "releaseGroupMbid": str(release_group_gid).lower() if release_group_gid else None,
        "coverReleaseMbid": str(cover_release_gid).lower() if cover_release_gid else None,
        "coverReleaseGroupMbid": str(cover_rg_gid).lower() if cover_rg_gid else None,
    }


def _artist_summary_row(
    gid: UUID | str,
    name: str,
    sort_name: str | None,
    artist_type: str | None,
    country: str | None,
    area: str | None,
    begin_year: int | None,
    end_year: int | None,
    ended: bool | None,
    comment: str | None,
    cover_release_gid: UUID | str | None,
    cover_rg_gid: UUID | str | None,
) -> dict:
    return {
        "entityType": "artist",
        "artistMbid": str(gid).lower(),
        "name": name,
        "sortName": sort_name or None,
        "type": artist_type or None,
        "country": country or None,
        "area": area or None,
        "beginYear": begin_year,
        "endYear": end_year,
        "ended": bool(ended),
        "comment": comment or None,
        "coverReleaseMbid": str(cover_release_gid).lower() if cover_release_gid else None,
        "coverReleaseGroupMbid": str(cover_rg_gid).lower() if cover_rg_gid else None,
    }


def _album_summary_row(
    rg_gid: UUID | str,
    title: str,
    artist_name: str,
    artist_gid: UUID | str | None,
    primary_type: str | None,
    secondary_types: list[str] | None,
    first_release_date: str | None,
    comment: str | None,
    representative_release_gid: UUID | str | None,
    cover_release_gid: UUID | str | None,
    cover_rg_gid: UUID | str | None,
) -> dict:
    canonical_rg = str(rg_gid).lower()
    return {
        "entityType": "release-group",
        "releaseGroupMbid": canonical_rg,
        "title": title,
        "artistName": artist_name,
        "artistMbid": str(artist_gid).lower() if artist_gid else None,
        "primaryType": primary_type or None,
        "secondaryTypes": [t for t in (secondary_types or []) if t],
        "firstReleaseDate": first_release_date,
        "comment": comment or None,
        "representativeReleaseMbid": str(representative_release_gid).lower() if representative_release_gid else None,
        "coverReleaseMbid": str(cover_release_gid).lower() if cover_release_gid else None,
        "coverReleaseGroupMbid": str(cover_rg_gid).lower() if cover_rg_gid else canonical_rg,
    }


def search_recordings(
    dsn: str,
    q: str,
    artist: str = "",
    limit: int = 20,
    offset: int = 0,
    official_only: bool = False,
) -> tuple[list[dict], bool]:
    """Búsqueda paginada de grabaciones con preservación de exactos, orden determinista y ventana acotada."""
    fts_clauses: list[str] = []
    fts_params: list[object] = []
    if q:
        fts_clauses.append(
            "musicbrainz.mb_simple_tsvector(r.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
        )
        fts_params.append(q)
    if artist:
        fts_clauses.append(
            "musicbrainz.mb_simple_tsvector(ac.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
        )
        fts_params.append(artist)
    if not fts_clauses:
        return [], False
    if official_only:
        fts_clauses.append(_OFFICIAL_RELEASE_EXISTS)

    exact_params: list[object] = []
    if q:
        exact_clauses = ["r.name = ANY(%s::text[])"]
        exact_params.append(_exact_case_variants(q))
        if artist:
            exact_clauses.append(
                "musicbrainz.mb_simple_tsvector(ac.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
            )
            exact_params.append(artist)
        if official_only:
            exact_clauses.append(_OFFICIAL_RELEASE_EXISTS)
        exact_from = """
            FROM musicbrainz.recording r
            JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
        """.strip()
        exact_where = " AND ".join(exact_clauses)
    else:
        exact_clauses = ["a.name = ANY(%s::text[])", "lower(ac.name) = lower(%s)"]
        exact_params.extend([_exact_case_variants(artist), artist])
        if official_only:
            exact_clauses.append(_OFFICIAL_RELEASE_EXISTS)
        exact_from = """
            FROM musicbrainz.artist a
            JOIN musicbrainz.artist_credit_name acn ON acn.artist = a.id
            JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
            JOIN musicbrainz.recording r ON r.artist_credit = ac.id
        """.strip()
        exact_where = " AND ".join(exact_clauses)

    order_parts: list[str] = []
    order_params: list[object] = []
    if q:
        order_parts.append("(lower(title) = lower(%s)) DESC")
        order_params.append(q)
    if artist:
        order_parts.append("(lower(artist_name) = lower(%s)) DESC")
        order_params.append(artist)
    order_parts.extend(["(comment IS NULL) DESC", "video ASC", "id ASC"])
    order_sql = ", ".join(order_parts)

    fetch_limit = limit + 1
    params: list[object] = [*exact_params, *fts_params, *order_params, *order_params, offset, fetch_limit]

    release_filter = f"AND rel.status = 1 AND rg.type IN (1, 2, 3) AND {_NO_SECONDARY_TYPE}" if official_only else ""
    sql = f"""
        WITH exact_matches AS MATERIALIZED (
            SELECT
                r.id,
                r.gid,
                r.name AS title,
                r.artist_credit,
                ac.name AS artist_name,
                r.length AS duration_ms,
                NULLIF(r.comment, '') AS comment,
                r.video,
                0 AS match_bucket
            {exact_from}
            WHERE {exact_where}
            LIMIT {_EXACT_CANDIDATE_WINDOW}
        ),
        fts_matches AS MATERIALIZED (
            SELECT
                r.id,
                r.gid,
                r.name AS title,
                r.artist_credit,
                ac.name AS artist_name,
                r.length AS duration_ms,
                NULLIF(r.comment, '') AS comment,
                r.video,
                1 AS match_bucket
            FROM musicbrainz.recording r
            JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
            WHERE {" AND ".join(fts_clauses)}
            LIMIT {_CATALOG_CANDIDATE_WINDOW}
        ),
        matches AS (
            SELECT DISTINCT ON (id)
                id,
                gid,
                title,
                artist_credit,
                artist_name,
                duration_ms,
                comment,
                video
            FROM (
                SELECT * FROM exact_matches
                UNION ALL
                SELECT * FROM fts_matches
            ) combined
            ORDER BY id ASC, match_bucket ASC
        ),
        ranked AS (
            SELECT
                id,
                gid,
                title,
                artist_credit,
                artist_name,
                duration_ms,
                comment,
                ROW_NUMBER() OVER (ORDER BY {order_sql}) AS ord
            FROM matches
            ORDER BY {order_sql}
            OFFSET %s
            LIMIT %s
        )
        SELECT
            rk.gid,
            rk.title,
            rk.artist_name,
            pa.gid AS artist_gid,
            rk.duration_ms,
            rk.comment,
            rel_pick.release_name,
            rel_pick.release_gid,
            rel_pick.rg_gid,
            rel_pick.cover_release_gid,
            rel_pick.cover_rg_gid
        FROM ranked rk
        LEFT JOIN LATERAL (
            SELECT a.gid
            FROM musicbrainz.artist_credit_name acn
            JOIN musicbrainz.artist a ON a.id = acn.artist
            WHERE acn.artist_credit = rk.artist_credit
            ORDER BY acn.position ASC
            LIMIT 1
        ) pa ON true
        LEFT JOIN LATERAL (
            WITH rel_cand AS (
                SELECT rel.id, rel.gid, rel.name, rel.status, rg.gid AS rg_gid, rg.type
                FROM musicbrainz.track tr
                JOIN musicbrainz.medium m ON m.id = tr.medium
                JOIN musicbrainz.release rel ON rel.id = m.release
                JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
                WHERE tr.recording = rk.id
                  {release_filter}
                LIMIT 40
            )
            SELECT
                rc.name AS release_name,
                rc.gid AS release_gid,
                rc.rg_gid AS rg_gid,
                CASE WHEN cov.has_cover THEN rc.gid ELSE NULL END AS cover_release_gid,
                CASE WHEN cov.has_cover THEN rc.rg_gid ELSE NULL END AS cover_rg_gid
            FROM rel_cand rc
            CROSS JOIN LATERAL (
                SELECT {_FRONT_COVER_EXISTS_RC} AS has_cover
            ) cov
            ORDER BY cov.has_cover DESC, (rc.status = 1) DESC, (rc.type = 1) DESC, (rc.type IN (1, 2, 3)) DESC, rc.id ASC
            LIMIT 1
        ) rel_pick ON true
        ORDER BY rk.ord ASC
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        if rows:
            has_more = len(rows) > limit
            return [_recording_summary_row(*row) for row in rows[:limit]], has_more
        if offset > 0:
            exists_sql = f"""
                SELECT
                    EXISTS (SELECT 1 {exact_from} WHERE {exact_where})
                    OR EXISTS (
                        SELECT 1
                        FROM musicbrainz.recording r
                        JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
                        WHERE {" AND ".join(fts_clauses)}
                    )
            """
            with conn.cursor() as cur:
                cur.execute(exists_sql, [*exact_params, *fts_params])
                exists_row = cur.fetchone()
            if exists_row and exists_row[0]:
                return [], False
        return _search_recordings_fuzzy(conn, q, artist, limit, offset=offset, official_only=official_only)
    except psycopg.Error:
        reset_connection()
        raise


def _search_recordings_fuzzy(
    conn: psycopg.Connection,
    q: str,
    artist: str,
    limit: int,
    offset: int = 0,
    *,
    official_only: bool = False,
) -> tuple[list[dict], bool]:
    """Búsqueda aproximada paginada de grabaciones para el catálogo, respetando `official_only` y portadas verificadas."""
    if not can_fuzz(q, artist) or any(value and not words(value) for value in (q, artist)):
        return [], False
    if not _fuzzy_ready(conn, q, artist):
        return [], False

    clauses: list[str] = []
    scores: list[str] = []
    params: dict[str, object] = {"title": q, "artist": artist, "limit": CANDIDATE_LIMIT}
    for key, column in (("title", "r.name"), ("artist", "ac.name")):
        value = params[key]
        if not value:
            continue
        if key == "artist":
            clauses.append("r.artist_credit = ANY(%(artist_ids)s::integer[])")
            scores.append("public.word_similarity(lower(%(artist)s), lower(ac.name::text))")
        elif any(len(word) >= 4 for word in words(str(value))):
            clauses.append(f"lower(%({key})s) OPERATOR(public.<%%) lower({column}::text)")
            scores.append(f"public.word_similarity(lower(%({key})s), lower({column}::text))")
        else:
            clauses.append(
                f"musicbrainz.mb_simple_tsvector({column}::text) @@ "
                f"plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%({key})s))"
            )
            scores.append("1.0")
    if official_only:
        clauses.append(_OFFICIAL_RELEASE_EXISTS)

    sql = f"""
        SELECT r.gid, r.name, ac.name, NULL, r.length, NULLIF(r.comment, '')
        FROM musicbrainz.recording r
        JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
        WHERE {" AND ".join(clauses)}
        ORDER BY LEAST({", ".join(scores)}) DESC,
                 ({" + ".join(scores)}) DESC, r.gid
        LIMIT %(limit)s
    """
    if not artist:
        sql = f"""
            WITH fuzzy_recordings AS MATERIALIZED (
                SELECT r.gid, r.name, r.artist_credit, r.length, r.comment
                FROM musicbrainz.recording r
                WHERE {" AND ".join(clauses)}
                ORDER BY {scores[0]} DESC, r.gid
                LIMIT %(limit)s
            )
            SELECT r.gid, r.name, ac.name, NULL, r.length, NULLIF(r.comment, '')
            FROM fuzzy_recordings r
            JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
        """

    with conn.transaction(), conn.cursor() as cur:
        threshold = WORD_SIMILARITY_THRESHOLD if artist else TITLE_ONLY_SIMILARITY_THRESHOLD
        cur.execute("SELECT set_config('pg_trgm.word_similarity_threshold', %s, true)", (str(threshold),))
        if artist:
            params["artist_ids"] = _fuzzy_artist_ids(cur, artist)
            if not params["artist_ids"]:
                return [], False
        cur.execute(sql, params)
        candidates = [_song_row(*row) for row in cur.fetchall()]

    ranked = rank_candidates(candidates, q, artist, limit=None)
    if not ranked:
        return [], False

    page = ranked[offset : offset + limit]
    has_more = len(ranked) > offset + limit
    if not page:
        return [], False

    ordered_ids = [str(song["id"]).lower() for song in page]
    release_filter = f"AND rel.status = 1 AND rg.type IN (1, 2, 3) AND {_NO_SECONDARY_TYPE}" if official_only else ""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                r.gid,
                r.name,
                ac.name,
                pa.gid,
                r.length,
                NULLIF(r.comment, ''),
                rel_pick.release_name,
                rel_pick.release_gid,
                rel_pick.rg_gid,
                rel_pick.cover_release_gid,
                rel_pick.cover_rg_gid
            FROM musicbrainz.recording r
            JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
            LEFT JOIN LATERAL (
                SELECT a.gid
                FROM musicbrainz.artist_credit_name acn
                JOIN musicbrainz.artist a ON a.id = acn.artist
                WHERE acn.artist_credit = r.artist_credit
                ORDER BY acn.position ASC
                LIMIT 1
            ) pa ON true
            LEFT JOIN LATERAL (
                WITH rel_cand AS (
                    SELECT rel.id, rel.gid, rel.name, rel.status, rg.gid AS rg_gid, rg.type
                    FROM musicbrainz.track tr
                    JOIN musicbrainz.medium m ON m.id = tr.medium
                    JOIN musicbrainz.release rel ON rel.id = m.release
                    JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
                    WHERE tr.recording = r.id
                      {release_filter}
                    LIMIT 40
                )
                SELECT
                    rc.name AS release_name,
                    rc.gid AS release_gid,
                    rc.rg_gid AS rg_gid,
                    CASE WHEN cov.has_cover THEN rc.gid ELSE NULL END AS cover_release_gid,
                    CASE WHEN cov.has_cover THEN rc.rg_gid ELSE NULL END AS cover_rg_gid
                FROM rel_cand rc
                CROSS JOIN LATERAL (
                    SELECT {_FRONT_COVER_EXISTS_RC} AS has_cover
                ) cov
                ORDER BY cov.has_cover DESC, (rc.status = 1) DESC, (rc.type = 1) DESC, (rc.type IN (1, 2, 3)) DESC, rc.id ASC
                LIMIT 1
            ) rel_pick ON true
            WHERE r.gid = ANY(%s::uuid[])
            """,
            (ordered_ids,),
        )
        by_id = {str(row[0]).lower(): _recording_summary_row(*row) for row in cur.fetchall()}
    return [by_id[gid] for gid in ordered_ids if gid in by_id], has_more


def search_artists(
    dsn: str,
    q: str,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[dict], bool]:
    """Búsqueda paginada de artistas con preservación de exactos, respaldo fuzzy paginado y ventana acotada."""
    clean_q = q.strip()
    if not clean_q:
        return [], False

    exact_variants = _exact_case_variants(clean_q)
    fetch_limit = limit + 1
    sql = f"""
        WITH exact_matches AS MATERIALIZED (
            SELECT
                a.id,
                a.gid,
                a.name,
                NULLIF(a.sort_name, '') AS sort_name,
                a.type,
                a.area,
                a.begin_date_year,
                a.end_date_year,
                a.ended,
                NULLIF(a.comment, '') AS comment,
                0 AS match_bucket
            FROM musicbrainz.artist a
            WHERE a.name = ANY(%s::text[])
            LIMIT {_EXACT_CANDIDATE_WINDOW}
        ),
        fts_matches AS MATERIALIZED (
            SELECT
                a.id,
                a.gid,
                a.name,
                NULLIF(a.sort_name, '') AS sort_name,
                a.type,
                a.area,
                a.begin_date_year,
                a.end_date_year,
                a.ended,
                NULLIF(a.comment, '') AS comment,
                1 AS match_bucket
            FROM musicbrainz.artist a
            WHERE musicbrainz.mb_simple_tsvector(a.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))
            LIMIT {_CATALOG_CANDIDATE_WINDOW}
        ),
        matches AS (
            SELECT DISTINCT ON (id)
                id,
                gid,
                name,
                sort_name,
                type,
                area,
                begin_date_year,
                end_date_year,
                ended,
                comment
            FROM (
                SELECT * FROM exact_matches
                UNION ALL
                SELECT * FROM fts_matches
            ) combined
            ORDER BY id ASC, match_bucket ASC
        ),
        ranked AS (
            SELECT
                id,
                gid,
                name,
                sort_name,
                type,
                area,
                begin_date_year,
                end_date_year,
                ended,
                comment,
                ROW_NUMBER() OVER (ORDER BY (lower(name) = lower(%s)) DESC, (comment IS NULL) DESC, id ASC) AS ord
            FROM matches
            ORDER BY (lower(name) = lower(%s)) DESC, (comment IS NULL) DESC, id ASC
            OFFSET %s
            LIMIT %s
        )
        SELECT
            rk.gid,
            rk.name,
            rk.sort_name,
            at.name AS artist_type,
            iso.code AS country,
            ar.name AS area_name,
            rk.begin_date_year,
            rk.end_date_year,
            rk.ended,
            rk.comment,
            cov.release_gid,
            cov.rg_gid
        FROM ranked rk
        LEFT JOIN musicbrainz.artist_type at ON at.id = rk.type
        LEFT JOIN musicbrainz.area ar ON ar.id = rk.area
        LEFT JOIN LATERAL (
            SELECT i.code
            FROM musicbrainz.iso_3166_1 i
            WHERE i.area = rk.area
            ORDER BY i.code ASC
            LIMIT 1
        ) iso ON true
        LEFT JOIN LATERAL (
            WITH rg_cand AS (
                SELECT rg.id, rg.gid, rg.type, rg.comment
                FROM musicbrainz.artist_credit_name acn
                JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
                JOIN musicbrainz.release_group rg ON rg.artist_credit = ac.id
                WHERE acn.artist = rk.id
                  AND ac.artist_count = 1
                  AND rg.type IN (1, 2, 3)
                LIMIT 40
            )
            SELECT rel.gid AS release_gid, rg_cand.gid AS rg_gid
            FROM rg_cand
            JOIN musicbrainz.release rel ON rel.release_group = rg_cand.id
            WHERE {_FRONT_COVER_EXISTS_REL}
            ORDER BY (rg_cand.type = 1) DESC, (rel.status = 1) DESC, (rg_cand.comment NOT ILIKE '%%live%%') DESC, rel.id ASC
            LIMIT 1
        ) cov ON true
        ORDER BY rk.ord ASC
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, (exact_variants, clean_q, clean_q, clean_q, offset, fetch_limit))
            rows = cur.fetchall()
        if rows:
            has_more = len(rows) > limit
            return [_artist_summary_row(*row) for row in rows[:limit]], has_more
        if offset > 0:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        EXISTS (SELECT 1 FROM musicbrainz.artist a WHERE a.name = ANY(%s::text[]))
                        OR EXISTS (
                            SELECT 1
                            FROM musicbrainz.artist a
                            WHERE musicbrainz.mb_simple_tsvector(a.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))
                        )
                    """,
                    (exact_variants, clean_q),
                )
                exists_row = cur.fetchone()
            if exists_row and exists_row[0]:
                return [], False
        return _search_artists_fuzzy(conn, clean_q, limit, offset=offset)
    except psycopg.Error:
        reset_connection()
        raise


def _search_artists_fuzzy(
    conn: psycopg.Connection,
    query: str,
    limit: int,
    offset: int = 0,
) -> tuple[list[dict], bool]:
    if not can_fuzz("", query) or not words(query):
        return [], False
    if not _fuzzy_indexes_ready(conn, ("musicbrainz.graphu_artist_name_trgm",)):
        return [], False
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            "SELECT set_config('pg_trgm.word_similarity_threshold', %s, true)",
            (str(TITLE_ONLY_SIMILARITY_THRESHOLD),),
        )
        cur.execute(
            """
            SELECT a.gid, a.name
            FROM musicbrainz.artist a
            WHERE lower(%s) OPERATOR(public.<%%) lower(a.name::text)
            ORDER BY public.word_similarity(lower(%s), lower(a.name::text)) DESC, a.gid
            LIMIT %s
            """,
            (query, query, CANDIDATE_LIMIT),
        )
        scored = [
            (field_score(query, name), str(gid).lower())
            for gid, name in cur.fetchall()
            if field_score(query, name) > 0
        ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    if not scored:
        return [], False
    page = scored[offset : offset + limit]
    has_more = len(scored) > offset + limit
    if not page:
        return [], False
    ordered_ids = [gid for _, gid in page]
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                a.gid,
                a.name,
                NULLIF(a.sort_name, ''),
                at.name,
                iso.code,
                ar.name,
                a.begin_date_year,
                a.end_date_year,
                a.ended,
                NULLIF(a.comment, ''),
                cov.release_gid,
                cov.rg_gid
            FROM musicbrainz.artist a
            LEFT JOIN musicbrainz.artist_type at ON at.id = a.type
            LEFT JOIN musicbrainz.area ar ON ar.id = a.area
            LEFT JOIN LATERAL (
                SELECT i.code FROM musicbrainz.iso_3166_1 i WHERE i.area = a.area ORDER BY i.code ASC LIMIT 1
            ) iso ON true
            LEFT JOIN LATERAL (
                WITH rg_cand AS (
                    SELECT rg.id, rg.gid, rg.type, rg.comment
                    FROM musicbrainz.artist_credit_name acn
                    JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
                    JOIN musicbrainz.release_group rg ON rg.artist_credit = ac.id
                    WHERE acn.artist = a.id AND ac.artist_count = 1 AND rg.type IN (1, 2, 3)
                    LIMIT 40
                )
                SELECT rel.gid AS release_gid, rg_cand.gid AS rg_gid
                FROM rg_cand
                JOIN musicbrainz.release rel ON rel.release_group = rg_cand.id
                WHERE {_FRONT_COVER_EXISTS_REL}
                ORDER BY (rg_cand.type = 1) DESC, (rel.status = 1) DESC, (rg_cand.comment NOT ILIKE '%%live%%') DESC, rel.id ASC
                LIMIT 1
            ) cov ON true
            WHERE a.gid = ANY(%s::uuid[])
            """,
            (ordered_ids,),
        )
        by_id = {str(row[0]).lower(): _artist_summary_row(*row) for row in cur.fetchall()}
    return [by_id[gid] for gid in ordered_ids if gid in by_id], has_more


def search_albums(
    dsn: str,
    q: str,
    artist: str = "",
    limit: int = 20,
    offset: int = 0,
    official_only: bool = False,
) -> tuple[list[dict], bool]:
    """Búsqueda paginada de álbumes canónicos (`release-group`), preservando exactos y orden determinista."""
    fts_clauses: list[str] = []
    fts_params: list[object] = []
    if q:
        fts_clauses.append(
            "musicbrainz.mb_simple_tsvector(rg.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
        )
        fts_params.append(q)
    if artist:
        fts_clauses.append(
            "musicbrainz.mb_simple_tsvector(ac.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
        )
        fts_params.append(artist)
    if not fts_clauses:
        return [], False

    official_clauses = (
        [
            "rg.type IN (1, 2, 3)",
            _NO_SECONDARY_TYPE,
            "EXISTS (SELECT 1 FROM musicbrainz.release rel WHERE rel.release_group = rg.id AND rel.status = 1)",
        ]
        if official_only
        else []
    )
    fts_clauses.extend(official_clauses)

    exact_params: list[object] = []
    if q:
        exact_clauses = ["rg.name = ANY(%s::text[])"]
        exact_params.append(_exact_case_variants(q))
        if artist:
            exact_clauses.append(
                "musicbrainz.mb_simple_tsvector(ac.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%s))"
            )
            exact_params.append(artist)
        exact_clauses.extend(official_clauses)
        exact_from = """
            FROM musicbrainz.release_group rg
            JOIN musicbrainz.artist_credit ac ON ac.id = rg.artist_credit
        """.strip()
        exact_where = " AND ".join(exact_clauses)
    else:
        exact_clauses = ["a.name = ANY(%s::text[])", "lower(ac.name) = lower(%s)"]
        exact_params.extend([_exact_case_variants(artist), artist])
        exact_clauses.extend(official_clauses)
        exact_from = """
            FROM musicbrainz.artist a
            JOIN musicbrainz.artist_credit_name acn ON acn.artist = a.id
            JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
            JOIN musicbrainz.release_group rg ON rg.artist_credit = ac.id
        """.strip()
        exact_where = " AND ".join(exact_clauses)

    order_parts: list[str] = []
    order_params: list[object] = []
    if q:
        order_parts.append("(lower(title) = lower(%s)) DESC")
        order_params.append(q)
    if artist:
        order_parts.append("(lower(artist_name) = lower(%s)) DESC")
        order_params.append(artist)
    order_parts.extend(["(rg_type = 1) DESC", "(rg_type IN (1, 2, 3)) DESC", "(comment IS NULL) DESC", "id ASC"])

    fetch_limit = limit + 1
    params: list[object] = [*exact_params, *fts_params, *order_params, *order_params, offset, fetch_limit]
    order_sql = ", ".join(order_parts)

    sql = f"""
        WITH exact_matches AS MATERIALIZED (
            SELECT
                rg.id,
                rg.gid,
                rg.name AS title,
                rg.artist_credit,
                ac.name AS artist_name,
                rg.type AS rg_type,
                NULLIF(rg.comment, '') AS comment,
                0 AS match_bucket
            {exact_from}
            WHERE {exact_where}
            LIMIT {_EXACT_CANDIDATE_WINDOW}
        ),
        fts_matches AS MATERIALIZED (
            SELECT
                rg.id,
                rg.gid,
                rg.name AS title,
                rg.artist_credit,
                ac.name AS artist_name,
                rg.type AS rg_type,
                NULLIF(rg.comment, '') AS comment,
                1 AS match_bucket
            FROM musicbrainz.release_group rg
            JOIN musicbrainz.artist_credit ac ON ac.id = rg.artist_credit
            WHERE {" AND ".join(fts_clauses)}
            LIMIT {_CATALOG_CANDIDATE_WINDOW}
        ),
        matches AS (
            SELECT DISTINCT ON (id)
                id,
                gid,
                title,
                artist_credit,
                artist_name,
                rg_type,
                comment
            FROM (
                SELECT * FROM exact_matches
                UNION ALL
                SELECT * FROM fts_matches
            ) combined
            ORDER BY id ASC, match_bucket ASC
        ),
        ranked AS (
            SELECT
                id,
                gid,
                title,
                artist_credit,
                artist_name,
                rg_type,
                comment,
                ROW_NUMBER() OVER (ORDER BY {order_sql}) AS ord
            FROM matches
            ORDER BY {order_sql}
            OFFSET %s
            LIMIT %s
        )
        SELECT
            rk.gid,
            rk.title,
            rk.artist_name,
            pa.gid AS artist_gid,
            pt.name AS primary_type,
            sec.secondary_types,
            rgm.first_release_date_year,
            rgm.first_release_date_month,
            rgm.first_release_date_day,
            rk.comment,
            rel_pick.release_gid,
            rel_pick.cover_release_gid
        FROM ranked rk
        LEFT JOIN musicbrainz.release_group_primary_type pt ON pt.id = rk.rg_type
        LEFT JOIN musicbrainz.release_group_meta rgm ON rgm.id = rk.id
        LEFT JOIN LATERAL (
            SELECT a.gid
            FROM musicbrainz.artist_credit_name acn
            JOIN musicbrainz.artist a ON a.id = acn.artist
            WHERE acn.artist_credit = rk.artist_credit
            ORDER BY acn.position ASC
            LIMIT 1
        ) pa ON true
        LEFT JOIN LATERAL (
            SELECT COALESCE(array_agg(st.name ORDER BY st.name), ARRAY[]::text[]) AS secondary_types
            FROM musicbrainz.release_group_secondary_type_join stj
            JOIN musicbrainz.release_group_secondary_type st ON st.id = stj.secondary_type
            WHERE stj.release_group = rk.id
        ) sec ON true
        LEFT JOIN LATERAL (
            WITH rel_cand AS (
                SELECT rel.id, rel.gid, rel.status
                FROM musicbrainz.release rel
                WHERE rel.release_group = rk.id
                LIMIT 40
            )
            SELECT
                rc.gid AS release_gid,
                CASE WHEN cov.has_cover THEN rc.gid ELSE NULL END AS cover_release_gid
            FROM rel_cand rc
            CROSS JOIN LATERAL (
                SELECT {_FRONT_COVER_EXISTS_RC} AS has_cover
            ) cov
            ORDER BY cov.has_cover DESC, (rc.status = 1) DESC, rc.id ASC
            LIMIT 1
        ) rel_pick ON true
        ORDER BY rk.ord ASC
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        if rows:
            has_more = len(rows) > limit
            items = [
                _album_summary_row(
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    row[5],
                    _format_partial_date(row[6], row[7], row[8]),
                    row[9],
                    row[10],
                    row[11],
                    row[0],
                )
                for row in rows[:limit]
            ]
            return items, has_more
        if offset > 0:
            exists_sql = f"""
                SELECT
                    EXISTS (SELECT 1 {exact_from} WHERE {exact_where})
                    OR EXISTS (
                        SELECT 1
                        FROM musicbrainz.release_group rg
                        JOIN musicbrainz.artist_credit ac ON ac.id = rg.artist_credit
                        WHERE {" AND ".join(fts_clauses)}
                    )
            """
            with conn.cursor() as cur:
                cur.execute(exists_sql, [*exact_params, *fts_params])
                exists_row = cur.fetchone()
            if exists_row and exists_row[0]:
                return [], False
        return _search_albums_fuzzy(conn, q, artist, limit, offset=offset, official_only=official_only)
    except psycopg.Error:
        reset_connection()
        raise


def _search_albums_fuzzy(
    conn: psycopg.Connection,
    q: str,
    artist: str,
    limit: int,
    offset: int = 0,
    *,
    official_only: bool = False,
) -> tuple[list[dict], bool]:
    if not can_fuzz(q, artist) or any(v and not words(v) for v in (q, artist)):
        return [], False
    required = tuple(
        idx
        for val, idx in (
            (q, "musicbrainz.graphu_release_group_name_trgm"),
            (artist, "musicbrainz.graphu_artist_credit_name_trgm"),
        )
        if val
    )
    if not _fuzzy_indexes_ready(conn, required):
        return [], False

    clauses: list[str] = []
    scores: list[str] = []
    params: dict[str, object] = {"title": q, "artist": artist, "limit": CANDIDATE_LIMIT}
    if q:
        if any(len(w) >= 4 for w in words(q)):
            clauses.append("lower(%(title)s) OPERATOR(public.<%%) lower(rg.name::text)")
            scores.append("public.word_similarity(lower(%(title)s), lower(rg.name::text))")
        else:
            clauses.append(
                "musicbrainz.mb_simple_tsvector(rg.name::text) @@ plainto_tsquery('musicbrainz.mb_simple', musicbrainz.mb_lower(%(title)s))"
            )
            scores.append("1.0")
    if artist:
        clauses.append("rg.artist_credit = ANY(%(artist_ids)s::integer[])")
        scores.append("public.word_similarity(lower(%(artist)s), lower(ac.name::text))")
    if official_only:
        clauses.append("rg.type IN (1, 2, 3)")
        clauses.append(_NO_SECONDARY_TYPE)
        clauses.append(
            "EXISTS (SELECT 1 FROM musicbrainz.release rel WHERE rel.release_group = rg.id AND rel.status = 1)"
        )

    sql = f"""
        SELECT rg.gid, rg.name, ac.name
        FROM musicbrainz.release_group rg
        JOIN musicbrainz.artist_credit ac ON ac.id = rg.artist_credit
        WHERE {" AND ".join(clauses)}
        ORDER BY LEAST({", ".join(scores)}) DESC, ({" + ".join(scores)}) DESC, rg.gid
        LIMIT %(limit)s
    """
    with conn.transaction(), conn.cursor() as cur:
        threshold = WORD_SIMILARITY_THRESHOLD if artist else TITLE_ONLY_SIMILARITY_THRESHOLD
        cur.execute("SELECT set_config('pg_trgm.word_similarity_threshold', %s, true)", (str(threshold),))
        if artist:
            params["artist_ids"] = _fuzzy_artist_ids(cur, artist)
            if not params["artist_ids"]:
                return [], False
        cur.execute(sql, params)
        raw_candidates = cur.fetchall()

    scored: list[tuple[float, str]] = []
    for gid, title, artist_name in raw_candidates:
        t_score = field_score(q, title) if q else 1.0
        a_score = field_score(artist, artist_name) if artist else 1.0
        if t_score > 0 and a_score > 0:
            scored.append((min(t_score, a_score) + t_score + a_score, str(gid).lower()))
    scored.sort(key=lambda item: (-item[0], item[1]))
    if not scored:
        return [], False

    page = scored[offset : offset + limit]
    has_more = len(scored) > offset + limit
    if not page:
        return [], False
    ordered_ids = [gid for _, gid in page]
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                rg.gid,
                rg.name,
                ac.name,
                pa.gid,
                pt.name,
                sec.secondary_types,
                rgm.first_release_date_year,
                rgm.first_release_date_month,
                rgm.first_release_date_day,
                NULLIF(rg.comment, ''),
                rel_pick.release_gid,
                rel_pick.cover_release_gid
            FROM musicbrainz.release_group rg
            JOIN musicbrainz.artist_credit ac ON ac.id = rg.artist_credit
            LEFT JOIN musicbrainz.release_group_primary_type pt ON pt.id = rg.type
            LEFT JOIN musicbrainz.release_group_meta rgm ON rgm.id = rg.id
            LEFT JOIN LATERAL (
                SELECT a.gid
                FROM musicbrainz.artist_credit_name acn
                JOIN musicbrainz.artist a ON a.id = acn.artist
                WHERE acn.artist_credit = rg.artist_credit
                ORDER BY acn.position ASC
                LIMIT 1
            ) pa ON true
            LEFT JOIN LATERAL (
                SELECT COALESCE(array_agg(st.name ORDER BY st.name), ARRAY[]::text[]) AS secondary_types
                FROM musicbrainz.release_group_secondary_type_join stj
                JOIN musicbrainz.release_group_secondary_type st ON st.id = stj.secondary_type
                WHERE stj.release_group = rg.id
            ) sec ON true
            LEFT JOIN LATERAL (
                WITH rel_cand AS (
                    SELECT rel.id, rel.gid, rel.status
                    FROM musicbrainz.release rel
                    WHERE rel.release_group = rg.id
                    LIMIT 40
                )
                SELECT
                    rc.gid AS release_gid,
                    CASE WHEN cov.has_cover THEN rc.gid ELSE NULL END AS cover_release_gid
                FROM rel_cand rc
                CROSS JOIN LATERAL (
                    SELECT {_FRONT_COVER_EXISTS_RC} AS has_cover
                ) cov
                ORDER BY cov.has_cover DESC, (rc.status = 1) DESC, rc.id ASC
                LIMIT 1
            ) rel_pick ON true
            WHERE rg.gid = ANY(%s::uuid[])
            """,
            (ordered_ids,),
        )
        by_id = {
            str(row[0]).lower(): _album_summary_row(
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
                row[5],
                _format_partial_date(row[6], row[7], row[8]),
                row[9],
                row[10],
                row[11],
                row[0],
            )
            for row in cur.fetchall()
        }
    return [by_id[gid] for gid in ordered_ids if gid in by_id], has_more


def recording_summary(dsn: str, mbid: str) -> dict | None:
    """Resumen ligero de una grabación (para favoritos y playlists, sin cargar tags, ISRCs ni lista completa de lanzamientos)."""
    try:
        UUID(mbid)
    except ValueError:
        return None

    sql = f"""
        WITH rec AS (
            SELECT id, gid, name, artist_credit, length, NULLIF(comment, '') AS comment
            FROM musicbrainz.recording
            WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT r.id, r.gid, r.name, r.artist_credit, r.length, NULLIF(r.comment, '') AS comment
            FROM musicbrainz.recording_gid_redirect red
            JOIN musicbrainz.recording r ON r.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.recording WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        )
        SELECT
            rec.gid,
            rec.name,
            ac.name AS artist_name,
            pa.gid AS artist_gid,
            rec.length,
            rec.comment,
            rel_pick.release_name,
            rel_pick.release_gid,
            rel_pick.rg_gid,
            rel_pick.cover_release_gid,
            rel_pick.cover_rg_gid
        FROM rec
        JOIN musicbrainz.artist_credit ac ON ac.id = rec.artist_credit
        LEFT JOIN LATERAL (
            SELECT a.gid
            FROM musicbrainz.artist_credit_name acn
            JOIN musicbrainz.artist a ON a.id = acn.artist
            WHERE acn.artist_credit = rec.artist_credit
            ORDER BY acn.position ASC
            LIMIT 1
        ) pa ON true
        LEFT JOIN LATERAL (
            WITH rel_cand AS (
                SELECT rel.id, rel.gid, rel.name, rel.status, rg.gid AS rg_gid, rg.type
                FROM musicbrainz.track tr
                JOIN musicbrainz.medium m ON m.id = tr.medium
                JOIN musicbrainz.release rel ON rel.id = m.release
                JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
                WHERE tr.recording = rec.id
                LIMIT 40
            )
            SELECT
                rc.name AS release_name,
                rc.gid AS release_gid,
                rc.rg_gid AS rg_gid,
                CASE WHEN cov.has_cover THEN rc.gid ELSE NULL END AS cover_release_gid,
                CASE WHEN cov.has_cover THEN rc.rg_gid ELSE NULL END AS cover_rg_gid
            FROM rel_cand rc
            CROSS JOIN LATERAL (
                SELECT {_FRONT_COVER_EXISTS_RC} AS has_cover
            ) cov
            ORDER BY cov.has_cover DESC, (rc.status = 1) DESC, (rc.type = 1) DESC, (rc.type IN (1, 2, 3)) DESC, rc.id ASC
            LIMIT 1
        ) rel_pick ON true
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, {"mbid": mbid})
            row = cur.fetchone()
        if not row:
            return None
        return _recording_summary_row(*row)
    except psycopg.Error:
        reset_connection()
        raise


def artist_summary(dsn: str, mbid: str) -> dict | None:
    """Resumen ligero de un artista (para favoritos, sin cargar discografía completa, top recordings ni relaciones)."""
    try:
        UUID(mbid)
    except ValueError:
        return None

    sql = f"""
        WITH art AS (
            SELECT
                id,
                gid,
                name,
                NULLIF(sort_name, '') AS sort_name,
                type,
                area,
                begin_date_year,
                end_date_year,
                ended,
                NULLIF(comment, '') AS comment
            FROM musicbrainz.artist
            WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT
                a.id,
                a.gid,
                a.name,
                NULLIF(a.sort_name, '') AS sort_name,
                a.type,
                a.area,
                a.begin_date_year,
                a.end_date_year,
                a.ended,
                NULLIF(a.comment, '') AS comment
            FROM musicbrainz.artist_gid_redirect red
            JOIN musicbrainz.artist a ON a.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        )
        SELECT
            art.gid,
            art.name,
            art.sort_name,
            at.name AS artist_type,
            iso.code AS country,
            ar.name AS area_name,
            art.begin_date_year,
            art.end_date_year,
            art.ended,
            art.comment,
            cov.release_gid,
            cov.rg_gid
        FROM art
        LEFT JOIN musicbrainz.artist_type at ON at.id = art.type
        LEFT JOIN musicbrainz.area ar ON ar.id = art.area
        LEFT JOIN LATERAL (
            SELECT i.code FROM musicbrainz.iso_3166_1 i WHERE i.area = art.area ORDER BY i.code ASC LIMIT 1
        ) iso ON true
        LEFT JOIN LATERAL (
            WITH rg_cand AS (
                SELECT rg.id, rg.gid, rg.type, rg.comment
                FROM musicbrainz.artist_credit_name acn
                JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
                JOIN musicbrainz.release_group rg ON rg.artist_credit = ac.id
                WHERE acn.artist = art.id
                  AND ac.artist_count = 1
                  AND rg.type IN (1, 2, 3)
                LIMIT 40
            )
            SELECT rel.gid AS release_gid, rg_cand.gid AS rg_gid
            FROM rg_cand
            JOIN musicbrainz.release rel ON rel.release_group = rg_cand.id
            WHERE {_FRONT_COVER_EXISTS_REL}
            ORDER BY (rg_cand.type = 1) DESC, (rel.status = 1) DESC, (rg_cand.comment NOT ILIKE '%%live%%') DESC, rel.id ASC
            LIMIT 1
        ) cov ON true
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, {"mbid": mbid})
            row = cur.fetchone()
        if not row:
            return None
        return _artist_summary_row(*row)
    except psycopg.Error:
        reset_connection()
        raise


def recording_detail(dsn: str, mbid: str) -> dict | None:
    """Ficha completa de una grabación (con resolución de redirecciones, créditos, tags, ISRCs y lanzamientos únicos)."""
    try:
        UUID(mbid)
    except ValueError:
        return None

    sql_rec = """
        WITH rec AS (
            SELECT id, gid, name, artist_credit, length, NULLIF(comment, '') AS comment
            FROM musicbrainz.recording
            WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT r.id, r.gid, r.name, r.artist_credit, r.length, NULLIF(r.comment, '') AS comment
            FROM musicbrainz.recording_gid_redirect red
            JOIN musicbrainz.recording r ON r.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.recording WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        )
        SELECT
            rec.id,
            rec.gid,
            rec.name,
            rec.artist_credit,
            ac.name AS artist_name,
            rec.length,
            rec.comment
        FROM rec
        JOIN musicbrainz.artist_credit ac ON ac.id = rec.artist_credit
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql_rec, {"mbid": mbid})
            row = cur.fetchone()
            if not row:
                return None
            rec_id, rec_gid, title, ac_id, artist_name, duration_ms, comment = row

            cur.execute(
                """
                SELECT a.gid, COALESCE(NULLIF(acn.name, ''), a.name), COALESCE(acn.join_phrase, '')
                FROM musicbrainz.artist_credit_name acn
                JOIN musicbrainz.artist a ON a.id = acn.artist
                WHERE acn.artist_credit = %s
                ORDER BY acn.position ASC
                """,
                (ac_id,),
            )
            artists = [
                {"artistMbid": str(a_gid).lower(), "name": a_name, "joinPhrase": join_phrase}
                for a_gid, a_name, join_phrase in cur.fetchall()
            ]
            primary_artist_mbid = artists[0]["artistMbid"] if artists else None

            cur.execute(
                """
                SELECT DISTINCT isrc
                FROM musicbrainz.isrc
                WHERE recording = %s
                ORDER BY isrc ASC
                LIMIT 20
                """,
                (rec_id,),
            )
            isrcs = [r[0] for r in cur.fetchall() if r[0]]

            cur.execute(
                """
                SELECT t.name, rt.count
                FROM musicbrainz.recording_tag rt
                JOIN musicbrainz.tag t ON t.id = rt.tag
                WHERE rt.recording = %s AND rt.count > 0
                ORDER BY rt.count DESC, t.name ASC
                LIMIT 25
                """,
                (rec_id,),
            )
            tags = [{"name": name, "count": int(count)} for name, count in cur.fetchall()]

            cur.execute(
                f"""
                WITH rec_rels AS (
                    SELECT DISTINCT ON (rel.id)
                        rel.id,
                        rel.gid AS release_gid,
                        rel.name AS release_title,
                        rel.status AS status_id,
                        rs.name AS status_name,
                        rg.gid AS rg_gid,
                        rg.name AS rg_title,
                        rg.type AS rg_type,
                        pt.name AS primary_type
                    FROM musicbrainz.track tr
                    JOIN musicbrainz.medium m ON m.id = tr.medium
                    JOIN musicbrainz.release rel ON rel.id = m.release
                    JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
                    LEFT JOIN musicbrainz.release_status rs ON rs.id = rel.status
                    LEFT JOIN musicbrainz.release_group_primary_type pt ON pt.id = rg.type
                    WHERE tr.recording = %s
                    ORDER BY rel.id
                    LIMIT 60
                )
                SELECT
                    rr.release_gid,
                    rr.rg_gid,
                    rr.release_title,
                    rr.rg_title,
                    rr.primary_type,
                    rr.status_name,
                    dt.date_year,
                    dt.date_month,
                    dt.date_day,
                    cov.has_cover
                FROM rec_rels rr
                LEFT JOIN LATERAL (
                    SELECT date_year, date_month, date_day
                    FROM (
                        SELECT date_year, date_month, date_day FROM musicbrainz.release_country WHERE release = rr.id
                        UNION ALL
                        SELECT date_year, date_month, date_day FROM musicbrainz.release_unknown_country WHERE release = rr.id
                    ) d
                    ORDER BY date_year ASC NULLS LAST, date_month ASC NULLS LAST, date_day ASC NULLS LAST
                    LIMIT 1
                ) dt ON true
                CROSS JOIN LATERAL (
                    SELECT {_FRONT_COVER_EXISTS_RR} AS has_cover
                ) cov
                ORDER BY cov.has_cover DESC, (rr.status_id = 1) DESC, (rr.rg_type = 1) DESC, (rr.rg_type IN (1, 2, 3)) DESC, dt.date_year ASC NULLS LAST, rr.id ASC
                LIMIT 30
                """,
                (rec_id,),
            )
            releases = []
            seen_releases: set[str] = set()
            cover_release_mbid = None
            cover_rg_mbid = None
            for rel_gid, rg_gid, rel_title, rg_title, primary_type, status_name, dy, dm, dd, has_cover in cur.fetchall():
                r_id = str(rel_gid).lower()
                if r_id in seen_releases:
                    continue
                seen_releases.add(r_id)
                g_id = str(rg_gid).lower()
                if has_cover and cover_release_mbid is None:
                    cover_release_mbid = r_id
                    cover_rg_mbid = g_id
                releases.append({
                    "releaseMbid": r_id,
                    "releaseGroupMbid": g_id,
                    "title": rel_title,
                    "releaseGroupTitle": rg_title,
                    "primaryType": primary_type,
                    "status": status_name,
                    "date": _format_partial_date(dy, dm, dd),
                })

        return {
            "entityType": "recording",
            "recordingMbid": str(rec_gid).lower(),
            "title": title,
            "artistName": artist_name,
            "artistMbid": primary_artist_mbid,
            "artists": artists,
            "durationMs": duration_ms,
            "comment": comment,
            "isrc": isrcs,
            "tags": tags,
            "releases": releases,
            "coverReleaseMbid": cover_release_mbid,
            "coverReleaseGroupMbid": cover_rg_mbid,
        }
    except psycopg.Error:
        reset_connection()
        raise


def artist_detail(dsn: str, mbid: str) -> dict | None:
    """Ficha completa de artista con tags, álbumes (release-groups), grabaciones y relaciones entre artistas."""
    try:
        UUID(mbid)
    except ValueError:
        return None

    sql_artist = """
        WITH art AS (
            SELECT
                id,
                gid,
                name,
                NULLIF(sort_name, '') AS sort_name,
                type,
                area,
                begin_date_year,
                end_date_year,
                ended,
                NULLIF(comment, '') AS comment
            FROM musicbrainz.artist
            WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT
                a.id,
                a.gid,
                a.name,
                NULLIF(a.sort_name, '') AS sort_name,
                a.type,
                a.area,
                a.begin_date_year,
                a.end_date_year,
                a.ended,
                NULLIF(a.comment, '') AS comment
            FROM musicbrainz.artist_gid_redirect red
            JOIN musicbrainz.artist a ON a.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        )
        SELECT
            art.id,
            art.gid,
            art.name,
            art.sort_name,
            at.name AS artist_type,
            iso.code AS country,
            ar.name AS area_name,
            art.begin_date_year,
            art.end_date_year,
            art.ended,
            art.comment
        FROM art
        LEFT JOIN musicbrainz.artist_type at ON at.id = art.type
        LEFT JOIN musicbrainz.area ar ON ar.id = art.area
        LEFT JOIN LATERAL (
            SELECT i.code FROM musicbrainz.iso_3166_1 i WHERE i.area = art.area ORDER BY i.code ASC LIMIT 1
        ) iso ON true
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql_artist, {"mbid": mbid})
            row = cur.fetchone()
            if not row:
                return None
            (
                art_id,
                art_gid,
                name,
                sort_name,
                artist_type,
                country,
                area_name,
                begin_year,
                end_year,
                ended,
                comment,
            ) = row
            canonical_artist_mbid = str(art_gid).lower()

            cur.execute(
                """
                SELECT t.name, at.count
                FROM musicbrainz.artist_tag at
                JOIN musicbrainz.tag t ON t.id = at.tag
                WHERE at.artist = %s AND at.count > 0
                ORDER BY at.count DESC, t.name ASC
                LIMIT 25
                """,
                (art_id,),
            )
            tags = [{"name": t_name, "count": int(cnt)} for t_name, cnt in cur.fetchall()]

            cur.execute(
                f"""
                WITH artist_rgs AS (
                    SELECT DISTINCT ON (rg.id)
                        rg.id,
                        rg.gid,
                        rg.name,
                        ac.name AS artist_name,
                        rg.type AS rg_type,
                        NULLIF(rg.comment, '') AS comment,
                        ac.artist_count
                    FROM musicbrainz.artist_credit_name acn
                    JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
                    JOIN musicbrainz.release_group rg ON rg.artist_credit = ac.id
                    WHERE acn.artist = %s
                    ORDER BY rg.id
                    LIMIT 80
                ),
                selected_rgs AS (
                    SELECT
                        arg.id,
                        arg.gid,
                        arg.name,
                        arg.artist_name,
                        arg.comment,
                        pt.name AS primary_type,
                        sec.secondary_types,
                        rgm.first_release_date_year,
                        rgm.first_release_date_month,
                        rgm.first_release_date_day,
                        ROW_NUMBER() OVER (
                            ORDER BY
                                (arg.artist_count = 1) DESC,
                                (arg.rg_type = 1) DESC,
                                (arg.rg_type IN (1, 2, 3)) DESC,
                                (COALESCE(array_length(sec.secondary_types, 1), 0) = 0) DESC,
                                rgm.first_release_date_year ASC NULLS LAST,
                                arg.id ASC
                        ) AS ord
                    FROM artist_rgs arg
                    LEFT JOIN musicbrainz.release_group_primary_type pt ON pt.id = arg.rg_type
                    LEFT JOIN musicbrainz.release_group_meta rgm ON rgm.id = arg.id
                    LEFT JOIN LATERAL (
                        SELECT COALESCE(array_agg(st.name ORDER BY st.name), ARRAY[]::text[]) AS secondary_types
                        FROM musicbrainz.release_group_secondary_type_join stj
                        JOIN musicbrainz.release_group_secondary_type st ON st.id = stj.secondary_type
                        WHERE stj.release_group = arg.id
                    ) sec ON true
                    ORDER BY
                        (arg.artist_count = 1) DESC,
                        (arg.rg_type = 1) DESC,
                        (arg.rg_type IN (1, 2, 3)) DESC,
                        (COALESCE(array_length(sec.secondary_types, 1), 0) = 0) DESC,
                        rgm.first_release_date_year ASC NULLS LAST,
                        arg.id ASC
                    LIMIT 24
                )
                SELECT
                    sr.gid,
                    sr.name,
                    sr.artist_name,
                    sr.primary_type,
                    sr.secondary_types,
                    sr.first_release_date_year,
                    sr.first_release_date_month,
                    sr.first_release_date_day,
                    sr.comment,
                    rel_pick.release_gid,
                    rel_pick.cover_release_gid
                FROM selected_rgs sr
                LEFT JOIN LATERAL (
                    WITH rel_cand AS (
                        SELECT rel.id, rel.gid, rel.status
                        FROM musicbrainz.release rel
                        WHERE rel.release_group = sr.id
                        LIMIT 40
                    )
                    SELECT
                        rc.gid AS release_gid,
                        CASE WHEN cov.has_cover THEN rc.gid ELSE NULL END AS cover_release_gid
                    FROM rel_cand rc
                    CROSS JOIN LATERAL (
                        SELECT {_FRONT_COVER_EXISTS_RC} AS has_cover
                    ) cov
                    ORDER BY cov.has_cover DESC, (rc.status = 1) DESC, rc.id ASC
                    LIMIT 1
                ) rel_pick ON true
                ORDER BY sr.ord ASC
                """,
                (art_id,),
            )
            albums = []
            cover_release_mbid = None
            cover_rg_mbid = None
            for (
                rg_gid,
                rg_title,
                rg_artist,
                primary_type,
                secondary_types,
                fy,
                fm,
                fd,
                rg_comment,
                rep_rel_gid,
                cov_rel_gid,
            ) in cur.fetchall():
                item = _album_summary_row(
                    rg_gid,
                    rg_title,
                    rg_artist,
                    canonical_artist_mbid,
                    primary_type,
                    secondary_types,
                    _format_partial_date(fy, fm, fd),
                    rg_comment,
                    rep_rel_gid,
                    cov_rel_gid,
                    rg_gid,
                )
                if item["coverReleaseMbid"] and cover_release_mbid is None:
                    cover_release_mbid = item["coverReleaseMbid"]
                    cover_rg_mbid = item["releaseGroupMbid"]
                albums.append(item)

            cur.execute(
                f"""
                WITH top_recs AS (
                    SELECT DISTINCT ON (r.id)
                        r.id,
                        r.gid,
                        r.name,
                        ac.name AS artist_name,
                        r.length,
                        NULLIF(r.comment, '') AS comment
                    FROM musicbrainz.artist_credit_name acn
                    JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
                    JOIN musicbrainz.recording r ON r.artist_credit = ac.id
                    WHERE acn.artist = %s
                    ORDER BY r.id
                    LIMIT 80
                ),
                selected_recs AS (
                    SELECT
                        tr.id,
                        tr.gid,
                        tr.name,
                        tr.artist_name,
                        tr.length,
                        tr.comment,
                        ROW_NUMBER() OVER (
                            ORDER BY
                                EXISTS (SELECT 1 FROM musicbrainz.track tk WHERE tk.recording = tr.id) DESC,
                                (tr.comment IS NULL) DESC,
                                tr.id ASC
                        ) AS ord
                    FROM top_recs tr
                    ORDER BY
                        EXISTS (SELECT 1 FROM musicbrainz.track tk WHERE tk.recording = tr.id) DESC,
                        (tr.comment IS NULL) DESC,
                        tr.id ASC
                    LIMIT 20
                )
                SELECT
                    sr.gid,
                    sr.name,
                    sr.artist_name,
                    sr.length,
                    sr.comment,
                    rel_pick.release_name,
                    rel_pick.release_gid,
                    rel_pick.rg_gid,
                    rel_pick.cover_release_gid,
                    rel_pick.cover_rg_gid
                FROM selected_recs sr
                LEFT JOIN LATERAL (
                    WITH rel_cand AS (
                        SELECT rel.id, rel.gid, rel.name, rel.status, rg.gid AS rg_gid, rg.type
                        FROM musicbrainz.track tk
                        JOIN musicbrainz.medium m ON m.id = tk.medium
                        JOIN musicbrainz.release rel ON rel.id = m.release
                        JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
                        WHERE tk.recording = sr.id
                        LIMIT 40
                    )
                    SELECT
                        rc.name AS release_name,
                        rc.gid AS release_gid,
                        rc.rg_gid AS rg_gid,
                        CASE WHEN cov.has_cover THEN rc.gid ELSE NULL END AS cover_release_gid,
                        CASE WHEN cov.has_cover THEN rc.rg_gid ELSE NULL END AS cover_rg_gid
                    FROM rel_cand rc
                    CROSS JOIN LATERAL (
                        SELECT {_FRONT_COVER_EXISTS_RC} AS has_cover
                    ) cov
                    ORDER BY (rc.status = 1) DESC, cov.has_cover DESC, (rc.type = 1) DESC, rc.id ASC
                    LIMIT 1
                ) rel_pick ON true
                ORDER BY sr.ord ASC
                """,
                (art_id,),
            )
            top_recordings = [
                _recording_summary_row(
                    r_gid,
                    r_title,
                    r_artist,
                    canonical_artist_mbid,
                    r_len,
                    r_comment,
                    rel_name,
                    rel_gid,
                    rg_gid,
                    cov_rel_gid,
                    cov_rg_gid,
                )
                for (
                    r_gid,
                    r_title,
                    r_artist,
                    r_len,
                    r_comment,
                    rel_name,
                    rel_gid,
                    rg_gid,
                    cov_rel_gid,
                    cov_rg_gid,
                ) in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT
                    lt.name AS rel_type,
                    CASE WHEN laa.entity0 = %s THEN 'forward' ELSE 'backward' END AS direction,
                    a2.gid AS target_gid,
                    a2.name AS target_name
                FROM musicbrainz.l_artist_artist laa
                JOIN musicbrainz.link l ON l.id = laa.link
                JOIN musicbrainz.link_type lt ON lt.id = l.link_type
                JOIN musicbrainz.artist a2 ON a2.id = CASE WHEN laa.entity0 = %s THEN laa.entity1 ELSE laa.entity0 END
                WHERE laa.entity0 = %s OR laa.entity1 = %s
                ORDER BY lt.name ASC, a2.name ASC, a2.gid ASC
                LIMIT 24
                """,
                (art_id, art_id, art_id, art_id),
            )
            relations = [
                {
                    "type": rel_type,
                    "direction": direction,
                    "targetType": "artist",
                    "targetMbid": str(target_gid).lower(),
                    "targetName": target_name,
                }
                for rel_type, direction, target_gid, target_name in cur.fetchall()
            ]

        return {
            "entityType": "artist",
            "artistMbid": canonical_artist_mbid,
            "name": name,
            "sortName": sort_name,
            "type": artist_type,
            "country": country,
            "area": area_name,
            "beginYear": begin_year,
            "endYear": end_year,
            "ended": bool(ended),
            "comment": comment,
            "tags": tags,
            "albums": albums,
            "topRecordings": top_recordings,
            "relations": relations,
            "coverReleaseMbid": cover_release_mbid,
            "coverReleaseGroupMbid": cover_rg_mbid,
        }
    except psycopg.Error:
        reset_connection()
        raise


def album_detail(dsn: str, mbid: str) -> dict | None:
    """Ficha de álbum canónico (`release-group`) con sus ediciones concretas únicas (`releases`) y lista de pistas."""
    try:
        UUID(mbid)
    except ValueError:
        return None

    sql_rg = """
        WITH rg AS (
            SELECT id, gid, name, artist_credit, type, NULLIF(comment, '') AS comment
            FROM musicbrainz.release_group
            WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT rg2.id, rg2.gid, rg2.name, rg2.artist_credit, rg2.type, NULLIF(rg2.comment, '') AS comment
            FROM musicbrainz.release_group_gid_redirect red
            JOIN musicbrainz.release_group rg2 ON rg2.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.release_group WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        )
        SELECT
            rg.id,
            rg.gid,
            rg.name,
            rg.artist_credit,
            ac.name AS artist_name,
            pt.name AS primary_type,
            rgm.first_release_date_year,
            rgm.first_release_date_month,
            rgm.first_release_date_day,
            rg.comment
        FROM rg
        JOIN musicbrainz.artist_credit ac ON ac.id = rg.artist_credit
        LEFT JOIN musicbrainz.release_group_primary_type pt ON pt.id = rg.type
        LEFT JOIN musicbrainz.release_group_meta rgm ON rgm.id = rg.id
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql_rg, {"mbid": mbid})
            row = cur.fetchone()
            if not row:
                return None
            rg_id, rg_gid, title, ac_id, artist_name, primary_type, fy, fm, fd, comment = row
            canonical_rg_mbid = str(rg_gid).lower()

            cur.execute(
                """
                SELECT a.gid, COALESCE(NULLIF(acn.name, ''), a.name), COALESCE(acn.join_phrase, '')
                FROM musicbrainz.artist_credit_name acn
                JOIN musicbrainz.artist a ON a.id = acn.artist
                WHERE acn.artist_credit = %s
                ORDER BY acn.position ASC
                """,
                (ac_id,),
            )
            artists = [
                {"artistMbid": str(a_gid).lower(), "name": a_name, "joinPhrase": join_phrase}
                for a_gid, a_name, join_phrase in cur.fetchall()
            ]
            primary_artist_mbid = artists[0]["artistMbid"] if artists else None

            cur.execute(
                """
                SELECT st.name
                FROM musicbrainz.release_group_secondary_type_join stj
                JOIN musicbrainz.release_group_secondary_type st ON st.id = stj.secondary_type
                WHERE stj.release_group = %s
                ORDER BY st.name ASC
                """,
                (rg_id,),
            )
            secondary_types = [r[0] for r in cur.fetchall() if r[0]]

            cur.execute(
                """
                SELECT t.name, rgt.count
                FROM musicbrainz.release_group_tag rgt
                JOIN musicbrainz.tag t ON t.id = rgt.tag
                WHERE rgt.release_group = %s AND rgt.count > 0
                ORDER BY rgt.count DESC, t.name ASC
                LIMIT 25
                """,
                (rg_id,),
            )
            tags = [{"name": t_name, "count": int(cnt)} for t_name, cnt in cur.fetchall()]

            cur.execute(
                f"""
                SELECT
                    rel.id,
                    rel.gid,
                    rel.name,
                    rs.name AS status_name,
                    NULLIF(rel.comment, '') AS comment,
                    dt.date_year,
                    dt.date_month,
                    dt.date_day,
                    dt.country_code,
                    tc.track_count,
                    cov.has_cover
                FROM musicbrainz.release rel
                LEFT JOIN musicbrainz.release_status rs ON rs.id = rel.status
                LEFT JOIN LATERAL (
                    SELECT date_year, date_month, date_day, country_code
                    FROM (
                        SELECT rc.date_year, rc.date_month, rc.date_day, iso.code AS country_code
                        FROM musicbrainz.release_country rc
                        LEFT JOIN musicbrainz.iso_3166_1 iso ON iso.area = rc.country
                        WHERE rc.release = rel.id
                        UNION ALL
                        SELECT ruc.date_year, ruc.date_month, ruc.date_day, NULL AS country_code
                        FROM musicbrainz.release_unknown_country ruc
                        WHERE ruc.release = rel.id
                    ) d
                    ORDER BY date_year ASC NULLS LAST, date_month ASC NULLS LAST, date_day ASC NULLS LAST
                    LIMIT 1
                ) dt ON true
                LEFT JOIN LATERAL (
                    SELECT COALESCE(SUM(m.track_count), 0)::int AS track_count
                    FROM musicbrainz.medium m
                    WHERE m.release = rel.id
                ) tc ON true
                CROSS JOIN LATERAL (
                    SELECT {_FRONT_COVER_EXISTS_REL} AS has_cover
                ) cov
                WHERE rel.release_group = %s
                ORDER BY
                    cov.has_cover DESC,
                    (rel.status = 1) DESC,
                    (COALESCE(tc.track_count, 0) > 0) DESC,
                    dt.date_year ASC NULLS LAST,
                    rel.id ASC
                LIMIT 30
                """,
                (rg_id,),
            )
            releases = []
            seen_releases: set[str] = set()
            representative_release = None
            representative_release_internal_id = None
            cover_release_mbid = None
            for (
                rel_internal_id,
                rel_gid,
                rel_title,
                status_name,
                rel_comment,
                dy,
                dm,
                dd,
                country_code,
                track_count,
                has_cover,
            ) in cur.fetchall():
                r_id = str(rel_gid).lower()
                if r_id in seen_releases:
                    continue
                seen_releases.add(r_id)
                if has_cover and cover_release_mbid is None:
                    cover_release_mbid = r_id
                release_entry = {
                    "releaseMbid": r_id,
                    "title": rel_title,
                    "status": status_name,
                    "date": _format_partial_date(dy, dm, dd),
                    "country": country_code,
                    "trackCount": int(track_count or 0),
                    "comment": rel_comment,
                }
                if representative_release is None:
                    representative_release = release_entry
                    representative_release_internal_id = rel_internal_id
                releases.append(release_entry)

            tracks = []
            if representative_release_internal_id is not None:
                cur.execute(
                    """
                    SELECT
                        r.gid AS recording_gid,
                        COALESCE(NULLIF(tr.name, ''), r.name) AS track_title,
                        ac.name AS artist_name,
                        pa.gid AS artist_gid,
                        COALESCE(tr.length, r.length) AS duration_ms,
                        m.position AS disc_number,
                        tr.position AS position,
                        tr.number AS track_number
                    FROM musicbrainz.medium m
                    JOIN musicbrainz.track tr ON tr.medium = m.id
                    JOIN musicbrainz.recording r ON r.id = tr.recording
                    JOIN musicbrainz.artist_credit ac ON ac.id = tr.artist_credit
                    LEFT JOIN LATERAL (
                        SELECT a.gid
                        FROM musicbrainz.artist_credit_name acn
                        JOIN musicbrainz.artist a ON a.id = acn.artist
                        WHERE acn.artist_credit = tr.artist_credit
                        ORDER BY acn.position ASC
                        LIMIT 1
                    ) pa ON true
                    WHERE m.release = %s
                      AND tr.is_data_track = false
                    ORDER BY m.position ASC, tr.position ASC
                    LIMIT 120
                    """,
                    (representative_release_internal_id,),
                )
                for rec_gid, tr_title, tr_artist, tr_artist_gid, tr_len, disc_no, pos, tr_no in cur.fetchall():
                    tracks.append({
                        "recordingMbid": str(rec_gid).lower(),
                        "title": tr_title,
                        "artistName": tr_artist,
                        "artistMbid": str(tr_artist_gid).lower() if tr_artist_gid else None,
                        "durationMs": tr_len,
                        "discNumber": int(disc_no),
                        "position": int(pos),
                        "trackNumber": str(tr_no) if tr_no is not None else str(pos),
                    })

        return {
            "entityType": "release-group",
            "releaseGroupMbid": canonical_rg_mbid,
            "title": title,
            "artistName": artist_name,
            "artistMbid": primary_artist_mbid,
            "artists": artists,
            "primaryType": primary_type,
            "secondaryTypes": secondary_types,
            "firstReleaseDate": _format_partial_date(fy, fm, fd),
            "comment": comment,
            "tags": tags,
            "representativeRelease": representative_release,
            "releases": releases,
            "tracks": tracks,
            "coverReleaseMbid": cover_release_mbid,
            "coverReleaseGroupMbid": canonical_rg_mbid,
        }
    except psycopg.Error:
        reset_connection()
        raise


def cover_target(dsn: str, entity_type: str, mbid: str) -> dict[str, str | None]:
    """Resuelve los MBIDs objetivo (`releaseMbid`, `releaseGroupMbid`) para portadas en Cover Art Archive."""
    try:
        canonical = str(UUID(mbid)).lower()
    except ValueError:
        return {"releaseMbid": None, "releaseGroupMbid": None}

    if entity_type == "recording":
        sql = """
            WITH rec AS (
                SELECT id FROM musicbrainz.recording WHERE gid = %(mbid)s::uuid
                UNION ALL
                SELECT r.id
                FROM musicbrainz.recording_gid_redirect red
                JOIN musicbrainz.recording r ON r.id = red.new_id
                WHERE red.gid = %(mbid)s::uuid
                  AND NOT EXISTS (SELECT 1 FROM musicbrainz.recording WHERE gid = %(mbid)s::uuid)
                LIMIT 1
            ),
            rel_cand AS (
                SELECT rel.id, rel.gid, rel.status, rg.gid AS rg_gid, rg.type
                FROM rec
                JOIN musicbrainz.track tr ON tr.recording = rec.id
                JOIN musicbrainz.medium m ON m.id = tr.medium
                JOIN musicbrainz.release rel ON rel.id = m.release
                JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
                LIMIT 60
            )
            SELECT rc.gid::text, rc.rg_gid::text
            FROM rel_cand rc
            JOIN cover_art_archive.cover_art ca ON ca.release = rc.id
            JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
            ORDER BY (rc.status = 1) DESC, (rc.type = 1) DESC, (rc.type IN (1, 2, 3)) DESC, ca.ordering ASC, rc.id ASC
            LIMIT 1
        """
    elif entity_type == "artist":
        sql = """
            WITH art AS (
                SELECT id FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid
                UNION ALL
                SELECT a.id
                FROM musicbrainz.artist_gid_redirect red
                JOIN musicbrainz.artist a ON a.id = red.new_id
                WHERE red.gid = %(mbid)s::uuid
                  AND NOT EXISTS (SELECT 1 FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid)
                LIMIT 1
            ),
            rg_cand AS (
                SELECT rg.id, rg.gid, rg.type, rg.comment, ac.artist_count
                FROM art
                JOIN musicbrainz.artist_credit_name acn ON acn.artist = art.id
                JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
                JOIN musicbrainz.release_group rg ON rg.artist_credit = ac.id
                WHERE rg.type IN (1, 2, 3)
                LIMIT 80
            )
            SELECT rel.gid::text, rg_cand.gid::text
            FROM rg_cand
            JOIN musicbrainz.release rel ON rel.release_group = rg_cand.id
            JOIN cover_art_archive.cover_art ca ON ca.release = rel.id
            JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
            ORDER BY (rg_cand.artist_count = 1) DESC, (rg_cand.type = 1) DESC, (rel.status = 1) DESC, (rg_cand.comment NOT ILIKE '%%live%%') DESC, ca.ordering ASC, rel.id ASC
            LIMIT 1
        """
    elif entity_type == "release-group":
        sql = """
            WITH rg AS (
                SELECT id, gid FROM musicbrainz.release_group WHERE gid = %(mbid)s::uuid
                UNION ALL
                SELECT rg2.id, rg2.gid
                FROM musicbrainz.release_group_gid_redirect red
                JOIN musicbrainz.release_group rg2 ON rg2.id = red.new_id
                WHERE red.gid = %(mbid)s::uuid
                  AND NOT EXISTS (SELECT 1 FROM musicbrainz.release_group WHERE gid = %(mbid)s::uuid)
                LIMIT 1
            )
            SELECT rel.gid::text, rg.gid::text
            FROM rg
            JOIN musicbrainz.release rel ON rel.release_group = rg.id
            JOIN cover_art_archive.cover_art ca ON ca.release = rel.id
            JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
            ORDER BY (rel.status = 1) DESC, ca.ordering ASC, rel.id ASC
            LIMIT 1
        """
    else:
        return {"releaseMbid": None, "releaseGroupMbid": None}

    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, {"mbid": canonical})
            row = cur.fetchone()
        if not row:
            return {
                "releaseMbid": None,
                "releaseGroupMbid": canonical if entity_type == "release-group" else None,
            }
        return {
            "releaseMbid": row[0].lower() if row[0] else None,
            "releaseGroupMbid": row[1].lower() if row[1] else (canonical if entity_type == "release-group" else None),
        }
    except psycopg.Error:
        reset_connection()
        raise


def recording_profile(dsn: str, mbid: str) -> tuple[dict, dict[str, int], str | None] | None:
    try:
        UUID(mbid)
    except ValueError:
        return None

    sql_rec = """
        WITH rec AS (
            SELECT id, gid, name, artist_credit, length, NULLIF(comment, '') AS comment
            FROM musicbrainz.recording
            WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT r.id, r.gid, r.name, r.artist_credit, r.length, NULLIF(r.comment, '') AS comment
            FROM musicbrainz.recording_gid_redirect red
            JOIN musicbrainz.recording r ON r.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.recording WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        )
        SELECT
            rec.id,
            rec.gid,
            rec.name,
            ac.name AS artist,
            rec.length,
            rec.comment,
            pa.id AS primary_artist_id,
            pa.gid AS primary_artist_gid,
            rel_pick.release_name,
            rel_pick.release_gid,
            rel_pick.rg_gid
        FROM rec
        JOIN musicbrainz.artist_credit ac ON ac.id = rec.artist_credit
        LEFT JOIN LATERAL (
            SELECT a.id, a.gid
            FROM musicbrainz.artist_credit_name acn
            JOIN musicbrainz.artist a ON a.id = acn.artist
            WHERE acn.artist_credit = rec.artist_credit
            ORDER BY acn.position ASC
            LIMIT 1
        ) pa ON true
        LEFT JOIN LATERAL (
            SELECT
                rel.name AS release_name,
                CASE WHEN cat.id IS NOT NULL THEN rel.gid ELSE NULL END AS release_gid,
                CASE WHEN cat.id IS NOT NULL THEN rg.gid ELSE NULL END AS rg_gid
            FROM musicbrainz.track tr
            JOIN musicbrainz.medium m ON m.id = tr.medium
            JOIN musicbrainz.release rel ON rel.id = m.release
            JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
            LEFT JOIN cover_art_archive.cover_art ca ON ca.release = rel.id
            LEFT JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
            WHERE tr.recording = rec.id
            ORDER BY (cat.id IS NOT NULL) DESC, (rel.status = 1) DESC, (rg.type = 1) DESC, ca.ordering ASC NULLS LAST, rel.id ASC
            LIMIT 1
        ) rel_pick ON true
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql_rec, {"mbid": mbid})
            row = cur.fetchone()
            if not row:
                return None
            rec_id, rec_gid, title, artist_name, duration, comment, artist_internal_id, artist_gid, *rel_info = row
            release_name, release_gid, rg_gid = (rel_info + [None, None, None])[:3]

            tags: dict[str, int] = {}
            cur.execute(
                """
                SELECT t.name, rt.count
                FROM musicbrainz.recording_tag rt
                JOIN musicbrainz.tag t ON t.id = rt.tag
                WHERE rt.recording = %s AND rt.count > 0
                """,
                (rec_id,),
            )
            for tag_name, count in cur.fetchall():
                tags[tag_name] = tags.get(tag_name, 0) + count

            if artist_internal_id is not None:
                cur.execute(
                    """
                    SELECT t.name, at.count
                    FROM musicbrainz.artist_tag at
                    JOIN musicbrainz.tag t ON t.id = at.tag
                    WHERE at.artist = %s AND at.count > 0
                    """,
                    (artist_internal_id,),
                )
                for tag_name, count in cur.fetchall():
                    tags[tag_name] = tags.get(tag_name, 0) + count

        song = _song_row(rec_gid, title, artist_name, release_name, duration, comment, release_gid, rg_gid)
        return song, tags, str(artist_gid) if artist_gid else None
    except psycopg.Error:
        reset_connection()
        raise


def recording_tag_sources(dsn: str, mbid: str) -> list[tuple[dict[str, str], list[str]]]:
    """Read positive tags from the canonical recording and its linked entities."""
    sql = """
        WITH rec AS (
            SELECT id, gid, name, artist_credit FROM musicbrainz.recording WHERE gid = %s::uuid
        ), album AS (
            SELECT rg.id, rg.gid, rg.name
            FROM rec
            JOIN musicbrainz.track t ON t.recording = rec.id
            JOIN musicbrainz.medium m ON m.id = t.medium
            JOIN musicbrainz.release rel ON rel.id = m.release
            JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
            WHERE rel.status = 1 AND rg.type = 1
              AND EXISTS (
                SELECT 1 FROM musicbrainz.release_group_tag rt
                WHERE rt.release_group = rg.id AND rt.count > 0
              )
            ORDER BY rg.id
            LIMIT 1
        ), artist AS (
            SELECT a.id, a.gid, a.name
            FROM rec
            JOIN musicbrainz.artist_credit_name acn ON acn.artist_credit = rec.artist_credit
            JOIN musicbrainz.artist a ON a.id = acn.artist
            WHERE EXISTS (SELECT 1 FROM musicbrainz.artist_tag at WHERE at.artist = a.id AND at.count > 0)
            ORDER BY acn.position
            LIMIT 1
        ), sources AS (
            SELECT 0 AS priority, 'recording' AS kind, id, gid, name FROM rec
            UNION ALL SELECT 1, 'album', id, gid, name FROM album
            UNION ALL SELECT 2, 'artist', id, gid, name FROM artist
        )
        SELECT s.kind, s.gid, s.name, array_agg(t.name ORDER BY tags.count DESC, tags.tag)
        FROM sources s
        JOIN LATERAL (
            SELECT tag, count FROM (
                SELECT tag, count FROM musicbrainz.recording_tag WHERE s.kind = 'recording' AND recording = s.id
                UNION ALL
                SELECT tag, count FROM musicbrainz.release_group_tag WHERE s.kind = 'album' AND release_group = s.id
                UNION ALL
                SELECT tag, count FROM musicbrainz.artist_tag WHERE s.kind = 'artist' AND artist = s.id
            ) related
            WHERE count > 0
            ORDER BY count DESC, tag
            LIMIT 50
        ) tags ON true
        JOIN musicbrainz.tag t ON t.id = tags.tag
        GROUP BY s.priority, s.kind, s.gid, s.name
        ORDER BY s.priority
    """
    try:
        with _connection(dsn).cursor() as cur:
            cur.execute(sql, (mbid,))
            return [({"type": kind, "id": str(gid), "name": name}, tags)
                    for kind, gid, name, tags in cur.fetchall()]
    except psycopg.Error:
        reset_connection()
        raise


def recording_content_metadata(dsn: str, mbid: str) -> tuple[str | None, list[str], bool, dict] | None:
    """(nota, etiquetas de la grabación, tiene lanzamiento oficial single/EP/álbum sin tipos secundarios, ese disco).

    Las etiquetas de contenido son las de la grabación, no los géneros del artista.
    El disco ({release, releaseMbid, releaseGroupMbid}) da la portada a canciones que llegan sin él (Last.fm).
    """
    sql = f"""
        SELECT r.comment, COALESCE(array_agg(t.name) FILTER (WHERE t.name IS NOT NULL), ARRAY[]::text[]),
               pick.name, pick.gid, pick.rg_gid
        FROM musicbrainz.recording r
        LEFT JOIN LATERAL (
            SELECT rel.name, rel.gid, rg.gid AS rg_gid
            FROM musicbrainz.track tr
            JOIN musicbrainz.medium m ON m.id = tr.medium
            JOIN musicbrainz.release rel ON rel.id = m.release
            JOIN musicbrainz.release_group rg ON rg.id = rel.release_group
            WHERE tr.recording = r.id
              AND rel.status = 1
              AND rg.type IN (1, 2, 3)
              AND {_NO_SECONDARY_TYPE}
            ORDER BY rel.id
            LIMIT 1
        ) pick ON true
        LEFT JOIN musicbrainz.recording_tag rt ON rt.recording = r.id AND rt.count > 0
        LEFT JOIN musicbrainz.tag t ON t.id = rt.tag
        WHERE r.gid = %(mbid)s::uuid
           OR r.id = (SELECT new_id FROM musicbrainz.recording_gid_redirect WHERE gid = %(mbid)s::uuid)
        GROUP BY r.id, r.comment, pick.name, pick.gid, pick.rg_gid
    """
    try:
        with _connection(dsn).cursor() as cur:
            cur.execute(sql, {"mbid": mbid})
            row = cur.fetchone()
        if not row:
            return None
        release = {"release": row[2], "releaseMbid": str(row[3]), "releaseGroupMbid": str(row[4])} if row[3] else {}
        return row[0], row[1], bool(release), release
    except psycopg.Error:
        reset_connection()
        raise


def artists_by_tags(dsn: str, top_tags: tuple[str, ...]) -> list[tuple[dict, dict[str, int]]]:
    if not top_tags:
        return []
    sql = """
        WITH top_artists AS (
            SELECT
                at.artist,
                COUNT(DISTINCT at.tag) AS matched_tags,
                SUM(at.count) AS matched_votes
            FROM musicbrainz.artist_tag at
            JOIN musicbrainz.tag t ON t.id = at.tag
            WHERE t.name = ANY(%s) AND at.count > 0
            GROUP BY at.artist
            ORDER BY matched_tags DESC, matched_votes DESC
            LIMIT 100
        )
        SELECT a.gid, a.name, t.name AS tag_name, at.count
        FROM top_artists ta
        JOIN musicbrainz.artist a ON a.id = ta.artist
        JOIN musicbrainz.artist_tag at ON at.artist = a.id
        JOIN musicbrainz.tag t ON t.id = at.tag
        WHERE at.count > 0
        ORDER BY ta.matched_tags DESC, ta.matched_votes DESC, a.id
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, (list(top_tags),))
            rows = cur.fetchall()
    except psycopg.Error:
        reset_connection()
        raise

    artists: dict[str, dict] = {}
    artist_tags: dict[str, dict[str, int]] = defaultdict(dict)
    for gid, name, tag_name, count in rows:
        key = str(gid)
        if key not in artists:
            artists[key] = {"id": key, "name": name}
        artist_tags[key][tag_name] = count
    return [(artists[key], artist_tags[key]) for key in artists]


def album_tracks(dsn: str, artist_id: str) -> list[dict]:
    try:
        UUID(artist_id)
    except ValueError:
        return []

    sql = f"""
        WITH a AS (
            SELECT id FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT ar.id
            FROM musicbrainz.artist_gid_redirect red
            JOIN musicbrainz.artist ar ON ar.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        ),
        rg AS (
            SELECT DISTINCT rg.id, rg.gid
            FROM a
            JOIN musicbrainz.artist_credit_name acn ON acn.artist = a.id
            JOIN musicbrainz.release_group rg ON rg.artist_credit = acn.artist_credit
            WHERE rg.type IN (1, 2, 3)
              AND {_NO_SECONDARY_TYPE}
              AND rg.comment NOT ILIKE '%%live%%'
            LIMIT 20
        ),
        rels AS (
            SELECT DISTINCT ON (rg.id)
                rel.id,
                rel.name,
                CASE WHEN cat.id IS NOT NULL THEN rel.gid ELSE NULL END AS release_gid,
                CASE WHEN cat.id IS NOT NULL THEN rg.gid ELSE NULL END AS rg_gid
            FROM rg
            JOIN musicbrainz.release rel ON rel.release_group = rg.id
            LEFT JOIN cover_art_archive.cover_art ca ON ca.release = rel.id
            LEFT JOIN cover_art_archive.cover_art_type cat ON cat.id = ca.id AND cat.type_id = 1
            WHERE rel.status = 1
              AND rel.comment NOT ILIKE '%%live%%'
            ORDER BY rg.id, (cat.id IS NOT NULL) DESC, ca.ordering ASC NULLS LAST, rel.id
        )
        SELECT
            r.gid,
            r.name,
            ac.name AS artist,
            rels.name AS release_name,
            r.length,
            NULLIF(r.comment, '') AS comment,
            rels.release_gid,
            rels.rg_gid
        FROM rels
        JOIN musicbrainz.medium m ON m.release = rels.id
        JOIN musicbrainz.track tr ON tr.medium = m.id
        JOIN musicbrainz.recording r ON r.id = tr.recording
        JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
        WHERE r.comment NOT ILIKE '%%live%%'
          AND tr.is_data_track = false
        ORDER BY rels.id, m.position, tr.position
        LIMIT 80
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, {"mbid": artist_id})
            rows = cur.fetchall()
    except psycopg.Error:
        reset_connection()
        raise

    tracks: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        recording_id = str(row[0])
        if recording_id not in seen:
            seen.add(recording_id)
            tracks.append(_song_row(*row))
    return tracks


def collaborators(dsn: str, artist_id: str) -> tuple[dict[str, int], dict[str, str]]:
    try:
        UUID(artist_id)
    except ValueError:
        return {}, {}

    sql = """
        WITH a AS (
            SELECT id FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid
            UNION ALL
            SELECT ar.id
            FROM musicbrainz.artist_gid_redirect red
            JOIN musicbrainz.artist ar ON ar.id = red.new_id
            WHERE red.gid = %(mbid)s::uuid
              AND NOT EXISTS (SELECT 1 FROM musicbrainz.artist WHERE gid = %(mbid)s::uuid)
            LIMIT 1
        ),
        recs AS (
            SELECT r.artist_credit
            FROM a
            JOIN musicbrainz.artist_credit_name acn ON acn.artist = a.id
            JOIN musicbrainz.artist_credit ac ON ac.id = acn.artist_credit
            JOIN musicbrainz.recording r ON r.artist_credit = ac.id
            WHERE ac.artist_count > 1
            LIMIT 100
        ),
        credit_collabs AS (
            SELECT a2.gid, a2.name, COUNT(*)::int AS cnt
            FROM recs
            JOIN musicbrainz.artist_credit_name acn2 ON acn2.artist_credit = recs.artist_credit
            JOIN musicbrainz.artist a2 ON a2.id = acn2.artist
            CROSS JOIN a
            WHERE a2.id <> a.id
            GROUP BY a2.gid, a2.name
        ),
        rel_collabs AS (
            SELECT a2.gid, a2.name, 1 AS cnt
            FROM a
            JOIN musicbrainz.l_artist_artist laa ON laa.entity0 = a.id OR laa.entity1 = a.id
            JOIN musicbrainz.link l ON l.id = laa.link
            JOIN musicbrainz.link_type lt ON lt.id = l.link_type
            JOIN musicbrainz.artist a2 ON a2.id = CASE WHEN laa.entity0 = a.id THEN laa.entity1 ELSE laa.entity0 END
            WHERE lt.name IN ('member of band', 'collaboration')
        )
        SELECT gid, name, SUM(cnt)::int AS total
        FROM (
            SELECT * FROM credit_collabs
            UNION ALL
            SELECT * FROM rel_collabs
        ) combined
        GROUP BY gid, name
    """
    try:
        conn = _connection(dsn)
        with conn.cursor() as cur:
            cur.execute(sql, {"mbid": artist_id})
            rows = cur.fetchall()
    except psycopg.Error:
        reset_connection()
        raise

    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    for gid, name, total in rows:
        key = str(gid)
        counts[key] = total
        names[key] = name
    return counts, names
