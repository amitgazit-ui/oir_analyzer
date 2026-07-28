from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import numpy as np
from numcodecs import Blosc

from .config import PipelineConfig
from .calibration import reviewed_detection_profile
from .colors import PRESENTATION_CLASSES, is_legacy_color, roi_color
from .db import Database
from .ingest import ingest_recording
from .geometry import geometry_to_mask, scale_geometry, split_polyline
from .processing import DetectionParameters, detect_structures, register_movie
from .render import overlay_png, preview_png
from .synthetic import generate_synthetic_movie
from .traces import default_baseline, measure_trace
from .zarr_compat import zarr


ProgressCallback = Callable[[float, str], None]


class CacheCorruptionError(RuntimeError):
    """Raised when a cached Zarr chunk can no longer be decompressed."""


class BackgroundRoiError(ValueError):
    """Raised when a project does not have exactly one usable background ROI."""


def _is_cache_corruption(exc: Exception) -> bool:
    message = str(exc).lower()
    return "blosc decompression" in message or (
        "decompress" in message and "blosc" in message
    )


class PipelineService:
    def __init__(self, config: PipelineConfig):
        self.config = config
        self.config.prepare()
        self.db = Database(config.database_path)
        self.base_parameters = DetectionParameters()
        self.parameters = self.base_parameters
        self.review_profile = reviewed_detection_profile(self.db)

    def _ensure_roi_colors(self, project_id: str) -> list[dict[str, Any]]:
        rois = self.db.list_rois(project_id)
        class_indices: dict[str, int] = {}
        presentation_index = 0
        for roi in rois:
            class_name = roi["class_name"]
            index = class_indices.get(class_name, 0)
            color_index = (
                presentation_index
                if class_name in PRESENTATION_CLASSES
                else index
            )
            if not roi.get("color") or is_legacy_color(roi.get("color")):
                self.db.set_roi_color(
                    roi["id"], roi_color(class_name, color_index)
                )
            if class_name in PRESENTATION_CLASSES:
                presentation_index += 1
            class_indices[class_name] = index + 1
        return self.db.list_rois(project_id)

    def _next_roi_color(self, project_id: str, class_name: str) -> str:
        rois = self._ensure_roi_colors(project_id)
        index = (
            sum(roi["class_name"] in PRESENTATION_CLASSES for roi in rois)
            if class_name in PRESENTATION_CLASSES
            else sum(roi["class_name"] == class_name for roi in rois)
        )
        return roi_color(class_name, index)

    def background_roi(self, project_id: str) -> dict[str, Any]:
        backgrounds = [
            roi for roi in self.db.list_rois(project_id)
            if (
                roi["visible"]
                and roi["status"] == "accepted"
                and roi["class_name"] == "background"
            )
        ]
        if len(backgrounds) != 1:
            if not backgrounds:
                raise BackgroundRoiError(
                    "Draw and accept one Background ROI before calculating traces."
                )
            raise BackgroundRoiError(
                "Keep exactly one accepted visible Background ROI before calculating traces."
            )
        return backgrounds[0]

    def _geometry_overlaps_recording(
        self,
        geometry: dict,
        recording: dict[str, Any],
    ) -> bool:
        return geometry_to_mask(
            geometry,
            (recording["height"], recording["width"]),
            recording["pixel_size_um"] or 1.0,
        ).any()

    def _add_metadata_rois(
        self,
        project_id: str,
        recording: dict[str, Any],
        embedded: list[dict[str, Any]],
        stimulation_regions: list[dict[str, Any]],
    ) -> None:
        presentation_index = sum(
            roi["class_name"] in PRESENTATION_CLASSES
            for roi in self.db.list_rois(project_id)
        )
        for index, item in enumerate(embedded, 1):
            geometry = item["geometry"]
            if not self._geometry_overlaps_recording(geometry, recording):
                continue
            self.db.add_roi(
                project_id,
                "soma",
                item["name"] or f"Metadata ROI {index}",
                geometry,
                confidence=1.0,
                status="accepted",
                source="olympus",
                color=roi_color("soma", presentation_index),
            )
            presentation_index += 1
        for index, item in enumerate(stimulation_regions, 1):
            geometry = item["geometry"]
            if not self._geometry_overlaps_recording(geometry, recording):
                continue
            self.db.add_roi(
                project_id,
                "stim",
                item["label"] or f"Stim {index}",
                geometry,
                confidence=1.0,
                status="accepted",
                source="olympus",
                color=roi_color("stim", presentation_index),
            )
            presentation_index += 1

    def _promote_legacy_metadata_rois(
        self,
        project_id: str,
        recording: dict[str, Any],
    ) -> None:
        for roi in self.db.list_rois(project_id):
            if roi["source"] != "olympus":
                continue
            overlaps = self._geometry_overlaps_recording(
                roi["geometry"],
                recording,
            )
            if not overlaps and roi["visible"]:
                self.db.update_roi(roi["id"], {"visible": 0})
                continue
            if (
                roi["class_name"] == "unknown"
                and roi["status"] != "rejected"
                and overlaps
            ):
                self.db.update_roi(
                    roi["id"],
                    {
                        "class_name": "soma",
                        "status": "accepted",
                        "color": self._next_roi_color(project_id, "soma"),
                    },
                )

    def _learned_parameters(self, project_id: str | None = None) -> DetectionParameters:
        self.review_profile = reviewed_detection_profile(
            self.db, exclude_project_id=project_id
        )
        sizes = self.review_profile.get("size_priors_um", {})
        axon_priors = self.review_profile.get("axon_priors", {})
        return replace(
            self.base_parameters,
            soma_diameter_um=tuple(
                sizes.get("soma", self.base_parameters.soma_diameter_um)
            ),
            punctum_radius_um=tuple(
                sizes.get("punctum", self.base_parameters.punctum_radius_um)
            ),
            axon_width_um=float(
                axon_priors.get("width_um", self.base_parameters.axon_width_um)
            ),
            axon_min_length_um=float(
                axon_priors.get(
                    "minimum_length_um", self.base_parameters.axon_min_length_um
                )
            ),
            axon_duplicate_overlap_fraction=float(
                axon_priors.get(
                    "duplicate_overlap_fraction",
                    self.base_parameters.axon_duplicate_overlap_fraction,
                )
            ),
            axon_duplicate_tolerance_um=float(
                axon_priors.get(
                    "duplicate_tolerance_um",
                    self.base_parameters.axon_duplicate_tolerance_um,
                )
            ),
            punctum_max_axon_distance_um=float(
                self.review_profile.get(
                    "punctum_max_axon_distance_um",
                    self.base_parameters.punctum_max_axon_distance_um,
                )
            ),
            high_confidence=float(
                self.review_profile.get(
                    "recommended_confidence_threshold",
                    self.base_parameters.high_confidence,
                )
            ),
        )

    def calibration_manifest(self) -> dict[str, Any]:
        path = Path(__file__).with_name("calibration.json")
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["parameter_hash"] = hashlib.sha256(
            json.dumps(self.parameters.as_dict(), sort_keys=True).encode()
        ).hexdigest()[:16]
        payload["reviewed_annotation_learning"] = self.review_profile
        return payload

    def available_files(self) -> list[dict[str, Any]]:
        files = []
        for root in self.config.data_roots:
            if not root.exists():
                continue
            for path in sorted(root.rglob("*")):
                if path.is_file() and path.suffix.lower() in {
                    ".oir",
                    ".oib",
                    ".oif",
                    ".tif",
                    ".tiff",
                }:
                    files.append(
                        {
                            "name": path.name,
                            "path": str(path),
                            "folder": str(path.parent),
                            "relative_folder": str(path.parent.relative_to(root)),
                            "is_lsm_stack": "_LSM" in path.stem,
                            "size_bytes": path.stat().st_size,
                        }
                    )
        return files

    def _project_dir(self, project_id: str) -> Path:
        return self.config.projects_dir / project_id

    def create_project(
        self,
        source: str | Path,
        name: str | None = None,
        channel: int = 0,
        z_index: int = 0,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        source_path = self.config.validate_source(source)
        for project in self.db.list_projects():
            existing_source = Path(project["source_path"]).expanduser().resolve()
            if (
                existing_source == source_path
                and project["status"] == "ingesting"
            ):
                raise ValueError(
                    "This recording is already importing. Please wait for the "
                    "current import to finish before starting it again."
                )
        project_id = self.db.create_project(
            name or source_path.stem,
            source_path,
            self.config.projects_dir / "pending",
        )
        project_dir = self._project_dir(project_id)
        project_dir.mkdir(parents=True, exist_ok=True)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE projects SET project_dir = ? WHERE id = ?",
                (str(project_dir), project_id),
            )
        try:
            self.db.update_project(project_id, status="ingesting")
            metadata = ingest_recording(
                source_path,
                project_dir / "movie.zarr",
                self.config,
                channel,
                z_index,
                progress,
            )
            embedded = metadata.pop("embedded_rois")
            self.db.save_recording(project_id, metadata)
            self.db.replace_events(project_id, metadata.get("stimulus_events", []))
            self.db.update_project(
                project_id,
                metadata_json=json.dumps(metadata),
                parameters_json=json.dumps(self.parameters.as_dict()),
                status="ready",
            )
            self._add_metadata_rois(
                project_id,
                metadata,
                embedded,
                metadata.get("stimulation_regions", []),
            )
            return self.project_payload(project_id)
        except Exception as exc:
            self.db.update_project(project_id, status="failed", error=str(exc))
            raise

    def create_synthetic_project(
        self, seed: int = 7, name: str = "Synthetic calibration"
    ) -> dict[str, Any]:
        synthetic = generate_synthetic_movie(seed=seed)
        source = self.config.instance_dir / f"synthetic_{seed}.oir"
        project_id = self.db.create_project(
            name, source, self.config.projects_dir / "pending"
        )
        project_dir = self._project_dir(project_id)
        project_dir.mkdir(parents=True, exist_ok=True)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE projects SET project_dir = ? WHERE id = ?",
                (str(project_dir), project_id),
            )
        root = zarr.open_group(str(project_dir / "movie.zarr"), mode="w")
        compressor = Blosc(cname="zstd", clevel=5, shuffle=Blosc.BITSHUFFLE)
        root.create_dataset(
            "raw",
            data=synthetic.movie,
            chunks=(1, 256, 256),
            compressor=compressor,
        )
        root.create_dataset(
            "mean_raw",
            data=synthetic.movie.mean(axis=0).astype(np.float32),
            compressor=compressor,
        )
        root.create_dataset(
            "std_raw",
            data=synthetic.movie.std(axis=0).astype(np.float32),
            compressor=compressor,
        )
        metadata = {
            "source_name": source.name,
            "frames": int(synthetic.movie.shape[0]),
            "height": int(synthetic.movie.shape[1]),
            "width": int(synthetic.movie.shape[2]),
            "channels": 1,
            "z_planes": 1,
            "channel": 0,
            "z_index": 0,
            "pixel_size_um": 0.2,
            "timestamps_s": synthetic.timestamps_s.tolist(),
            "embedded_roi_count": 0,
            "stimulation_regions": [],
            "bioformats_version": "synthetic",
            "dtype": str(synthetic.movie.dtype),
        }
        self.db.save_recording(project_id, metadata)
        self.db.replace_events(
            project_id,
            [
                {
                    "label": "Synthetic stimulus",
                    "start_s": synthetic.stimulus_s,
                    "end_s": synthetic.stimulus_s + 0.5,
                }
            ],
        )
        self.db.update_project(
            project_id,
            metadata_json=json.dumps(metadata),
            parameters_json=json.dumps(self.parameters.as_dict()),
            status="ready",
        )
        return self.project_payload(project_id)

    def repair_project_cache(
        self,
        project_id: str,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        project = self.db.get_project(project_id)
        recording = self.db.get_recording(project_id)
        source = self.config.validate_source(project["source_path"])
        project_dir = Path(project["project_dir"])
        store_path = project_dir / "movie.zarr"
        repair_path = project_dir / "movie.repair.zarr"
        backup_path = project_dir / "movie.corrupt.zarr"
        callback = progress or (lambda _fraction, _message: None)
        previous_status = project["status"]

        shutil.rmtree(repair_path, ignore_errors=True)
        shutil.rmtree(backup_path, ignore_errors=True)
        self.db.update_project(project_id, status="repairing", error=None)
        try:
            metadata = ingest_recording(
                source,
                repair_path,
                self.config,
                recording["channel"],
                recording["z_index"],
                lambda fraction, message: callback(
                    fraction * 0.55, message
                ),
            )
            metadata.pop("embedded_rois", None)
            expected_shape = (
                recording["frames"],
                recording["height"],
                recording["width"],
            )
            rebuilt_shape = (
                metadata["frames"],
                metadata["height"],
                metadata["width"],
            )
            if rebuilt_shape != expected_shape:
                raise ValueError(
                    "The source recording dimensions changed: "
                    f"expected {expected_shape}, found {rebuilt_shape}"
                )

            parameters = replace(
                self.base_parameters,
                max_shift_px=float(
                    project["parameters"].get(
                        "max_shift_px", self.base_parameters.max_shift_px
                    )
                ),
            )
            shifts = register_movie(
                str(repair_path),
                parameters,
                lambda fraction, message: callback(
                    0.55 + fraction * 0.4, message
                ),
            )

            root = zarr.open_group(str(repair_path), mode="r")
            movie = root["raw"]
            for index in range(movie.shape[0]):
                np.asarray(movie[index])
                callback(
                    0.95 + 0.04 * (index + 1) / movie.shape[0],
                    f"Verifying cached frame {index + 1} of {movie.shape[0]}",
                )
            np.asarray(root["mean_raw"])
            np.asarray(root["mean_registered"])

            if store_path.exists():
                os.replace(store_path, backup_path)
            try:
                os.replace(repair_path, store_path)
            except Exception:
                if backup_path.exists() and not store_path.exists():
                    os.replace(backup_path, store_path)
                raise

            self.db.update_shifts(project_id, shifts)
            self.db.delete_project_traces(project_id)
            self.db.update_project(
                project_id,
                metadata_json=json.dumps(metadata),
                status=previous_status,
                error=None,
            )
            shutil.rmtree(backup_path, ignore_errors=True)
            shutil.rmtree(project_dir / "export", ignore_errors=True)
            (project_dir / f"{project_id}_results.zip").unlink(missing_ok=True)
            callback(1.0, "Cached movie repaired")
            return self.project_payload(project_id)
        except Exception as exc:
            self.db.update_project(
                project_id,
                status=previous_status,
                error=f"Cache repair failed: {exc}",
            )
            raise
        finally:
            shutil.rmtree(repair_path, ignore_errors=True)

    def analyze_project(
        self, project_id: str, progress: ProgressCallback | None = None
    ) -> dict[str, Any]:
        project = self.db.get_project(project_id)
        recording = self.db.get_recording(project_id)
        self.parameters = self._learned_parameters(project_id)
        store = str(Path(project["project_dir"]) / "movie.zarr")
        callback = progress or (lambda _fraction, _message: None)
        self.db.update_project(project_id, status="registering", error=None)
        shifts = register_movie(
            store,
            self.parameters,
            lambda fraction, message: callback(fraction * 0.65, message),
        )
        self.db.update_shifts(project_id, shifts)
        self.db.update_project(project_id, status="detecting")
        soma_hints = self._embedded_soma_hints(project_id, recording)
        detected = detect_structures(
            store,
            recording["pixel_size_um"] or 1.0,
            self.parameters,
            soma_hint_geometries=soma_hints,
        )
        limits = self.review_profile.get("candidate_limits", {})
        limited = []
        for class_name in ("soma", "axon"):
            candidates = sorted(
                (
                    item for item in detected
                    if item["class_name"] == class_name
                ),
                key=lambda item: item["confidence"],
                reverse=True,
            )
            limited.extend(candidates[: limits.get(class_name, len(candidates))])
        detected = limited
        self.db.update_project(
            project_id,
            parameters_json=json.dumps(
                {
                    **self.parameters.as_dict(),
                    "reviewed_annotation_learning": self.review_profile,
                }
            ),
        )
        axon_segment_index = 0
        presentation_index = sum(
            roi["class_name"] in PRESENTATION_CLASSES
            for roi in self.db.list_rois(project_id)
        )
        for item in detected:
            class_name = item["class_name"]
            color = roi_color(class_name, presentation_index)
            presentation_index += 1
            roi_id = self.db.add_roi(
                project_id,
                class_name,
                item["label"],
                item["geometry"],
                item["confidence"],
                item["status"],
                item["source"],
                color=color,
            )
            if class_name == "axon":
                segment_length_px = 5.0 / max(recording["pixel_size_um"] or 1.0, 1e-6)
                for segment_points in split_polyline(
                    item["geometry"]["points"], segment_length_px
                ):
                    axon_segment_index += 1
                    segment_id = self.db.add_roi(
                        project_id,
                        "axon_segment",
                        f"Axon segment {axon_segment_index}",
                        {
                            "type": "polyline",
                            "points": segment_points,
                            "width_um": item["geometry"].get("width_um", 0.8),
                        },
                        item["confidence"],
                        "pending",
                        "automatic",
                        parent_id=roi_id,
                        color=color,
                    )
                    self.db.update_roi(segment_id, {"visible": 0})
        self.db.update_project(project_id, status="review")
        callback(1.0, f"Detected {len(detected)} structures")
        return self.project_payload(project_id)

    def _embedded_soma_hints(
        self, project_id: str, recording: dict[str, Any]
    ) -> list[dict]:
        pixel_size = recording["pixel_size_um"] or 1.0
        shape = (recording["height"], recording["width"])
        minimum, maximum = self.parameters.soma_diameter_um
        hints = []
        for roi in self.db.list_rois(project_id):
            geometry = roi["geometry"]
            if roi["source"] != "olympus" or geometry.get("type") != "ellipse":
                continue
            area_px = geometry_to_mask(geometry, shape, pixel_size).sum()
            equivalent_diameter_um = 2 * np.sqrt(area_px / np.pi) * pixel_size
            if minimum <= equivalent_diameter_um <= maximum:
                hints.append(geometry)
        return hints

    def project_payload(self, project_id: str) -> dict[str, Any]:
        project = self.db.get_project(project_id)
        try:
            recording = self.db.get_recording(project_id)
        except KeyError:
            recording = None
        if recording is not None:
            self._promote_legacy_metadata_rois(project_id, recording)
        return {
            "project": project,
            "recording": recording,
            "events": self.db.list_events(project_id),
            "rois": self._ensure_roi_colors(project_id),
        }

    def preview(self, project_id: str) -> bytes:
        project = self.db.get_project(project_id)
        return preview_png(str(Path(project["project_dir"]) / "movie.zarr"))

    def overlay(self, project_id: str) -> bytes:
        project = self.db.get_project(project_id)
        recording = self.db.get_recording(project_id)
        return overlay_png(
            str(Path(project["project_dir"]) / "movie.zarr"),
            self._ensure_roi_colors(project_id),
            recording["pixel_size_um"] or 1.0,
        )

    def add_roi(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        class_name = payload.get("class_name", "unknown")
        self._validate_roi_geometry(project_id, payload["geometry"])
        roi_id = self.db.add_roi(
            project_id,
            class_name,
            payload.get("label", "Manual ROI"),
            payload["geometry"],
            confidence=1.0,
            status=payload.get("status", "accepted"),
            source="manual",
            parent_id=payload.get("parent_id"),
            color=payload.get("color") or self._next_roi_color(project_id, class_name),
        )
        if class_name == "background":
            self.db.delete_project_traces(project_id)
        return self.db.get_roi(roi_id)

    def update_roi(self, roi_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.db.get_roi(roi_id)
        if "geometry" in payload:
            self._validate_roi_geometry(current["project_id"], payload["geometry"])
        class_name = payload.get("class_name", current["class_name"])
        if class_name != current["class_name"] and "color" not in payload:
            payload = {
                **payload,
                "color": self._next_roi_color(current["project_id"], class_name),
            }
        updated = self.db.update_roi(roi_id, payload)
        if (
            current["class_name"] == "background"
            or updated["class_name"] == "background"
            or "visible" in payload
            or "status" in payload
        ):
            self.db.delete_project_traces(current["project_id"])
        if (
            not updated["visible"]
            or updated["status"] != "accepted"
            or updated["class_name"] not in PRESENTATION_CLASSES
        ):
            self.db.remove_analysis_roi(roi_id)
        return updated

    def save_analysis_roi(self, roi_id: str) -> dict[str, Any]:
        roi = self.db.get_roi(roi_id)
        if (
            not roi["visible"]
            or roi["status"] != "accepted"
            or roi["class_name"] not in PRESENTATION_CLASSES
        ):
            raise ValueError(
                "Save an accepted visible Soma, Axon, or Stim ROI for later analysis."
            )
        self.background_roi(roi["project_id"])
        self.db.save_analysis_roi(roi_id, roi["project_id"])
        return self.saved_analysis_payload()

    def remove_analysis_roi(self, roi_id: str) -> dict[str, Any]:
        self.db.remove_analysis_roi(roi_id)
        return self.saved_analysis_payload()

    def saved_analysis_payload(self) -> dict[str, Any]:
        groups: dict[str, dict[str, Any]] = {}
        for row in self.db.list_saved_analysis_rois():
            project_id = row["project_id"]
            group = groups.setdefault(
                project_id,
                {
                    "project": {
                        "id": project_id,
                        "name": row["project_name"],
                        "source_path": row["source_path"],
                        "source_name": Path(row["source_path"]).name,
                    },
                    "rois": [],
                },
            )
            group["rois"].append(
                {
                    "id": row["roi_id"],
                    "label": row["label"],
                    "class_name": row["class_name"],
                    "color": row["color"],
                    "created_at": row["created_at"],
                }
            )
        projects = list(groups.values())
        return {
            "projects": projects,
            "roi_ids": [
                roi["id"] for project in projects for roi in project["rois"]
            ],
            "count": sum(len(project["rois"]) for project in projects),
        }

    def _validate_roi_geometry(self, project_id: str, geometry: dict) -> None:
        recording = self.db.get_recording(project_id)
        shape = (recording["height"], recording["width"])
        pixel_size_um = recording["pixel_size_um"] or 1.0
        if not geometry_to_mask(geometry, shape, pixel_size_um).any():
            raise ValueError(
                "ROI must overlap the recording image. Move it inside the image."
            )

    def list_roi_layouts(self) -> list[dict[str, Any]]:
        return self.db.list_roi_layouts()

    def save_roi_layout(self, project_id: str, name: str | None = None) -> dict[str, Any]:
        project = self.db.get_project(project_id)
        recording = self.db.get_recording(project_id)
        rois = [
            {
                "class_name": roi["class_name"],
                "label": roi["label"],
                "color": roi["color"],
                "geometry": roi["geometry"],
            }
            for roi in self._ensure_roi_colors(project_id)
            if (
                roi["visible"]
                and roi["status"] == "accepted"
                and roi["class_name"] in (*PRESENTATION_CLASSES, "background")
            )
        ]
        if not any(roi["class_name"] in PRESENTATION_CLASSES for roi in rois):
            raise ValueError("Accept at least one soma, axon, or stim ROI first")
        return self.db.save_roi_layout(
            (name or f"{project['name']} ROI layout").strip(),
            project_id,
            recording["width"],
            recording["height"],
            recording["pixel_size_um"],
            rois,
        )

    def apply_roi_layout(self, project_id: str, layout_id: str) -> dict[str, Any]:
        recording = self.db.get_recording(project_id)
        layout = self.db.get_roi_layout(layout_id)
        scale_x = recording["width"] / max(layout["width"], 1)
        scale_y = recording["height"] / max(layout["height"], 1)
        for item in layout["rois"]:
            self.db.add_roi(
                project_id,
                item["class_name"],
                item["label"],
                scale_geometry(item["geometry"], scale_x, scale_y),
                confidence=1.0,
                status="accepted",
                source="layout",
                color=item.get("color")
                or self._next_roi_color(project_id, item["class_name"]),
            )
        self.db.update_project(project_id, status="review")
        return self.project_payload(project_id)

    def set_events(self, project_id: str, events: list[dict[str, Any]]) -> list[dict]:
        self.db.replace_events(project_id, events)
        with self.db.connect() as conn:
            conn.execute(
                """
                DELETE FROM traces WHERE roi_id IN
                (SELECT id FROM rois WHERE project_id = ?)
                """,
                (project_id,),
            )
        return self.db.list_events(project_id)

    def get_or_measure_trace(
        self,
        project_id: str,
        roi_id: str,
        baseline: tuple[float, float] | None = None,
        background_method: str = "local",
    ) -> dict[str, Any]:
        project = self.db.get_project(project_id)
        recording = self.db.get_recording(project_id)
        roi = self.db.get_roi(roi_id)
        if roi["class_name"] == "background":
            raise BackgroundRoiError(
                "Select a Soma, Axon, or Stim ROI to calculate fluorescence; "
                "the Background ROI is used for subtraction."
            )
        rois = self.db.list_rois(project_id, include_hidden=False)
        events = self.db.list_events(project_id)
        timestamps = np.asarray(recording["timestamps_s"], dtype=float)
        selected_baseline = baseline or default_baseline(timestamps, events)
        background_roi = self.background_roi(project_id)
        cache_method = (
            f"manual_background:{background_roi['id']}:"
            f"r{background_roi['revision']}:dff_v2"
        )
        existing = self.db.get_trace(roi_id)
        if (
            existing is not None
            and existing["method"] == cache_method
            and existing["baseline_start_s"] == selected_baseline[0]
            and existing["baseline_end_s"] == selected_baseline[1]
        ):
            return existing
        try:
            trace = measure_trace(
                str(Path(project["project_dir"]) / "movie.zarr"),
                roi["geometry"],
                background_roi["geometry"],
                recording["timestamps_s"],
                recording["pixel_size_um"] or 1.0,
                recording["shifts"],
                [
                    item["geometry"]
                    for item in rois
                    if item["status"] != "rejected"
                ],
                selected_baseline,
                events,
                background_method,
            )
        except RuntimeError as exc:
            if not _is_cache_corruption(exc):
                raise
            raise CacheCorruptionError(
                "This project's cached movie is damaged. "
                "Click Repair cached movie to rebuild it from the original recording; "
                "your ROIs will be preserved."
            ) from exc
        self.db.replace_trace(
            roi_id,
            cache_method,
            selected_baseline[0],
            selected_baseline[1],
            trace,
        )
        return self.db.get_trace(roi_id) or {"data": trace}
