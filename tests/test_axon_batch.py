import tempfile
import unittest
from pathlib import Path

import numpy as np

from oir_pipeline.geometry import shifted_mask
from oir_pipeline.traces import _shifted_coordinates, measure_axon_traces, measure_trace
from oir_pipeline.zarr_compat import zarr


class AxonBatchTests(unittest.TestCase):
    def test_sparse_shifts_match_original_including_edges(self):
        rng = np.random.default_rng(10)
        mask = rng.random((19, 23)) > 0.7
        for shift in [(0, 0), (0.5, -0.5), (-1.5, 2.5), (30, -30),
                      *rng.uniform(-4, 4, (50, 2))]:
            result = np.zeros_like(mask)
            result[_shifted_coordinates(np.nonzero(mask), mask.shape, shift)] = True
            np.testing.assert_array_equal(result, shifted_mask(mask, shift))

    def test_batch_matches_original_fluorescence(self):
        rng = np.random.default_rng(12)
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'movie.zarr')
            root = zarr.open_group(path, mode='w')
            movie = rng.uniform(10, 100, (20, 32, 32)).astype(np.float32)
            movie[4, 0, 0] = np.nan
            root.create_dataset('raw', data=movie)
            root.create_dataset('mean_raw', data=np.nanmean(movie, axis=0))
            geometries = [dict(type='ellipse', center=[x, x], radii=[2, 2])
                          for x in [1, 15, 29]]
            background = dict(type='ellipse', center=[5, 25], radii=[3, 3])
            shifts = rng.uniform(-2, 2, (20, 2)).tolist()
            time = np.arange(20).tolist()
            batch = measure_axon_traces(path, geometries, background, time, 1, shifts, (0, 4))
            for geometry, actual in zip(geometries, batch):
                expected = measure_trace(path, geometry, background, time, 1,
                                         shifts, geometries, (0, 4))
                for key in ['raw', 'manual_background', 'corrected', 'dff', 'f0', 'area_px']:
                    np.testing.assert_allclose(actual[key], expected[key], equal_nan=True)


if __name__ == '__main__':
    unittest.main()
