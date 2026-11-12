from __future__ import annotations

import base64
import io
import os
import tempfile

cache_root = os.path.join(tempfile.gettempdir(), "oir_pipeline_cache")
os.makedirs(cache_root, exist_ok=True)
os.environ.setdefault("MPLCONFIGDIR", os.path.join(cache_root, "matplotlib"))
os.environ.setdefault("XDG_CACHE_HOME", cache_root)
os.makedirs(os.environ["MPLCONFIGDIR"], exist_ok=True)
import numpy as np
from PIL import Image

from .colors import roi_color
from .geometry import geometry_to_mask
from .processing import normalize_image
from .zarr_compat import zarr


def _pyplot():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def preview_png(store_path: str, registered: bool = True) -> bytes:
    root = zarr.open_group(store_path, mode="r")
    key = (
        "mean_registered"
        if registered and "mean_registered" in root
        else "mean_raw"
    )
    image = (normalize_image(np.asarray(root[key])) * 255).astype(np.uint8)
    output = np.stack(
        [
            np.clip(image.astype(np.uint16) * 2, 0, 255),
            image,
            np.clip(image.astype(np.uint16) // 3, 0, 255),
        ],
        axis=-1,
    ).astype(np.uint8)
    buffer = io.BytesIO()
    Image.fromarray(output).save(buffer, format="PNG")
    return buffer.getvalue()


def overlay_png(
    store_path: str,
    rois: list[dict],
    pixel_size_um: float,
) -> bytes:
    plt = _pyplot()
    root = zarr.open_group(store_path, mode="r")
    image = np.asarray(
        root["mean_registered" if "mean_registered" in root else "mean_raw"]
    )
    fig, ax = plt.subplots(figsize=(8, 7), dpi=140)
    ax.imshow(image, cmap="gray", vmin=np.percentile(image, 1), vmax=np.percentile(image, 99.7))
    class_indices: dict[str, int] = {}
    for roi in rois:
        if not roi.get("visible", 1) or roi.get("status") == "rejected":
            continue
        mask = geometry_to_mask(roi["geometry"], image.shape, pixel_size_um)
        if mask.any():
            class_name = roi["class_name"]
            index = class_indices.get(class_name, 0)
            color = roi.get("color") or roi_color(class_name, index)
            class_indices[class_name] = index + 1
            ax.contour(mask.astype(float), levels=[0.5], colors=[color], linewidths=1)
            ys, xs = np.nonzero(mask)
            ax.text(
                float(xs.mean()),
                float(ys.mean()),
                roi["label"],
                color=color,
                fontsize=6,
                bbox={"facecolor": "black", "alpha": 0.45, "pad": 1},
            )
    ax.axis("off")
    fig.tight_layout(pad=0)
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", bbox_inches="tight")
    plt.close(fig)
    return buffer.getvalue()


def png_data_url(payload: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


def frame_png(store_path: str, frame_index: int, shifts=None) -> bytes:
    """Display a movie frame in the same registered coordinates as ROI overlays."""
    from scipy.ndimage import shift
    root = zarr.open_group(store_path, mode='r')
    if not 0 <= frame_index < root['raw'].shape[0]:
        raise ValueError('Frame index is outside the movie (zero-based).')
    frame = np.asarray(root['raw'][frame_index], dtype=float)
    if shifts:
        frame = shift(frame, shifts[frame_index], order=1, mode='constant', cval=0)
    image = (normalize_image(frame) * 255).astype(np.uint8)
    buffer = io.BytesIO()
    Image.fromarray(image).save(buffer, format='PNG')
    return buffer.getvalue()
