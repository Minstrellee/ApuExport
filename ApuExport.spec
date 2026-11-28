# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path
import importlib.util
import os
import sys

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules


block_cipher = None

if "SPECPATH" in globals():
    project_dir = Path(SPECPATH).resolve()
else:
    project_dir = Path(__file__).resolve().parent

# OpenTIMS imports the vendor bridge through Python's SQLite extension during
# PyInstaller analysis. In conda, these DLLs live in Library/bin rather than
# DLLs; expose that directory before dependency inspection.
conda_library_bin = Path(sys.prefix) / "Library" / "bin"
if conda_library_bin.is_dir():
    os.environ["PATH"] = str(conda_library_bin) + os.pathsep + os.environ.get("PATH", "")


def safe_collect_dynamic_libs(package):
    try:
        return collect_dynamic_libs(package)
    except Exception:
        return []


def safe_collect_submodules(package):
    try:
        return collect_submodules(package)
    except Exception:
        return []


def package_file(package, *parts):
    spec = importlib.util.find_spec(package)
    if spec is None or spec.origin is None:
        return None
    path = Path(spec.origin).resolve().parent.joinpath(*parts)
    return path if path.exists() else None


runtime_binaries = []

native_dir = project_dir / "native"
thermo_raw_centroid_extension = native_dir / "_centroid2d_accel.pyd"
if thermo_raw_centroid_extension.is_file():
    runtime_binaries.append((str(thermo_raw_centroid_extension), "native"))

sciex_wiff_centroid_extensions = sorted(native_dir.glob("_centroid_accel*.pyd"))
for sciex_wiff_centroid_extension in sciex_wiff_centroid_extensions:
    runtime_binaries.append((str(sciex_wiff_centroid_extension), "native"))

# Conda keeps the native SQLite, FFI and OpenSSL dependencies outside the
# Python DLL directory.  Put the exact runtime libraries beside the EXE so
# the packaged reader can start on machines without the build environment.
for name in ("sqlite3.dll", "ffi.dll", "libssl-3-x64.dll", "libcrypto-3-x64.dll"):
    path = conda_library_bin / name
    if path.is_file():
        runtime_binaries.append((str(path), "."))

package_binaries = []
for package in ["pythonnet", "clr_loader", "opentimspy", "cryptography", "zstandard"]:
    package_binaries += safe_collect_dynamic_libs(package)

bridge_dll = package_file("opentims_bruker_bridge", "win64", "timsdata.dll")
if bridge_dll is not None:
    package_binaries.append((str(bridge_dll), "opentims_bruker_bridge/win64"))

hiddenimports = [
    "clr",
    "pythonnet",
    "clr_loader",
    "cffi",
    "numpy",
    "pandas",
    "opentimspy",
    "opentimspy.opentims",
    "opentims_bruker_bridge",
    "cryptography",
    "cryptography.hazmat.primitives.ciphers.aead",
    "zstandard",
    "native",
    "native._centroid2d_accel",
    "native._centroid_accel",
]
for package in ["opentimspy", "opentims_bruker_bridge", "cryptography", "zstandard"]:
    hiddenimports += safe_collect_submodules(package)

excludes = [
    "pyarrow",
    "matplotlib",
    "PIL",
    "Pillow",
    "tkinter",
    "tcl",
    "tk",
    "tqdm",
    "timspy",
    "scipy",
    "sklearn",
    "IPython",
    "jupyter",
    "notebook",
    "pytest",
]

datas = []

a = Analysis(
    ["ApuExport.py"],
    pathex=[str(project_dir), str(project_dir.parent)],
    binaries=runtime_binaries + package_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ApuExport",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ApuExport",
)
