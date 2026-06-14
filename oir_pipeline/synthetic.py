from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
from scipy import ndimage


@dataclass
class SyntheticMovie:
    movie: np.ndarray
    timestamps_s: np.ndarray
    rois: list[dict]
    masks: dict[str, np.ndarray]
    shifts: np.ndarray
    stimulus_s: float


def generate_synthetic_movie(
    seed: int = 7,
    frames: int = 80,
    shape: tuple[int, int] = (256, 256),
    pixel_size_um: float = 0.2,
) -> SyntheticMovie:
    rng = np.random.default_rng(seed)
    height, width = shape
    soma = np.zeros(shape, dtype=np.uint8)
    cv2.ellipse(soma, (78, 130), (25, 22), -12, 0, 360, 1, -1)
    axon = np.zeros(shape, dtype=np.uint8)
    points = np.asarray(
        [[94, 126], [122, 110], [150, 92], [181, 98], [215, 76]], dtype=np.int32
    )
    cv2.polylines(axon, [points], False, 1, 4)
    puncta = np.zeros(shape, dtype=np.uint8)
    punctum_centers = [(126, 108), (153, 93), (183, 98), (213, 77)]
    for center in punctum_centers:
        cv2.circle(puncta, center, 5, 1, -1)
    distractors = np.zeros(shape, dtype=np.uint8)
    cv2.circle(distractors, (205, 190), 6, 1, -1)
    cv2.circle(distractors, (35, 45), 5, 1, -1)
    base = (
        160
        + soma.astype(float) * 650
        + axon.astype(float) * 280
        + puncta.astype(float) * 430
        + distractors.astype(float) * 500
    )
    base = ndimage.gaussian_filter(base, 1.4)
    yy, xx = np.mgrid[:height, :width]
    base += 40 * (xx / width) + 20 * (yy / height)
    timestamps = np.arange(frames) * 0.5
    stimulus_s = 12.0
    response = np.where(
        timestamps >= stimulus_s,
        0.38 * np.exp(-(timestamps - stimulus_s) / 10),
        0,
    )
    movie = np.empty((frames, height, width), dtype=np.uint16)
    shifts = np.empty((frames, 2), dtype=float)
    for index, time_s in enumerate(timestamps):
        bleaching = np.exp(-time_s / 180)
        signal = base * bleaching
        signal += soma.astype(float) * 500 * response[index]
        signal += axon.astype(float) * 260 * np.roll(response, 1)[index]
        signal += puncta.astype(float) * 380 * np.roll(response, 2)[index]
        shift = np.asarray(
            [2.3 * np.sin(index / 14), 1.7 * np.cos(index / 17)]
        )
        shifts[index] = shift
        signal = ndimage.shift(signal, -shift, order=1, mode="nearest")
        noisy = rng.poisson(np.maximum(signal, 0)) + rng.normal(0, 7, shape)
        movie[index] = np.clip(noisy, 0, 65535).astype(np.uint16)
    rois = [
        {
            "class_name": "soma",
            "label": "Soma truth",
            "geometry": {
                "type": "ellipse",
                "center": [78, 130],
                "radii": [25, 22],
                "rotation": -12,
            },
        },
        {
            "class_name": "axon",
            "label": "Axon truth",
            "geometry": {
                "type": "polyline",
                "points": points.astype(float).tolist(),
                "width_um": 0.8,
            },
        },
    ]
    rois.extend(
        {
            "class_name": "punctum",
            "label": f"Punctum truth {index + 1}",
            "geometry": {
                "type": "ellipse",
                "center": list(center),
                "radii": [5, 5],
                "rotation": 0,
            },
        }
        for index, center in enumerate(punctum_centers)
    )
    return SyntheticMovie(
        movie=movie,
        timestamps_s=timestamps,
        rois=rois,
        masks={
            "soma": soma.astype(bool),
            "axon": axon.astype(bool),
            "punctum": puncta.astype(bool),
            "distractors": distractors.astype(bool),
        },
        shifts=shifts,
        stimulus_s=stimulus_s,
    )
