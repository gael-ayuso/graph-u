"""Contract tests for the recording-tag model using only small, local fixtures."""

import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tag_model import TagModelError, build_from_records, load_tag_model


SEED = "00000000-0000-0000-0000-000000000001"
CLOSE = "00000000-0000-0000-0000-000000000002"
PARTIAL = "00000000-0000-0000-0000-000000000003"
UNRELATED = "00000000-0000-0000-0000-000000000004"
EMPTY = "00000000-0000-0000-0000-000000000005"
UNKNOWN = "00000000-0000-0000-0000-000000000099"

# Deliberately out of MBID order: IDs must stay attached to their own vectors.
RECORDS = [
    (PARTIAL, ["rock"]),
    (EMPTY, []),
    (UNRELATED, ["electronic"]),
    (SEED, ["  ROCK ", "Jazz", "rock"]),
    (CLOSE, ["ｒｏｃｋ", "  JAZZ  "]),
]


class TagModelContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def build(self, path, records=RECORDS, **kwargs):
        return build_from_records(
            records, path, dataset_version="fixture-v1", **kwargs
        )

    def test_missing_publication_returns_none(self):
        self.assertIsNone(load_tag_model(self.root / "not-created"))
        self.assertIsNone(load_tag_model(self.root))

    def test_alignment_normalization_tfidf_ranking_and_limits(self):
        version = self.build(self.root, shard_rows=2)
        model = load_tag_model(self.root)
        self.assertIsNotNone(model)
        self.assertEqual(model.version, version)

        results = model.similar(SEED, 10)
        self.assertEqual([mbid for mbid, _ in results], [CLOSE, PARTIAL])
        self.assertAlmostEqual(results[0][1], 1.0, places=6)
        # Four nonempty documents: rock occurs in three, jazz in two.
        rock_idf = math.log(5 / 4) + 1
        jazz_idf = math.log(5 / 3) + 1
        expected = rock_idf / math.sqrt(rock_idf**2 + jazz_idf**2)
        self.assertAlmostEqual(results[1][1], expected, places=6)
        self.assertEqual(model.similar(SEED, 1), results[:1])
        self.assertEqual([mbid for mbid, _ in model.similar(SEED, 10, exclude_mbids=[CLOSE])], [PARTIAL])
        self.assertEqual({mbid for mbid, _ in model.similar(PARTIAL, 10)}, {SEED, CLOSE})
        self.assertEqual(model.similar(UNRELATED, 10), [])
        self.assertEqual(model.similar(EMPTY, 10), [])
        self.assertEqual(model.similar(UNKNOWN, 10), [])
        self.assertEqual(set(model.shared_tags(SEED, CLOSE, limit=10)), {"rock", "jazz"})
        self.assertEqual(set(model.shared_tags(SEED, UNRELATED, limit=10)), set())

    def test_reproducible_results_across_shard_sizes(self):
        first_dir, second_dir = self.root / "first", self.root / "second"
        self.build(first_dir, shard_rows=1)
        self.build(second_dir, shard_rows=3)
        first, second = load_tag_model(first_dir), load_tag_model(second_dir)
        for mbid, _ in RECORDS:
            with self.subTest(mbid=mbid):
                first_results = first.similar(mbid, 10)
                second_results = second.similar(mbid, 10)
                self.assertEqual([row[0] for row in first_results], [row[0] for row in second_results])
                for (_, a), (_, b) in zip(first_results, second_results):
                    self.assertAlmostEqual(a, b, places=7)

    def test_interrupted_build_preserves_active_publication(self):
        version = self.build(self.root, shard_rows=2)
        before = load_tag_model(self.root).similar(SEED, 10)

        def interrupted_records():
            yield (SEED, ["different"])
            raise RuntimeError("simulated interrupted input")

        with self.assertRaisesRegex(RuntimeError, "simulated interrupted input"):
            build_from_records(interrupted_records(), self.root, dataset_version="fixture-v2", shard_rows=1)

        active = load_tag_model(self.root)
        self.assertIsNotNone(active)
        self.assertEqual(active.version, version)
        self.assertEqual(active.similar(SEED, 10), before)

    def test_corrupted_shard_raises_when_used(self):
        version = self.build(self.root, shard_rows=2)
        model = load_tag_model(self.root)
        # Corrupt the second shard, so the query must validate more than its seed.
        shard = self.root / "versions" / version / model.metadata["shards"][-1]["file"]
        shard.write_bytes(b"corrupt shard")

        with self.assertRaises(TagModelError):
            model.similar(SEED, 10)

    def test_failed_active_pointer_replace_preserves_previous_version(self):
        version = self.build(self.root, shard_rows=2)
        before = load_tag_model(self.root).similar(SEED, 10)
        replace = os.replace
        pointer_replace_attempted = False

        def fail_pointer_replace(src, dst):
            nonlocal pointer_replace_attempted
            if Path(dst) == self.root / "active.json":
                pointer_replace_attempted = True
                raise OSError("simulated pointer replacement failure")
            return replace(src, dst)

        with patch("app.tag_model.os.replace", side_effect=fail_pointer_replace):
            with self.assertRaisesRegex(OSError, "simulated pointer replacement failure"):
                build_from_records([(SEED, ["different"])], self.root, dataset_version="fixture-v2")

        self.assertTrue(pointer_replace_attempted)
        active = load_tag_model(self.root)
        self.assertIsNotNone(active)
        self.assertEqual(active.version, version)
        self.assertEqual(active.similar(SEED, 10), before)


if __name__ == "__main__":
    unittest.main()
