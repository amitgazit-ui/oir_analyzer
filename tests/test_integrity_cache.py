import tempfile
import unittest
from pathlib import Path

import numpy as np

from oir_pipeline import integrity
from oir_pipeline.integrity import FRAME_STATS_KEY, movie_integrity_report
from oir_pipeline.zarr_compat import zarr


class IntegrityCacheTests(unittest.TestCase):
    def make_store(self, directory, movie):
        path = Path(directory) / "movie.zarr"
        zarr.open_group(str(path), mode="w").create_dataset("raw", data=movie, chunks=(1,) + movie.shape[1:])
        return path

    def test_cached_report_matches_full_scan_and_skips_reread(self):
        rng = np.random.default_rng(5)
        movie = rng.integers(0, 1000, (40, 16, 16), dtype=np.uint16)
        movie[1::2] = movie[0::2]  # systematic pairwise duplication -> warning
        with tempfile.TemporaryDirectory() as directory:
            path = self.make_store(directory, movie)
            first = movie_integrity_report(path)
            self.assertTrue(first["suspicious"])
            self.assertIn(FRAME_STATS_KEY, zarr.open_group(str(path), mode="r")["raw"].attrs)
            original = integrity.FrameStatsAccumulator.add
            integrity.FrameStatsAccumulator.add = lambda *_: self.fail("cached report re-read frames")
            try:
                second = movie_integrity_report(path)
            finally:
                integrity.FrameStatsAccumulator.add = original
            self.assertEqual(first, second)

    def test_recreated_movie_discards_old_statistics(self):
        rng = np.random.default_rng(6)
        with tempfile.TemporaryDirectory() as directory:
            duplicated = rng.integers(0, 1000, (40, 8, 8), dtype=np.uint16)
            duplicated[1::2] = duplicated[0::2]
            path = self.make_store(directory, duplicated)
            self.assertTrue(movie_integrity_report(path)["suspicious"])
            self.make_store(directory, rng.integers(0, 1000, (40, 8, 8), dtype=np.uint16))
            self.assertFalse(movie_integrity_report(path)["suspicious"])


if __name__ == "__main__":
    unittest.main()
