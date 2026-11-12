"""Fast review suggestions from cached summaries, never automatic acceptance."""
import numpy as np
from scipy import ndimage


def background_candidates(mean, std, rois, pixel_size_um):
    from .geometry import geometry_to_mask
    mean, std = np.asarray(mean, float), np.asarray(std, float)
    usable = np.isfinite(mean) & np.isfinite(std) & (mean > 0)
    if not usable.any():
        return []
    excluded = ~usable | (mean > np.percentile(mean[usable], 70))
    for roi in rois:
        if roi.get("status") != "rejected" and roi["class_name"] != "background":
            excluded |= geometry_to_mask(roi["geometry"], mean.shape, pixel_size_um)
    excluded = ndimage.binary_dilation(excluded, iterations=2)
    size = max(4, min(round(10 / max(pixel_size_um, 1e-6)), min(mean.shape) // 6))
    candidates = []
    for y in range(2, mean.shape[0] - size - 2, max(2, size // 2)):
        for x in range(2, mean.shape[1] - size - 2, max(2, size // 2)):
            patch = np.s_[y:y+size, x:x+size]
            if excluded[patch].any():
                continue
            score = float(np.mean(mean[patch]) + np.mean(std[patch]))
            candidates.append((score, x, y))
    selected = []
    for score, x, y in sorted(candidates):
        if any(abs(x - xx) < size * 2 and abs(y - yy) < size * 2 for _, xx, yy in selected):
            continue
        selected.append((score, x, y))
        if len(selected) == 3:
            break
    return [{"type": "polygon", "points": [[x,y],[x+size-1,y],[x+size-1,y+size-1],[x,y+size-1]]}
            for _, x, y in selected]
