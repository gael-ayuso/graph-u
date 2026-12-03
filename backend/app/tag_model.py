"""Offline, versioned recording-tag TF-IDF model; no catalogue writes."""
from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import math
import os
import shutil
import sqlite3
import tempfile
import unicodedata
import uuid
from bisect import bisect_left
from contextlib import closing
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path

import numpy as np
from scipy import sparse

FORMAT_VERSION = 1


class TagModelError(RuntimeError):
    """An active model exists but cannot be safely loaded."""


def _normalize(value):
    return " ".join(unicodedata.normalize("NFKC", str(value)).casefold().split()) if value is not None else ""


def _json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_from_records(records, output_dir, *, dataset_version, shard_rows=10000):
    """Build a snapshot from (MBID, iterable of tags); publish only after success.

    Staging is disk-backed. Duplicate MBID/tag pairs count once. Empty records are
    intentionally absent from the model. The iterable may stream in any order.
    """
    if not dataset_version or shard_rows < 1:
        raise ValueError("dataset_version and positive shard_rows are required")
    output = Path(output_dir)
    versions = output / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    version = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ-") + uuid.uuid4().hex[:12]
    work = Path(tempfile.mkdtemp(prefix=".building-", dir=versions))
    final = versions / version
    index = None
    try:
        stage = sqlite3.connect(work / "staging.sqlite")
        try:
            stage.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; CREATE TABLE terms (mbid TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY (mbid, tag)) WITHOUT ROWID;")
            pending = []
            for mbid, tags in records:
                key = str(mbid)
                if not key:
                    raise ValueError("empty MBID")
                for tag in tags:
                    cleaned = _normalize(tag)
                    if cleaned:
                        pending.append((key, cleaned))
                    if len(pending) >= 10000:
                        stage.executemany("INSERT OR IGNORE INTO terms VALUES (?, ?)", pending)
                        pending.clear()
            stage.executemany("INSERT OR IGNORE INTO terms VALUES (?, ?)", pending)
            stage.commit()
            count = stage.execute("SELECT COUNT(DISTINCT mbid) FROM terms").fetchone()[0]
            if not count:
                raise ValueError("no recordings with usable tags")
            words = list(stage.execute("SELECT tag, COUNT(*) FROM terms GROUP BY tag ORDER BY tag"))
            vocab = [word for word, _ in words]
            ids = {word: i for i, word in enumerate(vocab)}
            idf = np.array([math.log((1 + count) / (1 + df)) + 1 for _, df in words], dtype=np.float64)
            _json(work / "vocabulary.json", vocab)
            index = sqlite3.connect(work / "index.sqlite")
            index.execute("CREATE TABLE rows (mbid TEXT PRIMARY KEY, row_number INTEGER UNIQUE NOT NULL, shard INTEGER NOT NULL, offset INTEGER NOT NULL) WITHOUT ROWID")
            index.execute("CREATE INDEX rows_shard ON rows (shard, offset)")
            shards = []
            batch = []
            current = None
            tags = []
            row_number = 0

            def flush():
                nonlocal row_number
                if not batch:
                    return
                indptr, indices, data = [0], [], []
                shard_no = len(shards)
                mappings = []
                for offset, (mbid, row_tags) in enumerate(batch):
                    cols = sorted(ids[tag] for tag in row_tags)
                    weights = idf[cols]
                    weights = weights / np.linalg.norm(weights)
                    indices.extend(cols)
                    data.extend(weights.tolist())
                    indptr.append(len(indices))
                    mappings.append((mbid, row_number + offset, shard_no, offset))
                matrix = sparse.csr_matrix((np.asarray(data, dtype=np.float64), np.asarray(indices, dtype=np.int32), np.asarray(indptr, dtype=np.int32)), shape=(len(batch), len(vocab)))
                name = f"shard-{shard_no:06d}.npz"
                sparse.save_npz(work / name, matrix, compressed=True)
                shards.append({"file": name, "rows": len(batch), "sha256": _sha256(work / name)})
                index.executemany("INSERT INTO rows VALUES (?, ?, ?, ?)", mappings)
                row_number += len(batch)
                batch.clear()

            for mbid, tag in stage.execute("SELECT mbid, tag FROM terms ORDER BY mbid, tag"):
                if current is not None and mbid != current:
                    batch.append((current, tags))
                    if len(batch) >= shard_rows:
                        flush()
                    tags = []
                current = mbid
                tags.append(tag)
            if current is not None:
                batch.append((current, tags))
            flush()
            index.commit()
        finally:
            if index is not None:
                index.close()
            stage.close()
        (work / "staging.sqlite").unlink()
        metadata = {"format_version": FORMAT_VERSION, "version": version, "dataset_version": str(dataset_version), "created_at": datetime.now(timezone.utc).isoformat(), "recordings": count, "tags": len(vocab), "shard_rows": shard_rows, "shards": shards, "weighting": "binary-tf; smooth-idf=log((1+n)/(1+df))+1; l2", "normalization": "NFKC, casefold, collapse whitespace", "source": "recording tags only", "vocabulary_sha256": _sha256(work / "vocabulary.json"), "index_sha256": _sha256(work / "index.sqlite")}
        _json(work / "metadata.json", metadata)
        os.replace(work, final)
        # The pointer is a single atomic replacement on the same filesystem.
        pointer = output / (".active-" + uuid.uuid4().hex + ".tmp")
        try:
            _json(pointer, {"version": version})
            os.replace(pointer, output / "active.json")
        finally:
            pointer.unlink(missing_ok=True)
        return version
    finally:
        if work.exists():
            shutil.rmtree(work)


def _open_index(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


class TagModel:
    def __init__(self, path, metadata, vocabulary):
        self.path, self.metadata, self.vocabulary = path, metadata, vocabulary
        self.version = metadata["version"]

    def _locate(self, mbid):
        with closing(_open_index(self.path / "index.sqlite")) as db:
            return db.execute("SELECT shard, offset FROM rows WHERE mbid = ?", (str(mbid),)).fetchone()

    def _shard(self, number):
        try:
            entry = self.metadata["shards"][number]
            path = self.path / entry["file"]
            if _sha256(path) != entry["sha256"]:
                raise TagModelError("model shard checksum mismatch")
            matrix = sparse.load_npz(path).tocsr()
            if matrix.shape != (entry["rows"], len(self.vocabulary)):
                raise TagModelError("model shard shape mismatch")
            return matrix
        except (OSError, ValueError, KeyError, IndexError) as exc:
            raise TagModelError("invalid model shard") from exc

    def _row(self, mbid):
        if sparse.issparse(mbid):
            return mbid
        loc = self._locate(mbid)
        return None if loc is None else self._shard(loc[0]).getrow(loc[1])

    def has_vector(self, mbid):
        """Distinguish an absent vector from a vector with no similar candidates."""
        return sparse.issparse(mbid) or self._locate(mbid) is not None

    @cached_property
    def idf(self):
        # Each column occurs at most once per document in the published CSR.
        counts = np.zeros(len(self.vocabulary), dtype=np.int64)
        for number in range(len(self.metadata["shards"])):
            counts += np.bincount(self._shard(number).indices, minlength=len(counts))
        return np.log((1 + self.metadata["recordings"]) / (1 + counts)) + 1

    def project_tags(self, tags):
        """Project catalog tags into the same space as the recording corpus."""
        columns = set()
        for tag in tags:
            term = _normalize(tag)
            index = bisect_left(self.vocabulary, term)
            if index < len(self.vocabulary) and self.vocabulary[index] == term:
                columns.add(index)
        if not columns:
            return None
        indices = sorted(columns)
        weights = self.idf[indices]
        return sparse.csr_matrix((weights / np.linalg.norm(weights), indices, [0, len(indices)]),
                                 shape=(1, len(self.vocabulary)))

    def similarity(self, first, second):
        """Cosine for two recordings, or zero if either has no vector."""
        a, b = self._row(first), self._row(second)
        # Use the same sparse dot-product operation as similar(), including its
        # accumulation order, so published scores and ranking use one basis.
        return 0.0 if a is None or b is None else float((b @ a.T)[0, 0])

    def shared_tags(self, first, second, *, limit=20):
        if limit <= 0:
            return []
        a, b = self._row(first), self._row(second)
        if a is None or b is None:
            return []
        return [self.vocabulary[i] for i in sorted(set(a.indices) & set(b.indices))[:limit]]

    def similar(self, mbid, limit, *, exclude_mbids=()):
        if limit <= 0:
            return []
        seed = self._row(mbid)
        if seed is None:
            return []
        excluded = {str(item) for item in exclude_mbids}
        if isinstance(mbid, str):
            excluded.add(mbid)
        # Keep at most limit candidates; ties prefer lexicographically smaller MBID.
        candidates = []
        with closing(_open_index(self.path / "index.sqlite")) as db:
            for number, entry in enumerate(self.metadata["shards"]):
                scores = (self._shard(number) @ seed.T).tocoo()
                if not scores.nnz:
                    continue
                mapping = dict(db.execute("SELECT offset, mbid FROM rows WHERE shard = ?", (number,)))
                for offset, score in zip(scores.row, scores.data):
                    candidate = mapping[int(offset)]
                    if candidate not in excluded and score > 0:
                        # Sorting a bounded list is robust for string tie-breaking.
                        candidates.append((candidate, float(score)))
                candidates.sort(key=lambda pair: (-pair[1], pair[0]))
                del candidates[limit:]
        return candidates


def load_tag_model(model_dir):
    """Return None when unpublished; raise TagModelError for a corrupt publication."""
    root = Path(model_dir)
    pointer = root / "active.json"
    if not pointer.exists():
        return None
    try:
        version = json.loads(pointer.read_text(encoding="utf-8"))["version"]
        if not isinstance(version, str) or not version or Path(version).name != version or version in (".", ".."):
            raise ValueError("invalid version")
        path = root / "versions" / version
        metadata = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        if metadata["format_version"] != FORMAT_VERSION or metadata["version"] != version:
            raise ValueError("incompatible model")
        if _sha256(path / "vocabulary.json") != metadata["vocabulary_sha256"] or _sha256(path / "index.sqlite") != metadata["index_sha256"]:
            raise ValueError("model checksum mismatch")
        vocabulary = json.loads((path / "vocabulary.json").read_text(encoding="utf-8"))
        if len(vocabulary) != metadata["tags"]:
            raise ValueError("vocabulary size mismatch")
        if sum(shard["rows"] for shard in metadata["shards"]) != metadata["recordings"]:
            raise ValueError("row count mismatch")
        for shard in metadata["shards"]:
            name = shard["file"]
            if Path(name).name != name or not (path / name).is_file():
                raise ValueError("missing or invalid shard")
        return TagModel(path, metadata, vocabulary)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise TagModelError("invalid active tag model") from exc


def _catalog_records(conn, batch_size):
    # Named server cursor + bounded fetch: avoid materializing the join client-side.
    with conn.cursor(name="graphu_tag_model") as cur:
        cur.execute("SELECT r.gid, t.name FROM musicbrainz.recording_tag rt JOIN musicbrainz.recording r ON r.id = rt.recording JOIN musicbrainz.tag t ON t.id = rt.tag WHERE rt.count > 0")
        while rows := cur.fetchmany(batch_size):
            for gid, tag in rows:
                yield str(gid), (tag,)


COVERAGE_QUERIES = {
    "recordings_total": "SELECT count(*) FROM musicbrainz.recording",
    "recording_tag_rows": "SELECT count(*) FROM musicbrainz.recording_tag",
    "recordings_with_usable_own_tag": "SELECT count(DISTINCT rt.recording) FROM musicbrainz.recording_tag rt JOIN musicbrainz.tag t ON t.id = rt.tag WHERE rt.count > 0 AND t.name IS NOT NULL AND btrim(t.name, E' \\t\\n\\r\\f' || chr(11)) <> ''",
    "recording_tag_rows_blank_name": "SELECT count(*) FROM musicbrainz.recording_tag rt JOIN musicbrainz.tag t ON t.id = rt.tag WHERE t.name IS NULL OR btrim(t.name, E' \\t\\n\\r\\f' || chr(11)) = ''",
    "artists_with_usable_tag": "SELECT count(DISTINCT at.artist) FROM musicbrainz.artist_tag at JOIN musicbrainz.tag t ON t.id = at.tag WHERE at.count > 0 AND t.name IS NOT NULL AND btrim(t.name, E' \\t\\n\\r\\f' || chr(11)) <> ''",
    "release_groups_with_usable_tag": "SELECT count(DISTINCT rgt.release_group) FROM musicbrainz.release_group_tag rgt JOIN musicbrainz.tag t ON t.id = rgt.tag WHERE rgt.count > 0 AND t.name IS NOT NULL AND btrim(t.name, E' \\t\\n\\r\\f' || chr(11)) <> ''",
}


def main():
    parser = argparse.ArgumentParser(description="Prepare a recording-tag TF-IDF snapshot")
    parser.add_argument("command", choices=["build", "coverage"])
    parser.add_argument("--output", help="model output directory (required for build)")
    parser.add_argument("--dataset-version", required=True, help="MusicBrainz dump/replication identifier")
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument("--shard-rows", type=int, default=10000)
    parser.add_argument("--statement-timeout-ms", type=int, default=60000, help="per coverage query; 0 disables timeout")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("batch-size must be positive")
    if args.command == "build" and not args.output:
        parser.error("--output is required for build")
    if args.statement_timeout_ms < 0:
        parser.error("statement-timeout-ms cannot be negative")
    import psycopg
    from .config import get_settings
    settings = get_settings()
    if not settings.musicbrainz_database_url:
        parser.error("MUSICBRAINZ_DATABASE_URL is not configured")
    with psycopg.connect(settings.musicbrainz_database_url, connect_timeout=settings.db_connect_timeout_seconds, options="-c default_transaction_read_only=on") as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if args.command == "coverage":
                cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(args.statement_timeout_ms),))
                cur.execute("SET LOCAL max_parallel_workers_per_gather = 0")
                cur.execute("SET LOCAL work_mem = '4MB'")
                cur.execute("SELECT now(), current_database(), txid_current_snapshot()::text")
                captured_at, database, snapshot = cur.fetchone()
                report = {"dataset_version": args.dataset_version, "captured_at": captured_at.isoformat(), "database": database, "snapshot": snapshot, "counts": {}, "queries": COVERAGE_QUERIES}
                for name, query in COVERAGE_QUERIES.items():
                    cur.execute(query)
                    report["counts"][name] = cur.fetchone()[0]
                report["counts"]["recordings_without_usable_own_tag"] = report["counts"]["recordings_total"] - report["counts"]["recordings_with_usable_own_tag"]
            else:
                version = build_from_records(_catalog_records(conn, args.batch_size), args.output, dataset_version=args.dataset_version, shard_rows=args.shard_rows)
    print(json.dumps(report if args.command == "coverage" else {"version": version, "output": args.output}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
