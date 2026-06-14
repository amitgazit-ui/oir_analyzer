from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import cv2
import numpy as np
from scipy import ndimage
from skimage import exposure, feature, filters, measure, morphology, registration, segmentation

from .geometry import geometry_to_mask, mask_to_polygon, ordered_skeleton_points
from .zarr_compat import zarr


ProgressCallback = Callable[[float, str], None]


@dataclass(frozen=True, slots=True)
class DetectionParameters:
    max_shift_px: float = 30.0
    soma_diameter_um: tuple[float, float] = (4.0, 25.0)
    soma_min_circularity: float = 0.42
    soma_min_solidity: float = 0.72
    axon_width_um: float = 0.8
    axon_min_length_um: float = 4.0
    punctum_radius_um: tuple[float, float] = (0.25, 1.5)
    punctum_max_axon_distance_um: float = 1.2
    axon_duplicate_overlap_fraction: float = 0.65
    axon_duplicate_tolerance_um: float = 0.9
    high_confidence: float = 0.72

    def as_dict(self) -> dict:
        return {
            "max_shift_px": self.max_shift_px,
            "soma_diameter_um": list(self.soma_diameter_um),
            "soma_min_circularity": self.soma_min_circularity,
            "soma_min_solidity": self.soma_min_solidity,
            "axon_width_um": self.axon_width_um,
            "axon_min_length_um": self.axon_min_length_um,
            "punctum_radius_um": list(self.punctum_radius_um),
            "punctum_max_axon_distance_um": self.punctum_max_axon_distance_um,
            "axon_duplicate_overlap_fraction": self.axon_duplicate_overlap_fraction,
            "axon_duplicate_tolerance_um": self.axon_duplicate_tolerance_um,
            "high_confidence": self.high_confidence,
        }


def normalize_image(image: np.ndarray) -> np.ndarray:
    p1, p99 = np.percentile(image, (1, 99.7))
    return np.clip((image - p1) / max(p99 - p1, 1e-6), 0, 1).astype(np.float32)


def register_movie(
    store_path: str,
    parameters: DetectionParameters,
    progress: ProgressCallback | None = None,
) -> list[list[float]]:
    callback = progress or (lambda _fraction, _message: None)
    root = zarr.open_group(store_path, mode="a")
    movie = root["raw"]
    frames, height, width = movie.shape
    sample_count = min(frames, 20)
    sample_indices = np.linspace(0, frames - 1, sample_count).round().astype(int)
    reference = np.median(
        np.stack([normalize_image(movie[index]) for index in sample_indices]), axis=0
    )
    scale = min(1.0, 512 / max(height, width))
    ref_small = cv2.resize(reference, None, fx=scale, fy=scale)
    shifts: list[list[float]] = []
    sum_image = np.zeros((height, width), dtype=np.float64)
    sum_sq = np.zeros((height, width), dtype=np.float64)
    for index in range(frames):
        frame = np.asarray(movie[index], dtype=np.float32)
        moving = cv2.resize(normalize_image(frame), None, fx=scale, fy=scale)
        shift, _, _ = registration.phase_cross_correlation(
            ref_small, moving, upsample_factor=5
        )
        shift = np.asarray(shift, dtype=float) / scale
        shift = np.clip(
            shift, -parameters.max_shift_px, parameters.max_shift_px
        )
        shifts.append([float(shift[0]), float(shift[1])])
        registered = ndimage.shift(
            frame, shift=shift, order=1, mode="nearest", prefilter=False
        )
        sum_image += registered
        sum_sq += registered.astype(np.float64) ** 2
        callback(
            (index + 1) / frames,
            f"Registering frame {index + 1} of {frames}",
        )
    mean = (sum_image / frames).astype(np.float32)
    std = np.sqrt(np.maximum(sum_sq / frames - mean.astype(float) ** 2, 0)).astype(
        np.float32
    )
    root.create_dataset("mean_registered", data=mean, overwrite=True)
    root.create_dataset("std_registered", data=std, overwrite=True)
    root.create_dataset(
        "shifts",
        data=np.asarray(shifts, dtype=np.float32),
        chunks=(min(256, frames), 2),
        overwrite=True,
    )
    return shifts


def _soma_candidates(
    mean: np.ndarray,
    pixel_size_um: float,
    parameters: DetectionParameters,
) -> tuple[list[dict], np.ndarray]:
    norm = normalize_image(mean)
    smooth = filters.gaussian(norm, sigma=max(1, 0.35 / pixel_size_um))
    threshold = max(filters.threshold_otsu(smooth), np.quantile(smooth, 0.86))
    binary = smooth > threshold
    binary = morphology.closing(binary, morphology.disk(2))
    minimum_soma_area = max(
        20,
        int(np.pi * (parameters.soma_diameter_um[0] / 3 / pixel_size_um) ** 2),
    )
    binary = morphology.remove_small_objects(
        binary,
        max_size=minimum_soma_area - 1,
    )
    distance = ndimage.distance_transform_edt(binary)
    min_distance = max(3, int(parameters.soma_diameter_um[0] / pixel_size_um / 3))
    peaks = feature.peak_local_max(
        distance,
        min_distance=min_distance,
        labels=binary,
        exclude_border=False,
    )
    markers = np.zeros(binary.shape, dtype=np.int32)
    for index, (y, x) in enumerate(peaks, 1):
        markers[y, x] = index
    if not peaks.size:
        labels = measure.label(binary)
    else:
        markers = ndimage.label(markers > 0)[0]
        labels = segmentation.watershed(-distance, markers, mask=binary)
    rois: list[dict] = []
    soma_mask = np.zeros(binary.shape, dtype=bool)
    for region in measure.regionprops(labels, intensity_image=norm):
        diameter_um = region.equivalent_diameter_area * pixel_size_um
        perimeter = max(region.perimeter, 1)
        circularity = 4 * np.pi * region.area / (perimeter * perimeter)
        if not (
            parameters.soma_diameter_um[0]
            <= diameter_um
            <= parameters.soma_diameter_um[1]
        ):
            continue
        if circularity < parameters.soma_min_circularity:
            continue
        if region.solidity < parameters.soma_min_solidity:
            continue
        component = labels == region.label
        soma_mask |= component
        shape_score = min(1.0, circularity / 0.85) * min(1.0, region.solidity)
        intensity_score = min(1.0, region.intensity_mean / max(threshold, 1e-6))
        confidence = float(np.clip(0.65 * shape_score + 0.35 * intensity_score, 0, 1))
        rois.append(
            {
                "class_name": "soma",
                "geometry": mask_to_polygon(component),
                "confidence": confidence,
                "status": "pending",
                "source": "automatic",
            }
        )
    return rois, soma_mask


def _axon_candidates(
    mean: np.ndarray,
    std: np.ndarray,
    soma_mask: np.ndarray,
    pixel_size_um: float,
    parameters: DetectionParameters,
) -> tuple[list[dict], np.ndarray]:
    structural = normalize_image(mean)
    activity = exposure.equalize_adapthist(normalize_image(std), clip_limit=0.02)
    enhanced = 0.78 * structural + 0.22 * activity
    sigmas = tuple(
        value
        for value in np.linspace(
            max(0.6, 0.15 / pixel_size_um),
            max(1.2, 0.65 / pixel_size_um),
            4,
        )
    )
    ridges = filters.frangi(enhanced, sigmas=sigmas, black_ridges=False)
    excluded = morphology.dilation(
        soma_mask, morphology.disk(max(2, int(0.8 / pixel_size_um)))
    )
    valid = ridges[~excluded]
    if not valid.size:
        return [], np.zeros(mean.shape, dtype=bool)
    threshold = max(filters.threshold_otsu(valid), np.quantile(valid, 0.92))
    axon = ridges > threshold
    axon &= ~excluded
    minimum_axon_area = max(
        8, int(parameters.axon_min_length_um / pixel_size_um)
    )
    axon = morphology.remove_small_objects(
        axon, max_size=minimum_axon_area - 1
    )
    skeleton = morphology.skeletonize(axon)
    labels = measure.label(skeleton, connectivity=2)
    rois: list[dict] = []
    kept = np.zeros(mean.shape, dtype=bool)
    min_length_px = parameters.axon_min_length_um / pixel_size_um
    for region in measure.regionprops(labels):
        component = labels == region.label
        points = ordered_skeleton_points(component)
        if len(points) < 2:
            continue
        point_array = np.asarray(points, dtype=float)
        line_length_px = float(
            np.linalg.norm(np.diff(point_array, axis=0), axis=1).sum()
        )
        if line_length_px < min_length_px:
            continue
        kept |= component
        ridge_score = float(np.mean(ridges[component]) / max(threshold, 1e-6))
        length_score = min(1.0, line_length_px / max(min_length_px * 4, 1))
        branch_pixels = 0
        for y, x in np.argwhere(component):
            linked = component[
                max(0, y - 1) : y + 2,
                max(0, x - 1) : x + 2,
            ].sum() - 1
            branch_pixels += linked > 2
        branch_penalty = min(0.35, branch_pixels / max(component.sum(), 1))
        confidence = float(
            np.clip(
                0.65 * min(1, ridge_score)
                + 0.35 * length_score
                - branch_penalty,
                0,
                1,
            )
        )
        rois.append(
            {
                "class_name": "axon",
                "geometry": {
                    "type": "polyline",
                    "points": points,
                    "width_um": parameters.axon_width_um,
                },
                "confidence": confidence,
                "status": "pending",
                "source": "automatic",
            }
        )
    return rois, kept


def _punctum_candidates(
    mean: np.ndarray,
    skeleton: np.ndarray,
    pixel_size_um: float,
    parameters: DetectionParameters,
) -> list[dict]:
    norm = normalize_image(mean)
    min_sigma = max(0.8, parameters.punctum_radius_um[0] / pixel_size_um / np.sqrt(2))
    max_sigma = max(
        min_sigma + 0.2,
        parameters.punctum_radius_um[1] / pixel_size_um / np.sqrt(2),
    )
    blobs = feature.blob_log(
        norm,
        min_sigma=min_sigma,
        max_sigma=max_sigma,
        num_sigma=8,
        threshold=0.035,
        overlap=0.35,
    )
    distance = ndimage.distance_transform_edt(~skeleton) * pixel_size_um
    rois: list[dict] = []
    for y, x, sigma in blobs:
        iy, ix = int(round(y)), int(round(x))
        if not (0 <= iy < mean.shape[0] and 0 <= ix < mean.shape[1]):
            continue
        axon_distance = float(distance[iy, ix])
        if axon_distance > parameters.punctum_max_axon_distance_um:
            continue
        radius = float(np.sqrt(2) * sigma)
        local = norm[
            max(0, iy - int(radius)) : iy + int(radius) + 1,
            max(0, ix - int(radius)) : ix + int(radius) + 1,
        ]
        intensity_score = float(np.clip(local.mean() / 0.65, 0, 1))
        proximity_score = 1 - axon_distance / parameters.punctum_max_axon_distance_um
        confidence = float(np.clip(0.55 * intensity_score + 0.45 * proximity_score, 0, 1))
        rois.append(
            {
                "class_name": "punctum",
                "geometry": {
                    "type": "ellipse",
                    "center": [float(x), float(y)],
                    "radii": [radius, radius],
                    "rotation": 0,
                },
                "confidence": confidence,
                "status": "pending",
                "source": "automatic",
            }
        )
    return rois


def suppress_overlapping_axons(
    axons: list[dict],
    shape: tuple[int, int],
    pixel_size_um: float,
    overlap_fraction: float,
    tolerance_um: float,
) -> list[dict]:
    if len(axons) < 2:
        return axons
    tolerance_px = max(1, int(round(tolerance_um / max(pixel_size_um, 1e-6))))
    ordered = sorted(axons, key=lambda item: item["confidence"], reverse=True)
    kept: list[tuple[dict, np.ndarray]] = []
    for candidate in ordered:
        skeleton = morphology.skeletonize(
            geometry_to_mask(candidate["geometry"], shape, pixel_size_um)
        )
        if not skeleton.any():
            continue
        duplicate = False
        for _accepted, accepted_skeleton in kept:
            accepted_near = morphology.dilation(
                accepted_skeleton, morphology.disk(tolerance_px)
            )
            candidate_near = morphology.dilation(
                skeleton, morphology.disk(tolerance_px)
            )
            candidate_coverage = float(
                np.logical_and(skeleton, accepted_near).sum() / skeleton.sum()
            )
            accepted_coverage = float(
                np.logical_and(accepted_skeleton, candidate_near).sum()
                / accepted_skeleton.sum()
            )
            if max(candidate_coverage, accepted_coverage) >= overlap_fraction:
                duplicate = True
                break
        if not duplicate:
            kept.append((candidate, skeleton))
    return [item for item, _skeleton in kept]


def detect_structures(
    store_path: str,
    pixel_size_um: float,
    parameters: DetectionParameters | None = None,
    soma_hint_geometries: list[dict] | None = None,
) -> list[dict]:
    params = parameters or DetectionParameters()
    root = zarr.open_group(store_path, mode="r")
    mean_key = "mean_registered" if "mean_registered" in root else "mean_raw"
    std_key = "std_registered" if "std_registered" in root else "std_raw"
    mean = np.asarray(root[mean_key])
    std = np.asarray(root[std_key])
    soma_rois, soma_mask = _soma_candidates(mean, pixel_size_um, params)
    for geometry in soma_hint_geometries or []:
        soma_mask |= geometry_to_mask(geometry, mean.shape, pixel_size_um)
    axon_rois, skeleton = _axon_candidates(
        mean, std, soma_mask, pixel_size_um, params
    )
    axon_rois = suppress_overlapping_axons(
        axon_rois,
        mean.shape,
        pixel_size_um,
        params.axon_duplicate_overlap_fraction,
        params.axon_duplicate_tolerance_um,
    )
    puncta = _punctum_candidates(mean, skeleton, pixel_size_um, params)
    rois = soma_rois + axon_rois + puncta
    counters: dict[str, int] = {}
    for roi in rois:
        class_name = roi["class_name"]
        counters[class_name] = counters.get(class_name, 0) + 1
        prefix = {"soma": "Soma", "axon": "Axon", "punctum": "Punctum"}[class_name]
        roi["label"] = f"{prefix} {counters[class_name]}"
        roi["visible"] = roi["confidence"] >= params.high_confidence
    return rois
