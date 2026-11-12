"""
OIR Fluorescence Analyzer v2
- Paired soma and axon marking via clicks on image
- Full neuron segmentation (soma + dendrites) per marked cell
- Per-neuron ΔF/F graphs + combined graph
- Background auto-detected from unmarked dark regions
- No dashed lines in graphs
"""

import os, io, uuid, zipfile, traceback, tempfile, base64
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
from matplotlib.colors import to_hex
import cv2
from scipy import ndimage
from skimage import filters, morphology, measure, segmentation
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.chart import LineChart, Reference
from openpyxl.utils import get_column_letter
from flask import Flask, render_template, request, jsonify, send_file

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024

RESULTS_DIR = Path(tempfile.gettempdir()) / "oir_results_v2"
RESULTS_DIR.mkdir(exist_ok=True)

# Store loaded stacks temporarily keyed by session id
STACK_CACHE = {}

NEURON_COLORS = [
    "#4f8ef7", "#2ecc71", "#e74c3c", "#f39c12",
    "#9b59b6", "#1abc9c", "#e67e22", "#3498db",
    "#ff6b9d", "#00d2d3"
]

# ── Image loading ──────────────────────────────────────────────

def load_oir(filepath):
    ext = Path(filepath).suffix.lower()
    try:
        from aicsimageio import AICSImage
        if ext in {".oir", ".oib", ".oif"}:
            from aicsimageio.readers.bioformats_reader import BioformatsReader
            img = AICSImage(filepath, reader=BioformatsReader)
        else:
            img = AICSImage(filepath)
        data = img.get_image_data("TYX", C=0)
        return np.squeeze(data).astype(np.float32)
    except Exception as e1:
        try:
            import tifffile
            data = tifffile.imread(filepath).astype(np.float32)
            return _normalize_axes(data)
        except Exception as e2:
            raise RuntimeError(f"Cannot load file.\nAICS: {e1}\ntifffile: {e2}")

def _normalize_axes(data):
    if data.ndim == 2:   return data[np.newaxis]
    if data.ndim == 3:
        if data.shape[0] <= 4 and data.shape[1] > 16: return data[0:1]
        return data
    if data.ndim == 4:   return data[:, 0, :, :]
    if data.ndim == 5:   return data[:, 0, 0, :, :]
    raise ValueError(f"Unexpected shape {data.shape}")

# ── Neuron segmentation from seed point ───────────────────────

def segment_neuron_from_seed(mean_img, seed_x, seed_y, all_previous_masks=None):
    """
    Given a click point (seed), flood-fill to capture the whole neuron
    including soma and dendrites.
    Returns a boolean mask.
    """
    H, W = mean_img.shape

    # Normalise
    vmin, vmax = np.percentile(mean_img, (1, 99))
    norm = np.clip((mean_img - vmin) / (vmax - vmin + 1e-9), 0, 1).astype(np.float32)

    # Smooth
    blurred = cv2.GaussianBlur(norm, (5, 5), 1.5)

    # Threshold: keep everything above a local adaptive threshold
    # Use the seed pixel's intensity as reference — anything within
    # a generous range of it is "neuron"
    sy, sx = int(seed_y), int(seed_x)
    sy = np.clip(sy, 0, H - 1)
    sx = np.clip(sx, 0, W - 1)

    seed_val = blurred[sy, sx]
    # Threshold: pixels above 30% of seed value
    thresh = max(0.08, seed_val * 0.30)
    binary = (blurred > thresh).astype(np.uint8)

    # Connected component containing the seed
    labeled, n = ndimage.label(binary)
    if n == 0:
        return np.zeros((H, W), dtype=bool)

    seed_label = labeled[sy, sx]
    if seed_label == 0:
        # Use the bright connected component nearest to the clicked point.
        bright_y, bright_x = np.nonzero(labeled)
        nearest_idx = np.argmin((bright_y - sy) ** 2 + (bright_x - sx) ** 2)
        seed_label = int(labeled[bright_y[nearest_idx], bright_x[nearest_idx]])

    mask = (labeled == seed_label)

    # Morphological cleanup
    mask = morphology.binary_closing(mask, morphology.disk(2))
    mask = ndimage.binary_fill_holes(mask)
    mask = morphology.remove_small_objects(mask, min_size=30)

    # Remove overlap with previously segmented neurons
    if all_previous_masks:
        for prev in all_previous_masks:
            mask = mask & ~prev

    return mask

def segment_neuron_regions(mean_img, soma, axon, all_previous_masks=None):
    """Return separate soma and axon masks guided by paired points."""
    H, W = mean_img.shape
    soma_component = segment_neuron_from_seed(
        mean_img, soma["x"] * W, soma["y"] * H
    )
    axon_component = segment_neuron_from_seed(
        mean_img, axon["x"] * W, axon["y"] * H
    )

    sy = int(np.clip(soma["y"] * H, 0, H - 1))
    sx = int(np.clip(soma["x"] * W, 0, W - 1))
    yy, xx = np.ogrid[:H, :W]
    soma_radius = max(5, int(round(min(H, W) * 0.035)))
    soma_window = (xx - sx) ** 2 + (yy - sy) ** 2 <= soma_radius ** 2
    soma_mask = soma_component & soma_window
    soma_mask = morphology.binary_closing(soma_mask, morphology.disk(2))
    soma_mask = ndimage.binary_fill_holes(soma_mask)

    ay = int(np.clip(axon["y"] * H, 0, H - 1))
    ax = int(np.clip(axon["x"] * W, 0, W - 1))
    axon_radius = max(4, int(round(min(H, W) * 0.025)))
    axon_window = (xx - ax) ** 2 + (yy - ay) ** 2 <= axon_radius ** 2

    # Measure the selected distal axon/synaptic region, not every process in
    # the same connected neuron. The soma exclusion keeps the ROIs independent.
    soma_exclusion = morphology.binary_dilation(
        soma_mask, morphology.disk(max(2, soma_radius // 3))
    )
    axon_mask = axon_component & axon_window & ~soma_exclusion
    axon_mask = morphology.binary_closing(axon_mask, morphology.disk(1))
    axon_mask = morphology.remove_small_objects(axon_mask, min_size=8)

    if all_previous_masks:
        for prev in all_previous_masks:
            soma_mask &= ~prev
            axon_mask &= ~prev

    return soma_mask, axon_mask

def compute_background_mask(mean_img, all_neuron_masks):
    """Background = dark pixels not in any neuron."""
    combined = np.zeros(mean_img.shape, dtype=bool)
    for m in all_neuron_masks:
        combined |= m

    # Dilate combined mask slightly to avoid halo
    excluded = morphology.binary_dilation(combined, morphology.disk(5))

    # Background = low intensity in non-neuron area
    non_neuron = ~excluded
    if non_neuron.sum() < 100:
        non_neuron = ~combined

    if not non_neuron.any():
        raise ValueError("No background pixels remain after neuron segmentation")

    thresh = np.percentile(mean_img[non_neuron], 75)
    bg_mask = non_neuron & (mean_img <= thresh)
    if not bg_mask.any():
        raise ValueError("Could not identify a background region")
    return bg_mask

# ── Fluorescence measurement ──────────────────────────────────

def measure_neuron(stack, mask, bg_mask, frame_interval):
    raise ValueError("Legacy analysis is disabled: use app_pipeline.py with verified timing, explicit baseline and recorded events.")
    if not mask.any():
        raise ValueError("A selected neuron produced an empty ROI")
    if not bg_mask.any():
        raise ValueError("The background ROI is empty")

    T = stack.shape[0]
    time = np.arange(T) * frame_interval

    f_cell = np.array([stack[t][mask].mean() for t in range(T)])
    f_bg   = np.array([stack[t][bg_mask].mean() for t in range(T)])
    f_corr = f_cell - f_bg

    if not np.all(np.isfinite(f_corr)):
        raise ValueError("The selected ROI contains invalid fluorescence values")

    n_base = max(1, int(0.10 * T))
    f0 = f_corr[np.argsort(f_corr)[:n_base]].mean()
    if not np.isfinite(f0) or abs(f0) < 1e-9:
        finite_mean = float(np.mean(f_corr))
        f0 = finite_mean if np.isfinite(finite_mean) and abs(finite_mean) >= 1e-9 else 1.0

    df_f = (f_corr - f0) / f0
    if not np.all(np.isfinite(df_f)):
        raise ValueError("Could not calculate finite ΔF/F values for the selected ROI")

    return {
        "time": time,
        "F_cell": f_cell,
        "F_background": f_bg,
        "F_corrected": f_corr,
        "F0": float(f0),
        "dF_over_F": df_f,
    }

# ── Image → base64 for sending to browser ────────────────────

def img_to_b64(fig):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight",
                facecolor=fig.get_facecolor())
    buf.seek(0)
    return base64.b64encode(buf.read()).decode()

# ── Mean projection PNG (false colour) ───────────────────────

def mean_img_to_b64(mean_img):
    fig, ax = plt.subplots(figsize=(6, 6), facecolor="#0f1117")
    p1, p99 = np.percentile(mean_img, (1, 99))
    ax.imshow(mean_img, cmap="inferno", vmin=p1, vmax=p99, interpolation="nearest")
    ax.axis("off")
    plt.tight_layout(pad=0)
    b64 = img_to_b64(fig)
    plt.close(fig)
    return b64

# ── Overlay PNG showing all segmented neurons ─────────────────

def make_overlay_b64(mean_img, region_masks, bg_mask):
    fig, ax = plt.subplots(figsize=(6, 6), facecolor="#0f1117")
    p1, p99 = np.percentile(mean_img, (1, 99))
    ax.imshow(mean_img, cmap="gray", vmin=p1, vmax=p99, interpolation="nearest")

    patches = []
    for i, regions in enumerate(region_masks):
        hex_col = NEURON_COLORS[i % len(NEURON_COLORS)]
        rgb = tuple(int(hex_col.lstrip("#")[j:j+2], 16) / 255 for j in (0, 2, 4))
        soma_rgba = np.zeros((*mean_img.shape, 4), dtype=np.float32)
        soma_rgba[regions["soma"]] = [*rgb, 0.55]
        ax.imshow(soma_rgba, interpolation="nearest")
        ax.contour(regions["soma"].astype(float), levels=[0.5],
                   colors=[hex_col], linewidths=2.0)

        axon_rgba = np.zeros((*mean_img.shape, 4), dtype=np.float32)
        axon_rgba[regions["axon"]] = [*rgb, 0.22]
        ax.imshow(axon_rgba, interpolation="nearest")
        ax.contour(regions["axon"].astype(float), levels=[0.5],
                   colors=[hex_col], linewidths=1.0, linestyles="dotted")
        patches.append(mpatches.Patch(
            color=hex_col, alpha=0.8, label=f"Neuron {i+1}: soma / axon"
        ))

    if bg_mask is not None:
        bg_rgba = np.zeros((*mean_img.shape, 4), dtype=np.float32)
        bg_rgba[bg_mask] = [1.0, 1.0, 0.0, 0.3]
        ax.imshow(bg_rgba, interpolation="nearest")
        patches.append(mpatches.Patch(color="yellow", alpha=0.6, label="Background ROI"))

    ax.legend(handles=patches, loc="lower right", fontsize=7,
              framealpha=0.6, facecolor="#1a1d27", labelcolor="white")
    ax.set_title("Segmented ROIs", color="white", fontsize=11, fontweight="bold", pad=6)
    ax.axis("off")
    plt.tight_layout(pad=0.2)
    b64 = img_to_b64(fig)
    plt.close(fig)
    return b64

# ── Graphs ─────────────────────────────────────────────────────

def make_graphs_b64(neuron_results):
    n = len(neuron_results)
    fig, axes = plt.subplots(n + 1, 2,
                              figsize=(14, 4 * (n + 1)),
                              facecolor="#0f1117",
                              gridspec_kw={"hspace": 0.55, "wspace": 0.35})
    if n == 0:
        plt.close(fig)
        return None

    # Ensure axes is always 2D
    if n + 1 == 1:
        axes = axes[np.newaxis, :]

    label_kw = dict(color="#aab0c8", fontsize=9)
    title_kw = dict(color="white", fontsize=10, fontweight="bold", pad=6)

    def style_ax(ax, title, xlabel, ylabel):
        ax.set_facecolor("#1a1d27")
        ax.set_title(title, **title_kw)
        ax.set_xlabel(xlabel, **label_kw)
        ax.set_ylabel(ylabel, **label_kw)
        ax.tick_params(colors="#7b82a0", labelsize=8)
        for spine in ax.spines.values():
            spine.set_edgecolor("#2d3150")
        ax.grid(True, alpha=0.2, color="#2d3150")

    # Per-neuron rows
    for i, res in enumerate(neuron_results):
        col = NEURON_COLORS[i % len(NEURON_COLORS)]
        soma = res["soma"]
        axon = res["axon"]
        time = soma["time"]

        # Left: background-corrected fluorescence
        ax = axes[i][0]
        ax.plot(time, soma["F_corrected"], color=col, lw=2.2, label="Soma")
        ax.plot(time, axon["F_corrected"], color=col, lw=1.8,
                linestyle=":", label="Axon / synaptic end")
        style_ax(ax, f"Neuron {i+1} — Soma vs Axon", "Time (s)", "Corrected intensity")
        ax.legend(fontsize=7, framealpha=0.5, facecolor="#1a1d27", labelcolor="white")

        # Right: normalized response and peak delay
        ax2 = axes[i][1]
        soma_df = soma["dF_over_F"]
        axon_df = axon["dF_over_F"]
        ax2.plot(time, soma_df, color=col, lw=2.2, label="Soma ΔF/F₀")
        ax2.plot(time, axon_df, color=col, lw=1.8, linestyle=":",
                 label="Axon ΔF/F₀")
        ax2.axhline(0, color="#2d3150", lw=0.8)
        delay = time[int(np.argmax(axon_df))] - time[int(np.argmax(soma_df))]
        style_ax(ax2, f"Neuron {i+1} — Propagation (peak delay {delay:.3g} s)",
                 "Time (s)", "ΔF/F₀")
        ax2.legend(fontsize=7, framealpha=0.5, facecolor="#1a1d27", labelcolor="white")

    # Bottom combined row
    ax_l = axes[n][0]
    ax_r = axes[n][1]
    for i, res in enumerate(neuron_results):
        col = NEURON_COLORS[i % len(NEURON_COLORS)]
        soma = res["soma"]
        axon = res["axon"]
        ax_l.plot(soma["time"], soma["dF_over_F"], color=col, lw=1.8,
                  label=f"N{i+1} soma")
        ax_r.plot(axon["time"], axon["dF_over_F"], color=col, lw=1.8,
                  linestyle=":", label=f"N{i+1} axon")

    style_ax(ax_l, "All Soma Responses", "Time (s)", "ΔF/F₀")
    style_ax(ax_r, "All Axon Responses", "Time (s)", "ΔF/F₀")
    ax_l.axhline(0, color="#2d3150", lw=0.8)
    ax_r.axhline(0, color="#2d3150", lw=0.8)
    for ax in (ax_l, ax_r):
        ax.legend(fontsize=7, framealpha=0.5, facecolor="#1a1d27", labelcolor="white")

    fig.suptitle("OIR Fluorescence Analysis", color="white",
                 fontsize=13, fontweight="bold", y=1.005)

    b64 = img_to_b64(fig)
    plt.close(fig)
    return b64

# ── Excel export ───────────────────────────────────────────────

def make_xlsx(neuron_results, out_path):
    wb = openpyxl.Workbook()
    hfill = PatternFill("solid", fgColor="1F4E79")
    hfont = Font(color="FFFFFF", bold=True, name="Arial", size=10)
    bdr   = Border(bottom=Side(style="thin", color="AAAAAA"),
                   right=Side(style="thin", color="AAAAAA"))
    fills = [PatternFill("solid", fgColor=c) for c in ["D6E4F0", "EBF5FB"]]

    for i, res in enumerate(neuron_results):
        soma = res["soma"]
        axon = res["axon"]
        ws = wb.create_sheet(f"Neuron {i+1}") if i > 0 else wb.active
        ws.title = f"Neuron {i+1}"
        hdrs = ["Frame", "Time (s)", "Background", "Soma raw",
                "Soma corrected", "Soma ΔF/F₀", "Axon raw",
                "Axon corrected", "Axon ΔF/F₀"]
        widths = [8, 12, 14, 14, 16, 14, 14, 16, 14]
        for c, (h, w) in enumerate(zip(hdrs, widths), 1):
            cell = ws.cell(1, c, h)
            cell.font = hfont; cell.fill = hfill
            cell.alignment = Alignment(horizontal="center")
            ws.column_dimensions[get_column_letter(c)].width = w

        for j in range(len(soma["time"])):
            row = j + 2
            f = fills[j % 2]
            vals = [
                j + 1, round(float(soma["time"][j]), 4),
                round(float(soma["F_background"][j]), 4),
                round(float(soma["F_cell"][j]), 4),
                round(float(soma["F_corrected"][j]), 4),
                round(float(soma["dF_over_F"][j]), 6),
                round(float(axon["F_cell"][j]), 4),
                round(float(axon["F_corrected"][j]), 4),
                round(float(axon["dF_over_F"][j]), 6),
            ]
            for c, v in enumerate(vals, 1):
                cell = ws.cell(row, c, v)
                cell.fill = f; cell.border = bdr
                cell.alignment = Alignment(horizontal="center")
        ws.freeze_panes = "A2"

    # Summary sheet
    ws_s = wb.create_sheet("Summary")
    ws_s.column_dimensions["A"].width = 25
    ws_s.column_dimensions["B"].width = 16
    row = 1
    for i, res in enumerate(neuron_results):
        soma = res["soma"]
        axon = res["axon"]
        peak_delay = (
            axon["time"][int(np.argmax(axon["dF_over_F"]))]
            - soma["time"][int(np.argmax(soma["dF_over_F"]))]
        )
        ws_s.cell(row, 1, f"=== Neuron {i+1} ===").font = Font(bold=True, name="Arial")
        row += 1
        for label, val in [
            ("Soma F0", round(soma["F0"], 3)),
            ("Soma peak ΔF/F₀", round(float(soma["dF_over_F"].max()), 4)),
            ("Axon F0", round(axon["F0"], 3)),
            ("Axon peak ΔF/F₀", round(float(axon["dF_over_F"].max()), 4)),
            ("Axon peak delay (s)", round(float(peak_delay), 4)),
        ]:
            ws_s.cell(row, 1, label)
            ws_s.cell(row, 2, val)
            row += 1
        row += 1

    wb.save(out_path)

# ── Flask routes ───────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index_v2.html")

@app.route("/upload", methods=["POST"])
def upload():
    """Upload file, return mean-projection image + session id."""
    if "file" not in request.files:
        return jsonify({"error": "No file"}), 400
    f = request.files["file"]
    suffix = Path(f.filename).suffix.lower()
    if suffix not in (".oir", ".oib", ".oif", ".tif", ".tiff"):
        return jsonify({"error": f"Unsupported: {suffix}"}), 400

    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    f.save(tmp.name); tmp.close()

    try:
        stack = load_oir(tmp.name)
        if stack.ndim != 3 or stack.shape[0] == 0:
            raise ValueError(f"Expected a non-empty TYX image stack, got shape {stack.shape}")
        if not np.all(np.isfinite(stack)):
            raise ValueError("The image stack contains NaN or infinite pixel values")
        session_id = str(uuid.uuid4())[:8]
        STACK_CACHE[session_id] = stack
        mean_img = stack.mean(axis=0)
        b64 = mean_img_to_b64(mean_img)
        T, H, W = stack.shape[0], stack.shape[-2], stack.shape[-1]
        return jsonify({
            "session_id": session_id,
            "image_b64": b64,
            "n_frames": T,
            "height": H,
            "width": W,
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500
    finally:
        os.unlink(tmp.name)

@app.route("/analyze", methods=["POST"])
def analyze():
    """Receive paired soma/axon points, segment neurons, measure, return results."""
    data = request.get_json(silent=True) or {}
    session_id    = data.get("session_id")
    neurons       = data.get("neurons", [])  # [{soma: {x, y}, axon: {x, y}}, ...]
    try:
        frame_interval = float(data.get("frame_interval", 1.0))
    except (TypeError, ValueError):
        return jsonify({"error": "Frame interval must be a positive number"}), 400

    if session_id not in STACK_CACHE:
        return jsonify({"error": "Session expired — re-upload the file"}), 400
    if not neurons:
        return jsonify({"error": "No neurons marked — select a soma and axon for at least one cell"}), 400
    if not np.isfinite(frame_interval) or frame_interval <= 0:
        return jsonify({"error": "Frame interval must be a positive number"}), 400

    for i, neuron in enumerate(neurons):
        if not neuron.get("soma") or not neuron.get("axon"):
            return jsonify({"error": f"Neuron {i + 1} needs both a soma and an axon point"}), 400
        for point_name in ("soma", "axon"):
            point = neuron[point_name]
            try:
                x, y = float(point["x"]), float(point["y"])
            except (KeyError, TypeError, ValueError):
                return jsonify({"error": f"Neuron {i + 1} has an invalid {point_name} point"}), 400
            if not np.isfinite(x) or not np.isfinite(y) or not (0 <= x <= 1 and 0 <= y <= 1):
                return jsonify({"error": f"Neuron {i + 1} has an invalid {point_name} point"}), 400
            point["x"], point["y"] = x, y

    stack = STACK_CACHE[session_id]
    mean_img = stack.mean(axis=0)

    # Segment soma and axon as separate, non-overlapping ROIs.
    region_masks = []
    occupied_masks = []
    for i, neuron in enumerate(neurons):
        soma_mask, axon_mask = segment_neuron_regions(
            mean_img, neuron["soma"], neuron["axon"], occupied_masks
        )
        if not soma_mask.any():
            return jsonify({
                "error": f"Neuron {i + 1} produced an empty soma ROI. Move its soma marker onto the cell body."
            }), 400
        if not axon_mask.any():
            return jsonify({
                "error": f"Neuron {i + 1} produced an empty axon ROI. Move its axon marker onto a visible process or synaptic end."
            }), 400
        regions = {"soma": soma_mask, "axon": axon_mask}
        region_masks.append(regions)
        occupied_masks.append(soma_mask | axon_mask)

    try:
        bg_mask = compute_background_mask(mean_img, occupied_masks)
        neuron_results = []
        for regions in region_masks:
            neuron_results.append({
                "soma": measure_neuron(
                    stack, regions["soma"], bg_mask, frame_interval
                ),
                "axon": measure_neuron(
                    stack, regions["axon"], bg_mask, frame_interval
                ),
            })
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    # Build outputs
    job_id  = str(uuid.uuid4())[:8]
    out_dir = RESULTS_DIR / job_id
    out_dir.mkdir(exist_ok=True)

    overlay_b64 = make_overlay_b64(mean_img, region_masks, bg_mask)
    graphs_b64  = make_graphs_b64(neuron_results)

    # Save PNGs
    raw_path     = str(out_dir / "01_raw_image.png")
    overlay_path = str(out_dir / "02_roi_overlay.png")
    graphs_path  = str(out_dir / "03_graphs.png")
    xlsx_path    = str(out_dir / "04_data.xlsx")
    zip_path     = str(out_dir / "results.zip")

    # Raw image PNG
    fig, ax = plt.subplots(figsize=(6, 6), facecolor="#0f1117")
    p1, p99 = np.percentile(mean_img, (1, 99))
    ax.imshow(mean_img, cmap="inferno", vmin=p1, vmax=p99, interpolation="nearest")
    ax.axis("off"); plt.tight_layout(pad=0)
    fig.savefig(raw_path, dpi=150, bbox_inches="tight"); plt.close(fig)

    Path(overlay_path).write_bytes(base64.b64decode(overlay_b64))
    Path(graphs_path).write_bytes(base64.b64decode(graphs_b64))

    make_xlsx(neuron_results, xlsx_path)

    with zipfile.ZipFile(zip_path, "w") as zf:
        for fp in [raw_path, overlay_path, graphs_path, xlsx_path]:
            zf.write(fp, Path(fp).name)

    stats = []
    for i, result in enumerate(neuron_results):
        soma = result["soma"]
        axon = result["axon"]
        soma_peak_idx = int(np.argmax(soma["dF_over_F"]))
        axon_peak_idx = int(np.argmax(axon["dF_over_F"]))
        stats.append({
            "soma_f0": round(soma["F0"], 3),
            "soma_max_df": round(float(soma["dF_over_F"].max()), 4),
            "axon_f0": round(axon["F0"], 3),
            "axon_max_df": round(float(axon["dF_over_F"].max()), 4),
            "peak_delay_s": round(float(
                axon["time"][axon_peak_idx] - soma["time"][soma_peak_idx]
            ), 4),
            "soma_area_px": int(region_masks[i]["soma"].sum()),
            "axon_area_px": int(region_masks[i]["axon"].sum()),
        })

    return jsonify({
        "job_id":       job_id,
        "overlay_b64":  overlay_b64,
        "graphs_b64":   graphs_b64,
        "neuron_stats": stats,
        "n_neurons":    len(neurons),
        "colors":       [NEURON_COLORS[i % len(NEURON_COLORS)] for i in range(len(neurons))],
    })

@app.route("/download/<job_id>/<filename>")
def download(job_id, filename):
    path = RESULTS_DIR / job_id / filename
    if not path.exists(): return "Not found", 404
    return send_file(str(path), as_attachment=True, download_name=filename)

if __name__ == "__main__":
    app.run(debug=True, port=5050)
