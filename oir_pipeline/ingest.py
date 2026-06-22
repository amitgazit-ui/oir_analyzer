from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable

import numpy as np
from numcodecs import Blosc

from .config import PipelineConfig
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
        " Choose the matching *_LSM.oir file from the same experiment folder."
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
        "Olympus sometimes saves stimulation/metadata-only OIR files beside the "
        f"actual LSM image-stack OIR files.{hint} "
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


def ingest_recording(
    source: Path,
    store_path: Path,
    config: PipelineConfig,
    channel: int = 0,
    z_index: int = 0,
    progress: ProgressCallback | None = None,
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
    if channel >= dims.C or z_index >= dims.Z:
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
    timestamps: list[float] = []
    for plane in pixels.planes:
        if plane.the_c == channel and plane.the_z == z_index:
            # Bio-Formats exposes Olympus OIR TIMELAPSE positions as bare
            # millisecond floats after the physical-unit wrapper is lost.
            timestamp = _quantity_seconds(plane.delta_t, bare_values_are_ms=True)
            if timestamp is not None:
                timestamps.append(timestamp)
    if len(timestamps) != frames:
        timestamps = list(np.arange(frames, dtype=float))
    pps = image.physical_pixel_sizes
    pixel_size = float(pps.X or pps.Y or 1.0)
    embedded = parse_embedded_rois(metadata_source)
    stimulation_regions = parse_stimulation_regions(metadata_source)
    schedule = parse_stimulation_schedule(metadata_source)
    stimulus_events = []
    if schedule and timestamps:
        start_index = min(schedule["start_frame"], frames - 1)
        end_index = min(
            start_index + max(schedule["frame_count"] - 1, 0), frames - 1
        )
        stimulus_events.append(
            {
                "label": "OIR stimulation",
                "start_s": timestamps[start_index],
                "end_s": timestamps[end_index],
                "start_frame": start_index,
                "frame_count": schedule["frame_count"],
            }
        )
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
        "embedded_roi_count": len(embedded),
        "stimulation_regions": stimulation_regions,
        "stimulus_events": stimulus_events,
        "bioformats_version": str(BioformatsReader.bioformats_version()),
        "dtype": str(delayed.dtype),
    }
    root.attrs.update(metadata)
    callback(1.0, "Recording cached")
    return {**metadata, "embedded_rois": embedded}
