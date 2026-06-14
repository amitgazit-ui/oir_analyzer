from __future__ import annotations

import cv2
import heapq
import numpy as np
from scipy import ndimage
from skimage import measure, morphology


def mask_to_polygon(mask: np.ndarray, max_points: int = 120) -> dict:
    contours = measure.find_contours(mask.astype(float), 0.5)
    if not contours:
        return {"type": "polygon", "points": []}
    contour = max(contours, key=len)
    step = max(1, len(contour) // max_points)
    points = [[float(x), float(y)] for y, x in contour[::step]]
    return {"type": "polygon", "points": points}


def ordered_skeleton_points(mask: np.ndarray, max_points: int = 180) -> list[list[float]]:
    coords = np.argwhere(mask)
    if not len(coords):
        return []
    coord_set = {tuple(point) for point in coords}
    neighbors: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for point in coord_set:
        y, x = point
        neighbors[point] = [
            (yy, xx)
            for yy in range(y - 1, y + 2)
            for xx in range(x - 1, x + 2)
            if (yy, xx) in coord_set and (yy, xx) != point
        ]
    endpoints = [point for point, linked in neighbors.items() if len(linked) == 1]

    def farthest(start: tuple[int, int]):
        distances = {start: 0.0}
        previous: dict[tuple[int, int], tuple[int, int]] = {}
        queue = [(0.0, start)]
        while queue:
            distance, point = heapq.heappop(queue)
            if distance != distances.get(point):
                continue
            for linked in neighbors[point]:
                step = float(np.hypot(linked[0] - point[0], linked[1] - point[1]))
                candidate = distance + step
                if candidate < distances.get(linked, float("inf")):
                    distances[linked] = candidate
                    previous[linked] = point
                    heapq.heappush(queue, (candidate, linked))
        destination = max(distances, key=distances.get)
        return destination, previous

    seed = endpoints[0] if endpoints else tuple(coords[0])
    start, _ = farthest(seed)
    end, previous = farthest(start)
    path = [end]
    while path[-1] != start:
        parent = previous.get(path[-1])
        if parent is None:
            break
        path.append(parent)
    path.reverse()
    if len(path) > max_points:
        indices = np.linspace(0, len(path) - 1, max_points).round().astype(int)
        path = [path[index] for index in np.unique(indices)]
    return [[float(x), float(y)] for y, x in path]


def geometry_to_mask(
    geometry: dict,
    shape: tuple[int, int],
    pixel_size_um: float = 1.0,
) -> np.ndarray:
    height, width = shape
    mask = np.zeros(shape, dtype=np.uint8)
    kind = geometry.get("type")
    if kind == "ellipse":
        center = geometry.get("center", [0, 0])
        radii = geometry.get("radii", [1, 1])
        cv2.ellipse(
            mask,
            (int(round(center[0])), int(round(center[1]))),
            (max(1, int(round(radii[0]))), max(1, int(round(radii[1])))),
            float(geometry.get("rotation", 0)),
            0,
            360,
            1,
            -1,
        )
    elif kind == "polygon":
        points = np.asarray(geometry.get("points", []), dtype=np.float32)
        if len(points) >= 3:
            cv2.fillPoly(mask, [np.round(points).astype(np.int32)], 1)
    elif kind == "polyline":
        points = np.asarray(geometry.get("points", []), dtype=np.float32)
        if len(points) >= 2:
            width_px = max(
                1,
                int(
                    round(
                        geometry.get("width_px")
                        or geometry.get("width_um", 0.8) / max(pixel_size_um, 1e-6)
                    )
                ),
            )
            cv2.polylines(
                mask,
                [np.round(points).astype(np.int32)],
                False,
                1,
                thickness=width_px,
            )
    elif kind == "brush":
        radius = max(1, int(round(geometry.get("radius_px", 5))))
        for point in geometry.get("points", []):
            cv2.circle(mask, tuple(np.round(point).astype(int)), radius, 1, -1)
    return mask.astype(bool)


def shifted_mask(mask: np.ndarray, shift_yx: tuple[float, float]) -> np.ndarray:
    return ndimage.shift(
        mask.astype(np.uint8),
        shift=shift_yx,
        order=0,
        mode="constant",
        cval=0,
        prefilter=False,
    ).astype(bool)


def scale_geometry(geometry: dict, scale_x: float, scale_y: float) -> dict:
    result = {
        key: value
        for key, value in geometry.items()
        if key not in {"center", "radii", "points", "radius_px", "width_px"}
    }
    if "center" in geometry:
        result["center"] = [
            float(geometry["center"][0]) * scale_x,
            float(geometry["center"][1]) * scale_y,
        ]
    if "radii" in geometry:
        result["radii"] = [
            float(geometry["radii"][0]) * scale_x,
            float(geometry["radii"][1]) * scale_y,
        ]
    if "points" in geometry:
        result["points"] = [
            [float(point[0]) * scale_x, float(point[1]) * scale_y]
            for point in geometry["points"]
        ]
    if "radius_px" in geometry:
        result["radius_px"] = float(geometry["radius_px"]) * (
            scale_x + scale_y
        ) / 2
    if "width_px" in geometry:
        result["width_px"] = float(geometry["width_px"]) * (
            scale_x + scale_y
        ) / 2
    return result


def local_ring(mask: np.ndarray, inner_px: int, outer_px: int) -> np.ndarray:
    inner = morphology.dilation(mask, morphology.disk(max(1, inner_px)))
    outer = morphology.dilation(mask, morphology.disk(max(inner_px + 1, outer_px)))
    return outer & ~inner


def split_polyline(
    points: list[list[float]], segment_length_px: float
) -> list[list[list[float]]]:
    if len(points) < 2 or segment_length_px <= 0:
        return []
    result: list[list[list[float]]] = []
    current = [list(points[0])]
    remaining = float(segment_length_px)
    start = np.asarray(points[0], dtype=float)
    for endpoint_raw in points[1:]:
        endpoint = np.asarray(endpoint_raw, dtype=float)
        vector = endpoint - start
        distance = float(np.linalg.norm(vector))
        if distance == 0:
            continue
        direction = vector / distance
        while distance >= remaining:
            split = start + direction * remaining
            current.append(split.tolist())
            result.append(current)
            current = [split.tolist()]
            start = split
            vector = endpoint - start
            distance = float(np.linalg.norm(vector))
            if distance == 0:
                break
            direction = vector / distance
            remaining = float(segment_length_px)
        if distance > 0:
            current.append(endpoint.tolist())
            remaining -= distance
            start = endpoint
    if len(current) >= 2:
        result.append(current)
    return result
