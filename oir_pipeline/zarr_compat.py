"""Compatibility loader for the Zarr 2 / numcodecs combination in this project."""

import numcodecs.blosc as _blosc

if not hasattr(_blosc, "cbuffer_sizes") and hasattr(_blosc, "_cbuffer_sizes"):
    _blosc.cbuffer_sizes = _blosc._cbuffer_sizes
if not hasattr(_blosc, "cbuffer_metainfo") and hasattr(_blosc, "_cbuffer_metainfo"):
    _blosc.cbuffer_metainfo = _blosc._cbuffer_metainfo

import zarr

__all__ = ["zarr"]
