from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable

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


def parse_embedded_rois(path: str | Path) -> list[dict[str, Any]]:
    text = Path(path).read_bytes().decode("latin1", errors="ignore")
    pattern = re.compile(
        r'<roi:ROI[^>]*xsi:type="roi:AnalysisROI"[^>]*'
        r'id="(?P<id>[^"]+)"[^>]*name="(?P<name>[^"]*)"[^>]*'
        r'(?:objectId="(?P<object>[^"]*)")?[^>]*>.*?'
        r'<marker:coordinates[^>]*height="(?P<height>\d+)"[^>]*'
        r'width="(?P<width>\d+)"[^>]*x="(?P<x>-?\d+)"[^>]*'
        r'y="(?P<y>-?\d+)"[^>]*/>.*?</roi:ROI>',
        re.DOTALL,
    )
    unique: dict[str, dict[str, Any]] = {}
    for match in pattern.finditer(text):
        item = match.groupdict()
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
    text = Path(path).read_bytes().decode("latin1", errors="ignore")
    pattern = re.compile(
        r'<roi:ROI[^>]*xsi:type="roi:LSMStimulationROI"[^>]*'
        r'id="(?P<id>[1-9][^"]*)"[^>]*name="(?P<name>[^"]*)"[^>]*>.*?'
        r'<marker:coordinates[^>]*height="(?P<height>\d+)"[^>]*'
        r'width="(?P<width>\d+)"[^>]*x="(?P<x>-?\d+)"[^>]*'
        r'y="(?P<y>-?\d+)"[^>]*/>.*?</roi:ROI>',
        re.DOTALL,
    )
    unique: dict[str, dict[str, Any]] = {}
    for match in pattern.finditer(text):
        item = match.groupdict()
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
    text = Path(path).read_bytes().decode("latin1", errors="ignore")
    block = re.search(
        r'<fvCommonparam:synchronizedAcquisitionParamList '
        r'xsi:type="fvCommonparam:StimulationSynchronizedAcquisitionParam">'
        r'.*?<commonparam:frame>(?P<frame>\d+)</commonparam:frame>'
        r'.*?<fvCommonparam:stimulationFrameCount>(?P<count>\d+)'
        r'</fvCommonparam:stimulationFrameCount>.*?'
        r'</fvCommonparam:synchronizedAcquisitionParamList>',
        text,
        re.DOTALL,
    )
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
    configure_bioformats(config)
    from aicsimageio import AICSImage
    from aicsimageio.readers.bioformats_reader import BioformatsReader

    callback = progress or (lambda _fraction, _message: None)
    callback(0.01, "Opening OIR metadata")
    image_source = source
    metadata_source = source
    try:
        image = AICSImage(image_source, reader=BioformatsReader)
    except Exception as exc:
        message = str(exc)
        if "does not support the image" in message or "Unsupported file format" in message:
            companion = _matching_lsm_recording(source)
            if companion:
                callback(0.02, f"Using image stack {companion.name}")
                image_source = companion
                image = AICSImage(image_source, reader=BioformatsReader)
            else:
                raise ValueError(_unsupported_recording_message(source, exc)) from exc
        else:
            raise
    dims = image.dims
    if channel < 0 or z_index < 0 or channel >= dims.C or z_index >= dims.Z:
        raise ValueError(
            f"Requested C={channel}, Z={z_index}; recording has C={dims.C}, Z={dims.Z}"
        )
    delayed = image.get_image_dask_data("TYX", C=channel, Z=z_index)
    frames, height, width = map(int, delayed.shape)
    store_path.parent.mkdir(parents=True, exist_ok=True)
    root = zarr.open_group(str(store_path), mode="w")
    compressor = Blosc(cname="zstd", clevel=5, shuffle=Blosc.BITSHUFFLE)
    movie = root.create_dataset(
        "raw",
        shape=(frames, height, width),
        chunks=(1, min(512, height), min(512, width)),
        dtype=delayed.dtype,
        compressor=compressor,
        overwrite=True,
    )
    sum_image = np.zeros((height, width), dtype=np.float64)
    sum_sq = np.zeros((height, width), dtype=np.float64)
    for index in range(frames):
        frame = np.asarray(delayed[index].compute())
        movie[index] = frame
        float_frame = frame.astype(np.float64)
        sum_image += float_frame
        sum_sq += float_frame * float_frame
        callback(
            0.05 + 0.75 * (index + 1) / frames,
            f"Caching frame {index + 1} of {frames}",
        )
    mean = (sum_image / frames).astype(np.float32)
    variance = np.maximum(sum_sq / frames - mean.astype(np.float64) ** 2, 0)
    std = np.sqrt(variance).astype(np.float32)
    root.create_dataset("mean_raw", data=mean, compressor=compressor, overwrite=True)
    root.create_dataset("std_raw", data=std, compressor=compressor, overwrite=True)

    pixels = image.metadata.images[0].pixels
    timestamps, timing_source, timing_kind = acquisition_timing(
        pixels, frames, channel, z_index, frame_interval_s, timing_source)
    pps = image.physical_pixel_sizes
    pixel_size = float(pps.X or pps.Y or 1.0)
    embedded = parse_embedded_rois(metadata_source)
    stimulation_regions = parse_stimulation_regions(metadata_source)
    schedule = parse_stimulation_schedule(metadata_source)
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
        "timing_source": timing_source,
        "timing_kind": timing_kind,
        "frame_interval_s": frame_interval_s if timing_kind == "verified_interval" else None,
        "frame_indexing": "zero-based",
        "unverified_stimulation_schedule": schedule,
        "embedded_roi_count": len(embedded),
        "stimulation_regions": stimulation_regions,
        "stimulus_events": stimulus_events,
        "bioformats_version": str(BioformatsReader.bioformats_version()),
        "dtype": str(delayed.dtype),
    }
    root.attrs.update(metadata)
    callback(1.0, "Recording cached")
    return {**metadata, "embedded_rois": embedded}
