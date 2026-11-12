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


    def test_multi_roi_single_pass_matches_mask_shift_reference(self):
        """measure_traces must equal the original per-ROI scipy mask-shift method."""
        from skimage import morphology
        from oir_pipeline.geometry import geometry_to_mask, local_ring
        from oir_pipeline.traces import _finite_mean, measure_traces

        rng = np.random.default_rng(21)
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'movie.zarr')
            root = zarr.open_group(path, mode='w')
            movie = rng.uniform(50, 400, (70, 48, 40)).astype(np.float32)
            movie[7, 20, 20] = np.nan
            root.create_dataset('raw', data=movie, chunks=(1, 48, 40))
            root.create_dataset('mean_raw', data=np.nanmean(movie, axis=0))
            geometries = [dict(type='ellipse', center=c, radii=[3, 2], rotation=0)
                          for c in ([10, 12], [20, 20], [23, 22], [1, 46])]
            background = dict(type='ellipse', center=[34, 6], radii=[3, 3], rotation=0)
            shifts = rng.uniform(-3, 3, (70, 2)).tolist()
            time = (np.arange(70) * 0.25).tolist()
            pixel = 0.25
            actual = measure_traces(path, geometries, background, time, pixel, shifts,
                                    geometries, (0, 4))
            shape = movie.shape[1:]
            occupied = np.zeros(shape, bool)
            for g in geometries:
                occupied |= geometry_to_mask(g, shape, pixel)
            glob = ~morphology.dilation(occupied, morphology.disk(max(3, round(2.0 / pixel))))
            reference = np.nanmean(movie, axis=0)
            glob &= reference <= np.percentile(reference[glob], 55)
            bg = geometry_to_mask(background, shape, pixel)
            inner = max(2, round(0.5 / pixel)); outer = max(inner + 2, round(2.0 / pixel))
            for geometry, result in zip(geometries, actual):
                mask = geometry_to_mask(geometry, shape, pixel)
                ring = local_ring(mask, inner, outer) & ~occupied
                expected = {k: [] for k in ('raw', 'manual_background', 'local_background', 'global_background')}
                for index in range(movie.shape[0]):
                    inverse = tuple(-v for v in shifts[index])
                    frame = movie[index]
                    for key, m in (('raw', mask), ('manual_background', bg),
                                   ('local_background', ring), ('global_background', glob)):
                        expected[key].append(_finite_mean(frame[shifted_mask(m, inverse)]))
                local = np.asarray(expected['local_background'])
                expected['local_background'] = np.where(np.isfinite(local), local,
                                                        expected['global_background'])
                for key, values in expected.items():
                    np.testing.assert_array_equal(result[key], values, err_msg=key)
                self.assertEqual(result['area_px'], int(mask.sum()))


if __name__ == '__main__':
    unittest.main()
