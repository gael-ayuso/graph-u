"""Read-only history and a controlled comparison of GraphU recommenders."""

import argparse
import asyncio
import json
import math
import os
import platform
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import mean, median
from time import perf_counter
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

import httpx
import psycopg
from psycopg.rows import dict_row

from .auth import INTERNAL_AUTH_HEADER
from .config import get_settings, read_env
from .weighted_recommendations import DEFAULT_WEIGHTS, SIGNALS, dataset_hash

PROTOCOL = "graphu-evaluation-v1"
SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
VARIANTS = {
    "hybrid": ("hybrid", None),
    "tfidf": ("tfidf_cosine", None),
    "pagerank": ("graph_pagerank", None),
    "listens": ("weighted_hybrid", dict(zip(SIGNALS, (0, 0, 1), strict=True))),
    "equal": ("weighted_hybrid", DEFAULT_WEIGHTS),
    "prefer-tags": ("weighted_hybrid", dict(zip(SIGNALS, (0.6, 0.2, 0.2), strict=True))),
    "prefer-graph": ("weighted_hybrid", dict(zip(SIGNALS, (0.2, 0.6, 0.2), strict=True))),
    "prefer-listens": ("weighted_hybrid", dict(zip(SIGNALS, (0.2, 0.2, 0.6), strict=True))),
}


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def postgres_dsn(raw):
    # Prisma's schema parameter is a client option, not a libpq parameter.
    if not raw.startswith(("postgresql://", "postgres://")):
        return raw
    parsed = urlsplit(raw)
    query = urlencode([(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "schema"])
    return urlunsplit(parsed._replace(query=query))


def history(since, until, k):
    dsn = postgres_dsn(read_env("DATABASE_URL"))
    if not dsn:
        raise ValueError("Configura DATABASE_URL para consultar el historial.")
    with psycopg.connect(dsn, connect_timeout=4, row_factory=dict_row) as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        connection.execute("SET LOCAL statement_timeout = '30s'")
        sql = (SQL_DIR / "evaluate_recommendations.sql").read_text(encoding="utf-8")
        groups = connection.execute(sql, {"since": since, "until": until, "k": k}).fetchall()
        favorites = connection.execute("""
            SELECT
                (SELECT count(*) FROM app.user_favorite_recording WHERE "createdAt" >= %s AND "createdAt" < %s)
                    AS recordings,
                (SELECT count(*) FROM app.user_favorite_artist WHERE "createdAt" >= %s AND "createdAt" < %s)
                    AS artists,
                (SELECT count(*) FROM app.user_recording_feedback WHERE value = 'DISLIKE') AS active_dislikes_now
        """, (since, until, since, until)).fetchone()
    for group in groups:
        judged = group["likes_on_impressions"] + group["dislikes_on_impressions"]
        group["approval_among_voted"] = ratio(group["likes_on_impressions"], judged)
        group["vote_coverage"] = ratio(judged, group["impressions"])
        group["request_coverage"] = ratio(group["requests_with_results"], group["requests"] - group["pending"])
    return {"since": since.isoformat(), "until": until.isoformat(), "k": k,
            "groups": groups, "favorites": favorites}


def _uuids(items):
    if not isinstance(items, list):
        raise TypeError("Se esperaba una lista de MBID.")
    return [str(UUID(item)) for item in items]


def load_cases(path):
    manifest = json.loads(path.read_text(encoding="utf-8"))
    cases = []
    names = set()
    for raw in manifest["cases"]:
        name = raw["id"]
        seeds = _uuids(raw["seeds"])
        relevant = set(_uuids(raw.get("relevant", [])))
        irrelevant = set(_uuids(raw.get("irrelevant", [])))
        if not isinstance(name, str) or not name.strip() or name in names or not 1 <= len(seeds) <= 10 or len(seeds) != len(set(seeds)):
            raise ValueError("Cada caso necesita un ID único y de 1 a 10 semillas distintas.")
        if relevant & irrelevant or (relevant | irrelevant) & set(seeds):
            raise ValueError("Los juicios deben ser disjuntos y excluir las semillas.")
        names.add(name)
        cases.append({"id": name, "seeds": seeds, "relevant": sorted(relevant), "irrelevant": sorted(irrelevant)})
    if not cases:
        raise ValueError("El manifiesto necesita al menos un caso.")
    searches = manifest.get("searches", [])
    if not isinstance(searches, list) or any(
        not isinstance(query, dict) or not query or set(query) - {"q", "artist"}
        or any(not isinstance(value, str) or not 2 <= len(value.strip()) <= 150 for value in query.values())
        for query in searches
    ):
        raise ValueError("Las búsquedas necesitan un título o artista de 2 a 150 caracteres.")
    return cases, searches


def result_metrics(payload, case, k):
    rows = payload["recommendations"][:k]
    ids = {row["song"]["id"] for row in rows}
    artists = {row["artistId"] for row in rows}
    relevant = set(case["relevant"])
    judged = ids & relevant | ids & set(case["irrelevant"])
    positive = len(ids & relevant)
    seeds = payload["seedResults"]
    return {
        "results": len(rows), "fill": len(rows) / k,
        "seed_coverage": ratio(sum(bool(seed["recommendationIds"]) for seed in seeds), len(case["seeds"])),
        "seed_status": dict(Counter(seed["status"] for seed in seeds)),
        "distinct_artists": len(artists), "distinct_artist_ratio": ratio(len(artists), len(rows)),
        "artist_ids": sorted(artists), "recording_ids": sorted(ids),
        "judged": len(judged), "judgment_coverage": ratio(len(judged), len(rows)),
        "approval_among_judged": ratio(positive, len(judged)),
        "precision_at_k": positive / k if len(rows) == k and len(judged) == k else None,
        "model": payload.get("modelVersion"), "dataset": payload.get("datasetVersion"),
        "signals": {key: value["status"] for key, value in payload.get("blend", {}).get("signals", {}).items()},
        "effective_weights": payload.get("blend", {}).get("effectiveWeights"),
    }


def timings(samples, threshold):
    durations = sorted(sample["seconds"] for sample in samples)
    return {"samples": len(samples), "successes": sum(sample["ok"] for sample in samples),
            "p50_seconds": median(durations) if durations else None,
            "p95_seconds": durations[math.ceil(len(durations) * 0.95) - 1] if durations else None,
            "successful_under_target": sum(s["ok"] and s["seconds"] < threshold for s in samples),
            "target_seconds": threshold}


def summarize(samples):
    summaries = {}
    for variant in VARIANTS:
        group = [sample for sample in samples if sample["variant"] == variant]
        successful = [sample["metrics"] for sample in group if sample["ok"]]
        summary = timings(group, 5)
        for key in ("fill", "seed_coverage", "distinct_artist_ratio", "precision_at_k"):
            values = [row[key] for row in successful if row[key] is not None]
            summary[key] = mean(values) if values else None
        summary["precision_samples"] = sum(row["precision_at_k"] is not None for row in successful)
        summary["unique_recordings"] = len({item for row in successful for item in row["recording_ids"]})
        summary["unique_artists"] = len({item for row in successful for item in row["artist_ids"]})
        summary["errors"] = dict(Counter(sample["code"] for sample in group if not sample["ok"]))
        summary["signal_states"] = {
            signal: dict(Counter(row["signals"][signal] for row in successful if signal in row["signals"]))
            for signal in SIGNALS if any(signal in row["signals"] for row in successful)
        }
        summaries[variant] = summary
    return summaries


def catalog_snapshot():
    dsn = get_settings().musicbrainz_database_url
    if dsn:
        try:
            with psycopg.connect(dsn, connect_timeout=3, row_factory=dict_row) as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SET LOCAL statement_timeout = '3s'")
                counts = connection.execute("""
                    SELECT current_setting('server_version') AS postgres, row_to_json(r) AS replication,
                           current_database() AS catalog,
                           (SELECT reltuples::bigint FROM pg_class
                            WHERE oid = 'musicbrainz.recording'::regclass) AS estimated_recordings
                    FROM musicbrainz.replication_control r
                """).fetchone()
                return counts
        except psycopg.Error:
            return None
    return None


async def _measure(client, method, path, **kwargs):
    started = perf_counter()
    response = await client.request(method, path, **kwargs)
    sample = {"seconds": round(perf_counter() - started, 6), "http_status": response.status_code,
              "ok": response.is_success}
    if not response.is_success:
        try:
            sample["code"] = response.json().get("code") or f"HTTP_{response.status_code}"
        except (AttributeError, ValueError):
            sample["code"] = f"HTTP_{response.status_code}"
        return sample, None
    return sample, response.json()


async def benchmark(cases, searches, k, repeats):
    # All variants run serially in this isolated CLI process. The serving process
    # keeps its own configuration and the endpoint still performs normal auth.
    from .main import app

    initial_weights = os.environ.get("GRAPHU_WEIGHTED_WEIGHTS")
    token = get_settings().internal_api_token
    headers = {INTERNAL_AUTH_HEADER: token} if token else {}
    samples, search_samples = [], []
    start_snapshot = catalog_snapshot()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                 base_url="http://evaluation.local", headers=headers) as client:
        try:
            for trial in range(repeats):
                for query in searches:
                    sample, payload = await _measure(client, "GET", "/api/music/search", params=query)
                    search_samples.append({**sample, "query": query, "repeat": trial + 1,
                                           "results": len(payload["songs"]) if payload else None})
                for case_index, case in enumerate(cases):
                    order = list(VARIANTS)
                    offset = (trial + case_index) % len(order)
                    for variant in order[offset:] + order[:offset]:
                        strategy, weights = VARIANTS[variant]
                        if weights is not None:
                            os.environ["GRAPHU_WEIGHTED_WEIGHTS"] = json.dumps(weights)
                        print(f"{case['id']} · {variant} · {trial + 1}/{repeats}", file=sys.stderr, flush=True)
                        sample, payload = await _measure(client, "POST", "/api/recommendations",
                                                         json={"seeds": case["seeds"], "strategy": strategy, "limit": k})
                        samples.append({**sample, "variant": variant, "case": case["id"], "repeat": trial + 1,
                                        "metrics": result_metrics(payload, case, k) if payload else None})
        finally:
            if initial_weights is None:
                os.environ.pop("GRAPHU_WEIGHTED_WEIGHTS", None)
            else:
                os.environ["GRAPHU_WEIGHTED_WEIGHTS"] = initial_weights
    return {"conditions": {"concurrency": 1, "repeats": repeats, "k": k, "app": "FastAPI in-process",
                           "warmup": "none; shared process and catalog caches, rotated variant order",
                           "platform": platform.system(), "architecture": platform.machine(),
                           "logical_cpus": os.cpu_count(), "python": platform.python_version(),
                           "catalog_start": start_snapshot, "catalog_end": catalog_snapshot()},
            "manifest": dataset_hash({"cases": cases, "searches": searches}, "evaluation"),
            "case_count": len(cases), "weights": {key: weights for key, (_, weights) in VARIANTS.items()},
            "comparison": summarize(samples), "recommendations": samples,
            "search": {"summary": timings(search_samples, 3), "samples": search_samples}}


def bounded_int(upper):
    def parse(value):
        number = int(value)
        if not 1 <= number <= upper:
            raise argparse.ArgumentTypeError(f"El valor debe estar entre 1 y {upper}.")
        return number
    return parse


def timestamp(value):
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise argparse.ArgumentTypeError("Indica la zona horaria del rango, por ejemplo Z.")
    return date.astimezone(UTC)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--k", type=bounded_int(30), default=10)
    commands = parser.add_subparsers(dest="operation", required=True)
    history_parser = commands.add_parser("history")
    history_parser.add_argument("--since", type=timestamp)
    history_parser.add_argument("--until", type=timestamp)
    bench_parser = commands.add_parser("benchmark")
    bench_parser.add_argument("--manifest", type=Path, required=True)
    bench_parser.add_argument("--repeats", type=bounded_int(20), default=1)
    args = parser.parse_args()
    try:
        if args.operation == "history":
            until = args.until or datetime.now(UTC)
            since = args.since or until - timedelta(days=30)
            if since >= until:
                parser.error("--since debe ser anterior a --until.")
            output = history(since, until, args.k)
        else:
            cases, searches = load_cases(args.manifest)
            output = asyncio.run(benchmark(cases, searches, args.k, args.repeats))
    except psycopg.Error as error:
        parser.exit(1, f"No se pudo consultar PostgreSQL ({type(error).__name__}).\n")
    except (OSError, KeyError, TypeError, ValueError):
        parser.exit(1, "No se pudo leer la configuración o el manifiesto de evaluación.\n")
    print(json.dumps({"protocol": PROTOCOL, **output}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
