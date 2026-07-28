from __future__ import annotations


PRESENTATION_CLASSES = ("soma", "axon", "stim")

HIGH_CONTRAST_COLORS = (
    "#E41A1C",
    "#377EB8",
    "#4DAF4A",
    "#984EA3",
    "#FF7F00",
    "#00A6D6",
    "#A65628",
    "#F781BF",
    "#6A3D9A",
    "#1B9E77",
    "#D95F02",
    "#7570B3",
)

ROI_COLOR_PALETTES = {
    "soma": (
        "#b2182b",
        "#d6604d",
        "#ef8a62",
        "#f4a582",
        "#ca0020",
        "#f46d43",
    ),
    "axon": (
        "#08306b",
        "#08519c",
        "#2171b5",
        "#4292c6",
        "#6baed6",
        "#3182bd",
    ),
    "stim": (
        "#7b2cbf",
        "#9d4edd",
        "#c77dff",
        "#5a189a",
    ),
    "background": ("#4d4d4d", "#737373", "#969696"),
    "axon_segment": ("#6baed6", "#9ecae1", "#c6dbef"),
    "punctum": ("#f16913", "#fd8d3c", "#fdae6b"),
    "unknown": ("#756bb1", "#9e9ac8", "#bcbddc"),
}

LEGACY_COLORS = {
    color.upper()
    for palette in ROI_COLOR_PALETTES.values()
    for color in palette
}


def roi_color(class_name: str, index: int) -> str:
    if class_name in PRESENTATION_CLASSES:
        return HIGH_CONTRAST_COLORS[index % len(HIGH_CONTRAST_COLORS)]
    palette = ROI_COLOR_PALETTES.get(class_name, ROI_COLOR_PALETTES["unknown"])
    return palette[index % len(palette)]


def is_legacy_color(value: str | None) -> bool:
    return bool(value and value.upper() in LEGACY_COLORS)


def color_without_hash(value: str) -> str:
    return value.removeprefix("#").upper()
