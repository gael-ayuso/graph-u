"""Pruebas unitarias y de contrato del servicio de catálogo musical (Etapa 1 · T02)."""

from __future__ import annotations

import json
import re
import sys
from contextlib import nullcontext
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import uid

from app import auth, config
from app import musicbrainz as mb
from app import musicbrainz_db as mb_db

REC_MBID = "11111111-2222-4333-8444-555555555555"
REC_REDIRECT_MBID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
ARTIST_MBID = "99999999-8888-4777-8666-555555555555"
ARTIST_2_MBID = "88888888-7777-4666-8555-444444444444"
RELEASE_MBID = "77777777-6666-4555-8444-333333333333"
RELEASE_2_MBID = "77777777-6666-4555-8444-333333333334"
RG_MBID = "66666666-5555-4444-8333-222222222222"

_ENV_KEYS = (
    "MUSICBRAINZ_DATABASE_URL",
    "MUSICBRAINZ_USER_AGENT",
    "LASTFM_API_KEY",
    "GRAPHU_INTERNAL_API_TOKEN",
    "GRAPHU_REQUIRE_INTERNAL_AUTH",
    "MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK",
    "MUSICBRAINZ_DB_CONNECT_TIMEOUT",
    "MUSICBRAINZ_DB_STATEMENT_TIMEOUT_MS",
)


@pytest.fixture(autouse=True)
def isolate_catalog_runtime(monkeypatch, tmp_path):
    """Aísla variables de entorno, `.env.local`, red y PostgreSQL reales en cada prueba."""
    mb.reset_source_cache()
    monkeypatch.setattr(config, "_ENV_FILE", tmp_path / ".env.local")
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    def forbid(*_args, **_kwargs):
        raise AssertionError("No debe tocar PostgreSQL real ni red externa en pruebas aisladas.")

    monkeypatch.setattr(psycopg, "connect", forbid)
    monkeypatch.setattr(mb, "_get", forbid)
    yield
    mb.reset_source_cache()


def _enable_local_db(monkeypatch, dsn: str = "postgresql://mb_ro:secret_db_pw@127.0.0.1:5432/musicbrainz") -> None:
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda _dsn: True)
    mb.reset_source_cache()


class _ScriptedCursor:
    """Cursor falso en memoria que registra SQL ejecutado y despacha resultados programados."""

    def __init__(self, handler, executed: list[tuple[str, object]]) -> None:
        self._handler = handler
        self._executed = executed
        self._result: object = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql: str, params=None) -> None:
        self._executed.append((sql, params))
        self._result = self._handler(sql, params)

    def fetchall(self):
        return list(self._result) if isinstance(self._result, list) else []

    def fetchone(self):
        if isinstance(self._result, list):
            return self._result[0] if self._result else None
        return self._result


class _ScriptedConn:
    """Conexión falsa en memoria compatible con `with conn.transaction(), conn.cursor()`."""

    closed = False

    def __init__(self, handler) -> None:
        self._handler = handler
        self.executed: list[tuple[str, object]] = []

    def cursor(self):
        return _ScriptedCursor(self._handler, self.executed)

    def transaction(self):
        return nullcontext()

    def close(self) -> None:
        self.closed = True


def _sample_recording_summary(
    mbid: str = REC_MBID,
    title: str = "Reckoner",
    artist: str = "Radiohead",
) -> dict:
    return {
        "entityType": "recording",
        "recordingMbid": mbid,
        "title": title,
        "artistName": artist,
        "artistMbid": ARTIST_MBID,
        "durationMs": 290213,
        "comment": None,
        "releaseTitle": "In Rainbows",
        "releaseMbid": RELEASE_MBID,
        "releaseGroupMbid": RG_MBID,
        "coverReleaseMbid": RELEASE_MBID,
        "coverReleaseGroupMbid": RG_MBID,
    }


def _sample_artist_summary(mbid: str = ARTIST_MBID, name: str = "Björk") -> dict:
    return {
        "entityType": "artist",
        "artistMbid": mbid,
        "name": name,
        "sortName": name,
        "type": "Person",
        "country": "IS",
        "area": "Iceland",
        "beginYear": 1965,
        "endYear": None,
        "ended": False,
        "comment": "Icelandic singer-songwriter",
        "coverReleaseMbid": RELEASE_MBID,
        "coverReleaseGroupMbid": RG_MBID,
    }


def _sample_album_summary(mbid: str = RG_MBID, title: str = "In Rainbows") -> dict:
    return {
        "entityType": "release-group",
        "releaseGroupMbid": mbid,
        "title": title,
        "artistName": "Radiohead",
        "artistMbid": ARTIST_MBID,
        "primaryType": "Album",
        "secondaryTypes": [],
        "firstReleaseDate": "2007-10-10",
        "comment": None,
        "representativeReleaseMbid": RELEASE_MBID,
        "coverReleaseMbid": RELEASE_MBID,
        "coverReleaseGroupMbid": mbid,
    }


# ---------------------------------------------------------------------------
# Configuración (config.py)
# ---------------------------------------------------------------------------


def test_validate_postgres_dsn_accepts_postgres_and_conninfo_and_rejects_other_schemes() -> None:
    assert (
        config.validate_postgres_dsn("postgresql://ro:pass@localhost:5432/musicbrainz")
        == "postgresql://ro:pass@localhost:5432/musicbrainz"
    )
    assert (
        config.validate_postgres_dsn("  postgres://ro:pass@127.0.0.1/mb  ")
        == "postgres://ro:pass@127.0.0.1/mb"
    )
    conninfo = "host=127.0.0.1 port=5432 dbname=musicbrainz user=ro password=secret"
    assert config.validate_postgres_dsn(conninfo) == conninfo

    assert config.validate_postgres_dsn("") == ""
    assert config.validate_postgres_dsn("   ") == ""
    assert config.validate_postgres_dsn("http://localhost:5432/musicbrainz") == ""
    assert config.validate_postgres_dsn("https://example.com/db") == ""
    assert config.validate_postgres_dsn("mysql://user:pass@localhost:3306/mb") == ""


def test_redacted_summary_never_exposes_secrets_or_credentials(monkeypatch) -> None:
    db_secret = "s3cr3t_pg_password_987"
    internal_secret = "tok_graphu_internal_456"
    lastfm_secret = "lfm_private_key_123"

    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", f"postgresql://mb_ro:{db_secret}@db.internal:5432/mb")
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", internal_secret)
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "true")
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "false")
    monkeypatch.setenv("LASTFM_API_KEY", lastfm_secret)
    monkeypatch.setenv("MUSICBRAINZ_DB_CONNECT_TIMEOUT", "99")
    monkeypatch.setenv("MUSICBRAINZ_DB_STATEMENT_TIMEOUT_MS", "100")

    settings = config.get_settings()
    summary = settings.redacted_summary()
    serialized = json.dumps(summary)

    assert summary == {
        "hasLocalDatabaseUrl": True,
        "dbReadOnly": True,
        "dbConnectTimeoutSeconds": 30,
        "dbStatementTimeoutMs": 500,
        "allowPublicApiFallback": False,
        "internalAuthConfigured": True,
        "requireInternalAuth": True,
        "hasLastFmKey": True,
    }
    for secret in (db_secret, internal_secret, lastfm_secret, "db.internal", "mb_ro"):
        assert secret not in serialized


# ---------------------------------------------------------------------------
# Conexión de solo lectura y consultas SQL (musicbrainz_db.py)
# ---------------------------------------------------------------------------


def test_db_connection_enforces_read_only_and_statement_timeout(monkeypatch) -> None:
    captured: list[tuple[tuple, dict]] = []

    class FakeConn:
        closed = False

        def close(self) -> None:
            self.closed = True

    def fake_connect(*args, **kwargs):
        captured.append((args, kwargs))
        return FakeConn()

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    monkeypatch.setenv("MUSICBRAINZ_DB_CONNECT_TIMEOUT", "4")
    monkeypatch.setenv("MUSICBRAINZ_DB_STATEMENT_TIMEOUT_MS", "6500")

    dsn = "postgresql://ro:pass@127.0.0.1:5432/musicbrainz"
    conn = mb_db._connection(dsn)

    assert conn is not None
    assert len(captured) == 1
    args, kwargs = captured[0]
    assert args == (dsn,)
    assert kwargs["autocommit"] is True
    assert kwargs["connect_timeout"] == 4
    assert "-c default_transaction_read_only=on" in kwargs["options"]
    assert "-c statement_timeout=6500" in kwargs["options"]


@pytest.mark.parametrize(
    ("fn_name", "call_args", "official_only"),
    [
        ("search_recordings", ("Reckoner", "Radiohead"), False),
        ("search_recordings", ("Reckoner", "Radiohead"), True),
        ("search_recordings", ("", "Radiohead"), False),
        ("search_recordings", ("", "Radiohead"), True),
        ("search_artists", ("Radiohead",), None),
        ("search_albums", ("In Rainbows", "Radiohead"), False),
        ("search_albums", ("In Rainbows", "Radiohead"), True),
        ("search_albums", ("", "Radiohead"), False),
        ("search_albums", ("", "Radiohead"), True),
    ],
)
def test_db_catalog_search_sql_placeholders_match_params(
    monkeypatch, fn_name: str, call_args: tuple[str, ...], official_only: bool | None
) -> None:
    """Verifica que las consultas SQL paginadas pasen exactamente tantos parámetros como `%s`."""
    conn = _ScriptedConn(lambda _sql, _params: [])

    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: conn)
    monkeypatch.setattr(mb_db, "_search_fuzzy", lambda *_a, **_kw: [])
    monkeypatch.setattr(mb_db, "_search_recordings_fuzzy", lambda *_a, **_kw: ([], False))
    monkeypatch.setattr(mb_db, "_search_artists_fuzzy", lambda *_a, **_kw: ([], False))
    monkeypatch.setattr(mb_db, "_search_albums_fuzzy", lambda *_a, **_kw: ([], False))

    kwargs: dict[str, object] = {"limit": 10, "offset": 0}
    if official_only is not None:
        kwargs["official_only"] = official_only

    getattr(mb_db, fn_name)("postgresql://ro:pass@127.0.0.1:5432/mb", *call_args, **kwargs)

    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    placeholder_count = len(re.findall(r"(?<!%)%s", sql))
    assert isinstance(params, (list, tuple))
    assert placeholder_count == len(params), (
        f"{fn_name} generó {placeholder_count} placeholders %s pero pasó {len(params)} parámetros"
    )


@pytest.mark.parametrize(
    ("fn_name", "call_args"),
    [
        ("search_recordings", ("Reckoner", "Radiohead")),
        ("search_artists", ("Radiohead",)),
        ("search_albums", ("In Rainbows", "Radiohead")),
    ],
)
def test_h5_catalog_search_sql_preserves_exact_matches_and_deterministic_ordering(
    monkeypatch, fn_name: str, call_args: tuple[str, ...]
) -> None:
    """H5: las 3 búsquedas combinan `exact_matches` (LIMIT 200) + `fts_matches` (LIMIT 400) + `DISTINCT ON (id)` y `id ASC`."""
    conn = _ScriptedConn(lambda _sql, _params: [])

    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: conn)
    monkeypatch.setattr(mb_db, "_search_recordings_fuzzy", lambda *_a, **_kw: ([], False))
    monkeypatch.setattr(mb_db, "_search_artists_fuzzy", lambda *_a, **_kw: ([], False))
    monkeypatch.setattr(mb_db, "_search_albums_fuzzy", lambda *_a, **_kw: ([], False))

    getattr(mb_db, fn_name)("postgresql://ro:pass@127.0.0.1:5432/mb", *call_args, limit=10, offset=0)

    assert len(conn.executed) == 1
    sql, _params = conn.executed[0]
    assert "WITH exact_matches AS" in sql
    assert "LIMIT 200" in sql
    assert "fts_matches AS" in sql
    assert "LIMIT 400" in sql
    assert "matches AS (" in sql
    assert "SELECT DISTINCT ON (id)" in sql
    assert "SELECT * FROM exact_matches" in sql
    assert "UNION ALL" in sql
    assert "SELECT * FROM fts_matches" in sql
    assert "ORDER BY id ASC, match_bucket ASC" in sql
    assert "id ASC" in sql.split("ranked AS")[1]


def test_h1_recording_and_album_detail_deduplicate_caa_in_sql_and_public_api(monkeypatch) -> None:
    """H1: `recording_detail` y `album_detail` usan EXISTS en CAA (sin LEFT JOIN multiplicador) y deduplican `releases[]`."""
    rec_conn = _ScriptedConn(
        lambda sql, _params: (
            (101, REC_MBID, "Reckoner", 201, "Radiohead", 290213, None)
            if "FROM musicbrainz.recording" in sql
            else [(ARTIST_MBID, "Radiohead", "")]
            if "FROM musicbrainz.artist_credit_name" in sql
            else [("GBAYE0700123",)]
            if "FROM musicbrainz.isrc" in sql
            else [("alternative rock", 15)]
            if "FROM musicbrainz.recording_tag" in sql
            else [
                (RELEASE_MBID.upper(), RG_MBID, "In Rainbows", "In Rainbows", "Album", "Official", 2007, 10, 10, True),
                (RELEASE_MBID, RG_MBID, "In Rainbows", "In Rainbows", "Album", "Official", 2007, 10, 10, True),
                (RELEASE_2_MBID, RG_MBID, "In Rainbows (CD)", "In Rainbows", "Album", "Official", 2007, 12, 31, False),
            ]
        )
    )
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: rec_conn)

    rec_detail = mb_db.recording_detail("postgresql://ro:pass@127.0.0.1:5432/mb", REC_MBID)
    assert rec_detail is not None
    assert [r["releaseMbid"] for r in rec_detail["releases"]] == [RELEASE_MBID, RELEASE_2_MBID]
    rec_releases_sql = next(sql for sql, _ in rec_conn.executed if "WITH rec_rels AS" in sql)
    assert "EXISTS (" in rec_releases_sql
    assert "cover_art_archive.cover_art" in rec_releases_sql
    assert "type_id = 1" in rec_releases_sql
    assert "LEFT JOIN cover_art_archive.cover_art" not in rec_releases_sql

    alb_conn = _ScriptedConn(
        lambda sql, _params: (
            (301, RG_MBID, "In Rainbows", 201, "Radiohead", "Album", 2007, 10, 10, None)
            if "FROM musicbrainz.release_group" in sql
            else [(REC_MBID, "Reckoner", "Radiohead", ARTIST_MBID, 290213, 1, 7, "7")]
            if "FROM musicbrainz.medium m" in sql and "JOIN musicbrainz.track tr" in sql
            else [(ARTIST_MBID, "Radiohead", "")]
            if "FROM musicbrainz.artist_credit_name" in sql
            else []
            if "FROM musicbrainz.release_group_secondary_type_join" in sql
            else [("alternative rock", 25)]
            if "FROM musicbrainz.release_group_tag" in sql
            else [
                (401, RELEASE_MBID.upper(), "In Rainbows", "Official", "Digital", 2007, 10, 10, "XW", 10, True),
                (401, RELEASE_MBID, "In Rainbows", "Official", "Digital", 2007, 10, 10, "XW", 10, True),
                (402, RELEASE_2_MBID, "In Rainbows (CD)", "Official", "CD", 2007, 12, 31, "GB", 10, False),
            ]
            if "FROM musicbrainz.release rel" in sql
            else [(REC_MBID, "Reckoner", "Radiohead", ARTIST_MBID, 290213, 1, 7, "7")]
        )
    )
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: alb_conn)

    alb_detail = mb_db.album_detail("postgresql://ro:pass@127.0.0.1:5432/mb", RG_MBID)
    assert alb_detail is not None
    assert [r["releaseMbid"] for r in alb_detail["releases"]] == [RELEASE_MBID, RELEASE_2_MBID]
    alb_releases_sql = next(sql for sql, _ in alb_conn.executed if "FROM musicbrainz.release rel" in sql)
    assert "EXISTS (" in alb_releases_sql
    assert "cover_art_archive.cover_art" in alb_releases_sql
    assert "type_id = 1" in alb_releases_sql
    assert "LEFT JOIN cover_art_archive.cover_art" not in alb_releases_sql

    # También en modo API pública (`_recording_detail_api` y `_album_detail_api`)
    def fake_api_get(path: str, **_params):
        if path.startswith("/recording/"):
            return {
                "id": REC_MBID,
                "title": "Reckoner",
                "artist-credit": [{"name": "Radiohead", "artist": {"id": ARTIST_MBID, "name": "Radiohead"}}],
                "releases": [
                    {
                        "id": RELEASE_MBID.upper(),
                        "title": "In Rainbows",
                        "status": "Official",
                        "release-group": {"id": RG_MBID, "title": "In Rainbows", "primary-type": "Album"},
                    },
                    {
                        "id": RELEASE_MBID,
                        "title": "In Rainbows",
                        "status": "Official",
                        "release-group": {"id": RG_MBID, "title": "In Rainbows", "primary-type": "Album"},
                    },
                    {
                        "id": RELEASE_2_MBID,
                        "title": "In Rainbows (CD)",
                        "status": "Official",
                        "release-group": {"id": RG_MBID, "title": "In Rainbows", "primary-type": "Album"},
                    },
                ],
            }
        if path.startswith("/release-group/"):
            return {
                "id": RG_MBID,
                "title": "In Rainbows",
                "artist-credit": [{"name": "Radiohead", "artist": {"id": ARTIST_MBID, "name": "Radiohead"}}],
                "releases": [
                    {"id": RELEASE_MBID.upper(), "title": "In Rainbows", "status": "Official", "track-count": 10},
                    {"id": RELEASE_MBID, "title": "In Rainbows", "status": "Official", "track-count": 10},
                    {"id": RELEASE_2_MBID, "title": "In Rainbows (CD)", "status": "Official", "track-count": 10},
                ],
            }
        return {"media": []}

    monkeypatch.setattr(mb, "_get", fake_api_get)
    api_rec = mb._recording_detail_api(REC_MBID)
    assert [r["releaseMbid"] for r in api_rec["releases"]] == [RELEASE_MBID, RELEASE_2_MBID]

    api_alb = mb._album_detail_api(RG_MBID)
    assert [r["releaseMbid"] for r in api_alb["releases"]] == [RELEASE_MBID, RELEASE_2_MBID]


def test_h3_fuzzy_pagination_across_all_three_entities_and_primary_exists_guard(monkeypatch) -> None:
    """H3: paginación fuzzy estable en recordings, artists y albums, y bloqueo cuando la consulta primaria sí tenía resultados."""
    ids = [uid(10), uid(11), uid(12), uid(13)]
    monkeypatch.setattr(mb_db, "_fuzzy_indexes_ready", lambda _conn, _indexes: True)

    # 1) Recordings: primario vacío + EXISTS=False -> página 1 y página 2 fuzzy sin duplicados
    rec_candidates = [
        (ids[0], "Reckoner", "Radiohead", None, 290000, None),
        (ids[1], "Reckoner Live", "Radiohead", None, 295000, None),
        (ids[2], "Reckoner Acoustic", "Radiohead", None, 285000, None),
        (ids[3], "Reckoner Demo", "Radiohead", None, 280000, None),
    ]
    rec_enrich_map = {
        gid: (gid, title, "Radiohead", ARTIST_MBID, dur, None, "In Rainbows", RELEASE_MBID, RG_MBID, RELEASE_MBID, RG_MBID)
        for gid, title, _art, _rel, dur, _c in rec_candidates
    }

    def rec_handler(sql: str, params):
        if "WITH exact_matches AS" in sql:
            return []
        if "SELECT\n                    EXISTS (" in sql:
            return [(False,)]
        if "set_config('pg_trgm.word_similarity_threshold'" in sql:
            return []
        if "WITH fuzzy_recordings AS MATERIALIZED" in sql:
            return rec_candidates
        if "WHERE r.gid = ANY(%s::uuid[])" in sql:
            return [rec_enrich_map[gid] for gid in params[0]]
        return []

    rec_conn = _ScriptedConn(rec_handler)
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: rec_conn)
    rec_p1, rec_more1 = mb_db.search_recordings("postgresql://ro:pass@localhost/mb", "Reckoner", "", limit=2, offset=0)
    rec_p2, rec_more2 = mb_db.search_recordings("postgresql://ro:pass@localhost/mb", "Reckoner", "", limit=2, offset=2)
    assert len(rec_p1) == 2 and rec_more1 is True
    assert len(rec_p2) == 2 and rec_more2 is False
    assert {i["recordingMbid"] for i in rec_p1}.isdisjoint(i["recordingMbid"] for i in rec_p2)

    # 2) Artists: primario vacío + EXISTS=False -> página 1 y página 2 fuzzy sin duplicados
    art_candidates = [
        (ids[0], "Radiohead"),
        (ids[1], "Radiohead Tribute"),
        (ids[2], "Radiohead Quartet"),
        (ids[3], "Radiohead Ensemble"),
    ]
    art_enrich_map = {
        gid: (gid, name, name, "Group", "GB", "United Kingdom", 1985, None, False, None, RELEASE_MBID, RG_MBID)
        for gid, name in art_candidates
    }

    def art_handler(sql: str, params):
        if "WITH exact_matches AS" in sql:
            return []
        if "EXISTS (SELECT 1 FROM musicbrainz.artist a" in sql:
            return [(False,)]
        if "set_config('pg_trgm.word_similarity_threshold'" in sql:
            return []
        if "SELECT a.gid, a.name" in sql:
            return art_candidates
        if "WHERE a.gid = ANY(%s::uuid[])" in sql:
            return [art_enrich_map[gid] for gid in params[0]]
        return []

    art_conn = _ScriptedConn(art_handler)
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: art_conn)
    art_p1, art_more1 = mb_db.search_artists("postgresql://ro:pass@localhost/mb", "Radiohead", limit=2, offset=0)
    art_p2, art_more2 = mb_db.search_artists("postgresql://ro:pass@localhost/mb", "Radiohead", limit=2, offset=2)
    assert len(art_p1) == 2 and art_more1 is True
    assert len(art_p2) == 2 and art_more2 is False
    assert {i["artistMbid"] for i in art_p1}.isdisjoint(i["artistMbid"] for i in art_p2)

    # 3) Albums: primario vacío + EXISTS=False -> página 1 y página 2 fuzzy sin duplicados
    alb_candidates = [
        (ids[0], "In Rainbows", "Radiohead"),
        (ids[1], "In Rainbows Disk 2", "Radiohead"),
        (ids[2], "In Rainbows Live", "Radiohead"),
        (ids[3], "In Rainbows Sessions", "Radiohead"),
    ]
    alb_enrich_map = {
        gid: (gid, title, "Radiohead", ARTIST_MBID, "Album", [], 2007, 10, 10, None, RELEASE_MBID, RELEASE_MBID)
        for gid, title, _art in alb_candidates
    }

    def alb_handler(sql: str, params):
        if "WITH exact_matches AS" in sql:
            return []
        if "SELECT\n                    EXISTS (" in sql:
            return [(False,)]
        if "set_config('pg_trgm.word_similarity_threshold'" in sql:
            return []
        if "SELECT rg.gid, rg.name, ac.name" in sql:
            return alb_candidates
        if "WHERE rg.gid = ANY(%s::uuid[])" in sql:
            return [alb_enrich_map[gid] for gid in params[0]]
        return []

    alb_conn = _ScriptedConn(alb_handler)
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: alb_conn)
    alb_p1, alb_more1 = mb_db.search_albums("postgresql://ro:pass@localhost/mb", "In Rainbows", "", limit=2, offset=0)
    alb_p2, alb_more2 = mb_db.search_albums("postgresql://ro:pass@localhost/mb", "In Rainbows", "", limit=2, offset=2)
    assert len(alb_p1) == 2 and alb_more1 is True
    assert len(alb_p2) == 2 and alb_more2 is False
    assert {i["releaseGroupMbid"] for i in alb_p1}.isdisjoint(i["releaseGroupMbid"] for i in alb_p2)

    # 4) Cuando offset > 0 y el EXISTS primario es True, NINGUNA entidad entra en modo fuzzy
    def forbid_fuzzy(*_args, **_kwargs):
        raise AssertionError("No debe entrar en fuzzy cuando la búsqueda primaria sí tenía coincidencias.")

    monkeypatch.setattr(mb_db, "_search_recordings_fuzzy", forbid_fuzzy)
    monkeypatch.setattr(mb_db, "_search_artists_fuzzy", forbid_fuzzy)
    monkeypatch.setattr(mb_db, "_search_albums_fuzzy", forbid_fuzzy)

    primary_exists_conn = _ScriptedConn(
        lambda sql, _params: [(True,)] if "EXISTS (" in sql and "WITH exact_matches AS" not in sql else []
    )
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: primary_exists_conn)

    assert mb_db.search_recordings("postgresql://ro:pass@localhost/mb", "Reckoner", "", limit=10, offset=20) == ([], False)
    assert mb_db.search_artists("postgresql://ro:pass@localhost/mb", "Radiohead", limit=10, offset=20) == ([], False)
    assert mb_db.search_albums("postgresql://ro:pass@localhost/mb", "In Rainbows", "", limit=10, offset=20) == ([], False)


def test_h3_recordings_fuzzy_respects_official_only_and_separates_release_from_cover(monkeypatch) -> None:
    """H3: `_search_recordings_fuzzy` aplica `official_only` solo cuando se pide y separa edición de portada verificada."""
    monkeypatch.setattr(mb_db, "_fuzzy_indexes_ready", lambda _conn, _indexes: True)

    def make_conn() -> _ScriptedConn:
        return _ScriptedConn(
            lambda sql, _params: (
                [(REC_MBID, "Reckoner", "Radiohead", None, 290213, None)]
                if "WITH fuzzy_recordings AS MATERIALIZED" in sql
                else [
                    (
                        REC_MBID,
                        "Reckoner",
                        "Radiohead",
                        ARTIST_MBID,
                        290213,
                        None,
                        "In Rainbows",
                        RELEASE_MBID,
                        RG_MBID,
                        None,
                        None,
                    )
                ]
                if "WHERE r.gid = ANY(%s::uuid[])" in sql
                else []
            )
        )

    conn_all = make_conn()
    items_all, has_more_all = mb_db._search_recordings_fuzzy(conn_all, "Reckoner", "", limit=5, offset=0, official_only=False)
    assert has_more_all is False
    assert len(items_all) == 1
    assert items_all[0]["releaseMbid"] == RELEASE_MBID
    assert items_all[0]["releaseGroupMbid"] == RG_MBID
    assert items_all[0]["coverReleaseMbid"] is None
    assert items_all[0]["coverReleaseGroupMbid"] is None

    cand_sql_all = next(sql for sql, _ in conn_all.executed if "WITH fuzzy_recordings AS MATERIALIZED" in sql)
    enrich_sql_all = next(sql for sql, _ in conn_all.executed if "WHERE r.gid = ANY(%s::uuid[])" in sql)
    assert mb_db._OFFICIAL_RELEASE_EXISTS not in cand_sql_all
    assert "AND rel.status = 1 AND rg.type IN (1, 2, 3)" not in enrich_sql_all

    conn_official = make_conn()
    items_off, _ = mb_db._search_recordings_fuzzy(conn_official, "Reckoner", "", limit=5, offset=0, official_only=True)
    assert len(items_off) == 1
    cand_sql_off = next(sql for sql, _ in conn_official.executed if "WITH fuzzy_recordings AS MATERIALIZED" in sql)
    enrich_sql_off = next(sql for sql, _ in conn_official.executed if "WHERE r.gid = ANY(%s::uuid[])" in sql)
    assert mb_db._OFFICIAL_RELEASE_EXISTS in cand_sql_off
    assert "AND rel.status = 1 AND rg.type IN (1, 2, 3)" in enrich_sql_off


def test_h4_summary_queries_are_single_query_and_artist_detail_limits_before_lateral(monkeypatch) -> None:
    """H4: `recording_summary`/`artist_summary` ejecutan 1 sola query ligera y `artist_detail` recorta antes del LATERAL."""
    rec_conn = _ScriptedConn(
        lambda _sql, _params: (
            REC_REDIRECT_MBID,
            "Weird Fishes/Arpeggi",
            "Radiohead",
            ARTIST_MBID,
            318000,
            None,
            "In Rainbows",
            RELEASE_MBID,
            RG_MBID,
            RELEASE_MBID,
            RG_MBID,
        )
    )
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: rec_conn)
    rec_summary = mb_db.recording_summary("postgresql://ro:pass@localhost/mb", REC_MBID)
    assert rec_summary is not None
    assert rec_summary["recordingMbid"] == REC_REDIRECT_MBID
    assert len(rec_conn.executed) == 1
    rec_sql = rec_conn.executed[0][0]
    assert "musicbrainz.recording_gid_redirect" in rec_sql
    for forbidden in ("musicbrainz.recording_tag", "musicbrainz.isrc", "musicbrainz.release_country"):
        assert forbidden not in rec_sql

    art_conn = _ScriptedConn(
        lambda _sql, _params: (
            ARTIST_MBID,
            "Radiohead",
            "Radiohead",
            "Group",
            "GB",
            "United Kingdom",
            1985,
            None,
            False,
            None,
            RELEASE_MBID,
            RG_MBID,
        )
    )
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: art_conn)
    art_summary = mb_db.artist_summary("postgresql://ro:pass@localhost/mb", ARTIST_MBID)
    assert art_summary is not None
    assert art_summary["artistMbid"] == ARTIST_MBID
    assert len(art_conn.executed) == 1
    art_sql = art_conn.executed[0][0]
    assert "musicbrainz.artist_gid_redirect" in art_sql
    for forbidden in ("musicbrainz.artist_tag", "musicbrainz.l_artist_artist", "musicbrainz.recording"):
        assert forbidden not in art_sql

    detail_conn = _ScriptedConn(
        lambda sql, _params: (
            (501, ARTIST_MBID, "Radiohead", "Radiohead", "Group", "GB", "United Kingdom", 1985, None, False, None)
            if "FROM musicbrainz.artist\n" in sql
            else []
        )
    )
    monkeypatch.setattr(mb_db, "_connection", lambda _dsn: detail_conn)
    detail = mb_db.artist_detail("postgresql://ro:pass@localhost/mb", ARTIST_MBID)
    assert detail is not None

    albums_sql = next(sql for sql, _ in detail_conn.executed if "selected_rgs AS" in sql)
    assert "LIMIT 24" in albums_sql
    assert albums_sql.index("LIMIT 24") < albums_sql.index("FROM selected_rgs sr")
    assert albums_sql.index("FROM selected_rgs sr") < albums_sql.index("LEFT JOIN LATERAL (\n                    WITH rel_cand AS")

    recs_sql = next(sql for sql, _ in detail_conn.executed if "selected_recs AS" in sql)
    assert "LIMIT 20" in recs_sql
    assert recs_sql.index("LIMIT 20") < recs_sql.index("FROM selected_recs sr")
    assert recs_sql.index("FROM selected_recs sr") < recs_sql.index("LEFT JOIN LATERAL (\n                    WITH rel_cand AS")


# ---------------------------------------------------------------------------
# Autenticación interna (auth.py + endpoints protegidos + /health)
# ---------------------------------------------------------------------------


def test_internal_auth_configured_accepts_valid_token_and_rejects_missing_or_wrong(
    client, monkeypatch, isolate_external_sources
) -> None:
    expected_token = "graphu-internal-secret-token-777"
    wrong_token = "wrong-token-attempt-888"
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", expected_token)
    _enable_local_db(monkeypatch)
    monkeypatch.setattr(mb, "is_local_db_active", lambda force=False: True)

    monkeypatch.setattr(
        mb.mb_db,
        "search_recordings",
        lambda _dsn, _q, _artist, limit=20, offset=0, official_only=False: (
            [_sample_recording_summary()],
            False,
        ),
    )
    monkeypatch.setattr(mb.mb_db, "recording_summary", lambda _dsn, _mbid: _sample_recording_summary())
    monkeypatch.setattr(mb.mb_db, "artist_summary", lambda _dsn, _mbid: _sample_artist_summary())
    monkeypatch.setattr(mb, "search", lambda _t, _a: [{"id": REC_MBID, "title": "Reckoner", "artist": "Radiohead"}])
    monkeypatch.setattr(
        mb,
        "recording_profile",
        lambda _mbid: (
            {"id": uid(1), "title": "Seed", "artist": "Artist", "release": None, "duration": None, "comment": None},
            {"rock": 5},
            uid(2),
        ),
    )

    health_res = client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json()["internalAuth"] == "configured"
    assert expected_token not in health_res.text

    valid_headers = {auth.INTERNAL_AUTH_HEADER: expected_token}
    assert client.get("/api/catalog/search?type=recording&q=Reckoner", headers=valid_headers).status_code == 200
    assert client.get(f"/api/catalog/recordings/{REC_MBID}/summary", headers=valid_headers).status_code == 200
    assert client.get(f"/api/catalog/artists/{ARTIST_MBID}/summary", headers=valid_headers).status_code == 200
    assert client.get("/api/music/search?q=Reckoner", headers=valid_headers).status_code == 200
    assert client.post("/api/recommendations", json={"seeds": [uid(1)]}, headers=valid_headers).status_code == 200

    for bad_headers in ({}, {auth.INTERNAL_AUTH_HEADER: wrong_token}):
        for method, path, payload in (
            ("GET", "/api/catalog/search?type=recording&q=Reckoner", None),
            ("GET", f"/api/catalog/recordings/{REC_MBID}", None),
            ("GET", f"/api/catalog/recordings/{REC_MBID}/summary", None),
            ("GET", f"/api/catalog/artists/{ARTIST_MBID}/summary", None),
            ("GET", "/api/music/search?q=Reckoner", None),
            ("POST", "/api/recommendations", {"seeds": [uid(1)]}),
        ):
            res = client.request(method, path, headers=bad_headers, json=payload)
            assert res.status_code == 401
            assert res.json()["code"] == "INVALID_INTERNAL_AUTH"
            assert expected_token not in res.text
            assert wrong_token not in res.text


def test_internal_auth_required_unconfigured_returns_503_and_health_status(client, monkeypatch) -> None:
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "true")

    health_res = client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json()["internalAuth"] == "required_unconfigured"

    for method, path, payload in (
        ("GET", "/api/catalog/search?type=recording&q=Reckoner", None),
        ("GET", f"/api/catalog/recordings/{REC_MBID}/summary", None),
        ("GET", f"/api/catalog/artists/{ARTIST_MBID}/summary", None),
        ("GET", "/api/music/search?q=Reckoner", None),
        ("POST", "/api/recommendations", {"seeds": [uid(1)]}),
    ):
        res = client.request(method, path, json=payload)
        assert res.status_code == 503
        assert res.json()["code"] == "INTERNAL_AUTH_MISCONFIGURED"


def test_internal_auth_disabled_allows_no_header_but_rejects_unexpected_token(client, monkeypatch) -> None:
    _enable_local_db(monkeypatch)
    monkeypatch.setattr(
        mb.mb_db,
        "search_recordings",
        lambda _dsn, _q, _artist, limit=20, offset=0, official_only=False: ([], False),
    )

    health_res = client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json()["internalAuth"] == "disabled"

    ok_res = client.get("/api/catalog/search?type=recording&q=Reckoner")
    assert ok_res.status_code == 200

    unexpected_token = "unexpected-token-value-123"
    rejected = client.get(
        "/api/catalog/search?type=recording&q=Reckoner",
        headers={auth.INTERNAL_AUTH_HEADER: unexpected_token},
    )
    assert rejected.status_code == 401
    assert rejected.json()["code"] == "INVALID_INTERNAL_AUTH"
    assert unexpected_token not in rejected.text


# ---------------------------------------------------------------------------
# Búsqueda unificada GET /api/catalog/search
# ---------------------------------------------------------------------------


def test_catalog_search_recording_artist_and_album_contracts(client, monkeypatch) -> None:
    _enable_local_db(monkeypatch)
    rec_calls: list[tuple] = []
    art_calls: list[tuple] = []
    alb_calls: list[tuple] = []

    def fake_search_recordings(dsn, q, artist="", limit=20, offset=0, official_only=False):
        rec_calls.append((q, artist, limit, offset, official_only))
        return [_sample_recording_summary()], True

    def fake_search_artists(dsn, q, limit=20, offset=0):
        art_calls.append((q, limit, offset))
        return [_sample_artist_summary()], False

    def fake_search_albums(dsn, q, artist="", limit=20, offset=0, official_only=False):
        alb_calls.append((q, artist, limit, offset, official_only))
        return [_sample_album_summary()], False

    monkeypatch.setattr(mb.mb_db, "search_recordings", fake_search_recordings)
    monkeypatch.setattr(mb.mb_db, "search_artists", fake_search_artists)
    monkeypatch.setattr(mb.mb_db, "search_albums", fake_search_albums)

    rec_res = client.get(
        "/api/catalog/search",
        params={"type": "recording", "q": "Reckoner", "artist": "Radiohead", "limit": 5, "offset": 10, "officialOnly": "true"},
    )
    assert rec_res.status_code == 200
    rec_body = rec_res.json()
    assert rec_body["type"] == "recording"
    assert rec_body["source"] == "local_db"
    assert rec_body["query"] == {"q": "Reckoner", "artist": "Radiohead"}
    assert rec_body["pagination"] == {"limit": 5, "offset": 10, "count": 1, "hasMore": True, "nextOffset": 11}
    assert rec_body["items"][0]["entityType"] == "recording"
    assert rec_body["items"][0]["recordingMbid"] == REC_MBID
    assert rec_calls == [("Reckoner", "Radiohead", 5, 10, True)]

    art_res = client.get("/api/catalog/search", params={"type": "artist", "q": "Björk", "limit": 3, "offset": 0})
    assert art_res.status_code == 200
    art_body = art_res.json()
    assert art_body["type"] == "artist"
    assert art_body["pagination"] == {"limit": 3, "offset": 0, "count": 1, "hasMore": False, "nextOffset": None}
    assert art_body["items"][0]["entityType"] == "artist"
    assert art_body["items"][0]["name"] == "Björk"
    assert art_calls == [("Björk", 3, 0)]

    alb_res = client.get("/api/catalog/search", params={"type": "album", "q": "In Rainbows", "artist": "Radiohead"})
    assert alb_res.status_code == 200
    alb_body = alb_res.json()
    assert alb_body["type"] == "album"
    assert alb_body["items"][0]["entityType"] == "release-group"
    assert alb_body["items"][0]["releaseGroupMbid"] == RG_MBID
    assert alb_body["items"][0]["representativeReleaseMbid"] == RELEASE_MBID
    assert alb_calls == [("In Rainbows", "Radiohead", 20, 0, False)]


@pytest.mark.parametrize(
    ("offset", "limit", "item_count", "expected_has_more", "expected_next_offset"),
    [
        (190, 20, 20, False, None),
        (185, 15, 15, True, 200),
        (200, 20, 20, False, None),
    ],
)
def test_h2_catalog_search_enforces_max_catalog_offset_contract(
    client,
    monkeypatch,
    offset: int,
    limit: int,
    item_count: int,
    expected_has_more: bool,
    expected_next_offset: int | None,
) -> None:
    """H2: `nextOffset` nunca supera `MAX_CATALOG_OFFSET = 200` y `hasMore` pasa a False si avanzar lo rebasaría."""
    _enable_local_db(monkeypatch)
    monkeypatch.setattr(
        mb.mb_db,
        "search_recordings",
        lambda _dsn, _q, _artist="", limit=20, offset=0, official_only=False: (
            [_sample_recording_summary(mbid=uid(i + 1)) for i in range(item_count)],
            True,
        ),
    )

    res = client.get(
        "/api/catalog/search",
        params={"type": "recording", "q": "Reckoner", "limit": limit, "offset": offset},
    )
    assert res.status_code == 200
    assert res.json()["pagination"] == {
        "limit": limit,
        "offset": offset,
        "count": item_count,
        "hasMore": expected_has_more,
        "nextOffset": expected_next_offset,
    }


@pytest.mark.parametrize(
    "params",
    [
        {"type": "recording", "q": "Reckoner", "limit": 0},
        {"type": "recording", "q": "Reckoner", "limit": 51},
        {"type": "recording", "q": "Reckoner", "offset": -1},
        {"type": "recording", "q": "Reckoner", "offset": 201},
    ],
)
def test_catalog_search_rejects_out_of_range_pagination_with_422(client, params: dict) -> None:
    res = client.get("/api/catalog/search", params=params)
    assert res.status_code == 422


@pytest.mark.parametrize(
    ("params", "expected_code"),
    [
        ({"type": "release", "q": "In Rainbows"}, "INVALID_ENTITY_TYPE"),
        ({"type": "playlist", "q": "Rock"}, "INVALID_ENTITY_TYPE"),
        ({"type": "recording", "q": "", "artist": ""}, "INVALID_QUERY"),
        ({"type": "recording", "q": "a"}, "INVALID_QUERY"),
        ({"type": "recording", "artist": "a"}, "INVALID_QUERY"),
        ({"type": "recording", "q": "x" * 151}, "INVALID_QUERY"),
        ({"type": "artist", "q": "a"}, "INVALID_QUERY"),
        ({"type": "artist", "q": "", "artist": "Radiohead"}, "INVALID_QUERY"),
        ({"type": "album", "q": "   "}, "INVALID_QUERY"),
        ({"type": "album", "q": "y" * 151}, "INVALID_QUERY"),
    ],
)
def test_catalog_search_validates_entity_type_and_query_bounds(client, params: dict, expected_code: str) -> None:
    res = client.get("/api/catalog/search", params=params)
    assert res.status_code == 400
    assert res.json()["code"] == expected_code


@pytest.mark.parametrize(
    "query_text",
    [
        "Björk",
        "Sigur Rós",
        'Don\'t "Stop" Me Now',
    ],
)
def test_catalog_search_preserves_accents_and_special_characters(client, monkeypatch, query_text: str) -> None:
    _enable_local_db(monkeypatch)
    seen: list[str] = []

    def fake_search_recordings(_dsn, q, _artist="", limit=20, offset=0, official_only=False):
        seen.append(q)
        return [_sample_recording_summary(title=q)], False

    monkeypatch.setattr(mb.mb_db, "search_recordings", fake_search_recordings)

    res = client.get("/api/catalog/search", params={"type": "recording", "q": query_text})
    assert res.status_code == 200
    assert seen == [query_text]
    assert res.json()["query"]["q"] == query_text
    assert res.json()["items"][0]["title"] == query_text


def test_catalog_search_maps_db_errors_and_timeouts_without_fallback_or_dsn_leak(client, monkeypatch) -> None:
    secret_dsn = "postgresql://mb_ro:super_secret_pw@10.20.30.40:5432/musicbrainz"
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "false")
    _enable_local_db(monkeypatch, dsn=secret_dsn)

    def raise_operational(*_args, **_kwargs):
        raise psycopg.OperationalError(f"connection failed to {secret_dsn}")

    monkeypatch.setattr(mb.mb_db, "search_recordings", raise_operational)
    err_res = client.get("/api/catalog/search", params={"type": "recording", "q": "Reckoner"})
    assert err_res.status_code == 503
    assert err_res.json()["code"] == "CATALOG_UNAVAILABLE"
    for leaked in ("super_secret_pw", "10.20.30.40", "postgresql://", "OperationalError", "Traceback"):
        assert leaked not in err_res.text

    class FakeTimeoutError(psycopg.Error):
        sqlstate = "57014"

    def raise_timeout(*_args, **_kwargs):
        raise FakeTimeoutError("canceling statement due to statement timeout")

    monkeypatch.setattr(mb.mb_db, "search_recordings", raise_timeout)
    timeout_res = client.get("/api/catalog/search", params={"type": "recording", "q": "Reckoner"})
    assert timeout_res.status_code == 503
    assert timeout_res.json()["code"] == "CATALOG_TIMEOUT"
    assert "57014" not in timeout_res.text
    assert "super_secret_pw" not in timeout_res.text


# ---------------------------------------------------------------------------
# Resúmenes ligeros (/summary), fichas detalladas y portadas
# ---------------------------------------------------------------------------


def test_h4_recording_and_artist_summary_endpoints_return_lightweight_dto(client, monkeypatch) -> None:
    _enable_local_db(monkeypatch)
    monkeypatch.setattr(mb.mb_db, "recording_summary", lambda _dsn, _mbid: _sample_recording_summary(mbid=REC_REDIRECT_MBID))
    monkeypatch.setattr(mb.mb_db, "artist_summary", lambda _dsn, _mbid: _sample_artist_summary())

    rec_res = client.get(f"/api/catalog/recordings/{REC_MBID.upper()}/summary")
    assert rec_res.status_code == 200
    rec_body = rec_res.json()
    assert rec_body["entityType"] == "recording"
    assert rec_body["recordingMbid"] == REC_REDIRECT_MBID
    assert rec_body["source"] == "local_db"
    for heavy_field in ("artists", "isrc", "tags", "releases"):
        assert heavy_field not in rec_body

    art_res = client.get(f"/api/catalog/artists/{ARTIST_MBID.upper()}/summary")
    assert art_res.status_code == 200
    art_body = art_res.json()
    assert art_body["entityType"] == "artist"
    assert art_body["artistMbid"] == ARTIST_MBID
    assert art_body["source"] == "local_db"
    for heavy_field in ("tags", "albums", "topRecordings", "relations"):
        assert heavy_field not in art_body


def test_recording_detail_returns_credits_isrc_tags_releases_and_canonical_redirect(client, monkeypatch) -> None:
    _enable_local_db(monkeypatch)
    seen_mbids: list[str] = []

    def fake_recording_detail(_dsn: str, mbid: str):
        seen_mbids.append(mbid)
        return {
            "entityType": "recording",
            "recordingMbid": REC_REDIRECT_MBID,
            "title": "Weird Fishes/Arpeggi",
            "artistName": "Radiohead & Co.",
            "artistMbid": ARTIST_MBID,
            "artists": [
                {"artistMbid": ARTIST_MBID, "name": "Radiohead", "joinPhrase": " & "},
                {"artistMbid": ARTIST_2_MBID, "name": "Co.", "joinPhrase": ""},
            ],
            "durationMs": 318000,
            "comment": None,
            "isrc": ["GBAYE0700123"],
            "tags": [{"name": "alternative rock", "count": 12}],
            "releases": [
                {
                    "releaseMbid": RELEASE_MBID,
                    "releaseGroupMbid": RG_MBID,
                    "title": "In Rainbows",
                    "releaseGroupTitle": "In Rainbows",
                    "primaryType": "Album",
                    "status": "Official",
                    "date": "2007-10-10",
                }
            ],
            "coverReleaseMbid": RELEASE_MBID,
            "coverReleaseGroupMbid": RG_MBID,
        }

    monkeypatch.setattr(mb.mb_db, "recording_detail", fake_recording_detail)

    res = client.get(f"/api/catalog/recordings/{REC_MBID.upper()}")
    assert res.status_code == 200
    assert seen_mbids == [REC_MBID]
    body = res.json()
    assert body["entityType"] == "recording"
    assert body["recordingMbid"] == REC_REDIRECT_MBID
    assert len(body["artists"]) == 2
    assert body["isrc"] == ["GBAYE0700123"]
    assert body["tags"] == [{"name": "alternative rock", "count": 12}]
    assert body["releases"][0]["releaseMbid"] == RELEASE_MBID
    assert body["releases"][0]["releaseGroupMbid"] == RG_MBID
    assert body["source"] == "local_db"


def test_artist_detail_returns_tags_release_group_albums_top_recordings_and_relations(client, monkeypatch) -> None:
    _enable_local_db(monkeypatch)
    monkeypatch.setattr(
        mb.mb_db,
        "artist_detail",
        lambda _dsn, _mbid: {
            "entityType": "artist",
            "artistMbid": ARTIST_MBID,
            "name": "Radiohead",
            "sortName": "Radiohead",
            "type": "Group",
            "country": "GB",
            "area": "United Kingdom",
            "beginYear": 1985,
            "endYear": None,
            "ended": False,
            "comment": "UK rock band",
            "tags": [{"name": "art rock", "count": 40}],
            "albums": [_sample_album_summary()],
            "topRecordings": [_sample_recording_summary()],
            "relations": [
                {
                    "type": "member of band",
                    "direction": "backward",
                    "targetType": "artist",
                    "targetMbid": ARTIST_2_MBID,
                    "targetName": "Thom Yorke",
                }
            ],
            "coverReleaseMbid": RELEASE_MBID,
            "coverReleaseGroupMbid": RG_MBID,
        },
    )

    res = client.get(f"/api/catalog/artists/{ARTIST_MBID}")
    assert res.status_code == 200
    body = res.json()
    assert body["entityType"] == "artist"
    assert body["tags"] == [{"name": "art rock", "count": 40}]
    assert body["albums"][0]["entityType"] == "release-group"
    assert body["albums"][0]["releaseGroupMbid"] == RG_MBID
    assert body["topRecordings"][0]["recordingMbid"] == REC_MBID
    assert body["relations"][0]["targetMbid"] == ARTIST_2_MBID
    assert body["source"] == "local_db"


def test_album_detail_distinguishes_release_group_from_concrete_releases_and_tracks(client, monkeypatch) -> None:
    _enable_local_db(monkeypatch)
    rep_release = {
        "releaseMbid": RELEASE_MBID,
        "title": "In Rainbows",
        "status": "Official",
        "date": "2007-10-10",
        "country": "XW",
        "trackCount": 10,
        "comment": "Digital download",
    }
    second_edition = {
        "releaseMbid": RELEASE_2_MBID,
        "title": "In Rainbows (CD)",
        "status": "Official",
        "date": "2007-12-31",
        "country": "GB",
        "trackCount": 10,
        "comment": "CD edition",
    }
    monkeypatch.setattr(
        mb.mb_db,
        "album_detail",
        lambda _dsn, _mbid: {
            "entityType": "release-group",
            "releaseGroupMbid": RG_MBID,
            "title": "In Rainbows",
            "artistName": "Radiohead",
            "artistMbid": ARTIST_MBID,
            "artists": [{"artistMbid": ARTIST_MBID, "name": "Radiohead", "joinPhrase": ""}],
            "primaryType": "Album",
            "secondaryTypes": [],
            "firstReleaseDate": "2007-10-10",
            "comment": None,
            "tags": [{"name": "alternative rock", "count": 25}],
            "representativeRelease": rep_release,
            "releases": [rep_release, second_edition],
            "tracks": [
                {
                    "recordingMbid": REC_MBID,
                    "title": "Reckoner",
                    "artistName": "Radiohead",
                    "artistMbid": ARTIST_MBID,
                    "durationMs": 290213,
                    "discNumber": 1,
                    "position": 7,
                    "trackNumber": "7",
                }
            ],
            "coverReleaseMbid": RELEASE_MBID,
            "coverReleaseGroupMbid": RG_MBID,
        },
    )

    res = client.get(f"/api/catalog/albums/{RG_MBID}")
    assert res.status_code == 200
    body = res.json()
    assert body["entityType"] == "release-group"
    assert body["releaseGroupMbid"] == RG_MBID
    assert body["representativeRelease"]["releaseMbid"] == RELEASE_MBID
    assert [r["releaseMbid"] for r in body["releases"]] == [RELEASE_MBID, RELEASE_2_MBID]
    assert body["tracks"][0]["recordingMbid"] == REC_MBID
    assert body["tracks"][0]["position"] == 7
    assert body["source"] == "local_db"


def test_cover_target_endpoint_handles_valid_types_and_rejects_invalid_entity_type(client, monkeypatch) -> None:
    _enable_local_db(monkeypatch)
    monkeypatch.setattr(
        mb.mb_db,
        "cover_target",
        lambda _dsn, entity_type, mbid: {
            "releaseMbid": RELEASE_MBID if entity_type != "release-group" else RELEASE_2_MBID,
            "releaseGroupMbid": mbid if entity_type == "release-group" else RG_MBID,
        },
    )

    for entity_type, target_mbid, expected_rel, expected_rg in (
        ("recording", REC_MBID, RELEASE_MBID, RG_MBID),
        ("artist", ARTIST_MBID, RELEASE_MBID, RG_MBID),
        ("release-group", RG_MBID, RELEASE_2_MBID, RG_MBID),
    ):
        res = client.get(f"/api/catalog/covers/{entity_type}/{target_mbid.upper()}")
        assert res.status_code == 200
        assert res.json() == {"releaseMbid": expected_rel, "releaseGroupMbid": expected_rg}

    bad_type = client.get(f"/api/catalog/covers/album/{RG_MBID}")
    assert bad_type.status_code == 400
    assert bad_type.json()["code"] == "INVALID_ENTITY_TYPE"


@pytest.mark.parametrize(
    "path",
    [
        "/api/catalog/recordings/not-a-uuid",
        f"/api/catalog/recordings/{REC_MBID.replace('-', '')}",
        "/api/catalog/recordings/not-a-uuid/summary",
        "/api/catalog/artists/invalid-mbid",
        "/api/catalog/artists/invalid-mbid/summary",
        "/api/catalog/albums/1234",
        "/api/catalog/covers/recording/bad-mbid",
    ],
)
def test_detail_summary_and_cover_endpoints_reject_invalid_mbid_with_400(client, path: str) -> None:
    res = client.get(path)
    assert res.status_code == 400
    assert res.json()["code"] == "INVALID_MBID"


@pytest.mark.parametrize(
    ("path", "db_fn_name"),
    [
        (f"/api/catalog/recordings/{REC_MBID}", "recording_detail"),
        (f"/api/catalog/recordings/{REC_MBID}/summary", "recording_summary"),
        (f"/api/catalog/artists/{ARTIST_MBID}", "artist_detail"),
        (f"/api/catalog/artists/{ARTIST_MBID}/summary", "artist_summary"),
        (f"/api/catalog/albums/{RG_MBID}", "album_detail"),
    ],
)
def test_detail_and_summary_endpoints_return_404_not_found_when_entity_missing(
    client, monkeypatch, path: str, db_fn_name: str
) -> None:
    _enable_local_db(monkeypatch)
    monkeypatch.setattr(mb.mb_db, db_fn_name, lambda _dsn, _mbid: None)

    res = client.get(path)
    assert res.status_code == 404
    assert res.json()["code"] == "NOT_FOUND"
