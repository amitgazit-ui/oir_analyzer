from __future__ import annotations

import mmap
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np
from numcodecs import Blosc

from .config import PipelineConfig
from .timing import validate_timestamps, verified_timing
from .zarr_compat import zarr


ProgressCallback = Callable[[float, str], None]


def _nearby_lsm_recordings(source: Path) -> list[str]:
    return [path.name for path in _nearby_lsm_paths(source)[:5]]


def _nearby_lsm_paths(source: Path) -> list[Path]:
    if not source.parent.is_dir():
        return []
    exp_match = re.search(r"\bexp\d+\b", source.stem, re.IGNORECASE)
    exp_id = exp_match.group(0).lower() if exp_match else None
    candidates = [
        path
        for path in sorted(source.parent.glob("*.oir"))
        if path != source and "_LSM" in path.stem
    ]
    candidates.sort(
        key=lambda path: (
            0 if exp_id and exp_id in path.stem.lower() else 1,
            path.name.lower(),
        )
    )
    return candidates


def _matching_lsm_recording(source: Path) -> Path | None:
    candidates = _nearby_lsm_paths(source)
    if not candidates:
        return None
    exp_match = re.search(r"\bexp\d+\b", source.stem, re.IGNORECASE)
    if not exp_match:
        return candidates[0]
    exp_id = exp_match.group(0).lower()
    for candidate in candidates:
        if exp_id in candidate.stem.lower():
            return candidate
    return candidates[0]


def _is_likely_helper_file(source: Path) -> bool:
    name = source.name.lower()
    if source.suffix.lower() in {".tif", ".tiff"}:
        return True
    return any(token in name for token in ("registered", "time points"))


def _unsupported_recording_message(source: Path, exc: Exception) -> str:
    suggestions = _nearby_lsm_recordings(source)
    hint = (
        " No companion *_LSM.oir image stack was found in this folder."
        if not suggestions
        else " Try one of the nearby image-stack files: " + ", ".join(suggestions)
    )
    if _is_likely_helper_file(source):
        return (
            f"{source.name} does not look like the main Olympus image recording. "
            "It is probably a registered/helper TIFF or stimulation metadata file, "
            f"not the time-lapse image stack.{hint} "
            f"Original reader error: {exc}"
        )
    return (
        f"Bio-Formats cannot open this file as an image recording: {source.name}. "
        "This error alone does not establish that the file is metadata-only. "
        "The recording may be incomplete, damaged, or unsupported by this reader."
        f"{hint} Try opening it in Olympus/Fiji Bio-Formats or use another copy "
        "of the original recording. "
        f"Original reader error: {exc}"
    )


def configure_bioformats(config: PipelineConfig) -> None:
    os.environ.setdefault("JAVA_HOME", str(config.java_home))
    os.environ.setdefault("BIOFORMATS_VERSION", config.bioformats_version)
    os.environ.setdefault("BIOFORMATS_MEMO_DIR", str(config.memo_dir))
    import scyjava

    if not scyjava.jvm_started():
        scyjava.config.set_java_constraints(fetch="never")
        scyjava.config.set_heap_max(gb=config.java_heap_gb)
        scyjava.config.enable_headless_mode()


def _quantity_seconds(value: Any, bare_values_are_ms: bool = False) -> float | None:
    if value is None:
        return None
    try:
        return float(value.to("second").magnitude)
    except Exception:
        try:
            numeric = float(value)
            return numeric / 1000.0 if bare_values_are_ms else numeric
        except (TypeError, ValueError):
            return None


@contextmanager
def _metadata_bytes(path: str | Path) -> Iterator[bytes | mmap.mmap]:
    """Memory-map the recording so metadata regexes scan it without copying it into RAM.

    Searching the raw bytes is equivalent to searching their latin-1 decoding
    (one byte per character, ASCII-only patterns); matched groups are decoded
    with latin-1 to return identical strings.
    """
    with open(path, "rb") as handle:
        try:
            mapped = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:  # empty file cannot be mapped
            yield b""
            return
        try:
            yield mapped
        finally:
            mapped.close()


def _groups(match: re.Match) -> dict[str, str | None]:
    return {
        key: value.decode("latin1") if value is not None else None
        for key, value in match.groupdict().items()
    }


_EMBEDDED_ROI_PATTERN = re.compile(
    rb'<roi:ROI[^>]*xsi:type="roi:AnalysisROI"[^>]*'
    rb'id="(?P<id>[^"]+)"[^>]*name="(?P<name>[^"]*)"[^>]*'
    rb'(?:objectId="(?P<object>[^"]*)")?[^>]*>.*?'
    rb'<marker:coordinates[^>]*height="(?P<height>\d+)"[^>]*'
    rb'width="(?P<width>\d+)"[^>]*x="(?P<x>-?\d+)"[^>]*'
    rb'y="(?P<y>-?\d+)"[^>]*/>.*?</roi:ROI>',
    re.DOTALL,
)

_STIMULATION_REGION_PATTERN = re.compile(
    rb'<roi:ROI[^>]*xsi:type="roi:LSMStimulationROI"[^>]*'
    rb'id="(?P<id>[1-9][^"]*)"[^>]*name="(?P<name>[^"]*)"[^>]*>.*?'
    rb'<marker:coordinates[^>]*height="(?P<height>\d+)"[^>]*'
    rb'width="(?P<width>\d+)"[^>]*x="(?P<x>-?\d+)"[^>]*'
    rb'y="(?P<y>-?\d+)"[^>]*/>.*?</roi:ROI>',
    re.DOTALL,
)

_STIMULATION_SCHEDULE_PATTERN = re.compile(
    rb'<fvCommonparam:synchronizedAcquisitionParamList '
    rb'xsi:type="fvCommonparam:StimulationSynchronizedAcquisitionParam">'
    rb'.*?<commonparam:frame>(?P<frame>\d+)</commonparam:frame>'
    rb'.*?<fvCommonparam:stimulationFrameCount>(?P<count>\d+)'
    rb'</fvCommonparam:stimulationFrameCount>.*?'
    rb'</fvCommonparam:synchronizedAcquisitionParamList>',
    re.DOTALL,
)


def parse_recording_metadata(path: str | Path) -> dict[str, Any]:
    """Embedded ROIs, stimulation regions and schedule from a single file scan."""
    with _metadata_bytes(path) as data:
        return {
            "embedded_rois": _parse_embedded_rois(data),
            "stimulation_regions": _parse_stimulation_regions(data),
            "schedule": _parse_stimulation_schedule(data),
        }


def parse_embedded_rois(path: str | Path) -> list[dict[str, Any]]:
    with _metadata_bytes(path) as data:
        return _parse_embedded_rois(data)


def _parse_embedded_rois(data) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for match in _EMBEDDED_ROI_PATTERN.finditer(data):
        item = _groups(match)
        key = item.get("object") or (
            f"{item['id']}:{item['x']}:{item['y']}:{item['width']}:{item['height']}"
        )
        unique.setdefault(
            key,
            {
                "name": item["name"] or f"ROI {item['id']}",
                "geometry": {
                    "type": "ellipse",
                    "center": [
                        int(item["x"]) + int(item["width"]) / 2,
                        int(item["y"]) + int(item["height"]) / 2,
                    ],
                    "radii": [int(item["width"]) / 2, int(item["height"]) / 2],
                    "rotation": 0,
                },
            },
        )
    return list(unique.values())


def parse_stimulation_regions(path: str | Path) -> list[dict[str, Any]]:
    with _metadata_bytes(path) as data:
        return _parse_stimulation_regions(data)


def _parse_stimulation_regions(data) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for match in _STIMULATION_REGION_PATTERN.finditer(data):
        item = _groups(match)
        unique.setdefault(
            item["id"],
            {
                "label": item["name"] or f"Stimulus {item['id']}",
                "geometry": {
                    "type": "ellipse",
                    "center": [
                        int(item["x"]) + int(item["width"]) / 2,
                        int(item["y"]) + int(item["height"]) / 2,
                    ],
                    "radii": [int(item["width"]) / 2, int(item["height"]) / 2],
                    "rotation": 0,
                },
            },
        )
    return list(unique.values())


def parse_stimulation_schedule(path: str | Path) -> dict[str, int] | None:
    with _metadata_bytes(path) as data:
        return _parse_stimulation_schedule(data)


def _parse_stimulation_schedule(data) -> dict[str, int] | None:
    block = _STIMULATION_SCHEDULE_PATTERN.search(data)
    if not block:
        return None
    return {
        "start_frame": int(block.group("frame")),
        "frame_count": int(block.group("count")),
    }


def acquisition_timing(pixels, frames, channel=0, z_index=0, frame_interval_s=None, timing_source=None):
    by_frame = {}
    unit_factors = {"s": 1., "ms": .001, "µs": .000001, "us": .000001, "min": 60.}
    for plane in pixels.planes:
        if plane.the_c == channel and plane.the_z == z_index and plane.delta_t is not None:
            unit = getattr(plane.delta_t_unit, 'value', str(plane.delta_t_unit))
            if unit not in unit_factors:
                raise ValueError(f"Unsupported acquisition timestamp unit: {unit}")
            by_frame[int(plane.the_t)] = float(plane.delta_t) * unit_factors[unit]
    timestamps = [by_frame[i] for i in range(frames)] if set(by_frame) == set(range(frames)) else []
    verified_source = timing_source
    timing_source = 'OME Plane DeltaT with declared units, ordered by TheT'
    timing_kind = 'acquisition_timestamps'
    if not timestamps:
        if frame_interval_s is None:
            raise ValueError('Acquisition timestamps are incomplete. Supply verified frame interval and source; no one-second fallback is permitted.')
        verified = verified_timing(frames, frame_interval_s, verified_source)
        timestamps = verified['timestamps_s']
        timing_source, timing_kind = verified['timing_source'], verified['timing_kind']
    timestamps = validate_timestamps(timestamps, frames).tolist()
    return timestamps, timing_source, timing_kind


# Frames read from Bio-Formats per block: bounds memory (~16 MB per channel
# for 512x512 uint16) while keeping per-call overhead negligible.
_INGEST_BLOCK = 32


def _compressor() -> Blosc:
    # zstd level 1 is lossless like the previous level 5, ~4x faster to write,
    # and within ~2% of the file size. Existing stores keep their own setting.
    return Blosc(cname="zstd", clevel=1, shuffle=Blosc.BITSHUFFLE)


# Bio-Formats Memoizer: the first open of a recording saves the parsed reader
# state to config.memo_dir (BIOFORMATS_MEMO_DIR); later opens of the same
# unchanged file load it instead of re-parsing the whole OIR. aicsimageio opens
# the file several times per import, so without this every open pays the full
# parse. Value = minimum parse time (ms) worth caching.
_MEMOIZE_MS = 1


def _open_image(path: Path):
    from aicsimageio import AICSImage
    from aicsimageio.readers.bioformats_reader import BioformatsReader

    return AICSImage(path, reader=BioformatsReader, memoize=_MEMOIZE_MS)


def _log(message: str) -> None:
    print(f"[import] {message}", flush=True)


@contextmanager
def _open_planes(image, image_source: Path):
    """Yield a TCZYX dask array whose reads all share ONE open Bio-Formats handle.

    aicsimageio's default dask array re-opens the recording (a full Bio-Formats
    setId/metadata parse) for every chunk computed while the file is closed,
    i.e. once per frame. Keeping a BioFile open makes each frame a plain read.
    Falls back to the original per-frame path if the layout is unexpected.
    """
    from aicsimageio.readers.bioformats_reader import BioFile

    try:
        handle = BioFile(image_source, series=image.current_scene_index, memoize=_MEMOIZE_MS)
    except Exception:
        handle = None
    if handle is None or handle.core_meta.shape[-1] != 1:
        if handle is not None:
            handle.close()
        yield None
        return
    try:
        yield handle.to_dask()
    finally:
        handle.close()


def ingest_recording(
    source: Path,
    store_path: Path,
    config: PipelineConfig,
    channel: int = 0,
    z_index: int = 0,
    progress: ProgressCallback | None = None,
    frame_interval_s: float | None = None,
    timing_source: str | None = None,
) -> dict[str, Any]:
    return ingest_channels(
        source, {channel: store_path}, config, z_index, progress,
        frame_interval_s=frame_interval_s, timing_source=timing_source,
    )[channel]


def ingest_channels(
    source: Path,
    store_paths: dict[int, Path] | Callable[[int], dict[int, Path]],
    config: PipelineConfig,
    z_index: int = 0,
    progress: ProgressCallback | None = None,
    frame_interval_s: float | None = None,
    timing_source: str | None = None,
) -> dict[int, dict[str, Any]]:
    """Cache one or more channels of a recording in a single read of the file.

    ``store_paths`` maps channel -> zarr path, or is a callable that receives the
    recording's channel count (known only once the file is open) and returns
    that mapping.
    """
    from .integrity import FrameStatsAccumulator, store_frame_stats

    configure_bioformats(config)
    from aicsimageio import AICSImage
    from aicsimageio.readers.bioformats_reader import BioformatsReader

    callback = progress or (lambda _fraction, _message: None)
    callback(0.01, "Opening OIR metadata")
    started = time.perf_counter()
    image_source = source
    metadata_source = source
    try:
        image = _open_image(image_source)
    except Exception as exc:
        message = str(exc)
        if "does not support the image" in message or "Unsupported file format" in message:
            companion = _matching_lsm_recording(source)
            if companion:
                callback(0.02, f"Using image stack {companion.name}")
                image_source = companion
                image = _open_image(image_source)
            else:
                raise ValueError(_unsupported_recording_message(source, exc)) from exc
        else:
            raise
    dims = image.dims
    if callable(store_paths):
        store_paths = store_paths(int(dims.C))
    channels = list(store_paths)
    for channel in channels:
        if channel < 0 or z_index < 0 or channel >= dims.C or z_index >= dims.Z:
            raise ValueError(
                f"Requested C={channel}, Z={z_index}; recording has C={dims.C}, Z={dims.Z}"
            )
    delayed = {
        channel: image.get_image_dask_data("TYX", C=channel, Z=z_index)
        for channel in channels
    }
    first = delayed[channels[0]]
    frames, height, width = map(int, first.shape)
    dtype = first.dtype
    compressor = _compressor()
    stores = {}
    for channel, store_path in store_paths.items():
        store_path.parent.mkdir(parents=True, exist_ok=True)
        root = zarr.open_group(str(store_path), mode="w")
        movie = root.create_dataset(
            "raw",
            shape=(frames, height, width),
            chunks=(1, min(512, height), min(512, width)),
            dtype=dtype,
            compressor=compressor,
            overwrite=True,
        )
        stores[channel] = {
            "root": root,
            "movie": movie,
            "sum": np.zeros((height, width), dtype=np.float64),
            "sum_sq": np.zeros((height, width), dtype=np.float64),
            "integrity": FrameStatsAccumulator(),
        }

    opened = time.perf_counter()
    try:
        size_mb = image_source.stat().st_size / 1e6
    except OSError:
        size_mb = float("nan")
    _log(f"{image_source.name}: {size_mb:,.1f} MB, {frames} frames {height}x{width}, "
         f"channels {channels}; opened in {opened - started:.1f} s")
    with _open_planes(image, image_source) as planes:
        use_open_handle = planes is not None and tuple(planes.shape[0:1] + planes.shape[3:5]) == (frames, height, width)
        for block_start in range(0, frames, _INGEST_BLOCK):
            block_end = min(frames, block_start + _INGEST_BLOCK)
            for channel in channels:
                if use_open_handle:
                    block = np.asarray(planes[block_start:block_end, channel, z_index].compute(scheduler="synchronous"))
                else:
                    block = np.stack([np.asarray(delayed[channel][index].compute())
                                      for index in range(block_start, block_end)])
                block = block.astype(dtype, copy=False)
                state = stores[channel]
                state["movie"][block_start:block_end] = block
                for frame in block:
                    float_frame = frame.astype(np.float64)
                    state["sum"] += float_frame
                    state["sum_sq"] += float_frame * float_frame
                    state["integrity"].add(frame)
            callback(
                0.05 + 0.75 * block_end / frames,
                f"Caching frame {block_end} of {frames}",
            )

    pixels_read = time.perf_counter()
    _log(f"read pixels in {pixels_read - opened:.1f} s "
         f"({'one open handle' if use_open_handle else 'per-frame fallback'})")
    pixels = image.metadata.images[0].pixels
    pps = image.physical_pixel_sizes
    pixel_size = float(pps.X or pps.Y or 1.0)
    metadata_read = time.perf_counter()
    _log(f"read OME metadata in {metadata_read - pixels_read:.1f} s")
    parsed = parse_recording_metadata(metadata_source)
    _log(f"scanned file for ROIs/stimulation in {time.perf_counter() - metadata_read:.1f} s")
    embedded = parsed["embedded_rois"]
    stimulation_regions = parsed["stimulation_regions"]
    schedule = parsed["schedule"]
    results = {}
    for channel in channels:
        state = stores[channel]
        root = state["root"]
        mean = (state["sum"] / frames).astype(np.float32)
        variance = np.maximum(state["sum_sq"] / frames - mean.astype(np.float64) ** 2, 0)
        std = np.sqrt(variance).astype(np.float32)
        root.create_dataset("mean_raw", data=mean, compressor=compressor, overwrite=True)
        root.create_dataset("std_raw", data=std, compressor=compressor, overwrite=True)
        store_frame_stats(state["movie"], state["integrity"].as_dict())

        timestamps, channel_timing_source, timing_kind = acquisition_timing(
            pixels, frames, channel, z_index, frame_interval_s, timing_source)
        stimulus_events = []
        # A synchronized acquisition configuration is not evidence of an external puff.
        # Preserve it for review, but require a recorded event with known semantics.
        metadata = {
            "source_name": source.name,
            "image_source_name": image_source.name,
            "image_source_path": str(image_source),
            "metadata_source_name": metadata_source.name,
            "metadata_source_path": str(metadata_source),
            "frames": frames,
            "height": height,
            "width": width,
            "channels": int(dims.C),
            "z_planes": int(dims.Z),
            "channel": channel,
            "z_index": z_index,
            "pixel_size_um": pixel_size,
            "timestamps_s": timestamps,
            "timing_source": channel_timing_source,
            "timing_kind": timing_kind,
            "frame_interval_s": frame_interval_s if timing_kind == "verified_interval" else None,
            "frame_indexing": "zero-based",
            "unverified_stimulation_schedule": schedule,
            "embedded_roi_count": len(embedded),
            "stimulation_regions": stimulation_regions,
            "stimulus_events": stimulus_events,
            "bioformats_version": str(BioformatsReader.bioformats_version()),
            "dtype": str(dtype),
        }
        root.attrs.update(metadata)
        results[channel] = {**metadata, "embedded_rois": embedded}
    _log(f"total {time.perf_counter() - started:.1f} s")
    callback(1.0, "Recording cached")
    return results
