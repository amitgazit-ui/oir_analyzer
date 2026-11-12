"""Import speed paths: one open Bio-Formats handle, one pass for all channels.

Bio-Formats itself is replaced by small fakes that mimic aicsimageio's
behaviour (a closed BioFile re-opens the recording for every chunk read).
"""
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import dask.array as da
import numpy as np

from oir_pipeline import ingest
from oir_pipeline.config import PipelineConfig
from oir_pipeline.integrity import FRAME_STATS_KEY, _exact_pair_indices_movie, _frame_stats
from oir_pipeline.zarr_compat import zarr


def make_movie(frames=45, channels=2, height=24, width=20):
    rng = np.random.default_rng(3)
    movie = rng.integers(0, 4000, (frames, channels, 1, height, width), dtype=np.uint16)
    movie[10, :] = movie[11, :]  # one exact duplicate even/odd pair
    return movie  # T C Z Y X


class Counter:
    opens = 0
    biofile_opens = 0
    memoize = []


def fake_modules(movie, biofile_fails=False):
    frames, channels, z_planes, _height, _width = movie.shape

    class FakeBioFile:
        def __init__(self, path, series=0, meta=True, memoize=0):
            Counter.memoize.append(memoize)
            if biofile_fails:
                raise RuntimeError("no handle")
            Counter.biofile_opens += 1
            self.core_meta = SimpleNamespace(shape=movie.shape + (1,))

        def to_dask(self):
            return da.from_array(movie, chunks=(1, 1, 1) + movie.shape[3:])

        def close(self):
            pass

    class FakeReader:
        @staticmethod
        def bioformats_version():
            return "fake"

    def per_frame_reopen(block):
        if block.size:  # dask probes with empty arrays to infer the output type
            Counter.opens += 1  # aicsimageio: closed file is opened for every chunk
        return block

    class FakeImage:
        current_scene_index = 0

        def __init__(self, path, reader=None, memoize=0):
            Counter.memoize.append(memoize)
            self.dims = SimpleNamespace(C=channels, Z=z_planes)
            planes = [
                SimpleNamespace(the_c=c, the_z=0, the_t=t, delta_t=t * 250.0,
                                delta_t_unit=SimpleNamespace(value="ms"))
                for t in range(frames) for c in range(channels)
            ]
            self.metadata = SimpleNamespace(images=[SimpleNamespace(pixels=SimpleNamespace(planes=planes))])
            self.physical_pixel_sizes = SimpleNamespace(X=0.3, Y=0.3)

        def get_image_dask_data(self, order, C, Z):
            data = da.from_array(movie[:, C, Z], chunks=(1,) + movie.shape[3:])
            return data.map_blocks(per_frame_reopen, dtype=movie.dtype)

    aics = types.ModuleType("aicsimageio")
    aics.AICSImage = FakeImage
    readers = types.ModuleType("aicsimageio.readers")
    bf = types.ModuleType("aicsimageio.readers.bioformats_reader")
    bf.BioformatsReader = FakeReader
    bf.BioFile = FakeBioFile
    return {"aicsimageio": aics, "aicsimageio.readers": readers,
            "aicsimageio.readers.bioformats_reader": bf}


class IngestSpeedTests(unittest.TestCase):
    def run_ingest(self, movie, channels, biofile_fails=False):
        Counter.opens = Counter.biofile_opens = 0
        Counter.memoize = []
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "rec.oir"
        source.write_bytes(b"\x00binary<roi:ROI nothing here")
        config = PipelineConfig(root=directory, data_roots=(directory,), java_home=directory)
        with ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, fake_modules(movie, biofile_fails)))
            stack.enter_context(patch.object(ingest, "configure_bioformats", lambda _config: None))
            stack.enter_context(patch.object(ingest, "_INGEST_BLOCK", 8))
            result = ingest.ingest_channels(
                source, {c: directory / f"c{c}.zarr" for c in channels}, config)
        return directory, result

    def assert_store_matches(self, store, expected):
        root = zarr.open_group(str(store), mode="r")
        np.testing.assert_array_equal(root["raw"][:], expected)
        as_float = expected.astype(np.float64)
        mean = as_float.mean(axis=0).astype(np.float32)
        np.testing.assert_allclose(root["mean_raw"][:], mean, rtol=1e-6)
        np.testing.assert_allclose(root["std_raw"][:], as_float.std(axis=0), rtol=1e-4, atol=1e-3)
        cached = root["raw"].attrs[FRAME_STATS_KEY]
        means, stds = _frame_stats(root["raw"])
        self.assertEqual(cached["means"], means.tolist())
        self.assertEqual(cached["stds"], stds.tolist())
        self.assertEqual(cached["pair_indices"], _exact_pair_indices_movie(root["raw"]))
        self.assertIn(10, cached["pair_indices"])

    def test_both_channels_from_one_open_handle(self):
        movie = make_movie()
        directory, result = self.run_ingest(movie, [0, 1])
        self.assertEqual(Counter.biofile_opens, 1)
        self.assertTrue(Counter.memoize and all(value > 0 for value in Counter.memoize),
                        "every Bio-Formats open must use the memo cache")
        self.assertEqual(Counter.opens, 0, "per-frame re-open path must not be used")
        for channel in (0, 1):
            self.assert_store_matches(directory / f"c{channel}.zarr", movie[:, channel, 0])
            self.assertEqual(result[channel]["channel"], channel)
            self.assertEqual(result[channel]["frames"], movie.shape[0])
            self.assertAlmostEqual(result[channel]["timestamps_s"][4], 1.0)

    def test_fallback_path_gives_identical_cache(self):
        movie = make_movie()
        directory, _result = self.run_ingest(movie, [1], biofile_fails=True)
        self.assertEqual(Counter.opens, movie.shape[0])
        self.assert_store_matches(directory / "c1.zarr", movie[:, 1, 0])

    def test_channel_list_can_depend_on_channel_count(self):
        movie = make_movie(channels=1)
        seen = []

        def paths(count):
            seen.append(count)
            return {0: Path(tempfile.mkdtemp()) / "only.zarr"}

        Counter.opens = Counter.biofile_opens = 0
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "rec.oir"
        source.write_bytes(b"")
        config = PipelineConfig(root=directory, data_roots=(directory,), java_home=directory)
        with patch.dict(sys.modules, fake_modules(movie)), \
                patch.object(ingest, "configure_bioformats", lambda _config: None):
            result = ingest.ingest_channels(source, paths, config)
        self.assertEqual(seen, [1])
        self.assertEqual(list(result), [0])


class MetadataScanTests(unittest.TestCase):
    def test_single_scan_matches_individual_parsers(self):
        roi = ('<roi:ROI xsi:type="roi:AnalysisROI" id="4" name="Cell µ" objectId="o1">'
               '<marker:coordinates height="10" width="12" x="3" y="40"/></roi:ROI>')
        stim = ('<roi:ROI xsi:type="roi:LSMStimulationROI" id="2" name="Spot">'
                '<marker:coordinates height="6" width="6" x="-1" y="9"/></roi:ROI>')
        schedule = ('<fvCommonparam:synchronizedAcquisitionParamList '
                    'xsi:type="fvCommonparam:StimulationSynchronizedAcquisitionParam">'
                    '<commonparam:frame>7</commonparam:frame>\xff'
                    '<fvCommonparam:stimulationFrameCount>3</fvCommonparam:stimulationFrameCount>'
                    '</fvCommonparam:synchronizedAcquisitionParamList>')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rec.oir"
            path.write_bytes(b"\x00\xfe" * 500 + (roi + stim + schedule).encode("latin1") + b"\x01" * 50)
            parsed = ingest.parse_recording_metadata(path)
            self.assertEqual(parsed["embedded_rois"], ingest.parse_embedded_rois(path))
            self.assertEqual(parsed["embedded_rois"][0]["name"], "Cell µ")
            self.assertEqual(parsed["embedded_rois"][0]["geometry"]["center"], [9.0, 45.0])
            self.assertEqual(parsed["stimulation_regions"][0]["label"], "Spot")
            self.assertEqual(parsed["schedule"], {"start_frame": 7, "frame_count": 3})
            empty = Path(directory) / "empty.oir"
            empty.write_bytes(b"")
            self.assertEqual(ingest.parse_recording_metadata(empty),
                             {"embedded_rois": [], "stimulation_regions": [], "schedule": None})


if __name__ == "__main__":
    unittest.main()
