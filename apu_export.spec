# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path
import importlib.util

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules


block_cipher = None

if "SPECPATH" in globals():
    project_dir = Path(SPECPATH).resolve()
else:
    project_dir = Path(__file__).resolve().parent
lib_dir = project_dir / "lib"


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


local_binaries = []
if lib_dir.exists():
    for path in sorted(lib_dir.iterdir()):
        if path.is_file():
            # ApuExport uses opentimspy's packaged Windows Bruker bridge DLL.
            # The local official timsdata.dll is large and is not loaded by the current code path.
            if path.name.lower() == "timsdata.dll":
                continue
            local_binaries.append((str(path), "lib"))

package_binaries = []
for package in ["pythonnet", "clr_loader", "opentimspy"]:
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
]
for package in ["opentimspy", "opentims_bruker_bridge"]:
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
schema_doc = project_dir / "apu_export_summary_json_schema.md"
if schema_doc.exists():
    datas.append((str(schema_doc), "."))

a = Analysis(
    ["apu_export.py"],
    pathex=[str(project_dir)],
    binaries=local_binaries + package_binaries,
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
