# ApuExport native accelerators

This directory contains optional C extensions used to accelerate profile-to-centroid processing:

- `_centroid2d_accel.pyd` / `centroid2d_accel.c`: the no-gap 2D centroid path used for Thermo RAW profile scans.
- `_centroid_accel*.pyd` / `centroid_accel.c`: the sparse, gap-aware centroid path used for SCIEX WIFF profile scans.

The Python implementation remains available as a fallback when either extension is unavailable. The PyInstaller spec copies these extensions beside the packaged `native` package.
