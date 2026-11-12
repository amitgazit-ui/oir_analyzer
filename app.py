"""
OIR Fluorescence Analyzer - Flask Application
Analyzes Olympus OIR/OIB/OIF microscopy files:
- Detects cell body and background ROIs
- Measures fluorescence over time
- Subtracts background
- Generates ΔF/F traces and exports results
"""

import os
import io
import uuid
import zipfile
import traceback
import tempfile
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
from matplotlib.colors import Normalize
from matplotlib.cm import ScalarMappable

import cv2
from scipy import ndimage
from skimage import filters, morphology, segmentation, measure, exposure
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.chart import LineChart, Reference
from openpyxl.utils import get_column_letter

from flask import Flask, render_template, request, jsonify, send_file

try:
    import oiffile
    HAS_OIFFILE = True
except ImportError:
    HAS_OIFFILE = False

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500 MB

RESULTS_DIR = Path(tempfile.gettempdir()) / "oir_results"
RESULTS_DIR.mkdir(exist_ok=True)


# ─────────────────────────────────────────────────────────────
# OIR / OIB / OIF loading
# ─────────────────────────────────────────────────────────────

def load_oir(filepath: str) -> np.ndarray:
    """
    Load an Olympus image file (OIR / OIB / OIF).
    Returns a float32 array with shape (T, Y, X) or (T, C, Y, X).
    """
    ext = Path(filepath).suffix.lower()

    if ext in (".oib", ".oif") and HAS_OIFFILE:
        with oiffile.OifFile(filepath) as f:
            data = f.asarray()  # axes vary; typically TCYX or TZYX or TYX
        data = np.squeeze(data).astype(np.float32)
        return _normalize_axes(data)

    # Fallback: try tifffile for .oir / .tif containers
    import tifffile
    data = tifffile.imread(filepath).astype(np.float32)
    return _normalize_axes(data)


def _normalize_axes(data: np.ndarray) -> np.ndarray:
    """
    Ensure output is (T, Y, X).
    If there is a channel axis, pick the first channel (or average if 2+).
    """
    if data.ndim == 2:          # single Y×X frame
        return data[np.newaxis]  # → (1, Y, X)
    if data.ndim == 3:          # T×Y×X  or  C×Y×X  or  1×Y×X
        # Heuristic: if first dim << second, likely (C, Y, X)
        if data.shape[0] <= 4 and data.shape[1] > 16 and data.shape[2] > 16:
            return data[0:1]    # one channel → (1, Y, X)
        return data             # treat as T×Y×X
    if data.ndim == 4:          # T×C×Y×X
        return data[:, 0, :, :]  # first channel → (T, Y, X)
    if data.ndim == 5:          # T×Z×C×Y×X  or similar
        return data[:, 0, 0, :, :]
    raise ValueError(f"Unexpected data shape {data.shape}")


# ─────────────────────────────────────────────────────────────
# Cell + background detection
# ─────────────────────────────────────────────────────────────

def detect_rois(stack: np.ndarray):
    """
    Detect cell body mask and background mask from the time-averaged image.

    Returns
    -------
    mean_img   : 2-D float32, time-averaged projection
    cell_mask  : bool array, True = cell body
    bg_mask    : bool array, True = background region
    labels     : int array for visualisation (0=bg_roi, 1=cell, 2=excluded)
    """
    mean_img = stack.mean(axis=0)

    # Normalise to [0, 1] for processing
    vmin, vmax = np.percentile(mean_img, (1, 99))
    norm = np.clip((mean_img - vmin) / (vmax - vmin + 1e-9), 0, 1)

    # ── Cell segmentation ──────────────────────────────────────
    # Gentle Gaussian blur then Otsu threshold
    blurred = filters.gaussian(norm, sigma=2)
    thresh = filters.threshold_otsu(blurred)
    binary = blurred > thresh

    # Keep only the largest connected component (main cell body)
    labeled, n = ndimage.label(binary)
    if n == 0:
        # Fallback: use top-20% intensity
        thresh2 = np.percentile(norm, 80)
        binary = norm > thresh2
        labeled, n = ndimage.label(binary)

    sizes = ndimage.sum(binary, labeled, range(1, n + 1))
    largest = np.argmax(sizes) + 1
    cell_mask = labeled == largest

    # Morphological cleanup
    cell_mask = morphology.binary_closing(cell_mask, morphology.disk(3))
    cell_mask = ndimage.binary_fill_holes(cell_mask)
    cell_mask = morphology.remove_small_objects(cell_mask, min_size=50)

    # ── Background region ──────────────────────────────────────
    # Dilate cell by a margin, then take the ring just outside as BG
    dilated = morphology.binary_dilation(cell_mask, morphology.disk(20))
    ring = dilated & ~cell_mask

    # Background = low-intensity pixels in the ring
    bg_thresh = np.percentile(mean_img[ring], 75)
    bg_mask = ring & (mean_img <= bg_thresh)

    # Label map for visualisation
    vis = np.zeros(mean_img.shape, dtype=np.uint8)
    vis[bg_mask] = 1    # background ROI
    vis[cell_mask] = 2  # cell body

    return mean_img, cell_mask, bg_mask, vis


# ─────────────────────────────────────────────────────────────
# Fluorescence measurement
# ─────────────────────────────────────────────────────────────

def measure_fluorescence(stack: np.ndarray, cell_mask: np.ndarray,
                         bg_mask: np.ndarray, frame_interval: float = 1.0):
    raise ValueError("Legacy analysis is disabled: use app_pipeline.py with verified timing, explicit baseline and recorded events.")
    """
    Measure mean fluorescence per frame for cell and background ROIs,
    compute background-subtracted F and ΔF/F₀.

    Returns a dict of 1-D arrays (all length T).
    """
    T = stack.shape[0]
    time = np.arange(T) * frame_interval

    f_cell = np.array([stack[t][cell_mask].mean() for t in range(T)])
    f_bg   = np.array([stack[t][bg_mask].mean()   for t in range(T)])

    f_corr = f_cell - f_bg          # background-subtracted

    # F₀ = mean of quietest 10 % of frames (baseline)
    n_baseline = max(1, int(0.10 * T))
    sorted_idx = np.argsort(f_corr)
    f0 = f_corr[sorted_idx[:n_baseline]].mean()
    if f0 == 0:
        f0 = f_corr.mean() or 1.0

    df_over_f = (f_corr - f0) / f0

    return {
        "time": time,
        "F_cell": f_cell,
        "F_background": f_bg,
        "F_corrected": f_corr,
        "F0": float(f0),
        "dF_over_F": df_over_f,
    }


# ─────────────────────────────────────────────────────────────
# Plotting helpers
# ─────────────────────────────────────────────────────────────

def make_raw_image_png(mean_img: np.ndarray, out_path: str):
    """Save a clean false-colour image of the mean projection."""
    fig, ax = plt.subplots(figsize=(6, 6), dpi=150)
    p1, p99 = np.percentile(mean_img, (1, 99))
    im = ax.imshow(mean_img, cmap="inferno", vmin=p1, vmax=p99, interpolation="nearest")
    plt.colorbar(im, ax=ax, fraction=0.046, pad=0.04, label="Intensity (a.u.)")
    ax.set_title("Mean Projection", fontsize=13, fontweight="bold")
    ax.axis("off")
    plt.tight_layout()
    plt.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)


def make_overlay_png(mean_img: np.ndarray, cell_mask: np.ndarray,
                     bg_mask: np.ndarray, out_path: str):
    """Save image with cell (cyan) and background (yellow) ROI overlays."""
    fig, ax = plt.subplots(figsize=(6, 6), dpi=150)
    p1, p99 = np.percentile(mean_img, (1, 99))
    ax.imshow(mean_img, cmap="gray", vmin=p1, vmax=p99, interpolation="nearest")

    # Colour overlays
    cell_rgba = np.zeros((*mean_img.shape, 4), dtype=np.float32)
    cell_rgba[cell_mask] = [0.0, 1.0, 1.0, 0.35]   # cyan, semi-transparent

    bg_rgba = np.zeros((*mean_img.shape, 4), dtype=np.float32)
    bg_rgba[bg_mask] = [1.0, 1.0, 0.0, 0.45]       # yellow

    ax.imshow(cell_rgba, interpolation="nearest")
    ax.imshow(bg_rgba,   interpolation="nearest")

    # Contour lines
    ax.contour(cell_mask.astype(float), levels=[0.5], colors=["cyan"],  linewidths=1.5)
    ax.contour(bg_mask.astype(float),   levels=[0.5], colors=["yellow"], linewidths=1.0)

    patch_cell = mpatches.Patch(color="cyan",   alpha=0.7, label="Cell body ROI")
    patch_bg   = mpatches.Patch(color="yellow", alpha=0.7, label="Background ROI")
    ax.legend(handles=[patch_cell, patch_bg], loc="lower right",
              fontsize=9, framealpha=0.7)

    ax.set_title("Detected ROIs", fontsize=13, fontweight="bold")
    ax.axis("off")
    plt.tight_layout()
    plt.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)


def make_graphs_png(results: dict, frame_interval: float, out_path: str):
    """Save a 2-panel graph: Fluorescence over time + ΔF/F."""
    time    = results["time"]
    f_cell  = results["F_cell"]
    f_bg    = results["F_background"]
    f_corr  = results["F_corrected"]
    df_f    = results["dF_over_F"]
    f0      = results["F0"]

    fig, axes = plt.subplots(2, 1, figsize=(10, 7), dpi=150,
                              gridspec_kw={"hspace": 0.45})

    # ─ Panel 1: raw & corrected fluorescence ─────────────────
    ax = axes[0]
    ax.plot(time, f_cell,  color="#1f77b4", lw=1.5, label="Cell (raw)")
    ax.plot(time, f_bg,    color="#ff7f0e", lw=1.2, ls="--", label="Background")
    ax.plot(time, f_corr,  color="#2ca02c", lw=2.0, label="Cell − BG")
    ax.axhline(f0, color="gray", lw=1.0, ls=":", label=f"F₀ = {f0:.1f}")
    ax.set_xlabel(f"Time ({frame_interval} s / frame × frame index)", fontsize=10)
    ax.set_ylabel("Fluorescence Intensity (a.u.)", fontsize=10)
    ax.set_title("Fluorescence Over Time", fontsize=12, fontweight="bold")
    ax.legend(fontsize=8, framealpha=0.7)
    ax.grid(True, alpha=0.3)
    ax.spines[["top", "right"]].set_visible(False)

    # ─ Panel 2: ΔF/F ──────────────────────────────────────────
    ax2 = axes[1]
    ax2.fill_between(time, df_f, 0, where=(df_f >= 0),
                     color="#2ca02c", alpha=0.25, label="Positive ΔF/F")
    ax2.fill_between(time, df_f, 0, where=(df_f < 0),
                     color="#d62728", alpha=0.25, label="Negative ΔF/F")
    ax2.plot(time, df_f, color="#2ca02c", lw=2.0)
    ax2.axhline(0, color="black", lw=0.8, ls="-")
    ax2.set_xlabel(f"Time ({frame_interval} s / frame × frame index)", fontsize=10)
    ax2.set_ylabel("ΔF/F₀", fontsize=10)
    ax2.set_title("ΔF/F (Background-Subtracted)", fontsize=12, fontweight="bold")
    ax2.legend(fontsize=8, framealpha=0.7)
    ax2.grid(True, alpha=0.3)
    ax2.spines[["top", "right"]].set_visible(False)

    fig.suptitle("Olympus OIR Fluorescence Analysis", fontsize=14,
                 fontweight="bold", y=1.01)
    plt.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)


# ─────────────────────────────────────────────────────────────
# Excel export
# ─────────────────────────────────────────────────────────────

def make_xlsx(results: dict, cell_area_px: int, bg_area_px: int,
              n_frames: int, frame_interval: float, out_path: str):
    """Export all numeric data to a formatted Excel workbook."""
    wb = openpyxl.Workbook()

    # ── Sheet 1: Raw Data ──────────────────────────────────────
    ws = wb.active
    ws.title = "Fluorescence Data"

    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(color="FFFFFF", bold=True, name="Arial", size=10)
    cell_fill   = PatternFill("solid", fgColor="D6E4F0")
    alt_fill    = PatternFill("solid", fgColor="EBF5FB")
    border_thin = Border(
        bottom=Side(style="thin", color="AAAAAA"),
        right=Side(style="thin", color="AAAAAA"),
    )

    headers = ["Frame", "Time (s)", "F Cell (raw)", "F Background",
               "F Corrected (Cell−BG)", "ΔF/F₀"]
    col_widths = [8, 12, 16, 16, 22, 14]

    for c, (h, w) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[get_column_letter(c)].width = w

    ws.row_dimensions[1].height = 18

    time   = results["time"]
    f_cell = results["F_cell"]
    f_bg   = results["F_background"]
    f_corr = results["F_corrected"]
    df_f   = results["dF_over_F"]

    for i in range(len(time)):
        row = i + 2
        fill = cell_fill if i % 2 == 0 else alt_fill
        values = [i + 1, round(float(time[i]), 4),
                  round(float(f_cell[i]), 4),
                  round(float(f_bg[i]), 4),
                  round(float(f_corr[i]), 4),
                  round(float(df_f[i]), 6)]
        for c, v in enumerate(values, 1):
            cell = ws.cell(row=row, column=c, value=v)
            cell.fill = fill
            cell.alignment = Alignment(horizontal="center")
            cell.border = border_thin

    ws.freeze_panes = "A2"

    # ── Sheet 2: Summary Stats ─────────────────────────────────
    ws2 = wb.create_sheet("Summary")
    ws2.column_dimensions["A"].width = 30
    ws2.column_dimensions["B"].width = 20

    summary_rows = [
        ("Parameter", "Value"),
        ("Number of frames", n_frames),
        ("Frame interval (s)", frame_interval),
        ("Total duration (s)", round(float(time[-1]), 2)),
        ("Cell area (pixels)", cell_area_px),
        ("Background area (pixels)", bg_area_px),
        ("F₀ (baseline)", round(float(results["F0"]), 4)),
        ("Mean F cell (raw)", round(float(f_cell.mean()), 4)),
        ("Mean F background", round(float(f_bg.mean()), 4)),
        ("Mean F corrected", round(float(f_corr.mean()), 4)),
        ("Max ΔF/F₀", round(float(df_f.max()), 6)),
        ("Min ΔF/F₀", round(float(df_f.min()), 6)),
        ("Mean ΔF/F₀", round(float(df_f.mean()), 6)),
        ("Std ΔF/F₀", round(float(df_f.std()), 6)),
    ]

    for r, (label, val) in enumerate(summary_rows, 1):
        c1 = ws2.cell(row=r, column=1, value=label)
        c2 = ws2.cell(row=r, column=2, value=val)
        if r == 1:
            for c in (c1, c2):
                c.font = header_font
                c.fill = header_fill
                c.alignment = Alignment(horizontal="center")
        else:
            fill = cell_fill if r % 2 == 0 else alt_fill
            for c in (c1, c2):
                c.fill = fill
                c.border = border_thin

    # ── Sheet 3: dF/F Chart data + embedded chart ─────────────
    ws3 = wb.create_sheet("dF_F Chart")
    ws3["A1"] = "Time (s)"
    ws3["B1"] = "ΔF/F₀"
    for i in range(len(time)):
        ws3.cell(row=i + 2, column=1, value=round(float(time[i]), 4))
        ws3.cell(row=i + 2, column=2, value=round(float(df_f[i]), 6))

    chart = LineChart()
    chart.title = "ΔF/F₀ Over Time"
    chart.style = 10
    chart.y_axis.title = "ΔF/F₀"
    chart.x_axis.title = "Time (s)"
    chart.height = 12
    chart.width  = 22

    data_ref   = Reference(ws3, min_col=2, min_row=1, max_row=len(time) + 1)
    labels_ref = Reference(ws3, min_col=1, min_row=2, max_row=len(time) + 1)
    chart.add_data(data_ref, titles_from_data=True)
    chart.set_categories(labels_ref)
    chart.series[0].graphicalProperties.line.solidFill = "2CA02C"
    chart.series[0].graphicalProperties.line.width = 20000

    ws3.add_chart(chart, "D2")

    wb.save(out_path)


# ─────────────────────────────────────────────────────────────
# Core pipeline
# ─────────────────────────────────────────────────────────────

def run_analysis(filepath: str, frame_interval: float = 1.0) -> dict:
    """Full pipeline: load → detect → measure → export."""
    stack = load_oir(filepath)
    T, H, W = stack.shape[0], stack.shape[-2], stack.shape[-1]

    mean_img, cell_mask, bg_mask, vis_labels = detect_rois(stack)
    fluorescence = measure_fluorescence(stack, cell_mask, bg_mask, frame_interval)

    # Create output directory
    job_id = str(uuid.uuid4())[:8]
    out_dir = RESULTS_DIR / job_id
    out_dir.mkdir(exist_ok=True)

    raw_png     = str(out_dir / "01_raw_image.png")
    overlay_png = str(out_dir / "02_roi_overlay.png")
    graphs_png  = str(out_dir / "03_fluorescence_graphs.png")
    xlsx_path   = str(out_dir / "04_fluorescence_data.xlsx")
    zip_path    = str(out_dir / "results.zip")

    make_raw_image_png(mean_img, raw_png)
    make_overlay_png(mean_img, cell_mask, bg_mask, overlay_png)
    make_graphs_png(fluorescence, frame_interval, graphs_png)
    make_xlsx(fluorescence,
              cell_area_px=int(cell_mask.sum()),
              bg_area_px=int(bg_mask.sum()),
              n_frames=T,
              frame_interval=frame_interval,
              out_path=xlsx_path)

    # Bundle into zip
    with zipfile.ZipFile(zip_path, "w") as zf:
        for f in [raw_png, overlay_png, graphs_png, xlsx_path]:
            zf.write(f, Path(f).name)

    return {
        "job_id":       job_id,
        "n_frames":     T,
        "image_size":   f"{W} × {H}",
        "cell_area_px": int(cell_mask.sum()),
        "bg_area_px":   int(bg_mask.sum()),
        "f0":           round(float(fluorescence["F0"]), 3),
        "max_df_f":     round(float(fluorescence["dF_over_F"].max()), 4),
        "min_df_f":     round(float(fluorescence["dF_over_F"].min()), 4),
        "paths": {
            "raw":     raw_png,
            "overlay": overlay_png,
            "graphs":  graphs_png,
            "xlsx":    xlsx_path,
            "zip":     zip_path,
        }
    }


# ─────────────────────────────────────────────────────────────
# Flask routes
# ─────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/analyze", methods=["POST"])
def analyze():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "Empty filename"}), 400

    frame_interval = float(request.form.get("frame_interval", 1.0))

    suffix = Path(f.filename).suffix.lower()
    if suffix not in (".oir", ".oib", ".oif", ".tif", ".tiff"):
        return jsonify({"error": f"Unsupported file type: {suffix}"}), 400

    # Save upload to tmp
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    f.save(tmp.name)
    tmp.close()

    try:
        result = run_analysis(tmp.name, frame_interval)
        return jsonify(result)
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500
    finally:
        os.unlink(tmp.name)


@app.route("/result/<job_id>/<filename>")
def serve_result(job_id, filename):
    path = RESULTS_DIR / job_id / filename
    if not path.exists():
        return "File not found", 404
    mime = "image/png" if filename.endswith(".png") else (
           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
           if filename.endswith(".xlsx") else "application/zip")
    return send_file(str(path), mimetype=mime, as_attachment=False)


@app.route("/download/<job_id>/<filename>")
def download_result(job_id, filename):
    path = RESULTS_DIR / job_id / filename
    if not path.exists():
        return "File not found", 404
    return send_file(str(path), as_attachment=True, download_name=filename)


if __name__ == "__main__":
    app.run(debug=True, port=5000)
