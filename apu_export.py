#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ApuExport Thermo RAW / Bruker timsTOF .d / SCIEX WIFF / existing MS1-MS2 pair summary and MS1/MS2 exporter.

Usage:
  python apu_export.py --input input.raw --summary
  python apu_export.py --input input.raw --output-dir output_dir --summary --export-ms
  python apu_export.py --input sample.d --output-dir output_dir --summary
  python apu_export.py --input sample.d --output-dir output_dir --export-ms --workers 2 --mz-decimals 5 --intensity-decimals 1
  python apu_export.py --input sample.wiff --output-dir output_dir --export-ms --workers 2
  python apu_export.py --input sample.ms1 --output-dir output_dir --summary --export-ms
  python apu_export.py --input input.raw --output-dir output_dir --export-mzml
  python apu_export.py --input input.raw --output-dir output_dir --export-mgf

The script is self-contained except for Python packages and vendor reader DLLs.
Put DLLs in ./lib next to this script or next to the packaged exe:
  ThermoFisher.CommonCore.Data.dll
  ThermoFisher.CommonCore.RawFileReader.dll
  timsdata.dll
  C_timsTOF_Reader*.dll
  SCIEX ClearCore2 / WIFF reader DLLs
"""

from __future__ import annotations

import argparse
import array
import base64
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zlib
import binascii
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape


PROTON = 1.00727645224
np = None
pd = None


class _CountingUtf8Writer:
    def __init__(self, raw_handle):
        self._raw_handle = raw_handle
        self._offset = 0
        self._sha1 = hashlib.sha1()

    def write(self, text: str) -> None:
        data = text.encode("utf-8")
        self._raw_handle.write(data)
        self._sha1.update(data)
        self._offset += len(data)

    def tell(self) -> int:
        return self._offset

    def checksum(self) -> str:
        return self._sha1.hexdigest()


def _script_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _runtime_internal_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass).resolve()
    return _script_dir()


def _candidate_dll_dirs(user_dir: Optional[str]) -> List[Path]:
    base = _script_dir()
    internal = _runtime_internal_dir()
    dirs = [
        Path(user_dir).resolve() if user_dir else None,
        internal / "lib",
        base / "lib",
        base / "_internal" / "lib",
        base.parent / "lib",
        Path.cwd() / "lib",
    ]
    out: List[Path] = []
    seen = set()
    for item in dirs:
        if item is None:
            continue
        key = str(item).lower()
        if key not in seen:
            out.append(item)
            seen.add(key)
    return out


def _format_dll_search_dirs(user_dir: Optional[str] = None) -> str:
    return "; ".join(str(folder) for folder in _candidate_dll_dirs(user_dir))


def load_thermo_api(dll_dir: Optional[str] = None):
    last_error: Optional[Exception] = None
    for folder in _candidate_dll_dirs(dll_dir):
        data_dll = folder / "ThermoFisher.CommonCore.Data.dll"
        raw_dll = folder / "ThermoFisher.CommonCore.RawFileReader.dll"
        if not data_dll.exists() or not raw_dll.exists():
            continue
        try:
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(str(folder))
            sys.path.insert(0, str(folder))
            import clr  # type: ignore

            clr.AddReference(str(data_dll))
            clr.AddReference(str(raw_dll))
            import ThermoFisher  # type: ignore
            from ThermoFisher.CommonCore.Data.Interfaces import IScanEventBase  # type: ignore
            from ThermoFisher.CommonCore.RawFileReader import RawFileReaderAdapter  # type: ignore

            return ThermoFisher, IScanEventBase, RawFileReaderAdapter, folder
        except Exception as exc:  # pragma: no cover - depends on local DLL runtime
            last_error = exc
    detail = f" Last error: {last_error}" if last_error else ""
    raise RuntimeError("Cannot load Thermo RawFileReader DLLs. Searched DLL directories: " + _format_dll_search_dirs(dll_dir) + "." + detail)


SCIEX_DLLS = [
    "Sciex.Data.SimpleTypes.dll",
    "Sciex.Data.XYData.dll",
    "Sciex.FMan.dll",
    "Sciex.Wiff.dll",
    "Sciex.Clearcore.FMan.dll",
    "Clearcore2.Utility.dll",
    "Clearcore2.Compression.dll",
    "Clearcore2.StructuredStorage.dll",
    "Clearcore2.RawXYProcessing.dll",
    "Clearcore2.InternalRawXYProcessing.dll",
    "Clearcore2.Domain.Acquisition.dll",
    "Clearcore2.Data.CommonInterfaces.dll",
    "Clearcore2.Data.dll",
    "Clearcore2.Data.WiffReader.dll",
    "Clearcore2.Data.Wiff2.dll",
    "Clearcore2.Data.AnalystDataProvider.dll",
]


def load_sciex_api(dll_dir: Optional[str] = None):
    last_error: Optional[Exception] = None
    for folder in _candidate_dll_dirs(dll_dir):
        if not (folder / "Clearcore2.Data.AnalystDataProvider.dll").exists():
            continue
        try:
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(str(folder))
            sys.path.insert(0, str(folder))
            import clr  # type: ignore

            for dll in SCIEX_DLLS:
                path = folder / dll
                if path.exists():
                    clr.AddReference(str(path))
            from Clearcore2.Data.AnalystDataProvider import AnalystDataProviderFactory, AnalystWiffDataProvider  # type: ignore

            return AnalystWiffDataProvider, AnalystDataProviderFactory, folder
        except Exception as exc:  # pragma: no cover - depends on local DLL runtime
            last_error = exc
    detail = f" Last error: {last_error}" if last_error else ""
    raise RuntimeError("Cannot load SCIEX ClearCore2 WIFF DLLs. Searched DLL directories: " + _format_dll_search_dirs(dll_dir) + "." + detail)


def load_numeric_libs():
    global np, pd
    if np is not None and pd is not None:
        return np, pd
    try:
        import numpy as _np  # type: ignore
        import pandas as _pd  # type: ignore
    except Exception as exc:
        raise RuntimeError("Reading Bruker .d files requires numpy and pandas.") from exc
    np = _np
    pd = _pd
    return np, pd


def patch_pandas_negative_series_indexing() -> None:
    _, pd_local = load_numeric_libs()
    if getattr(pd_local.Series, "_apu_export_negative_index_patch", False):
        return
    original_getitem = pd_local.Series.__getitem__

    def patched_getitem(self, key):
        if isinstance(key, int) and key < 0:
            try:
                return original_getitem(self, key)
            except KeyError:
                return self.iloc[key]
        return original_getitem(self, key)

    pd_local.Series.__getitem__ = patched_getitem
    pd_local.Series._apu_export_negative_index_patch = True


def prepend_local_dll_dirs() -> None:
    paths = [folder for folder in _candidate_dll_dirs(None) if folder.exists()]
    if not paths:
        return
    resolved = [str(path.resolve()) for path in paths]
    os.environ["PATH"] = os.pathsep.join(resolved + [os.environ.get("PATH", "")])
    if hasattr(os, "add_dll_directory"):
        for folder in resolved:
            try:
                os.add_dll_directory(folder)
            except OSError:
                pass


def load_tims_reader():
    load_numeric_libs()
    patch_pandas_negative_series_indexing()
    prepend_local_dll_dirs()
    try:
        from opentimspy.opentims import OpenTIMS  # type: ignore

        return OpenTIMS
    except Exception as exc:
        raise RuntimeError("Cannot import opentimspy.opentims.OpenTIMS. Install opentimspy and Bruker DLLs.") from exc


def analysis_db(d_dir: Path) -> Path:
    db = d_dir / "analysis.tdf"
    if not db.exists():
        raise FileNotFoundError(f"analysis.tdf not found under {d_dir}")
    return db


def table_exists(d_dir: Path, table: str) -> bool:
    db = analysis_db(d_dir)
    with sqlite3.connect(str(db)) as conn:
        row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row is not None


def read_sql_table(d_dir: Path, table: str):
    _, pd_local = load_numeric_libs()
    db = analysis_db(d_dir)
    with sqlite3.connect(str(db)) as conn:
        return pd_local.read_sql_query(f"SELECT * FROM {table}", conn)


def dotnet_array_to_list(values) -> List[float]:
    return [float(values[i]) for i in range(values.Length)]


def safe_text(value: object) -> str:
    if value is None:
        return ""
    try:
        return str(value).replace("\r", "\\r").replace("\n", "\\n").replace("\t", " ")
    except Exception:
        return "<unprintable>"


def dump_dotnet_properties(obj: object, max_value_len: int = 4000) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if obj is None:
        return out
    try:
        props = obj.GetType().GetProperties()
    except Exception:
        return out
    for prop in props:
        name = safe_text(getattr(prop, "Name", ""))
        try:
            if prop.GetIndexParameters().Length:
                continue
            text = safe_text(prop.GetValue(obj, None))
            if len(text) > max_value_len:
                text = text[:max_value_len] + "...<truncated>"
            out[name] = text
        except Exception:
            continue
    return out


def dotnet_method_names(obj: object) -> List[str]:
    try:
        return sorted({safe_text(method.Name) for method in obj.GetType().GetMethods()})
    except Exception:
        return []


def dotnet_property_names(obj: object) -> List[str]:
    try:
        props = obj.GetType().GetProperties()
        return sorted(safe_text(prop.Name) for prop in props)
    except Exception:
        return []


def dotnet_type_name(obj: object) -> str:
    if obj is None:
        return "<None>"
    try:
        return safe_text(obj.GetType().FullName)
    except Exception:
        return type(obj).__name__


def call_noarg(obj: object, name: str) -> Optional[object]:
    try:
        func = getattr(obj, name)
    except Exception:
        return None
    try:
        return func()
    except TypeError:
        return None
    except Exception:
        return None


def iter_dotnet_collection(value: object, max_items: int = 10000) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    try:
        length = int(value.Length)
        return [safe_text(value[i]) for i in range(min(length, max_items))]
    except Exception:
        pass
    try:
        return [safe_text(item) for _, item in zip(range(max_items), value)]
    except Exception:
        return [safe_text(value)]


def call_method(obj: object, name: str, *args):
    try:
        return getattr(obj, name)(*args), None
    except Exception as exc:
        return None, exc


def int_property(obj: object, name: str, default: int = 0) -> int:
    try:
        return int(getattr(obj, name))
    except Exception:
        return default


class ThermoRaw:
    def __init__(self, raw_path: str, dll_dir: Optional[str] = None):
        self.raw_path = str(Path(raw_path).resolve())
        self.ThermoFisher, self.IScanEventBase, self.RawFileReaderAdapter, self.dll_dir = load_thermo_api(dll_dir)
        self.source = self.RawFileReaderAdapter.FileFactory(self.raw_path)
        if not self.source.IsOpen:
            raise RuntimeError(f"Cannot open RAW file: {self.raw_path}")
        self.source.SelectInstrument(self.ThermoFisher.CommonCore.Data.Business.Device.MS, 1)
        self.first_scan = int(self.source.RunHeaderEx.FirstSpectrum)
        self.last_scan = int(self.source.RunHeaderEx.LastSpectrum)

    def close(self) -> None:
        try:
            self.source.Dispose()
        except Exception:
            pass

    def ms_order(self, scan: int) -> int:
        return int(self.IScanEventBase(self.source.GetScanEventForScanNumber(scan)).MSOrder)

    def scan_filter(self, scan: int) -> str:
        return safe_text(self.source.GetScanEventStringForScanNumber(scan))

    def rt_seconds(self, scan: int) -> float:
        return float(self.source.RetentionTimeFromScanNumber(scan)) * 60.0

    def trailer(self, scan: int) -> Dict[str, str]:
        data = self.source.GetTrailerExtraInformation(scan)
        out: Dict[str, str] = {}
        for i in range(data.Length):
            out[safe_text(data.Labels[i]).strip()] = safe_text(data.Values[i]).strip()
        return out

    def scan_stats(self, scan: int):
        return self.source.GetScanStatsForScanNumber(scan)

    def scan_event(self, scan: int):
        return self.IScanEventBase(self.source.GetScanEventForScanNumber(scan))

    def centroid_peaks(self, scan: int) -> Tuple[List[float], List[float]]:
        stats = self.source.GetScanStatsForScanNumber(scan)
        if stats.IsCentroidScan:
            seg = self.source.GetSegmentedScanFromScanNumber(scan, stats)
            return dotnet_array_to_list(seg.Positions), dotnet_array_to_list(seg.Intensities)
        scan_obj = self.ThermoFisher.CommonCore.Data.Business.Scan.FromFile(self.source, scan)
        if scan_obj.HasCentroidStream:
            stream = self.source.GetCentroidStream(scan, False)
            return dotnet_array_to_list(stream.Masses), dotnet_array_to_list(stream.Intensities)
        seg = self.source.GetSegmentedScanFromScanNumber(scan, stats)
        return dotnet_array_to_list(seg.Positions), dotnet_array_to_list(seg.Intensities)

    def creation_date(self) -> str:
        try:
            return safe_text(self.source.CreationDate)
        except Exception:
            return ""

    def comment(self) -> str:
        try:
            return safe_text(self.source.FileHeader.Comment1)
        except Exception:
            return ""

    def instrument_names(self) -> str:
        try:
            names = self.source.GetAllInstrumentNamesFromInstrumentMethod()
            return " -> ".join(safe_text(names[i]) for i in range(names.Length))
        except Exception:
            return ""

    def isolation_width(self, scan: int) -> Optional[float]:
        try:
            return float(self.scan_event(scan).GetIsolationWidth(0))
        except Exception:
            return None

    def activation_type(self, scan: int) -> str:
        try:
            return safe_text(self.scan_event(scan).GetActivationType(0))
        except Exception:
            return ""


class BrukerD:
    def __init__(self, d_path: str, load_reader: bool = True):
        load_numeric_libs()
        self.path = Path(d_path).resolve()
        if not self.path.exists() or not self.path.is_dir() or self.path.suffix.lower() != ".d":
            raise FileNotFoundError(f"Input must be a Bruker .d directory: {self.path}")
        self.reader = None
        if load_reader:
            OpenTIMS = load_tims_reader()
            self.reader = OpenTIMS(str(self.path))
        self.frames = read_sql_table(self.path, "Frames")
        self.dia_frame_info = read_sql_table(self.path, "DiaFrameMsMsInfo") if table_exists(self.path, "DiaFrameMsMsInfo") else pd.DataFrame()
        self.dia_windows = read_sql_table(self.path, "DiaFrameMsMsWindows") if table_exists(self.path, "DiaFrameMsMsWindows") else pd.DataFrame()
        self.global_metadata = read_sql_table(self.path, "GlobalMetadata") if table_exists(self.path, "GlobalMetadata") else pd.DataFrame()

    def close(self) -> None:
        if self.reader is None:
            return
        close = getattr(self.reader, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:
            pass

    def frame_ids(self) -> List[int]:
        if "Id" not in self.frames.columns:
            return []
        return [int(x) for x in self.frames["Id"].tolist()]

    def ms_order(self, frame_id: int) -> int:
        row = self.frames.loc[self.frames["Id"] == frame_id]
        if row.empty or "MsMsType" not in row.columns:
            return 1
        return 1 if int(row.iloc[0]["MsMsType"]) == 0 else 2

    def rt_seconds(self, frame_id: int) -> float:
        row = self.frames.loc[self.frames["Id"] == frame_id]
        if row.empty:
            return 0.0
        if "Time" in row.columns:
            return float(row.iloc[0]["Time"])
        if "Rt" in row.columns:
            return float(row.iloc[0]["Rt"])
        return 0.0

    def frame_recorded_stats(self, frame_id: int) -> Tuple[int, Optional[float], Optional[float], Optional[float], int]:
        row = self.frames.loc[self.frames["Id"] == frame_id]
        if row.empty:
            return 0, None, None, None, 0
        record = row.iloc[0]

        def int_field(name: str) -> int:
            if name not in self.frames.columns:
                return 0
            try:
                return int(record[name])
            except Exception:
                return 0

        def float_field(name: str) -> Optional[float]:
            if name not in self.frames.columns:
                return None
            try:
                return float(record[name])
            except Exception:
                return None

        number_of_peaks = int_field("NumPeaks")
        bpi = float_field("MaxIntensity")
        tic = float_field("SummedIntensities")
        ion_mobility_bins = int_field("NumScans")
        return number_of_peaks, bpi, None, tic, ion_mobility_bins

    def frame_peaks(self, frame_id: int):
        if self.reader is None:
            raise RuntimeError("Bruker peak reader is not loaded. Use load_reader=True for MS export.")
        _, pd_local = load_numeric_libs()
        df = self.reader.query([frame_id])
        if isinstance(df, pd_local.DataFrame):
            return df
        return pd_local.DataFrame(df)

    def window_for_frame(self, frame_id: int) -> Optional[Tuple[int, float, float, float, float]]:
        windows = self.windows_for_frame(frame_id)
        return windows[0] if windows else None

    def windows_for_frame(self, frame_id: int) -> List[Tuple[int, float, float, float, float]]:
        if self.dia_frame_info.empty or self.dia_windows.empty:
            return []
        info = self.dia_frame_info.loc[self.dia_frame_info["Frame"] == frame_id]
        if info.empty:
            return []
        win_group = int(info.iloc[0].get("WindowGroup", info.iloc[0].get("WindowGroupId", 0)))
        candidates = self.dia_windows
        if "WindowGroup" in candidates.columns:
            candidates = candidates.loc[candidates["WindowGroup"] == win_group]
        elif "WindowGroupId" in candidates.columns:
            candidates = candidates.loc[candidates["WindowGroupId"] == win_group]
        if candidates.empty:
            return []
        if "ScanNumBegin" in candidates.columns:
            candidates = candidates.sort_values("ScanNumBegin")
        windows: List[Tuple[int, float, float, float, float]] = []
        for _, row in candidates.iterrows():
            mz = float(row.get("IsolationMz", row.get("IsolationMass", row.get("Mz", 0.0))))
            width = float(row.get("IsolationWidth", row.get("Width", 0.0)))
            scan_begin = float(row.get("ScanNumBegin", 0.0))
            scan_end = float(row.get("ScanNumEnd", 0.0))
            windows.append((win_group, mz, width, scan_begin, scan_end))
        return windows

    def creation_date(self) -> str:
        if self.global_metadata.empty:
            return ""
        key_col = "Key" if "Key" in self.global_metadata.columns else "Name" if "Name" in self.global_metadata.columns else None
        value_col = "Value" if "Value" in self.global_metadata.columns else None
        if key_col is None or value_col is None:
            return ""
        candidates = {
            "AcquisitionDateTime",
            "AcquisitionDate",
            "AcquisitionTime",
            "AcquisitionDateTimeIso",
            "Date",
        }
        for _, row in self.global_metadata.iterrows():
            if safe_text(row.get(key_col, "")) in candidates:
                return safe_text(row.get(value_col, ""))
        return ""

    def comment(self) -> str:
        return ""


def _mzml_local_name(tag: object) -> str:
    text = safe_text(tag)
    return text.rsplit("}", 1)[-1]


def _mzml_cv_params(element: object) -> List[Dict[str, str]]:
    params: List[Dict[str, str]] = []
    if not isinstance(element, ET.Element):
        return params
    for node in element.iter():
        if _mzml_local_name(node.tag) != "cvParam":
            continue
        params.append({
            "accession": safe_text(node.attrib.get("accession")),
            "name": safe_text(node.attrib.get("name")),
            "value": safe_text(node.attrib.get("value")),
            "unit_accession": safe_text(node.attrib.get("unitAccession")),
            "unit_name": safe_text(node.attrib.get("unitName")),
        })
    return params


def _mzml_first_param(params: Sequence[Dict[str, str]], accession: str) -> Optional[Dict[str, str]]:
    for param in params:
        if param.get("accession") == accession:
            return param
    return None


def _mzml_param_float(param: Optional[Dict[str, str]]) -> Optional[float]:
    if not param:
        return None
    try:
        return float(param.get("value", ""))
    except (TypeError, ValueError):
        return None


def _mzml_param_int(param: Optional[Dict[str, str]]) -> Optional[int]:
    value = _mzml_param_float(param)
    return int(value) if value is not None else None


class MzmlSpectrum:
    def __init__(
        self,
        index: int,
        spectrum_id: str,
        ms_level: int,
        rt_seconds: float,
        mzs: Optional[List[float]],
        intensities: Optional[List[float]],
        scan_filter: str,
        precursor_mz: Optional[float],
        isolation_width: Optional[float],
        precursor_ref: str,
        precursor_scan: Optional[int],
        charge: int,
        ion_injection_time: Optional[float],
        bpi: Optional[float],
        bpm: Optional[float],
        tic: Optional[float],
        collision_energy: Optional[float],
        activation_type: str,
    ):
        self.index = index
        self.spectrum_id = spectrum_id
        self.ms_level = ms_level
        self.rt_seconds = rt_seconds
        self.mzs = mzs or []
        self.intensities = intensities or []
        self.scan_filter = scan_filter
        self.precursor_mz = precursor_mz
        self.isolation_width = isolation_width
        self.precursor_ref = precursor_ref
        self.precursor_scan = precursor_scan
        self.charge = charge
        self.ion_injection_time = ion_injection_time
        self.bpi = bpi
        self.bpm = bpm
        self.tic = tic
        self.collision_energy = collision_energy
        self.activation_type = activation_type
        match = re.search(r"(?:^|\s)scan=(\d+)", spectrum_id, flags=re.IGNORECASE)
        self.scan_number = int(match.group(1)) if match else index + 1


class MzmlFile:
    """Streaming mzML reader used by the MS1/MS2 text exporter."""

    def __init__(self, mzml_path: str):
        self.path = Path(mzml_path).resolve()
        if not self.path.is_file() or self.path.suffix.lower() != ".mzml":
            raise FileNotFoundError(f"Input must be an mzML file: {self.path}")
        self.spectrum_offsets, self.index_list_offset = self._read_indexed_spectrum_offsets(self.path)
        self.spectrum_count = 0
        self.max_scan_number = 0
        self.export_plan: List[Tuple[int, int]] = []
        last_ms1_scan = 0
        indexed_total = len(self.spectrum_offsets)
        for spectrum in self._iter_spectra(decode_arrays=False):
            self.spectrum_count += 1
            self.max_scan_number = max(self.max_scan_number, spectrum.scan_number)
            if indexed_total and (self.spectrum_count == 1 or self.spectrum_count % 1000 == 0 or self.spectrum_count == indexed_total):
                print_progress("Read mzML metadata progress", self.spectrum_count, indexed_total, final=(self.spectrum_count == indexed_total))
            if spectrum.ms_level == 1:
                last_ms1_scan = spectrum.scan_number
                self.export_plan.append((spectrum.index, last_ms1_scan))
            elif spectrum.ms_level == 2:
                self.export_plan.append((spectrum.index, last_ms1_scan))
        if indexed_total != self.spectrum_count:
            self.spectrum_offsets = []
            self.index_list_offset = 0
        self.width = max(6, len(str(max(1, self.max_scan_number))))

    @staticmethod
    def _scan_spectrum_offsets(path: Path, file_size: int) -> Tuple[List[int], int]:
        """Locate spectrum start tags in a plain mzML byte stream without decoding peak arrays."""
        offsets: List[int] = []
        pattern = re.compile(br"<spectrum(?=[\s>])", flags=re.IGNORECASE)
        block_size = 8 * 1024 * 1024
        overlap = b""
        position = 0
        try:
            with path.open("rb") as handle:
                while True:
                    block = handle.read(block_size)
                    if not block:
                        break
                    data = overlap + block
                    data_start = position - len(overlap)
                    for match in pattern.finditer(data):
                        offset = data_start + match.start()
                        if not offsets or offset != offsets[-1]:
                            offsets.append(offset)
                    position += len(block)
                    overlap = data[-64:]
        except OSError:
            return [], 0
        return offsets, file_size

    @staticmethod
    def _read_indexed_spectrum_offsets(path: Path) -> Tuple[List[int], int]:
        """Read indexedmzML offsets, or construct equivalent offsets for a standard plain mzML file."""
        try:
            file_size = path.stat().st_size
            if file_size <= 0:
                return [], 0
            with path.open("rb") as handle:
                handle.seek(max(0, file_size - min(file_size, 262144)))
                tail = handle.read()
                offset_match = re.search(br"<indexListOffset>\s*(\d+)\s*</indexListOffset>", tail, flags=re.IGNORECASE)
                if offset_match:
                    index_list_offset = int(offset_match.group(1))
                    if 0 <= index_list_offset < file_size:
                        handle.seek(index_list_offset)
                        index_data = handle.read()
                        spectrum_index = re.search(
                            br"<index\b[^>]*\bname\s*=\s*[\"']spectrum[\"'][^>]*>(.*?)</index>",
                            index_data,
                            flags=re.IGNORECASE | re.DOTALL,
                        )
                        if spectrum_index is not None:
                            offsets = [
                                int(match.group(1))
                                for match in re.finditer(
                                    br"<offset\b[^>]*>\s*(\d+)\s*</offset>",
                                    spectrum_index.group(1),
                                    flags=re.IGNORECASE,
                                )
                            ]
                            if offsets and offsets == sorted(offsets) and offsets[-1] < index_list_offset:
                                return offsets, index_list_offset
        except (OSError, ValueError):
            return [], 0
        return MzmlFile._scan_spectrum_offsets(path, file_size)
    @staticmethod
    def _decode_binary_array(binary_array: ET.Element) -> Tuple[Optional[str], List[float]]:
        params = _mzml_cv_params(binary_array)
        if _mzml_first_param(params, "MS:1000514"):
            array_type = "mz"
        elif _mzml_first_param(params, "MS:1000515"):
            array_type = "intensity"
        else:
            return None, []
        binary_node = next((node for node in binary_array.iter() if _mzml_local_name(node.tag) == "binary"), None)
        encoded = "".join((binary_node.text or "").split()) if binary_node is not None else ""
        if not encoded:
            return array_type, []
        try:
            raw = base64.b64decode(encoded)
            if _mzml_first_param(params, "MS:1000574"):
                raw = zlib.decompress(raw)
            typecode = "d" if _mzml_first_param(params, "MS:1000523") else "f"
            values = array.array(typecode)
            values.frombytes(raw)
            file_is_little_endian = not bool(_mzml_first_param(params, "MS:1000140"))
            if file_is_little_endian != (sys.byteorder == "little"):
                values.byteswap()
            return array_type, [float(value) for value in values]
        except (ValueError, TypeError, zlib.error, binascii.Error) as exc:
            raise ValueError(f"Cannot decode mzML binary array: {exc}") from exc

    @classmethod
    def _parse_spectrum(cls, index: int, element: ET.Element, decode_arrays: bool) -> MzmlSpectrum:
        params = _mzml_cv_params(element)
        ms_level = _mzml_param_int(_mzml_first_param(params, "MS:1000511")) or 0
        rt_param = _mzml_first_param(params, "MS:1000016")
        rt_seconds = _mzml_param_float(rt_param) or 0.0
        if rt_param and (rt_param.get("unit_accession") == "UO:0000031" or "minute" in rt_param.get("unit_name", "").lower()):
            rt_seconds *= 60.0

        precursor_node = next((node for node in element.iter() if _mzml_local_name(node.tag) == "precursor"), None)
        precursor_ref = safe_text(precursor_node.attrib.get("spectrumRef")) if precursor_node is not None else ""
        precursor_params = _mzml_cv_params(precursor_node) if precursor_node is not None else []
        precursor_mz = _mzml_param_float(_mzml_first_param(precursor_params, "MS:1000744"))
        if precursor_mz is None:
            precursor_mz = _mzml_param_float(_mzml_first_param(precursor_params, "MS:1000827"))
        lower = _mzml_param_float(_mzml_first_param(precursor_params, "MS:1000828"))
        upper = _mzml_param_float(_mzml_first_param(precursor_params, "MS:1000829"))
        isolation_width = lower + upper if lower is not None and upper is not None else None
        charge = _mzml_param_int(_mzml_first_param(precursor_params, "MS:1000041")) or 0
        precursor_match = re.search(r"(?:^|\s)scan=(\d+)", precursor_ref, flags=re.IGNORECASE)
        precursor_scan = int(precursor_match.group(1)) if precursor_match else None

        activation_node = next((node for node in element.iter() if _mzml_local_name(node.tag) == "activation"), None)
        activation_params = _mzml_cv_params(activation_node) if activation_node is not None else []
        activation_type = next((param.get("name", "") for param in activation_params if param.get("accession") != "MS:1000045"), "")
        collision_energy = _mzml_param_float(_mzml_first_param(activation_params, "MS:1000045"))

        mzs: List[float] = []
        intensities: List[float] = []
        if decode_arrays:
            for binary_array in element.iter():
                if _mzml_local_name(binary_array.tag) != "binaryDataArray":
                    continue
                array_type, values = cls._decode_binary_array(binary_array)
                if array_type == "mz":
                    mzs = values
                elif array_type == "intensity":
                    intensities = values

        filter_param = _mzml_first_param(params, "MS:1000512")
        spectrum_id = safe_text(element.attrib.get("id")) or f"scan={index + 1}"
        return MzmlSpectrum(
            index=index,
            spectrum_id=spectrum_id,
            ms_level=ms_level,
            rt_seconds=rt_seconds,
            mzs=mzs,
            intensities=intensities,
            scan_filter=filter_param.get("value", "") if filter_param else "",
            precursor_mz=precursor_mz,
            isolation_width=isolation_width,
            precursor_ref=precursor_ref,
            precursor_scan=precursor_scan,
            charge=charge,
            ion_injection_time=_mzml_param_float(_mzml_first_param(params, "MS:1000927")),
            bpi=_mzml_param_float(_mzml_first_param(params, "MS:1000505")),
            bpm=_mzml_param_float(_mzml_first_param(params, "MS:1000504")),
            tic=_mzml_param_float(_mzml_first_param(params, "MS:1000285")),
            collision_energy=collision_energy,
            activation_type=activation_type,
        )

    def _iter_spectra(self, decode_arrays: bool = True):
        context = ET.iterparse(str(self.path), events=("end",))
        index = 0
        for _, element in context:
            if _mzml_local_name(element.tag) != "spectrum":
                continue
            yield self._parse_spectrum(index, element, decode_arrays)
            index += 1
            element.clear()

    def iter_spectra(self):
        return self._iter_spectra(decode_arrays=True)

    def close(self) -> None:
        pass

def write_block(handle, title: str) -> None:
    handle.write("\n" + "=" * 88 + "\n")
    handle.write(title + "\n")
    handle.write("=" * 88 + "\n")


def print_progress(label: str, current: int, total: int, final: bool = False) -> None:
    if total <= 0:
        return
    percent = current / total * 100.0
    end = "\n" if final else ""
    print(f"\r{label}: {percent:6.2f}% ({current}/{total})", end=end, flush=True)


def _print_export_start(kind: str) -> None:
    print(f"Exporting {kind} files...", flush=True)


def write_key_values(handle, title: str, values: Dict[str, str]) -> None:
    handle.write(f"\n[{title}]\n")
    if not values:
        handle.write("<unavailable>\n")
        return
    for key in sorted(values):
        handle.write(f"{key}\t{values[key]}\n")


def get_named_source_object(raw: ThermoRaw, names: Sequence[str]) -> Optional[object]:
    for name in names:
        if not name.startswith("Get"):
            try:
                value = getattr(raw.source, name)
                if value is not None:
                    return value
            except Exception:
                pass
        value = call_noarg(raw.source, name)
        if value is not None:
            return value
    return None


def write_object_structure(handle, title: str, obj: object, include_values: bool = True) -> None:
    write_block(handle, title)
    handle.write(f"Type\t{dotnet_type_name(obj)}\n")
    handle.write("\n[Properties]\n")
    props = dotnet_property_names(obj)
    if not props:
        handle.write("<none or unavailable>\n")
    values = dump_dotnet_properties(obj, max_value_len=1000) if include_values else {}
    for name in props:
        if include_values and name in values:
            handle.write(f"{name}\t{values[name]}\n")
        else:
            handle.write(name + "\n")
    handle.write("\n[Methods]\n")
    methods = dotnet_method_names(obj)
    if not methods:
        handle.write("<none or unavailable>\n")
    for name in methods:
        handle.write(name + "\n")


def write_object_or_collection(handle, title: str, obj: object) -> None:
    write_key_values(handle, title, dump_dotnet_properties(obj))
    items = iter_dotnet_collection(obj, max_items=5000)
    if items and not (len(items) == 1 and items[0] == safe_text(obj)):
        handle.write(f"\n[{title} items]\n")
        for i, item in enumerate(items):
            handle.write(f"{i}\t{item}\n")


def write_value_detail(handle, title: str, value: object) -> None:
    handle.write(f"\n[{title}]\n")
    if value is None:
        handle.write("<unavailable>\n")
        return
    handle.write(f"Type\t{dotnet_type_name(value)}\n")
    props = dump_dotnet_properties(value, max_value_len=4000)
    if props:
        for key in sorted(props):
            handle.write(f"{key}\t{props[key]}\n")
    items = iter_dotnet_collection(value, max_items=20000)
    if items and not (len(items) == 1 and items[0] == safe_text(value)):
        handle.write(f"[{title} items]\n")
        for i, item in enumerate(items):
            handle.write(f"{i}\t{item}\n")
    elif not props:
        handle.write(safe_text(value) + "\n")


def write_api_call(handle, title: str, obj: object, name: str, *args) -> bool:
    value, err = call_method(obj, name, *args)
    args_text = ", ".join(safe_text(arg) for arg in args)
    call_title = f"{title}: {name}({args_text})"
    if err is not None:
        handle.write(f"\n[{call_title}]\n<error>\t{safe_text(err)}\n")
        return False
    write_value_detail(handle, call_title, value)
    return True


def write_api_call_first_success(handle, title: str, obj: object, name: str, arg_variants: Sequence[Tuple[object, ...]]) -> bool:
    errors: List[str] = []
    for args in arg_variants:
        value, err = call_method(obj, name, *args)
        args_text = ", ".join(safe_text(arg) for arg in args)
        if err is None:
            write_value_detail(handle, f"{title}: {name}({args_text})", value)
            return True
        errors.append(f"{name}({args_text}) -> {safe_text(err)}")
    handle.write(f"\n[{title}: {name}]\n<all variants failed>\n")
    for err in errors:
        handle.write(err + "\n")
    return False


def try_scan_log(raw: ThermoRaw, scan: int, names: Sequence[str]) -> List[Tuple[str, object]]:
    out: List[Tuple[str, object]] = []
    for name in names:
        try:
            value = getattr(raw.source, name)(scan)
            out.append((name, value))
        except Exception:
            pass
    return out


def find_first_scan_by_order(raw: ThermoRaw, order: int) -> Optional[int]:
    for scan in range(raw.first_scan, raw.last_scan + 1):
        try:
            if raw.ms_order(scan) == order:
                return scan
        except Exception:
            continue
    return None


def write_structure(raw: ThermoRaw, output_dir: str) -> Path:
    """Dump the RawFileReader-visible object structure for this RAW file.

    This report is intentionally broad. It lists public properties and methods
    on the objects exposed by the official API so you can inspect what the RAW
    can expose before deciding what should be promoted into summary output.
    """
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    structure_path = out / f"{Path(raw.raw_path).stem}.structure.txt"
    first_ms1 = find_first_scan_by_order(raw, 1)
    first_ms2 = find_first_scan_by_order(raw, 2)

    with structure_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("Thermo RAW API structure dump\n")
        handle.write(f"Path\t{raw.raw_path}\n")
        handle.write(f"DLLDir\t{raw.dll_dir}\n")
        handle.write(f"FirstScan\t{raw.first_scan}\n")
        handle.write(f"LastScan\t{raw.last_scan}\n")

        write_object_structure(handle, "raw.source", raw.source)
        write_object_structure(handle, "raw.source.FileHeader", getattr(raw.source, "FileHeader", None))
        write_object_structure(handle, "raw.source.RunHeaderEx", getattr(raw.source, "RunHeaderEx", None))

        for title, names in [
            ("candidate.SampleInformation", ["SampleInformation", "SampleInfo", "GetSampleInformation", "GetSampleInfo"]),
            ("candidate.SequenceRow", ["SequenceRow", "GetSequenceRow"]),
            ("candidate.InstrumentData", ["InstrumentData", "GetInstrumentData"]),
            ("candidate.InstrumentMethod", ["InstrumentMethod", "GetInstrumentMethod", "GetInstrumentMethods"]),
            ("candidate.TuneMethodOrData", ["TuneData", "GetTuneData", "GetTuneDataTable", "GetTuneMethod"]),
            ("candidate.StatusLog", ["StatusLog", "GetStatusLog", "GetStatusLogForCurrentController"]),
            ("candidate.ErrorLog", ["ErrorLog", "GetErrorLog", "GetErrorLogForCurrentController"]),
        ]:
            write_object_structure(handle, title, get_named_source_object(raw, names))

        if first_ms1 is not None:
            write_object_structure(handle, f"MS1 scan event: scan {first_ms1}", raw.scan_event(first_ms1))
            write_object_structure(handle, f"MS1 scan statistics: scan {first_ms1}", raw.scan_stats(first_ms1))
            write_key_values(handle, f"MS1 trailer extra: scan {first_ms1}", raw.trailer(first_ms1))
        if first_ms2 is not None:
            write_object_structure(handle, f"MS2 scan event: scan {first_ms2}", raw.scan_event(first_ms2))
            write_object_structure(handle, f"MS2 scan statistics: scan {first_ms2}", raw.scan_stats(first_ms2))
            write_key_values(handle, f"MS2 trailer extra: scan {first_ms2}", raw.trailer(first_ms2))

        write_block(handle, "All raw.source metadata-looking methods")
        keywords = ("Method", "Tune", "Instrument", "Sample", "Status", "Error", "Log", "Header", "Report", "Trailer", "Scan")
        for name in dotnet_method_names(raw.source):
            if any(keyword.lower() in name.lower() for keyword in keywords):
                handle.write(name + "\n")

    return structure_path


def write_scan_detail(handle, raw: ThermoRaw, scan: Optional[int], title: str) -> None:
    write_block(handle, title)
    if scan is None:
        handle.write("No scan found.\n")
        return
    handle.write(f"Scan\t{scan}\n")
    handle.write(f"MSOrder\t{raw.ms_order(scan)}\n")
    handle.write(f"RT_sec\t{raw.rt_seconds(scan):.6f}\n")
    handle.write(f"ScanFilter\t{raw.scan_filter(scan)}\n")
    handle.write(f"ActivationType\t{raw.activation_type(scan)}\n")
    handle.write(f"IsolationWidth\t{raw.isolation_width(scan)}\n")
    write_key_values(handle, "Scan Event", dump_dotnet_properties(raw.scan_event(scan)))
    write_key_values(handle, "Scan Statistics", dump_dotnet_properties(raw.scan_stats(scan)))
    write_key_values(handle, "Trailer Extra", raw.trailer(scan))


def write_raw_api_reports(handle, raw: ThermoRaw, first_ms1: Optional[int], first_ms2: Optional[int]) -> None:
    write_block(handle, "RAW API REPORTS")

    write_object_or_collection(handle, "Sample Information", getattr(raw.source, "SampleInformation", None))
    write_object_or_collection(handle, "AutoSampler Information", getattr(raw.source, "AutoSamplerInformation", None))
    write_object_or_collection(handle, "Selected Instrument", getattr(raw.source, "SelectedInstrument", None))
    write_object_or_collection(handle, "User Label", getattr(raw.source, "UserLabel", None))

    handle.write("\n[Instrument Names]\n")
    for method_name in ("GetAllInstrumentNamesFromInstrumentMethod", "GetAllInstrumentFriendlyNamesFromInstrumentMethod"):
        value, err = call_method(raw.source, method_name)
        if err is None:
            handle.write(method_name + "\n")
            for i, item in enumerate(iter_dotnet_collection(value, max_items=1000)):
                handle.write(f"{i}\t{item}\n")
        else:
            handle.write(f"{method_name}\t<error>\t{safe_text(err)}\n")

    inst_count = int_property(raw.source, "InstrumentMethodsCount", 0)
    handle.write(f"\n[Instrument Methods Count]\n{inst_count}\n")
    for idx in range(inst_count):
        value, err = call_method(raw.source, "GetInstrumentMethod", idx)
        if err is not None:
            handle.write(f"\n[Instrument Method: GetInstrumentMethod({idx})]\n<error>\t{safe_text(err)}\n")
            continue
        write_value_detail(handle, f"Instrument Method: GetInstrumentMethod({idx})", value)


def representative_scan_data(raw: ThermoRaw, scan: Optional[int]) -> Optional[Dict[str, object]]:
    if scan is None:
        return None
    return {
        "scan": scan,
        "ms_order": raw.ms_order(scan),
        "rt_sec": raw.rt_seconds(scan),
        "scan_filter": raw.scan_filter(scan),
        "activation_type": raw.activation_type(scan),
        "isolation_width": raw.isolation_width(scan),
        "scan_event": dump_dotnet_properties(raw.scan_event(scan)),
        "scan_statistics": dump_dotnet_properties(raw.scan_stats(scan)),
        "trailer_extra": raw.trailer(scan),
    }


def instrument_method_data(raw: ThermoRaw) -> List[Dict[str, object]]:
    methods: List[Dict[str, object]] = []
    inst_count = int_property(raw.source, "InstrumentMethodsCount", 0)
    for idx in range(inst_count):
        value, err = call_method(raw.source, "GetInstrumentMethod", idx)
        if err is not None:
            methods.append({"index": idx, "error": safe_text(err)})
            continue
        methods.append({"index": idx, "lines": iter_dotnet_collection(value, max_items=50000)})
    return methods


def ordered_properties(values: Dict[str, str], preferred: Sequence[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key in preferred:
        if key in values:
            out[key] = values[key]
    for key in sorted(values):
        if key not in out:
            out[key] = values[key]
    return out


def instrument_name_list(raw: ThermoRaw) -> List[str]:
    text = raw.instrument_names()
    if not text:
        return []
    return [part.strip() for part in text.split("->") if part.strip()]


def infer_ms_order_from_filter(scan_filter: str) -> Optional[int]:
    lower = scan_filter.lower()
    if " ms2 " in lower or "full ms2" in lower:
        return 2
    if " ms " in lower or "full ms " in lower:
        return 1
    return None


def write_summary(raw: ThermoRaw, output_dir: str) -> Tuple[Path, Path]:
    """Write human-readable and JSON RAW-level metadata summaries.

    This function deliberately does not read peak arrays or m/z lists.
    """
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    summary_txt_path = out / f"{Path(raw.raw_path).stem}.summary.txt"
    summary_json_path = out / f"{Path(raw.raw_path).stem}.summary.json"

    ms1_count = 0
    ms2_count = 0
    other_count = 0
    first_ms1: Optional[int] = None
    first_ms2: Optional[int] = None
    scan_filter_counts: Dict[str, int] = {}
    total = raw.last_scan - raw.first_scan + 1
    for idx, scan in enumerate(range(raw.first_scan, raw.last_scan + 1), start=1):
        if idx == 1 or idx % 1000 == 0 or idx == total:
            print_progress("Summary progress", idx, total, final=(idx == total))
        order = raw.ms_order(scan)
        if order == 1:
            ms1_count += 1
            if first_ms1 is None:
                first_ms1 = scan
        elif order == 2:
            ms2_count += 1
            if first_ms2 is None:
                first_ms2 = scan
        else:
            other_count += 1
        scan_filter = raw.scan_filter(scan)
        scan_filter_counts[scan_filter] = scan_filter_counts.get(scan_filter, 0) + 1

    file_header = dump_dotnet_properties(getattr(raw.source, "FileHeader", None))
    run_header = dump_dotnet_properties(getattr(raw.source, "RunHeaderEx", None))
    sample_information = dump_dotnet_properties(getattr(raw.source, "SampleInformation", None))
    autosampler_information = dump_dotnet_properties(getattr(raw.source, "AutoSamplerInformation", None))
    selected_instrument = dump_dotnet_properties(getattr(raw.source, "SelectedInstrument", None))
    instrument_methods = instrument_method_data(raw)
    sorted_scan_filter_counts = [
        {
            "count": count,
            "ms_order": infer_ms_order_from_filter(scan_filter),
            "scan_filter": scan_filter,
        }
        for scan_filter, count in sorted(scan_filter_counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    summary_json = {
        "schema": {
            "name": "apu_export_raw_summary",
            "version": "1.0",
            "source_type": "thermo_raw",
        },
        "input": {
            "raw_path": raw.raw_path,
            "dll_dir": safe_text(raw.dll_dir),
        },
        "summary": {
            "creation_date": raw.creation_date(),
            "comment": raw.comment(),
            "instrument_names": raw.instrument_names(),
            "first_scan": raw.first_scan,
            "last_scan": raw.last_scan,
            "rt_start_sec": raw.rt_seconds(raw.first_scan),
            "rt_end_sec": raw.rt_seconds(raw.last_scan),
            "ms1_count": ms1_count,
            "ms2_count": ms2_count,
            "other_scan_count": other_count,
            "number_of_scan_events": len(scan_filter_counts),
        },
        "run": {
            "file_header": ordered_properties(
                file_header,
                [
                    "FileType",
                    "CreationDate",
                    "ModifiedDate",
                    "Revision",
                    "CheckSum",
                    "WhoCreatedId",
                    "WhoCreatedLogon",
                    "WhoModifiedId",
                    "WhoModifiedLogon",
                ],
            ),
            "run_header": ordered_properties(
                run_header,
                [
                    "FirstSpectrum",
                    "LastSpectrum",
                    "SpectraCount",
                    "StartTime",
                    "EndTime",
                    "ExpectedRunTime",
                    "LowMass",
                    "HighMass",
                    "MassResolution",
                    "StatusLogCount",
                    "ErrorLogCount",
                    "TuneDataCount",
                    "TrailerExtraCount",
                    "TrailerScanEventCount",
                ],
            ),
        },
        "sample": {
            "sample_information": ordered_properties(
                sample_information,
                [
                    "RawFileName",
                    "SampleName",
                    "SampleId",
                    "SampleType",
                    "InstrumentMethodFile",
                    "ProcessingMethodFile",
                    "CalibrationFile",
                    "Path",
                    "Vial",
                    "InjectionVolume",
                    "DilutionFactor",
                    "SampleVolume",
                    "SampleWeight",
                    "Comment",
                ],
            ),
            "autosampler_information": ordered_properties(
                autosampler_information,
                ["TrayName", "TrayIndex", "VialIndex", "TrayShape", "VialsPerTray", "VialsPerTrayX", "VialsPerTrayY"],
            ),
        },
        "instrument": {
            "names": instrument_name_list(raw),
            "selected": ordered_properties(selected_instrument, ["DeviceType", "InstrumentIndex"]),
            "methods": instrument_methods,
        },
        "scan_events": {
            "counts": sorted_scan_filter_counts,
        },
        "representative_scans": {
            "ms1": representative_scan_data(raw, first_ms1),
            "ms2": representative_scan_data(raw, first_ms2),
        },
    }

    with summary_json_path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(summary_json, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    with summary_txt_path.open("w", encoding="utf-8", newline="\n") as handle:
        write_block(handle, "RAW FILE COMMON INFORMATION")
        handle.write(f"Path\t{raw.raw_path}\n")
        handle.write(f"DLLDir\t{raw.dll_dir}\n")
        handle.write(f"CreationDate\t{raw.creation_date()}\n")
        handle.write(f"Comment\t{raw.comment()}\n")
        handle.write(f"InstrumentNames\t{raw.instrument_names()}\n")
        handle.write(f"FirstScan\t{raw.first_scan}\n")
        handle.write(f"LastScan\t{raw.last_scan}\n")
        handle.write(f"RTStart_sec\t{raw.rt_seconds(raw.first_scan):.6f}\n")
        handle.write(f"RTEnd_sec\t{raw.rt_seconds(raw.last_scan):.6f}\n")
        handle.write(f"MS1Count\t{ms1_count}\n")
        handle.write(f"MS2Count\t{ms2_count}\n")
        handle.write(f"OtherScanCount\t{other_count}\n")
        handle.write(f"NumberOfScanEvents\t{len(scan_filter_counts)}\n")
        write_key_values(handle, "File Header", file_header)
        write_key_values(handle, "Run Header Ex", run_header)

        write_raw_api_reports(handle, raw, first_ms1, first_ms2)

        write_block(handle, "SCAN FILTER / SCAN EVENT COUNTS")
        handle.write("Count\tScanFilter\n")
        for row in sorted_scan_filter_counts:
            handle.write(f"{row['count']}\t{row['scan_filter']}\n")

        write_scan_detail(handle, raw, first_ms1, "REPRESENTATIVE MS1 SCAN")
        write_scan_detail(handle, raw, first_ms2, "REPRESENTATIVE MS2 SCAN")

    return summary_txt_path, summary_json_path


def d_output_stem(d_path: Path) -> str:
    name = d_path.name
    return name[:-2] if name.lower().endswith(".d") else name


class WiffFile:
    def __init__(self, wiff_path: str, dll_dir: Optional[str] = None, sample_index: int = 0):
        self.wiff_path = str(Path(wiff_path).resolve())
        self.path = Path(self.wiff_path)
        if not self.path.exists() or not self.path.is_file() or self.path.suffix.lower() != ".wiff":
            raise FileNotFoundError(f"Input must be a SCIEX .wiff file: {self.path}")
        AnalystWiffDataProvider, AnalystDataProviderFactory, folder = load_sciex_api(dll_dir)
        self.dll_dir = folder
        self.sample_index = sample_index
        self.provider = AnalystWiffDataProvider()
        self.sample_count = int(self.provider.GetNumberOfSamples(self.wiff_path))
        if sample_index < 0 or sample_index >= self.sample_count:
            raise ValueError(f"WIFF sample index {sample_index} is out of range; sample count is {self.sample_count}")
        self.sample = AnalystDataProviderFactory.CreateSample(self.wiff_path, sample_index, self.provider)
        if not self.sample.HasMassSpectrometerData:
            raise RuntimeError(f"WIFF sample {sample_index} has no mass spectrometer data")
        self.ms_sample = self.sample.MassSpectrometerSample
        self.experiment_count = int(self.ms_sample.ExperimentCount)
        self._details_cache: Dict[int, object] = {}
        self._ms_order_cache: Dict[int, int] = {}

    def close(self) -> None:
        for obj in (getattr(self, "sample", None), getattr(self, "provider", None)):
            if obj is None:
                continue
            for method_name in ("Dispose", "Close"):
                method = getattr(obj, method_name, None)
                if method is None:
                    continue
                try:
                    method()
                except Exception:
                    pass
                break

    def creation_date(self) -> str:
        try:
            return datetime.fromtimestamp(self.path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""

    def instrument_name(self) -> str:
        return safe_text(getattr(self.ms_sample, "InstrumentName", ""))

    def experiment(self, experiment_index: int):
        return self.ms_sample.GetMSExperiment(int(experiment_index))

    def experiment_details(self, experiment_index: int):
        experiment_index = int(experiment_index)
        if experiment_index not in self._details_cache:
            exp = self.experiment(experiment_index)
            try:
                self._details_cache[experiment_index] = exp.Details
            finally:
                dispose = getattr(exp, "Dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
        return self._details_cache[experiment_index]

    def experiment_scan_count(self, experiment_index: int) -> int:
        try:
            return int(self.experiment_details(experiment_index).NumberOfScans)
        except Exception:
            return 0

    def max_scan_count(self) -> int:
        if self.experiment_count <= 0:
            return 0
        return max(self.experiment_scan_count(i) for i in range(self.experiment_count))

    def ms_order(self, experiment_index: int) -> int:
        experiment_index = int(experiment_index)
        if experiment_index not in self._ms_order_cache:
            details = self.experiment_details(experiment_index)
            exp_type = safe_text(getattr(details, "ExperimentType", "")).lower()
            name = safe_text(getattr(details, "Name", "")).lower()
            if "product" in exp_type or "msms" in exp_type or " pi " in f" {name} ":
                order = 2
            elif exp_type == "ms" or "tof ms" in name:
                order = 1
            else:
                exp = self.experiment(experiment_index)
                try:
                    info = exp.GetMassSpectrumInfo(0)
                    order = int(info.MSLevel)
                finally:
                    dispose = getattr(exp, "Dispose", None)
                    if dispose is not None:
                        try:
                            dispose()
                        except Exception:
                            pass
            self._ms_order_cache[experiment_index] = 1 if order <= 1 else 2
        return self._ms_order_cache[experiment_index]

    def first_ms1_experiment_index(self) -> int:
        for experiment_index in range(self.experiment_count):
            if self.ms_order(experiment_index) == 1:
                return experiment_index
        return 0

    def spectrum_arrays(self, experiment, scan_index: int):
        spectrum = experiment.GetMassSpectrum(int(scan_index))
        return spectrum, spectrum.GetCopyOfXValues(), spectrum.GetCopyOfYValues()


def json_safe_value(value: Any, bytes_preview: int = 96) -> Any:
    if value is None:
        return None
    if isinstance(value, bytes):
        preview = value[:bytes_preview].hex()
        if len(value) > bytes_preview:
            preview += "...<truncated>"
        return {"type": "bytes", "length": len(value), "hex_preview": preview}
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value:
            return None
        return value
    if isinstance(value, dict):
        return {safe_text(key): json_safe_value(item, bytes_preview) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe_value(item, bytes_preview) for item in value]
    try:
        item = value.item()
        if item is not value:
            return json_safe_value(item, bytes_preview)
    except Exception:
        pass
    try:
        if pd is not None and pd.isna(value):
            return None
    except Exception:
        pass
    return safe_text(value)


def text_value(value: Any, max_len: int = 500) -> str:
    if isinstance(value, bytes):
        preview = value[:48].hex()
        if len(value) > 48:
            preview += "...<truncated>"
        return f"<bytes length={len(value)} hex_preview={preview}>"
    safe = json_safe_value(value)
    if isinstance(safe, (dict, list)):
        text = json.dumps(safe, ensure_ascii=False)
    else:
        text = safe_text(safe)
    if len(text) > max_len:
        return text[:max_len] + "...<truncated>"
    return text


def df_to_records(df, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    if df is None or df.empty:
        return []
    rows = df.head(limit) if limit is not None else df
    records: List[Dict[str, Any]] = []
    for _, row in rows.iterrows():
        records.append({safe_text(col): json_safe_value(row[col]) for col in rows.columns})
    return records


def d_table_names(d_path: Path) -> List[str]:
    with sqlite3.connect(str(analysis_db(d_path))) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    return [safe_text(row[0]) for row in rows]


def d_table_count(d_path: Path, table: str) -> int:
    with sqlite3.connect(str(analysis_db(d_path))) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def d_table_columns(d_path: Path, table: str) -> List[Dict[str, Any]]:
    with sqlite3.connect(str(analysis_db(d_path))) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [
        {
            "cid": int(row[0]),
            "name": safe_text(row[1]),
            "type": safe_text(row[2]),
            "notnull": int(row[3]),
            "default": json_safe_value(row[4]),
            "pk": int(row[5]),
        }
        for row in rows
    ]


def d_query_records(d_path: Path, query: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
    with sqlite3.connect(str(analysis_db(d_path))) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query, tuple(params)).fetchall()
    return [{safe_text(key): json_safe_value(row[key]) for key in row.keys()} for row in rows]


def global_metadata_dict(data: BrukerD) -> Dict[str, Any]:
    if data.global_metadata.empty or "Key" not in data.global_metadata.columns or "Value" not in data.global_metadata.columns:
        return {}
    out: Dict[str, Any] = {}
    for _, row in data.global_metadata.iterrows():
        out[safe_text(row.get("Key", ""))] = json_safe_value(row.get("Value"))
    return out


def numeric_column_summary(df, column: str) -> Dict[str, Any]:
    if df is None or df.empty or column not in df.columns:
        return {}
    series = df[column].dropna()
    if series.empty:
        return {}
    return {
        "min": json_safe_value(series.min()),
        "max": json_safe_value(series.max()),
        "sum": json_safe_value(series.sum()),
        "mean": json_safe_value(series.mean()),
    }


def first_frame_id(data: BrukerD, order: int) -> Optional[int]:
    if data.frames.empty or "Id" not in data.frames.columns or "MsMsType" not in data.frames.columns:
        return None
    if order == 1:
        rows = data.frames.loc[data.frames["MsMsType"] == 0]
    else:
        rows = data.frames.loc[data.frames["MsMsType"] != 0]
    if rows.empty:
        return None
    return int(rows.iloc[0]["Id"])


def frame_row_record(data: BrukerD, frame_id: Optional[int]) -> Dict[str, Any]:
    if frame_id is None or data.frames.empty or "Id" not in data.frames.columns:
        return {}
    rows = data.frames.loc[data.frames["Id"] == frame_id]
    if rows.empty:
        return {}
    return {safe_text(col): json_safe_value(rows.iloc[0][col]) for col in rows.columns}


def d_windows_records(data: BrukerD) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    if data.dia_windows.empty:
        return records
    rows = data.dia_windows
    if "WindowGroup" in rows.columns:
        sort_cols = ["WindowGroup"]
        if "ScanNumBegin" in rows.columns:
            sort_cols.append("ScanNumBegin")
        rows = rows.sort_values(sort_cols)
    for _, row in rows.iterrows():
        record = {safe_text(col): json_safe_value(row[col]) for col in rows.columns}
        try:
            mz = float(row.get("IsolationMz"))
            width = float(row.get("IsolationWidth"))
            record["MzLeft"] = mz - width / 2.0
            record["MzRight"] = mz + width / 2.0
        except Exception:
            pass
        records.append(record)
    return records


def frame_properties_records(d_path: Path, frame_id: Optional[int], limit: int = 1000) -> List[Dict[str, Any]]:
    if frame_id is None or not table_exists(d_path, "FrameProperties"):
        return []
    return d_query_records(
        d_path,
        """
        SELECT
            fp.Frame,
            fp.Property,
            pd.PermanentName,
            pd.DisplayGroupName,
            pd.DisplayName,
            pd.DisplayDimension,
            fp.Value
        FROM FrameProperties fp
        LEFT JOIN PropertyDefinitions pd ON fp.Property = pd.Id
        WHERE fp.Frame = ?
        ORDER BY fp.Property
        LIMIT ?
        """,
        (frame_id, limit),
    )


def group_properties_records(d_path: Path, limit: int = 2000) -> List[Dict[str, Any]]:
    if not table_exists(d_path, "GroupProperties"):
        return []
    return d_query_records(
        d_path,
        """
        SELECT
            gp.PropertyGroup,
            gp.Property,
            pd.PermanentName,
            pd.DisplayGroupName,
            pd.DisplayName,
            pd.DisplayDimension,
            gp.Value
        FROM GroupProperties gp
        LEFT JOIN PropertyDefinitions pd ON gp.Property = pd.Id
        ORDER BY gp.PropertyGroup, gp.Property
        LIMIT ?
        """,
        (limit,),
    )


def d_table_records_if_exists(d_path: Path, table: str, limit: int = 200) -> List[Dict[str, Any]]:
    if not table_exists(d_path, table):
        return []
    return d_query_records(d_path, f"SELECT * FROM {table} LIMIT ?", (limit,))


def d_summary_table_info(d_path: Path) -> Dict[str, Dict[str, Any]]:
    info: Dict[str, Dict[str, Any]] = {}
    for table in d_table_names(d_path):
        info[table] = {
            "row_count": d_table_count(d_path, table),
            "columns": d_table_columns(d_path, table),
        }
    return info


D_GLOBAL_METADATA_KEYS = [
    "SchemaType",
    "SchemaVersionMajor",
    "SchemaVersionMinor",
    "ClosedProperly",
    "AcquisitionSoftwareVendor",
    "AcquisitionSoftware",
    "AcquisitionSoftwareVersion",
    "AcquisitionFirmwareVersion",
    "InstrumentVendor",
    "InstrumentName",
    "InstrumentFamily",
    "InstrumentRevision",
    "InstrumentSourceType",
    "InstrumentSerialNumber",
    "OperatorName",
    "Description",
    "SampleName",
    "MethodName",
    "AcquisitionDateTime",
    "MzAcqRangeLower",
    "MzAcqRangeUpper",
    "OneOverK0AcqRangeLower",
    "OneOverK0AcqRangeUpper",
    "TimsCompressionType",
    "MaxNumPeaksPerScan",
    "DenoisingEnabled",
    "PeakWidthEstimateValue",
    "PeakWidthEstimateType",
    "PeakListIndexScaleFactor",
    "DigitizerType",
    "DigitizerSerialNumber",
    "DigitizerFullScale",
]


D_FRAME_SUMMARY_KEYS = [
    "Id",
    "Time",
    "Polarity",
    "ScanMode",
    "MsMsType",
    "TimsId",
    "MaxIntensity",
    "SummedIntensities",
    "NumScans",
    "NumPeaks",
    "PropertyGroup",
    "AccumulationTime",
    "RampTime",
    "Pressure",
    "Denoised",
]


D_METHOD_PARAMETER_KEYS = {
    "Mode_IonPolarity",
    "Mode_ScanBegin",
    "Mode_ScanEnd",
    "Mode_ScanMode",
    "Source_Type",
    "Source_EnableESI",
    "Source_CapillarySetValue",
    "Source_EndPlateOffsetSetValue",
    "Source_NebulizerSetValue",
    "Source_DryGasSetValue",
    "Source_DryHeaterSetValue",
    "Source_SheathGasFlowSetValue",
    "IMS_RampOn",
    "IMS_Cycle_TransferTime",
    "IMS_Cycle_PurgeLength",
    "IMS_Cycle_PurgeTransferDelay",
    "IMS_Service_RampTime",
    "IMS_Service_AccumulationTime",
    "IMS_CalibrationTransitTime",
    "IMS_imeX_Active",
    "IMS_imeX_Mode",
    "IMS_imeX_AccumulationTime",
    "IMS_imeX_RampEndForAccumulationCalculation",
    "Ims_Stepping_Active",
    "IMS_ATS_Active",
    "IMS_SplitScan_Active",
    "MSMS_Pasef_NumRampsPerCycle",
    "MSMS_Pasef_CycleOverlap",
    "MSMS_Pasef_MsRepetitions",
    "MSMS_Pasef_Scheduler_SwitchingTime",
    "MSMS_Pasef_Scheduler_MeasuringTime",
    "MSMS_Pasef_Scheduler_TargetIntensity",
    "MSMS_Pasef_IntensityThreshold",
    "MSMS_Pasef_AllowedCharge_Minimum",
    "MSMS_Pasef_AllowedCharge_Maximum",
    "MSMS_Pasef_MobilogramGridMzWidth",
    "MSMS_Pasef_MobilogramGridMzOverlap",
    "MSMS_Pasef_ExclusionActive",
    "MSMS_Pasef_ExclusionReleaseTime",
    "Quadrupole_IsolationMass_Set",
    "Quadrupole_IsolationResolution_Set",
    "Quadrupole_IonEnergy_Offset_Set",
    "Quadrupole_Smart_IonEnergy_Switch",
    "MSMS_AcquisitionControl_Switch_Active",
    "MSMS_AcquisitionControl_Dynamic_Active",
    "MSMS_AcquisitionControl_Fix_SpectraRate",
    "MSMS_AcquisitionControl_Fix_SampleTime",
    "MSMS_AcquisitionControl_TargetIntensity",
    "SpectraAcquisition_DenoisingFilterActive",
    "SpectraAcquisition_Dia_Pasef_DenoisingFilterActive",
}


def compact_global_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]:
    return {key: metadata[key] for key in D_GLOBAL_METADATA_KEYS if key in metadata}


def compact_frame_record(data: BrukerD, frame_id: Optional[int]) -> Dict[str, Any]:
    record = frame_row_record(data, frame_id)
    return {key: record[key] for key in D_FRAME_SUMMARY_KEYS if key in record}


def d_table_row_counts(d_path: Path) -> Dict[str, int]:
    return {table: d_table_count(d_path, table) for table in d_table_names(d_path)}


def calibration_info_entries(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for record in records:
        key = record.get("KeyName")
        if not key:
            continue
        value = record.get("Value")
        if isinstance(value, dict) and value.get("type") == "bytes":
            continue
        entry = {
            "key": key,
            "value": value,
        }
        polarity = record.get("KeyPolarity")
        if polarity not in (None, ""):
            entry["polarity"] = polarity
        entries.append(entry)
    return entries


def calibration_model_summary(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    models: List[Dict[str, Any]] = []
    for record in records:
        model: Dict[str, Any] = {}
        for key in ("Id", "ModelType"):
            if key in record:
                model[key] = record[key]
        if model:
            models.append(model)
    return {
        "row_count": len(records),
        "models": models,
    }


def d_calibration_summary(d_path: Path) -> Dict[str, Any]:
    summary: Dict[str, Any] = {}
    calibration_info = d_table_records_if_exists(d_path, "CalibrationInfo", limit=500)
    if calibration_info:
        summary["CalibrationInfo"] = {
            "row_count": len(calibration_info),
            "entries": calibration_info_entries(calibration_info),
        }
    for table in ("MzCalibration", "TimsCalibration"):
        records = d_table_records_if_exists(d_path, table, limit=100)
        if records:
            summary[table] = calibration_model_summary(records)
    collision_sweeping = d_table_records_if_exists(d_path, "CollisionEnergySweepingInfo", limit=500)
    if collision_sweeping:
        summary["CollisionEnergySweepingInfo"] = {
            "row_count": len(collision_sweeping),
            "records": collision_sweeping,
        }
    return summary


def method_parameters_by_group(group_properties: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for record in group_properties:
        group = safe_text(record.get("DisplayGroupName"))
        key = safe_text(record.get("PermanentName"))
        if key not in D_METHOD_PARAMETER_KEYS:
            continue
        value = record.get("Value")
        if isinstance(value, dict) and value.get("type") == "bytes":
            continue
        item: Dict[str, Any] = {
            "key": key,
            "name": record.get("DisplayName"),
            "value": value,
        }
        unit = record.get("DisplayDimension")
        if unit not in (None, ""):
            item["unit"] = unit
        grouped.setdefault(group, []).append(item)
    return {group: grouped[group] for group in sorted(grouped)}


def d_frames_overview(data: BrukerD) -> Dict[str, Any]:
    frames = data.frames
    if frames.empty:
        return {}
    msms_counts: Dict[str, int] = {}
    if "MsMsType" in frames.columns:
        counts = frames["MsMsType"].value_counts().sort_index()
        msms_counts = {safe_text(key): int(value) for key, value in counts.items()}
    overview: Dict[str, Any] = {
        "frame_count": int(len(frames)),
        "msms_type_counts": msms_counts,
        "ms1_frame_count": int((frames["MsMsType"] == 0).sum()) if "MsMsType" in frames.columns else 0,
        "ms2_frame_count": int((frames["MsMsType"] != 0).sum()) if "MsMsType" in frames.columns else 0,
        "rt_start_sec": json_safe_value(frames["Time"].min()) if "Time" in frames.columns else None,
        "rt_end_sec": json_safe_value(frames["Time"].max()) if "Time" in frames.columns else None,
    }
    for column in ["NumScans", "NumPeaks", "MaxIntensity", "SummedIntensities", "AccumulationTime", "RampTime", "Pressure"]:
        summary = numeric_column_summary(frames, column)
        if summary:
            overview[column] = summary
    return overview


def write_d_records(handle, title: str, records: Sequence[Dict[str, Any]], columns: Optional[Sequence[str]] = None, limit: int = 100) -> None:
    handle.write(f"\n[{title}]\n")
    if not records:
        handle.write("<unavailable>\n")
        return
    shown = list(records[:limit])
    if columns is None:
        columns = list(shown[0].keys())
    handle.write("\t".join(columns) + "\n")
    for record in shown:
        handle.write("\t".join(text_value(record.get(col, "")) for col in columns) + "\n")
    if len(records) > limit:
        handle.write(f"... truncated {len(records) - limit} rows\n")


def write_d_summary(data: BrukerD, output_dir: str) -> Tuple[Path, Path]:
    """Write Bruker .d metadata summaries without reading peak arrays."""
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = d_output_stem(data.path)
    summary_txt_path = out / f"{stem}.summary.txt"
    summary_json_path = out / f"{stem}.summary.json"

    db_path = analysis_db(data.path)
    bin_path = data.path / "analysis.tdf_bin"
    global_metadata = compact_global_metadata(global_metadata_dict(data))
    frames_overview = d_frames_overview(data)
    windows = d_windows_records(data)
    first_ms1 = first_frame_id(data, 1)
    first_ms2 = first_frame_id(data, 2)
    representative = {
        "ms1": {
            "frame_id": first_ms1,
            "frame": compact_frame_record(data, first_ms1),
        },
        "ms2": {
            "frame_id": first_ms2,
            "frame": compact_frame_record(data, first_ms2),
            "windows": [
                {
                    "WindowGroup": window_group,
                    "IsolationMz": isolation_mz,
                    "IsolationWidth": isolation_width,
                    "MzLeft": isolation_mz - isolation_width / 2.0,
                    "MzRight": isolation_mz + isolation_width / 2.0,
                    "ScanNumBegin": scan_begin,
                    "ScanNumEnd": scan_end,
                }
                for window_group, isolation_mz, isolation_width, scan_begin, scan_end in data.windows_for_frame(first_ms2) if first_ms2 is not None
            ],
        },
    }
    group_properties = group_properties_records(data.path)
    method_parameters = method_parameters_by_group(group_properties)
    table_row_counts = d_table_row_counts(data.path)
    error_log_count = d_table_count(data.path, "ErrorLog") if table_exists(data.path, "ErrorLog") else 0
    logs = {
        "ErrorLog": {"row_count": error_log_count},
    }
    if error_log_count:
        logs["ErrorLog"]["records"] = d_table_records_if_exists(data.path, "ErrorLog", limit=200)

    summary_json = {
        "schema": {
            "name": "apu_export_d_summary",
            "version": "1.0",
            "source_type": "bruker_tdf",
        },
        "input": {
            "d_path": str(data.path),
            "analysis_tdf": str(db_path),
            "analysis_tdf_bin": str(bin_path),
        },
        "files": {
            "analysis_tdf_bytes": db_path.stat().st_size if db_path.exists() else None,
            "analysis_tdf_bin_bytes": bin_path.stat().st_size if bin_path.exists() else None,
        },
        "global_metadata": global_metadata,
        "frames": {
            "overview": frames_overview,
        },
        "dia": {
            "frame_msms_info_count": int(len(data.dia_frame_info)),
            "window_count": len(windows),
            "windows": windows,
        },
        "method_parameters": method_parameters,
        "representative_frames": representative,
        "logs": logs,
        "tables": {
            "row_counts": table_row_counts,
        },
    }

    with summary_json_path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(summary_json, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    with summary_txt_path.open("w", encoding="utf-8", newline="\n") as handle:
        write_block(handle, "BRUKER .D COMMON INFORMATION")
        handle.write(f"Path\t{data.path}\n")
        handle.write(f"AnalysisTDF\t{db_path}\n")
        handle.write(f"AnalysisTDFBytes\t{db_path.stat().st_size if db_path.exists() else ''}\n")
        handle.write(f"AnalysisTDFBin\t{bin_path}\n")
        handle.write(f"AnalysisTDFBinBytes\t{bin_path.stat().st_size if bin_path.exists() else ''}\n")
        for key in [
            "AcquisitionDateTime",
            "SampleName",
            "MethodName",
            "InstrumentName",
            "InstrumentSerialNumber",
            "AcquisitionSoftware",
            "AcquisitionSoftwareVersion",
            "MzAcqRangeLower",
            "MzAcqRangeUpper",
            "OneOverK0AcqRangeLower",
            "OneOverK0AcqRangeUpper",
        ]:
            if key in global_metadata:
                handle.write(f"{key}\t{text_value(global_metadata[key])}\n")

        write_block(handle, "FRAMES OVERVIEW")
        for key, value in frames_overview.items():
            if isinstance(value, dict):
                handle.write(f"{key}\t{json.dumps(value, ensure_ascii=False)}\n")
            else:
                handle.write(f"{key}\t{text_value(value)}\n")

        write_block(handle, "DIA WINDOWS")
        write_d_records(
            handle,
            "DiaFrameMsMsWindows",
            windows,
            ["WindowGroup", "ScanNumBegin", "ScanNumEnd", "IsolationMz", "IsolationWidth", "MzLeft", "MzRight", "CollisionEnergy"],
            limit=500,
        )

        write_block(handle, "REPRESENTATIVE FRAMES")
        write_d_records(handle, "Representative MS1 Frame", [representative["ms1"]["frame"]], limit=1)
        write_d_records(handle, "Representative MS2 Frame", [representative["ms2"]["frame"]], limit=1)
        write_d_records(
            handle,
            "Representative MS2 Windows",
            representative["ms2"]["windows"],
            ["WindowGroup", "ScanNumBegin", "ScanNumEnd", "IsolationMz", "IsolationWidth", "MzLeft", "MzRight"],
            limit=100,
        )

        write_block(handle, "METHOD PARAMETERS")
        if not method_parameters:
            handle.write("<unavailable>\n")
        for group, records in method_parameters.items():
            write_d_records(handle, group, records, ["key", "name", "value", "unit"], limit=300)

        write_block(handle, "LOGS")
        handle.write(f"ErrorLogCount\t{logs['ErrorLog']['row_count']}\n")
        if logs["ErrorLog"].get("records"):
            write_d_records(handle, "ErrorLog", logs["ErrorLog"]["records"], limit=200)

        write_block(handle, "SQLITE TABLES")
        for table, row_count in sorted(table_row_counts.items()):
            handle.write(f"{table}\trows={row_count}\n")

    return summary_txt_path, summary_json_path


def _zfill_width(last_scan: int) -> int:
    return max(6, len(str(last_scan)))


def _first_existing(trailer: Dict[str, str], names: Sequence[str]) -> Optional[str]:
    lower = {k.lower(): v for k, v in trailer.items()}
    for name in names:
        if name.lower() in lower:
            return lower[name.lower()]
    for key, value in lower.items():
        if any(name.lower() in key for name in names):
            return value
    return None


def _first_exact(trailer: Dict[str, str], names: Sequence[str]) -> Optional[str]:
    normalized = {k.rstrip(":").strip().lower(): v for k, v in trailer.items()}
    for name in names:
        key = name.rstrip(":").strip().lower()
        if key in normalized:
            return normalized[key]
    return None


def _parse_float(text: Optional[str]) -> Optional[float]:
    if text is None:
        return None
    cleaned = "".join(ch for ch in str(text) if ch.isdigit() or ch in ".-+eE")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _format_float(value: Optional[float], decimals: int) -> str:
    if value is None:
        return ""
    return f"{value:.{decimals}f}"


def _activation_center_from_filter(scan_filter: str) -> Optional[float]:
    match = re.search(r"ms2\s+([0-9]+(?:\.[0-9]+)?)@", scan_filter, flags=re.IGNORECASE)
    if match:
        return _parse_float(match.group(1))
    return None


def _scan_stat_float(stats: object, name: str) -> Optional[float]:
    try:
        return float(getattr(stats, name))
    except Exception:
        return None


def _safe_sequence_len(values) -> int:
    try:
        return len(values)
    except Exception:
        try:
            return _dotnet_len(values)
        except Exception:
            return 0


def _sequence_peak_stats(mzs, intensities) -> Tuple[int, Optional[float], Optional[float], float]:
    count = min(_safe_sequence_len(mzs), _safe_sequence_len(intensities))
    tic = 0.0
    best_intensity = None
    best_mz = None
    for i in range(count):
        try:
            intensity = float(intensities[i])
        except Exception:
            continue
        tic += intensity
        if best_intensity is None or intensity > best_intensity:
            best_intensity = intensity
            try:
                best_mz = float(mzs[i])
            except Exception:
                best_mz = None
    return count, best_intensity, best_mz, tic


def _write_peak_lines(handle, mzs: Sequence[float], intensities: Sequence[float], mz_decimals: int, intensity_decimals: int) -> None:
    mz_fmt = f"{{:.{mz_decimals}f}}"
    intensity_fmt = f"{{:.{intensity_decimals}f}}"
    for mz, intensity in zip(mzs, intensities):
        handle.write(f"{mz_fmt.format(mz)} {intensity_fmt.format(intensity)}\n")


def _header_duration_seconds(first_rt_seconds: Optional[float], last_rt_seconds: Optional[float]) -> str:
    try:
        first = float(first_rt_seconds or 0.0)
        last = float(last_rt_seconds or 0.0)
    except (TypeError, ValueError):
        return "0"
    return str(max(0, int(round(last - first))))


def _header_instrument_name(vendor: str, instrument: object, fallback: str) -> str:
    name = " ".join(safe_text(instrument).replace("->", " ").split())
    if not name:
        return fallback
    if vendor.lower() in name.lower():
        return name
    return f"{vendor}_{name}"


def _is_truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return safe_text(value).strip().lower() in {"1", "true", "yes", "on"}


def _acquisition_type_from_ms2_samples(samples: Sequence[Tuple[str, Optional[float]]]) -> str:
    if not samples:
        return "DDA"
    wide_windows = 0
    checked = 0
    for scan_filter, isolation_width in samples:
        text = safe_text(scan_filter).lower()
        if any(token in text for token in ("dia", "swath", "all ion", "aif", "wideband")):
            return "DIA"
        checked += 1
        try:
            if isolation_width is not None and float(isolation_width) >= 5.0:
                wide_windows += 1
        except (TypeError, ValueError):
            pass
    return "DIA" if checked and wide_windows * 2 >= checked else "DDA"


def _write_standard_export_headers(
    handles: Sequence[object],
    creation_date: str,
    source_name: str,
    instrument_name: str,
    duration_seconds: str,
    acquisition_type: str,
    comment: str = "",
) -> None:
    for handle in handles:
        handle.write(f"H\tCreationDate\t{creation_date}\n")
        handle.write("H\tExtractor\tApuExport\n")
        handle.write(f"H\tSource file\t{source_name}\n")
        handle.write("H\tDataType\tCentroided\n")
        handle.write(f"H\tInstrument\t{instrument_name}\n")
        handle.write(f"H\tDuration\t{duration_seconds}\n")
        handle.write(f"H\t{acquisition_type}\n")
        handle.write(f"H\tComments\t{comment}\n")


def _raw_acquisition_type(raw: ThermoRaw, max_ms2_samples: int = 250) -> str:
    samples: List[Tuple[str, Optional[float]]] = []
    for scan in range(raw.first_scan, raw.last_scan + 1):
        if raw.ms_order(scan) != 2:
            continue
        samples.append((raw.scan_filter(scan), raw.isolation_width(scan)))
        if len(samples) >= max_ms2_samples:
            break
    return _acquisition_type_from_ms2_samples(samples)


def _raw_duration_seconds(raw: ThermoRaw) -> str:
    return _header_duration_seconds(raw.rt_seconds(raw.first_scan), raw.rt_seconds(raw.last_scan))


def _write_export_headers(raw: ThermoRaw, handles: Sequence[object]) -> None:
    _write_standard_export_headers(
        handles,
        raw.creation_date(),
        Path(raw.raw_path).name,
        _header_instrument_name("Thermo", raw.instrument_names(), "Thermo_RAW"),
        _raw_duration_seconds(raw),
        _raw_acquisition_type(raw),
        raw.comment(),
    )


def _write_export_scan(
    raw: ThermoRaw,
    ms1,
    ms2,
    scan: int,
    order: int,
    last_ms1_scan: int,
    width: int,
    mz_decimals: int,
    intensity_decimals: int,
    header_only: bool = False,
) -> Tuple[int, int]:
    scan_id = str(scan).zfill(width)
    rt = raw.rt_seconds(scan)
    trailer = raw.trailer(scan)
    stats = raw.scan_stats(scan)
    mzs, intensities = raw.centroid_peaks(scan)
    number_of_peaks, calc_bpi, calc_bpm, calc_tic = _sequence_peak_stats(mzs, intensities)
    bpi = _scan_stat_float(stats, "BasePeakIntensity")
    if bpi is None:
        bpi = calc_bpi
    bpm = _scan_stat_float(stats, "BasePeakMass")
    if bpm is None:
        bpm = calc_bpm
    tic = _scan_stat_float(stats, "TIC")
    if tic is None:
        tic = calc_tic
    ion_injection_time = _first_exact(trailer, ["Ion Injection Time (ms)", "Ion Injection Time"])
    if order == 1:
        ms1.write(f"S\t{scan_id}\t{scan_id}\n")
        ms1.write(f"I\tNativeID\tcontrollerType=0 controllerNumber=1 scan={scan}\n")
        ms1.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
        ms1.write(f"I\tRetTime\t{rt:.6f}\n")
        ms1.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
        ms1.write(f"I\tBPM\t{_format_float(bpm, mz_decimals)}\n")
        ms1.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
        ms1.write(f"I\tIonInjectionTime\t{ion_injection_time or ''}\n")
        ms1.write(f"I\tInstrumentType\t{raw.scan_filter(scan)}\n")
        if not header_only:
            _write_peak_lines(ms1, mzs, intensities, mz_decimals, intensity_decimals)
        return 1, 0
    if order == 2:
        scan_filter = raw.scan_filter(scan)
        activation_center = _activation_center_from_filter(scan_filter)
        activation_center_text = _format_float(activation_center, mz_decimals)
        charge = int(_parse_float(_first_existing(trailer, ["Charge State", "Charge"])) or 0)
        mono_mz = _parse_float(_first_exact(trailer, ["Monoisotopic M/Z", "Monoisotopic Mass", "Precursor Mass"]))
        mono_mz_text = _format_float(mono_mz, mz_decimals) if mono_mz and mono_mz > 0 else ""
        precursor_mh = ""
        if mono_mz and charge:
            precursor_mh = f"{mono_mz * charge - (charge - 1) * PROTON:.7f}"
        ms2.write(f"S\t{scan_id}\t{scan_id}\t{activation_center_text}\n")
        ms2.write(f"I\tNativeID\tcontrollerType=0 controllerNumber=1 scan={scan}\n")
        ms2.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
        ms2.write(f"I\tRetTime\t{rt:.6f}\n")
        ms2.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
        ms2.write(f"I\tBPM\t{_format_float(bpm, mz_decimals)}\n")
        ms2.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
        ms2.write(f"I\tIonInjectionTime\t{ion_injection_time or ''}\n")
        ms2.write(f"I\tActivationType\t{raw.activation_type(scan)}\n")
        ms2.write(f"I\tInstrumentType\t{scan_filter}\n")
        ms2.write(f"I\tPrecursorScan\t{last_ms1_scan}\n")
        ms2.write(f"I\tActivationCenter\t{activation_center_text}\n")
        ms2.write(f"I\tIsolationWidth\t{raw.isolation_width(scan)}\n")
        ms2.write(f"I\tMonoisotopicMz\t{mono_mz_text}\n")
        ms2.write(f"Z\t{charge}\t{precursor_mh}\n")
        if not header_only:
            _write_peak_lines(ms2, mzs, intensities, mz_decimals, intensity_decimals)
        return 0, 1
    return 0, 0


def _write_mzml_export_headers(data: MzmlFile, handles: Sequence[object]) -> None:
    try:
        creation_date = datetime.fromtimestamp(data.path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        creation_date = ""
    for handle in handles:
        handle.write(f"H\tCreationDate\t{creation_date}\n")
        handle.write("H\tExtractor\tApuExport\n")
        handle.write(f"H\tSource file\t{data.path.name}\n")
        handle.write("H\tComments\t\n")


def _mzml_export_scan_id(spectrum: MzmlSpectrum, width: int) -> str:
    return str(spectrum.scan_number).zfill(width)


def _write_mzml_export_spectrum(
    width: int,
    ms1,
    ms2,
    spectrum: MzmlSpectrum,
    last_ms1_scan: int,
    header_only: bool,
    mz_decimals: int,
    intensity_decimals: int,
) -> Tuple[int, int, int]:
    if spectrum.ms_level not in (1, 2):
        return 0, 0, last_ms1_scan
    count, calc_bpi, calc_bpm, calc_tic = _sequence_peak_stats(spectrum.mzs, spectrum.intensities)
    bpi = spectrum.bpi if spectrum.bpi is not None else calc_bpi
    bpm = spectrum.bpm if spectrum.bpm is not None else calc_bpm
    tic = spectrum.tic if spectrum.tic is not None else calc_tic
    scan = spectrum.scan_number
    scan_id = _mzml_export_scan_id(spectrum, width)
    native_id = spectrum.spectrum_id
    if spectrum.ms_level == 1:
        ms1.write(f"S\t{scan_id}\t{scan_id}\n")
        ms1.write(f"I\tNativeID\t{native_id}\n")
        ms1.write(f"I\tNumberOfPeaks\t{count}\n")
        ms1.write(f"I\tRetTime\t{spectrum.rt_seconds:.6f}\n")
        ms1.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
        ms1.write(f"I\tBPM\t{_format_float(bpm, mz_decimals)}\n")
        ms1.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
        ms1.write(f"I\tIonInjectionTime\t{_format_float(spectrum.ion_injection_time, 6)}\n")
        ms1.write(f"I\tInstrumentType\t{spectrum.scan_filter}\n")
        if not header_only:
            _write_peak_lines(ms1, spectrum.mzs, spectrum.intensities, mz_decimals, intensity_decimals)
        return 1, 0, scan

    precursor_mz = spectrum.precursor_mz
    precursor_text = _format_float(precursor_mz, mz_decimals)
    precursor_scan = spectrum.precursor_scan or last_ms1_scan
    charge = spectrum.charge
    precursor_mh = ""
    if precursor_mz and charge:
        precursor_mh = f"{precursor_mz * charge - (charge - 1) * PROTON:.7f}"
    ms2.write(f"S\t{scan_id}\t{scan_id}\t{precursor_text}\n")
    ms2.write(f"I\tNativeID\t{native_id}\n")
    ms2.write(f"I\tNumberOfPeaks\t{count}\n")
    ms2.write(f"I\tRetTime\t{spectrum.rt_seconds:.6f}\n")
    ms2.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
    ms2.write(f"I\tBPM\t{_format_float(bpm, mz_decimals)}\n")
    ms2.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
    ms2.write(f"I\tIonInjectionTime\t{_format_float(spectrum.ion_injection_time, 6)}\n")
    ms2.write(f"I\tActivationType\t{spectrum.activation_type}\n")
    ms2.write(f"I\tInstrumentType\t{spectrum.scan_filter}\n")
    ms2.write(f"I\tPrecursorScan\t{precursor_scan}\n")
    ms2.write(f"I\tActivationCenter\t{precursor_text}\n")
    ms2.write(f"I\tIsolationWidth\t{_format_float(spectrum.isolation_width, mz_decimals)}\n")
    ms2.write("I\tMonoisotopicMz\t\n")
    ms2.write(f"Z\t{charge}\t{precursor_mh}\n")
    if not header_only:
        _write_peak_lines(ms2, spectrum.mzs, spectrum.intensities, mz_decimals, intensity_decimals)
    return 0, 1, last_ms1_scan


def export_mzml_ms_single(data: MzmlFile, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False) -> Tuple[Path, Path, int, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    n_ms1 = 0
    n_ms2 = 0
    last_ms1_scan = 0
    with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
        _write_mzml_export_headers(data, (ms1, ms2))
        for index, spectrum in enumerate(data.iter_spectra(), start=1):
            if index == 1 or index % 1000 == 0 or index == data.spectrum_count:
                print_progress("Export mzML .ms1/.ms2 progress", index, data.spectrum_count, final=(index == data.spectrum_count))
            add_ms1, add_ms2, last_ms1_scan = _write_mzml_export_spectrum(data.width, ms1, ms2, spectrum, last_ms1_scan, header_only, mz_decimals, intensity_decimals)
            n_ms1 += add_ms1
            n_ms2 += add_ms2
    return ms1_path, ms2_path, n_ms1, n_ms2


def _read_mzml_spectrum_at(handle, start_offset: int, end_offset: int, index: int) -> MzmlSpectrum:
    handle.seek(start_offset)
    fragment = handle.read(end_offset - start_offset)
    start_match = re.search(br"<spectrum\b", fragment)
    end_match = re.search(br"</spectrum\s*>", fragment[start_match.start() :] if start_match else b"")
    if start_match is None or end_match is None:
        raise ValueError(f"Cannot locate indexed mzML spectrum {index} at byte offset {start_offset}")
    spectrum_bytes = fragment[start_match.start() : start_match.start() + end_match.end()]
    try:
        element = ET.fromstring(spectrum_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"Cannot parse indexed mzML spectrum {index}: {exc}") from exc
    return MzmlFile._parse_spectrum(index, element, decode_arrays=True)

def _build_mzml_parallel_plan(data: MzmlFile) -> List[Tuple[int, int, int, int]]:
    if len(data.spectrum_offsets) != data.spectrum_count or data.index_list_offset <= 0:
        return []
    plan: List[Tuple[int, int, int, int]] = []
    for index, last_ms1_scan in data.export_plan:
        if index < 0 or index >= len(data.spectrum_offsets):
            return []
        start_offset = data.spectrum_offsets[index]
        end_offset = data.spectrum_offsets[index + 1] if index + 1 < len(data.spectrum_offsets) else data.index_list_offset
        if end_offset <= start_offset:
            return []
        plan.append((index, last_ms1_scan, start_offset, end_offset))
    return plan


def _export_mzml_ms_worker(
    mzml_path: str,
    tmp_dir: str,
    stem: str,
    width: int,
    mz_decimals: int,
    intensity_decimals: int,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int]],
    header_only: bool,
) -> Tuple[int, str, str, int, int]:
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_ms1 = part_dir / f"{chunk_id:04d}.ms1.part"
    part_ms2 = part_dir / f"{chunk_id:04d}.ms2.part"
    n_ms1 = 0
    n_ms2 = 0
    with open(mzml_path, "rb") as source, part_ms1.open("w", encoding="utf-8", newline="\n") as ms1, part_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
        for index, last_ms1_scan, start_offset, end_offset in chunk:
            spectrum = _read_mzml_spectrum_at(source, start_offset, end_offset, index)
            add_ms1, add_ms2, _ = _write_mzml_export_spectrum(
                width,
                ms1,
                ms2,
                spectrum,
                last_ms1_scan,
                header_only,
                mz_decimals,
                intensity_decimals,
            )
            n_ms1 += add_ms1
            n_ms2 += add_ms2
    return chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2


def export_mzml_ms_parallel(
    data: MzmlFile,
    out_dir: str,
    workers: int,
    mz_decimals: int,
    intensity_decimals: int,
    header_only: bool = False,
    export_chunk_size: int = 1000,
) -> Tuple[Path, Path, int, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    plan = _build_mzml_parallel_plan(data)
    chunks = _chunk_items_by_size(plan, export_chunk_size)
    if not chunks:
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_mzml_export_headers(data, (ms1, ms2))
        return ms1_path, ms2_path, 0, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan("mzML MS1/MS2 export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_mzml_ms_", dir=str(out)))
    try:
        results: List[Tuple[int, str, str, int, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_mzml_ms_worker,
                    str(data.path),
                    str(tmp_dir),
                    stem,
                    data.width,
                    mz_decimals,
                    intensity_decimals,
                    chunk_id,
                    chunk,
                    header_only,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                results.append(future.result())
                done = len(results)
                print_progress("Export worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        n_ms1 = sum(item[3] for item in results)
        n_ms2 = sum(item[4] for item in results)
        tmp_ms1 = tmp_dir / f"{stem}.ms1"
        tmp_ms2 = tmp_dir / f"{stem}.ms2"
        with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_mzml_export_headers(data, (ms1, ms2))
            for _, part_ms1, part_ms2, _, _ in results:
                _append_file(ms1, part_ms1)
                _append_file(ms2, part_ms2)
        os.replace(str(tmp_ms1), str(ms1_path))
        os.replace(str(tmp_ms2), str(ms2_path))
        return ms1_path, ms2_path, n_ms1, n_ms2
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_mzml_ms(
    data: MzmlFile,
    out_dir: str,
    workers: int = 1,
    mz_decimals: int = 5,
    intensity_decimals: int = 1,
    header_only: bool = False,
    export_chunk_size: int = 1000,
) -> Tuple[Path, Path, int, int]:
    _print_export_start("MS1/MS2")
    if workers <= 1:
        return export_mzml_ms_single(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
    if not _build_mzml_parallel_plan(data):
        print("mzML input has no usable spectrum index; --workers is ignored and streaming export is used.", flush=True)
        return export_mzml_ms_single(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
    return export_mzml_ms_parallel(
        data,
        out_dir,
        workers,
        mz_decimals,
        intensity_decimals,
        header_only=header_only,
        export_chunk_size=export_chunk_size,
    )

def _build_export_plan(raw: ThermoRaw) -> List[Tuple[int, int, int]]:
    plan: List[Tuple[int, int, int]] = []
    last_ms1_scan = raw.first_scan
    total = raw.last_scan - raw.first_scan + 1
    for idx, scan in enumerate(range(raw.first_scan, raw.last_scan + 1), start=1):
        if idx == 1 or idx % 1000 == 0 or idx == total:
            print_progress("Export plan progress", idx, total, final=(idx == total))
        order = raw.ms_order(scan)
        if order == 1:
            last_ms1_scan = scan
            plan.append((scan, order, last_ms1_scan))
        elif order == 2:
            plan.append((scan, order, last_ms1_scan))
    return plan


def _chunk_plan(plan: Sequence[Tuple[int, int, int]], workers: int) -> List[List[Tuple[int, int, int]]]:
    if not plan:
        return []
    chunk_size = max(1, (len(plan) + workers - 1) // workers)
    return [list(plan[i : i + chunk_size]) for i in range(0, len(plan), chunk_size)]


def _ensure_worker_tmp_dir(tmp_dir: str) -> Path:
    path = Path(tmp_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _export_ms_worker(
    raw_path: str,
    dll_dir: Optional[str],
    tmp_dir: str,
    stem: str,
    width: int,
    mz_decimals: int,
    intensity_decimals: int,
    chunk_id: int,
    chunk: List[Tuple[int, int, int]],
    header_only: bool,
) -> Tuple[int, str, str, int, int]:
    raw = ThermoRaw(raw_path, dll_dir)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_ms1 = part_dir / f"{chunk_id:04d}.ms1.part"
    part_ms2 = part_dir / f"{chunk_id:04d}.ms2.part"
    n_ms1 = 0
    n_ms2 = 0
    try:
        with part_ms1.open("w", encoding="utf-8", newline="\n") as ms1, part_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
            for scan, order, last_ms1_scan in chunk:
                add_ms1, add_ms2 = _write_export_scan(raw, ms1, ms2, scan, order, last_ms1_scan, width, mz_decimals, intensity_decimals, header_only)
                n_ms1 += add_ms1
                n_ms2 += add_ms2
    finally:
        raw.close()
    return chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2


def _append_file(dst, src_path: str) -> None:
    with open(src_path, "r", encoding="utf-8", newline="") as src:
        shutil.copyfileobj(src, dst)


def _append_mzml_part(dst, src_path: str, spectrum_offsets: List[Tuple[str, int]]) -> None:
    with open(src_path, "r", encoding="utf-8", newline="") as src:
        for line in src:
            pos = line.find("<spectrum ")
            if pos >= 0:
                match = re.search(r'\bid="([^"]+)"', line)
                if match:
                    spectrum_offsets.append((match.group(1), dst.tell() + pos))
            dst.write(line)


def export_ms_single(raw: ThermoRaw, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False) -> Tuple[Path, Path, int, int]:
    """Export centroid peak arrays to text .ms1/.ms2 files in one process."""
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = Path(raw.raw_path).stem
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    width = _zfill_width(raw.last_scan)
    n_ms1 = 0
    n_ms2 = 0
    last_ms1_scan = raw.first_scan
    with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
        _write_export_headers(raw, (ms1, ms2))
        total = raw.last_scan - raw.first_scan + 1
        for idx, scan in enumerate(range(raw.first_scan, raw.last_scan + 1), start=1):
            order = raw.ms_order(scan)
            if idx == 1 or idx % 1000 == 0 or idx == total:
                print_progress("Export .ms1/.ms2 progress", idx, total, final=(idx == total))
            if order not in (1, 2):
                continue
            if order == 1:
                last_ms1_scan = scan
            add_ms1, add_ms2 = _write_export_scan(raw, ms1, ms2, scan, order, last_ms1_scan, width, mz_decimals, intensity_decimals, header_only)
            n_ms1 += add_ms1
            n_ms2 += add_ms2
    return ms1_path, ms2_path, n_ms1, n_ms2


def export_ms_parallel(raw: ThermoRaw, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:
    """Export .ms1/.ms2 with multiple independent RAW reader processes."""
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = Path(raw.raw_path).stem
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    width = _zfill_width(raw.last_scan)

    plan = _build_export_plan(raw)
    chunks = _chunk_items_by_size(plan, export_chunk_size)
    if not chunks:
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_export_headers(raw, (ms1, ms2))
        return ms1_path, ms2_path, 0, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan("RAW MS1/MS2 export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_ms_", dir=str(out)))
    try:
        results: List[Tuple[int, str, str, int, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_ms_worker,
                    raw.raw_path,
                    safe_text(raw.dll_dir),
                    str(tmp_dir),
                    stem,
                    width,
                    mz_decimals,
                    intensity_decimals,
                    chunk_id,
                    chunk,
                    header_only,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        n_ms1 = sum(item[3] for item in results)
        n_ms2 = sum(item[4] for item in results)
        tmp_ms1 = tmp_dir / f"{stem}.ms1"
        tmp_ms2 = tmp_dir / f"{stem}.ms2"
        with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_export_headers(raw, (ms1, ms2))
            for _, part_ms1, part_ms2, _, _ in results:
                _append_file(ms1, part_ms1)
                _append_file(ms2, part_ms2)
        os.replace(str(tmp_ms1), str(ms1_path))
        os.replace(str(tmp_ms2), str(ms2_path))
        return ms1_path, ms2_path, n_ms1, n_ms2
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_ms(raw: ThermoRaw, out_dir: str, workers: int = 1, mz_decimals: int = 5, intensity_decimals: int = 1, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:
    """Export centroid peak arrays to text .ms1/.ms2 files."""
    _print_export_start("MS1/MS2 header-only" if header_only else "MS1/MS2")
    if workers <= 1:
        return export_ms_single(raw, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
    return export_ms_parallel(raw, out_dir, workers, mz_decimals, intensity_decimals, header_only=header_only, export_chunk_size=export_chunk_size)


def _xml_attr(value: object) -> str:
    return xml_escape(safe_text(value), {'"': "&quot;"})


def _file_uri(path: Path) -> str:
    try:
        return path.resolve().as_uri()
    except Exception:
        return "file:///" + str(path.resolve()).replace("\\", "/")


def _cv_param(
    accession: str,
    name: str,
    value: Optional[object] = None,
    unit_cv: Optional[str] = None,
    unit_accession: Optional[str] = None,
    unit_name: Optional[str] = None,
) -> str:
    attrs = [f'cvRef="MS"', f'accession="{accession}"', f'name="{_xml_attr(name)}"']
    if value is not None:
        attrs.append(f'value="{_xml_attr(value)}"')
    if unit_cv and unit_accession and unit_name:
        attrs.extend([f'unitCvRef="{unit_cv}"', f'unitAccession="{unit_accession}"', f'unitName="{_xml_attr(unit_name)}"'])
    return "<cvParam " + " ".join(attrs) + "/>"


def _user_param(name: str, value: object) -> str:
    return f'<userParam name="{_xml_attr(name)}" value="{_xml_attr(value)}"/>'


def _binary_float_array(values: Sequence[float], typecode: str) -> str:
    data = array.array(typecode, (float(value) for value in values))
    if sys.byteorder != "little":
        data.byteswap()
    return base64.b64encode(zlib.compress(data.tobytes())).decode("ascii")


def _slice_values(values, count: int):
    try:
        return values[:count]
    except Exception:
        return list(values)[:count]


def _spectrum_array_stats(mzs, intensities, count: int) -> Dict[str, Optional[float]]:
    if count <= 0:
        return {"low_mz": None, "high_mz": None, "bpm": None, "bpi": None, "tic": 0.0}
    low_mz: Optional[float] = None
    high_mz: Optional[float] = None
    bpm: Optional[float] = None
    bpi: Optional[float] = None
    tic = 0.0
    for mz, intensity in zip(mzs, intensities):
        mz_f = float(mz)
        intensity_f = float(intensity)
        if low_mz is None or mz_f < low_mz:
            low_mz = mz_f
        if high_mz is None or mz_f > high_mz:
            high_mz = mz_f
        if bpi is None or intensity_f > bpi:
            bpi = intensity_f
            bpm = mz_f
        tic += intensity_f
    return {"low_mz": low_mz, "high_mz": high_mz, "bpm": bpm, "bpi": bpi, "tic": tic}


def _write_mzml_header(handle, mzml_id: str, source_path: Path, spectrum_count: int) -> None:
    handle.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    handle.write('<indexedmzML xmlns="http://psi.hupo.org/ms/mzml" ')
    handle.write('xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" ')
    handle.write('xsi:schemaLocation="http://psi.hupo.org/ms/mzml http://psidev.info/files/ms/mzML/xsd/mzML1.1.2_idx.xsd">\n')
    handle.write('  <mzML xmlns="http://psi.hupo.org/ms/mzml" ')
    handle.write('xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" ')
    handle.write('xsi:schemaLocation="http://psi.hupo.org/ms/mzml http://psidev.info/files/ms/mzML/xsd/mzML1.1.0.xsd" ')
    handle.write(f'id="{_xml_attr(mzml_id)}" version="1.1.0">\n')
    handle.write('    <cvList count="2">\n')
    handle.write('      <cv id="MS" fullName="Proteomics Standards Initiative Mass Spectrometry Ontology" version="4.1.249" URI="https://raw.githubusercontent.com/HUPO-PSI/psi-ms-CV/master/psi-ms.obo"/>\n')
    handle.write('      <cv id="UO" fullName="Unit Ontology" version="unknown" URI="http://purl.obolibrary.org/obo/uo.obo"/>\n')
    handle.write('    </cvList>\n')
    handle.write('    <fileDescription>\n')
    handle.write('      <fileContent>\n')
    handle.write(f'        {_cv_param("MS:1000579", "MS1 spectrum")}\n')
    handle.write(f'        {_cv_param("MS:1000580", "MSn spectrum")}\n')
    handle.write('      </fileContent>\n')
    handle.write('      <sourceFileList count="1">\n')
    handle.write(f'        <sourceFile id="SF1" name="{_xml_attr(source_path.name)}" location="{_xml_attr(_file_uri(source_path.parent))}">\n')
    handle.write(f'          {_user_param("source file path", str(source_path))}\n')
    handle.write('        </sourceFile>\n')
    handle.write('      </sourceFileList>\n')
    handle.write('    </fileDescription>\n')
    handle.write('    <softwareList count="1">\n')
    handle.write('      <software id="ApuExport" version="1.0">\n')
    handle.write(f'        {_cv_param("MS:1000799", "custom unreleased software tool")}\n')
    handle.write('      </software>\n')
    handle.write('    </softwareList>\n')
    handle.write('    <instrumentConfigurationList count="1">\n')
    handle.write('      <instrumentConfiguration id="IC1">\n')
    handle.write('        <componentList count="0"/>\n')
    handle.write('      </instrumentConfiguration>\n')
    handle.write('    </instrumentConfigurationList>\n')
    handle.write('    <dataProcessingList count="1">\n')
    handle.write('      <dataProcessing id="DP1">\n')
    handle.write('        <processingMethod order="1" softwareRef="ApuExport">\n')
    handle.write(f'          {_cv_param("MS:1000544", "Conversion to mzML")}\n')
    handle.write(f'          {_cv_param("MS:1000035", "peak picking")}\n')
    handle.write('        </processingMethod>\n')
    handle.write('      </dataProcessing>\n')
    handle.write('    </dataProcessingList>\n')
    handle.write(f'    <run id="{_xml_attr(mzml_id)}" defaultInstrumentConfigurationRef="IC1">\n')
    handle.write(f'      <spectrumList count="{spectrum_count}" defaultDataProcessingRef="DP1">\n')


def _write_mzml_footer(handle, spectrum_offsets: Sequence[Tuple[str, int]]) -> None:
    handle.write('      </spectrumList>\n')
    handle.write('    </run>\n')
    handle.write('  </mzML>\n')
    index_offset = handle.tell() + 2 if hasattr(handle, "tell") else 0
    handle.write('  <indexList count="1">\n')
    handle.write('    <index name="spectrum">\n')
    for spectrum_id, offset in spectrum_offsets:
        handle.write(f'      <offset idRef="{_xml_attr(spectrum_id)}">{offset}</offset>\n')
    handle.write('    </index>\n')
    handle.write('  </indexList>\n')
    handle.write(f'  <indexListOffset>{index_offset}</indexListOffset>\n')
    checksum = handle.checksum() if hasattr(handle, "checksum") else ""
    handle.write(f'  <fileChecksum>{checksum}</fileChecksum>\n')
    handle.write('</indexedmzML>\n')


def _write_mzml_binary_data_array(handle, encoded: str, precision_accession: str, precision_name: str, array_accession: str, array_name: str, unit_cv: Optional[str] = None, unit_accession: Optional[str] = None, unit_name: Optional[str] = None) -> None:
    handle.write(f'          <binaryDataArray encodedLength="{len(encoded)}">\n')
    handle.write(f'            {_cv_param(precision_accession, precision_name)}\n')
    handle.write(f'            {_cv_param("MS:1000574", "zlib compression")}\n')
    handle.write(f'            {_cv_param(array_accession, array_name, unit_cv=unit_cv, unit_accession=unit_accession, unit_name=unit_name)}\n')
    handle.write(f'            <binary>{encoded}</binary>\n')
    handle.write('          </binaryDataArray>\n')


def _write_mzml_spectrum(
    handle,
    index: int,
    spectrum_id: str,
    ms_level: int,
    rt_sec: float,
    mzs,
    intensities,
    scan_filter: Optional[str] = None,
    precursor_mz: Optional[float] = None,
    isolation_width: Optional[float] = None,
    precursor_ref: Optional[str] = None,
    user_params: Optional[Dict[str, object]] = None,
    mobility=None,
    spectrum_offsets: Optional[List[Tuple[str, int]]] = None,
) -> None:
    count = min(len(mzs), len(intensities))
    if mobility is not None:
        count = min(count, len(mobility))
    mz_values = _slice_values(mzs, count)
    intensity_values = _slice_values(intensities, count)
    mobility_values = _slice_values(mobility, count) if mobility is not None else None
    stats = _spectrum_array_stats(mz_values, intensity_values, count)

    if spectrum_offsets is not None and hasattr(handle, "tell"):
        spectrum_offsets.append((spectrum_id, handle.tell() + 6))
    handle.write(f'      <spectrum index="{index}" id="{_xml_attr(spectrum_id)}" defaultArrayLength="{count}" dataProcessingRef="DP1">\n')
    handle.write(f'        {_cv_param("MS:1000796", "spectrum title", spectrum_id)}\n')
    handle.write(f'        {_cv_param("MS:1000511", "ms level", ms_level)}\n')
    handle.write(f'        {_cv_param("MS:1000579", "MS1 spectrum") if ms_level == 1 else _cv_param("MS:1000580", "MSn spectrum")}\n')
    handle.write(f'        {_cv_param("MS:1000130", "positive scan")}\n')
    handle.write(f'        {_cv_param("MS:1000127", "centroid spectrum")}\n')
    if stats["low_mz"] is not None:
        low_mz_text = f"{stats['low_mz']:.10g}"
        handle.write(f'        {_cv_param("MS:1000528", "lowest observed m/z", low_mz_text, "MS", "MS:1000040", "m/z")}\n')
    if stats["high_mz"] is not None:
        high_mz_text = f"{stats['high_mz']:.10g}"
        handle.write(f'        {_cv_param("MS:1000527", "highest observed m/z", high_mz_text, "MS", "MS:1000040", "m/z")}\n')
    if stats["bpm"] is not None:
        bpm_text = f"{stats['bpm']:.10g}"
        handle.write(f'        {_cv_param("MS:1000504", "base peak m/z", bpm_text, "MS", "MS:1000040", "m/z")}\n')
    if stats["bpi"] is not None:
        bpi_text = f"{stats['bpi']:.10g}"
        handle.write(f'        {_cv_param("MS:1000505", "base peak intensity", bpi_text, "MS", "MS:1000131", "number of detector counts")}\n')
    tic_text = f"{stats['tic']:.10g}"
    handle.write(f'        {_cv_param("MS:1000285", "total ion current", tic_text, "MS", "MS:1000131", "number of detector counts")}\n')
    handle.write('        <scanList count="1">\n')
    handle.write(f'          {_cv_param("MS:1000795", "no combination")}\n')
    handle.write('          <scan>\n')
    handle.write(f'            {_cv_param("MS:1000016", "scan start time", f"{rt_sec:.10g}", "UO", "UO:0000010", "second")}\n')
    handle.write(f'            {_cv_param("MS:1000616", "preset scan configuration", ms_level)}\n')
    if scan_filter:
        handle.write(f'            {_cv_param("MS:1000512", "filter string", scan_filter)}\n')
    if user_params:
        for name, value in user_params.items():
            if value not in (None, ""):
                handle.write(f'            {_user_param(name, value)}\n')
    if stats["low_mz"] is not None and stats["high_mz"] is not None:
        low_mz_text = f"{stats['low_mz']:.10g}"
        high_mz_text = f"{stats['high_mz']:.10g}"
        handle.write('            <scanWindowList count="1">\n')
        handle.write('              <scanWindow>\n')
        handle.write(f'                {_cv_param("MS:1000501", "scan window lower limit", low_mz_text, "MS", "MS:1000040", "m/z")}\n')
        handle.write(f'                {_cv_param("MS:1000500", "scan window upper limit", high_mz_text, "MS", "MS:1000040", "m/z")}\n')
        handle.write('              </scanWindow>\n')
        handle.write('            </scanWindowList>\n')
    handle.write('          </scan>\n')
    handle.write('        </scanList>\n')
    if ms_level > 1 and precursor_mz is not None:
        ref_attr = f' spectrumRef="{_xml_attr(precursor_ref)}"' if precursor_ref else ""
        handle.write('        <precursorList count="1">\n')
        handle.write(f'          <precursor{ref_attr}>\n')
        if isolation_width and isolation_width > 0:
            half_width = isolation_width / 2.0
            precursor_mz_text = f"{precursor_mz:.10g}"
            half_width_text = f"{half_width:.10g}"
            handle.write('            <isolationWindow>\n')
            handle.write(f'              {_cv_param("MS:1000827", "isolation window target m/z", precursor_mz_text, "MS", "MS:1000040", "m/z")}\n')
            handle.write(f'              {_cv_param("MS:1000828", "isolation window lower offset", half_width_text, "MS", "MS:1000040", "m/z")}\n')
            handle.write(f'              {_cv_param("MS:1000829", "isolation window upper offset", half_width_text, "MS", "MS:1000040", "m/z")}\n')
            handle.write(f'              {_user_param("ms level", 1)}\n')
            handle.write('            </isolationWindow>\n')
        handle.write('            <selectedIonList count="1">\n')
        handle.write('              <selectedIon>\n')
        precursor_mz_text = f"{precursor_mz:.10g}"
        handle.write(f'                {_cv_param("MS:1000744", "selected ion m/z", precursor_mz_text, "MS", "MS:1000040", "m/z")}\n')
        handle.write('              </selectedIon>\n')
        handle.write('            </selectedIonList>\n')
        handle.write('            <activation>\n')
        handle.write(f'              {_cv_param("MS:1000422", "beam-type collision-induced dissociation")}\n')
        collision_value = user_params.get("collision energy") if user_params else None
        if collision_value not in (None, ""):
            handle.write(f'              {_cv_param("MS:1000045", "collision energy", collision_value, "UO", "UO:0000266", "electronvolt")}\n')
        handle.write('            </activation>\n')
        handle.write('          </precursor>\n')
        handle.write('        </precursorList>\n')
    array_count = 3 if mobility_values is not None else 2
    handle.write(f'        <binaryDataArrayList count="{array_count}">\n')
    _write_mzml_binary_data_array(
        handle,
        _binary_float_array(mz_values, "f"),
        "MS:1000521",
        "32-bit float",
        "MS:1000514",
        "m/z array",
        "MS",
        "MS:1000040",
        "m/z",
    )
    _write_mzml_binary_data_array(
        handle,
        _binary_float_array(intensity_values, "f"),
        "MS:1000521",
        "32-bit float",
        "MS:1000515",
        "intensity array",
        "MS",
        "MS:1000131",
        "number of detector counts",
    )
    if mobility_values is not None:
        _write_mzml_binary_data_array(
            handle,
            _binary_float_array(mobility_values, "f"),
            "MS:1000521",
            "32-bit float",
            "MS:1003008",
            "raw inverse reduced ion mobility array",
            "MS",
            "MS:1002814",
            "volt-second per square centimeter",
        )
    handle.write('        </binaryDataArrayList>\n')
    handle.write('      </spectrum>\n')


def _chunk_items(items: Sequence[Any], workers: int) -> List[List[Any]]:
    if not items:
        return []
    chunk_size = max(1, (len(items) + workers - 1) // workers)
    return [list(items[i : i + chunk_size]) for i in range(0, len(items), chunk_size)]


def _chunk_items_by_size(items: Sequence[Any], chunk_size: int) -> List[List[Any]]:
    if not items:
        return []
    size = max(1, int(chunk_size))
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _parallel_worker_count(workers: int, chunks: Sequence[Sequence[Any]]) -> int:
    return max(1, min(max(1, int(workers)), len(chunks)))


def _print_chunk_plan(label: str, chunks: Sequence[Sequence[Any]], chunk_size: int, workers: int) -> None:
    print(f"{label}: {len(chunks)} chunks, up to {max(1, int(chunk_size))} spectra/chunk, workers={workers}", flush=True)


def _write_raw_mzml_spectrum(raw: ThermoRaw, handle, index: int, scan: int, order: int, last_ms1_scan: int, spectrum_offsets: Optional[List[Tuple[str, int]]] = None) -> None:
    scan_filter = raw.scan_filter(scan)
    trailer = raw.trailer(scan)
    mzs, intensities = raw.centroid_peaks(scan)
    precursor_mz = None
    isolation_width = None
    precursor_ref = None
    if order == 2:
        precursor_mz = _activation_center_from_filter(scan_filter)
        if precursor_mz is None:
            precursor_mz = _parse_float(_first_exact(trailer, ["Monoisotopic M/Z", "Monoisotopic Mass", "Precursor Mass"]))
        isolation_width = raw.isolation_width(scan)
        precursor_ref = f"controllerType=0 controllerNumber=1 scan={last_ms1_scan}" if last_ms1_scan else None
    _write_mzml_spectrum(
        handle,
        index,
        f"controllerType=0 controllerNumber=1 scan={scan}",
        order,
        raw.rt_seconds(scan),
        mzs,
        intensities,
        scan_filter=scan_filter,
        precursor_mz=precursor_mz,
        isolation_width=isolation_width,
        precursor_ref=precursor_ref,
        user_params={"scan number": scan, "activation type": raw.activation_type(scan) if order == 2 else ""},
        spectrum_offsets=spectrum_offsets,
    )


def export_raw_mzml_single(raw: ThermoRaw, out_dir: str) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = Path(raw.raw_path).stem
    mzml_path = out / f"{stem}.mzML"
    plan = _build_export_plan(raw)
    spectrum_offsets: List[Tuple[str, int]] = []
    with mzml_path.open("wb") as raw_handle:
        handle = _CountingUtf8Writer(raw_handle)
        _write_mzml_header(handle, stem, Path(raw.raw_path), len(plan))
        total = len(plan)
        for index, (scan, order, last_ms1_scan) in enumerate(plan):
            if index == 0 or (index + 1) % 1000 == 0 or index + 1 == total:
                print_progress("Export mzML progress", index + 1, total, final=(index + 1 == total))
            _write_raw_mzml_spectrum(raw, handle, index, scan, order, last_ms1_scan, spectrum_offsets)
        _write_mzml_footer(handle, spectrum_offsets)
    return mzml_path, len(plan)


def _export_raw_mzml_worker(
    raw_path: str,
    dll_dir: Optional[str],
    tmp_dir: str,
    stem: str,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int]],
) -> Tuple[int, str, int]:
    raw = ThermoRaw(raw_path, dll_dir)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_path = part_dir / f"{chunk_id:04d}.mzML.part"
    try:
        with part_path.open("w", encoding="utf-8", newline="\n") as handle:
            for index, scan, order, last_ms1_scan in chunk:
                _write_raw_mzml_spectrum(raw, handle, index, scan, order, last_ms1_scan)
    finally:
        raw.close()
    return chunk_id, str(part_path), len(chunk)


def export_raw_mzml_parallel(raw: ThermoRaw, out_dir: str, workers: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = Path(raw.raw_path).stem
    mzml_path = out / f"{stem}.mzML"
    plan = _build_export_plan(raw)
    indexed_plan = [(index, scan, order, last_ms1_scan) for index, (scan, order, last_ms1_scan) in enumerate(plan)]
    chunks = _chunk_items_by_size(indexed_plan, export_chunk_size)
    if not chunks:
        with mzml_path.open("wb") as raw_handle:
            handle = _CountingUtf8Writer(raw_handle)
            _write_mzml_header(handle, stem, Path(raw.raw_path), 0)
            _write_mzml_footer(handle, [])
        return mzml_path, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan("RAW mzML export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_mzml_", dir=str(out)))
    try:
        results: List[Tuple[int, str, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_raw_mzml_worker,
                    raw.raw_path,
                    safe_text(raw.dll_dir),
                    str(tmp_dir),
                    stem,
                    chunk_id,
                    chunk,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export mzML worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        tmp_mzml = tmp_dir / f"{stem}.mzML"
        spectrum_offsets: List[Tuple[str, int]] = []
        with tmp_mzml.open("wb") as raw_handle:
            handle = _CountingUtf8Writer(raw_handle)
            _write_mzml_header(handle, stem, Path(raw.raw_path), len(plan))
            for _, part_path, _ in results:
                _append_mzml_part(handle, part_path, spectrum_offsets)
            _write_mzml_footer(handle, spectrum_offsets)
        os.replace(str(tmp_mzml), str(mzml_path))
        return mzml_path, len(plan)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_raw_mzml(raw: ThermoRaw, out_dir: str, workers: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    _print_export_start("mzML")
    if workers <= 1:
        return export_raw_mzml_single(raw, out_dir)
    return export_raw_mzml_parallel(raw, out_dir, workers, export_chunk_size=export_chunk_size)


def _write_d_mzml_spectrum(
    data: BrukerD,
    handle,
    index: int,
    spectrum_id: int,
    frame_id: int,
    order: int,
    last_ms1_frame: int,
    window_group: int,
    activation_center: float,
    isolation_width: float,
    scan_begin: float,
    scan_end: float,
    spectrum_offsets: Optional[List[Tuple[str, int]]] = None,
) -> None:
    peaks = data.frame_peaks(frame_id)
    if order == 2 and scan_begin > 0 and scan_end > 0 and "scan" in peaks.columns:
        peaks = peaks.loc[(peaks["scan"] >= scan_begin) & (peaks["scan"] <= scan_end)]
    if "mz" in peaks.columns:
        mzs = peaks["mz"].to_numpy()
    else:
        mzs = []
    if "intensity" in peaks.columns:
        intensities = peaks["intensity"].to_numpy()
    else:
        intensities = []
    mobility_col = _d_mobility_column(peaks)
    mobility = peaks[mobility_col].to_numpy() if mobility_col else None
    if order == 1:
        spectrum_id_text = f"frame={frame_id}"
        precursor_mz = None
        isolation = None
    else:
        spectrum_id_text = f"frame={frame_id} windowGroup={window_group} scanBegin={scan_begin:g} scanEnd={scan_end:g}"
        precursor_mz = activation_center if activation_center > 0 else None
        isolation = isolation_width if isolation_width > 0 else None
    _write_mzml_spectrum(
        handle,
        index,
        spectrum_id_text,
        order,
        data.rt_seconds(frame_id),
        mzs,
        intensities,
        precursor_mz=precursor_mz,
        isolation_width=isolation,
        user_params={
            "frame": frame_id,
            "spectrum id": spectrum_id,
            "last MS1 spectrum": last_ms1_frame if order == 2 else "",
            "window group": window_group if order == 2 else "",
            "scan begin": scan_begin if order == 2 else "",
            "scan end": scan_end if order == 2 else "",
        },
        mobility=mobility,
        spectrum_offsets=spectrum_offsets,
    )


def export_d_mzml_single(data: BrukerD, out_dir: str) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
    mzml_path = out / f"{stem}.mzML"
    plan = _build_d_export_plan(data)
    spectrum_offsets: List[Tuple[str, int]] = []
    with mzml_path.open("wb") as raw_handle:
        handle = _CountingUtf8Writer(raw_handle)
        _write_mzml_header(handle, stem, data.path, len(plan))
        total = len(plan)
        for index, (spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan):
            if index == 0 or (index + 1) % 200 == 0 or index + 1 == total:
                print_progress("Export .d mzML progress", index + 1, total, final=(index + 1 == total))
            _write_d_mzml_spectrum(
                data,
                handle,
                index,
                spectrum_id,
                frame_id,
                order,
                last_ms1_frame,
                window_group,
                activation_center,
                isolation_width,
                scan_begin,
                scan_end,
                spectrum_offsets,
            )
        _write_mzml_footer(handle, spectrum_offsets)
    return mzml_path, len(plan)


def _export_d_mzml_worker(
    d_path: str,
    tmp_dir: str,
    stem: str,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int, int, int, float, float, float, float]],
) -> Tuple[int, str, int]:
    data = BrukerD(d_path)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_path = part_dir / f"{chunk_id:04d}.mzML.part"
    try:
        with part_path.open("w", encoding="utf-8", newline="\n") as handle:
            for index, spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in chunk:
                _write_d_mzml_spectrum(
                    data,
                    handle,
                    index,
                    spectrum_id,
                    frame_id,
                    order,
                    last_ms1_frame,
                    window_group,
                    activation_center,
                    isolation_width,
                    scan_begin,
                    scan_end,
                )
    finally:
        data.close()
    return chunk_id, str(part_path), len(chunk)


def export_d_mzml_parallel(data: BrukerD, out_dir: str, workers: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
    mzml_path = out / f"{stem}.mzML"
    plan = _build_d_export_plan(data)
    indexed_plan = [
        (index, spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end)
        for index, (spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan)
    ]
    chunks = _chunk_items_by_size(indexed_plan, export_chunk_size)
    if not chunks:
        with mzml_path.open("wb") as raw_handle:
            handle = _CountingUtf8Writer(raw_handle)
            _write_mzml_header(handle, stem, data.path, 0)
            _write_mzml_footer(handle, [])
        return mzml_path, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan(".d mzML export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_mzml_", dir=str(out)))
    try:
        results: List[Tuple[int, str, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_d_mzml_worker,
                    str(data.path),
                    str(tmp_dir),
                    stem,
                    chunk_id,
                    chunk,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export .d mzML worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        tmp_mzml = tmp_dir / f"{stem}.mzML"
        spectrum_offsets: List[Tuple[str, int]] = []
        with tmp_mzml.open("wb") as raw_handle:
            handle = _CountingUtf8Writer(raw_handle)
            _write_mzml_header(handle, stem, data.path, len(plan))
            for _, part_path, _ in results:
                _append_mzml_part(handle, part_path, spectrum_offsets)
            _write_mzml_footer(handle, spectrum_offsets)
        os.replace(str(tmp_mzml), str(mzml_path))
        return mzml_path, len(plan)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_d_mzml(data: BrukerD, out_dir: str, workers: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    _print_export_start("mzML")
    if workers <= 1:
        return export_d_mzml_single(data, out_dir)
    return export_d_mzml_parallel(data, out_dir, workers, export_chunk_size=export_chunk_size)


def _mgf_value(value: object) -> str:
    return safe_text(value).replace("\r", " ").replace("\n", " ").strip()


def _write_mgf_header_line(handle, key: str, value: object) -> None:
    if value in (None, ""):
        return
    handle.write(f"{key}={_mgf_value(value)}\n")


def _mgf_charge(charge: int) -> str:
    if charge <= 0:
        return ""
    return f"{charge}+"


def _write_mgf_peak_lines(handle, mzs, intensities, mz_decimals: int, intensity_decimals: int) -> None:
    _write_peak_lines(handle, mzs, intensities, mz_decimals, intensity_decimals)


def _write_mgf_spectrum(
    handle,
    title: str,
    rt_sec: float,
    mzs,
    intensities,
    mz_decimals: int,
    intensity_decimals: int,
    pepmass: Optional[float] = None,
    charge: int = 0,
    params: Optional[Dict[str, object]] = None,
) -> None:
    handle.write("BEGIN IONS\n")
    _write_mgf_header_line(handle, "TITLE", title)
    if pepmass is not None and pepmass > 0:
        _write_mgf_header_line(handle, "PEPMASS", _format_float(pepmass, mz_decimals))
    _write_mgf_header_line(handle, "RTINSECONDS", f"{rt_sec:.6f}")
    charge_text = _mgf_charge(charge)
    if charge_text:
        _write_mgf_header_line(handle, "CHARGE", charge_text)
    _write_mgf_header_line(handle, "MSLEVEL", 2)
    if params:
        for key, value in params.items():
            _write_mgf_header_line(handle, key, value)
    _write_mgf_peak_lines(handle, mzs, intensities, mz_decimals, intensity_decimals)
    handle.write("END IONS\n\n")


def _write_raw_mgf_spectrum(
    raw: ThermoRaw,
    handle,
    scan: int,
    last_ms1_scan: int,
    mz_decimals: int,
    intensity_decimals: int,
) -> None:
    scan_filter = raw.scan_filter(scan)
    trailer = raw.trailer(scan)
    mzs, intensities = raw.centroid_peaks(scan)
    pepmass = _activation_center_from_filter(scan_filter)
    if pepmass is None:
        pepmass = _parse_float(_first_exact(trailer, ["Monoisotopic M/Z", "Monoisotopic Mass", "Precursor Mass"]))
    charge = int(_parse_float(_first_existing(trailer, ["Charge State", "Charge"])) or 0)
    _write_mgf_spectrum(
        handle,
        f"{Path(raw.raw_path).name} scan={scan}",
        raw.rt_seconds(scan),
        mzs,
        intensities,
        mz_decimals,
        intensity_decimals,
        pepmass=pepmass,
        charge=charge,
        params={
            "SCANS": scan,
            "NATIVEID": f"controllerType=0 controllerNumber=1 scan={scan}",
            "PRECURSOR_SCAN": last_ms1_scan,
            "ISOLATION_WIDTH": raw.isolation_width(scan),
            "ACTIVATION": raw.activation_type(scan),
        },
    )


def _raw_mgf_plan(raw: ThermoRaw) -> List[Tuple[int, int]]:
    return [(scan, last_ms1_scan) for scan, order, last_ms1_scan in _build_export_plan(raw) if order == 2]


def export_raw_mgf_single(raw: ThermoRaw, out_dir: str, mz_decimals: int, intensity_decimals: int) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = Path(raw.raw_path).stem
    mgf_path = out / f"{stem}.mgf"
    plan = _raw_mgf_plan(raw)
    total = len(plan)
    with mgf_path.open("w", encoding="utf-8", newline="\n") as handle:
        for idx, (scan, last_ms1_scan) in enumerate(plan, start=1):
            if idx == 1 or idx % 1000 == 0 or idx == total:
                print_progress("Export MGF progress", idx, total, final=(idx == total))
            _write_raw_mgf_spectrum(raw, handle, scan, last_ms1_scan, mz_decimals, intensity_decimals)
    return mgf_path, total


def _export_raw_mgf_worker(
    raw_path: str,
    dll_dir: Optional[str],
    tmp_dir: str,
    stem: str,
    mz_decimals: int,
    intensity_decimals: int,
    chunk_id: int,
    chunk: List[Tuple[int, int]],
) -> Tuple[int, str, int]:
    raw = ThermoRaw(raw_path, dll_dir)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_path = part_dir / f"{chunk_id:04d}.mgf.part"
    try:
        with part_path.open("w", encoding="utf-8", newline="\n") as handle:
            for scan, last_ms1_scan in chunk:
                _write_raw_mgf_spectrum(raw, handle, scan, last_ms1_scan, mz_decimals, intensity_decimals)
    finally:
        raw.close()
    return chunk_id, str(part_path), len(chunk)


def export_raw_mgf_parallel(raw: ThermoRaw, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = Path(raw.raw_path).stem
    mgf_path = out / f"{stem}.mgf"
    plan = _raw_mgf_plan(raw)
    chunks = _chunk_items_by_size(plan, export_chunk_size)
    if not chunks:
        mgf_path.write_text("", encoding="utf-8")
        return mgf_path, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan("RAW MGF export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_mgf_", dir=str(out)))
    try:
        results: List[Tuple[int, str, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_raw_mgf_worker,
                    raw.raw_path,
                    safe_text(raw.dll_dir),
                    str(tmp_dir),
                    stem,
                    mz_decimals,
                    intensity_decimals,
                    chunk_id,
                    chunk,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export MGF worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        tmp_mgf = tmp_dir / f"{stem}.mgf"
        with tmp_mgf.open("w", encoding="utf-8", newline="\n") as handle:
            for _, part_path, _ in results:
                _append_file(handle, part_path)
        os.replace(str(tmp_mgf), str(mgf_path))
        return mgf_path, len(plan)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_raw_mgf(raw: ThermoRaw, out_dir: str, workers: int = 1, mz_decimals: int = 5, intensity_decimals: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    _print_export_start("MGF")
    if workers <= 1:
        return export_raw_mgf_single(raw, out_dir, mz_decimals, intensity_decimals)
    return export_raw_mgf_parallel(raw, out_dir, workers, mz_decimals, intensity_decimals, export_chunk_size=export_chunk_size)


def _write_d_mgf_spectrum(
    data: BrukerD,
    handle,
    spectrum_id: int,
    frame_id: int,
    last_ms1_frame: int,
    window_group: int,
    activation_center: float,
    isolation_width: float,
    scan_begin: float,
    scan_end: float,
    mz_decimals: int,
    intensity_decimals: int,
) -> None:
    peaks = data.frame_peaks(frame_id)
    if scan_begin > 0 and scan_end > 0 and "scan" in peaks.columns:
        peaks = peaks.loc[(peaks["scan"] >= scan_begin) & (peaks["scan"] <= scan_end)]
    mzs = peaks["mz"].to_numpy() if "mz" in peaks.columns else []
    intensities = peaks["intensity"].to_numpy() if "intensity" in peaks.columns else []
    _write_mgf_spectrum(
        handle,
        f"{data.path.name} frame={frame_id} window_group={window_group}",
        data.rt_seconds(frame_id),
        mzs,
        intensities,
        mz_decimals,
        intensity_decimals,
        pepmass=activation_center if activation_center > 0 else None,
        charge=0,
        params={
            "SCANS": spectrum_id,
            "FRAME": frame_id,
            "NATIVEID": f"frame={frame_id} window_group={window_group} scan_begin={scan_begin:g} scan_end={scan_end:g}",
            "PRECURSOR_SCAN": last_ms1_frame,
            "WINDOW_GROUP": window_group,
            "ISOLATION_WIDTH": f"{isolation_width:.6f}" if isolation_width > 0 else "",
            "SCAN_BEGIN": f"{scan_begin:g}",
            "SCAN_END": f"{scan_end:g}",
        },
    )


def _d_mgf_plan(data: BrukerD) -> List[Tuple[int, int, int, int, float, float, float, float]]:
    return [
        (spectrum_id, frame_id, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end)
        for spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in _build_d_export_plan(data)
        if order == 2
    ]


def export_d_mgf_single(data: BrukerD, out_dir: str, mz_decimals: int, intensity_decimals: int) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
    mgf_path = out / f"{stem}.mgf"
    plan = _d_mgf_plan(data)
    total = len(plan)
    with mgf_path.open("w", encoding="utf-8", newline="\n") as handle:
        for idx, (spectrum_id, frame_id, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan, start=1):
            if idx == 1 or idx % 200 == 0 or idx == total:
                print_progress("Export .d MGF progress", idx, total, final=(idx == total))
            _write_d_mgf_spectrum(
                data,
                handle,
                spectrum_id,
                frame_id,
                last_ms1_frame,
                window_group,
                activation_center,
                isolation_width,
                scan_begin,
                scan_end,
                mz_decimals,
                intensity_decimals,
            )
    return mgf_path, total


def _export_d_mgf_worker(
    d_path: str,
    tmp_dir: str,
    stem: str,
    mz_decimals: int,
    intensity_decimals: int,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int, float, float, float, float]],
) -> Tuple[int, str, int]:
    data = BrukerD(d_path)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_path = part_dir / f"{chunk_id:04d}.mgf.part"
    try:
        with part_path.open("w", encoding="utf-8", newline="\n") as handle:
            for spectrum_id, frame_id, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in chunk:
                _write_d_mgf_spectrum(
                    data,
                    handle,
                    spectrum_id,
                    frame_id,
                    last_ms1_frame,
                    window_group,
                    activation_center,
                    isolation_width,
                    scan_begin,
                    scan_end,
                    mz_decimals,
                    intensity_decimals,
                )
    finally:
        data.close()
    return chunk_id, str(part_path), len(chunk)


def export_d_mgf_parallel(data: BrukerD, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
    mgf_path = out / f"{stem}.mgf"
    plan = _d_mgf_plan(data)
    chunks = _chunk_items_by_size(plan, export_chunk_size)
    if not chunks:
        mgf_path.write_text("", encoding="utf-8")
        return mgf_path, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan(".d MGF export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_mgf_", dir=str(out)))
    try:
        results: List[Tuple[int, str, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_d_mgf_worker,
                    str(data.path),
                    str(tmp_dir),
                    stem,
                    mz_decimals,
                    intensity_decimals,
                    chunk_id,
                    chunk,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export .d MGF worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        tmp_mgf = tmp_dir / f"{stem}.mgf"
        with tmp_mgf.open("w", encoding="utf-8", newline="\n") as handle:
            for _, part_path, _ in results:
                _append_file(handle, part_path)
        os.replace(str(tmp_mgf), str(mgf_path))
        return mgf_path, len(plan)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_d_mgf(data: BrukerD, out_dir: str, workers: int = 1, mz_decimals: int = 5, intensity_decimals: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    _print_export_start("MGF")
    if workers <= 1:
        return export_d_mgf_single(data, out_dir, mz_decimals, intensity_decimals)
    return export_d_mgf_parallel(data, out_dir, workers, mz_decimals, intensity_decimals, export_chunk_size=export_chunk_size)


def _d_header_metadata_value(data: BrukerD, names: Sequence[str]) -> str:
    metadata = global_metadata_dict(data)
    for name in names:
        value = safe_text(metadata.get(name, "")).strip()
        if value:
            return value
    return ""


def _d_duration_seconds(data: BrukerD) -> str:
    for column in ("Time", "Rt"):
        if column not in data.frames.columns:
            continue
        values: List[float] = []
        for value in data.frames[column].tolist():
            try:
                values.append(float(value))
            except (TypeError, ValueError):
                continue
        if values:
            return _header_duration_seconds(min(values), max(values))
    return "0"


def _d_acquisition_type(data: BrukerD) -> str:
    return "DIA" if not data.dia_frame_info.empty and not data.dia_windows.empty else "DDA"


def _write_d_export_headers(data: BrukerD, handles: Sequence[object]) -> None:
    model = _d_header_metadata_value(data, ("InstrumentName", "InstrumentFamily"))
    vendor = _d_header_metadata_value(data, ("InstrumentVendor",)) or "Bruker"
    _write_standard_export_headers(
        handles,
        data.creation_date(),
        data.path.name,
        _header_instrument_name(vendor, model, "Bruker_timsTOF"),
        _d_duration_seconds(data),
        _d_acquisition_type(data),
    )


D_MOBILITY_DECIMALS = 3


def _d_mobility_column(peaks) -> Optional[str]:
    for col in ("inv_ion_mobility", "mobility"):
        if col in peaks.columns:
            return col
    return None


def _write_d_peak_lines(handle, peaks, mz_decimals: int, intensity_decimals: int) -> None:
    if "mz" not in peaks.columns or "intensity" not in peaks.columns:
        return
    mz_fmt = f"{{:.{mz_decimals}f}}"
    intensity_fmt = f"{{:.{intensity_decimals}f}}"
    mobility_fmt = f"{{:.{D_MOBILITY_DECIMALS}f}}"
    mobility_col = _d_mobility_column(peaks)
    if mobility_col:
        for mz, intensity, mobility in zip(peaks["mz"].to_numpy(), peaks["intensity"].to_numpy(), peaks[mobility_col].to_numpy()):
            handle.write(f"{mz_fmt.format(float(mz))} {intensity_fmt.format(float(intensity))} {mobility_fmt.format(float(mobility))}\n")
    else:
        for mz, intensity in zip(peaks["mz"].to_numpy(), peaks["intensity"].to_numpy()):
            handle.write(f"{mz_fmt.format(float(mz))} {intensity_fmt.format(float(intensity))}\n")


def _d_peak_table_stats(peaks) -> Tuple[int, Optional[float], Optional[float], float]:
    try:
        count = int(len(peaks))
    except Exception:
        return 0, None, None, 0.0
    if count == 0 or "intensity" not in peaks.columns:
        return count, None, None, 0.0
    intensities = peaks["intensity"]
    tic = float(intensities.sum())
    if "mz" not in peaks.columns:
        return count, float(intensities.max()) if count else None, None, tic
    try:
        max_idx = intensities.idxmax()
        bpi = float(peaks.loc[max_idx, "intensity"])
        bpm = float(peaks.loc[max_idx, "mz"])
    except Exception:
        bpi = None
        bpm = None
    return count, bpi, bpm, tic


def _write_d_export_frame(
    data: BrukerD,
    ms1,
    ms2,
    spectrum_id: int,
    frame_id: int,
    order: int,
    last_ms1_frame: int,
    window_group: int,
    activation_center: float,
    isolation_width: float,
    scan_begin: float,
    scan_end: float,
    width: int,
    mz_decimals: int,
    intensity_decimals: int,
    header_only: bool = False,
) -> Tuple[int, int]:
    scan_id = str(spectrum_id).zfill(width)
    rt = data.rt_seconds(frame_id)
    peaks = data.frame_peaks(frame_id)
    if order == 2 and scan_begin > 0 and scan_end > 0 and "scan" in peaks.columns:
        peaks = peaks.loc[(peaks["scan"] >= scan_begin) & (peaks["scan"] <= scan_end)]
    number_of_peaks, bpi, _, tic, ion_mobility_bins = data.frame_recorded_stats(frame_id)
    calc_number_of_peaks, calc_bpi, _, calc_tic = _d_peak_table_stats(peaks)
    if order == 2 or number_of_peaks is None:
        number_of_peaks = calc_number_of_peaks
    if bpi is None:
        bpi = calc_bpi
    if order == 2 or tic is None:
        tic = calc_tic
    if order == 1:
        ms1.write(f"S\t{scan_id}\t{scan_id}\n")
        ms1.write(f"I\tNativeID\tframe={frame_id}\n")
        ms1.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
        ms1.write(f"I\tRetTime\t{rt:.6f}\n")
        ms1.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
        ms1.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
        ms1.write("I\tInstrumentType\tBruker timsTOF MS1\n")
        ms1.write(f"I\tIonMobilityBins\t{ion_mobility_bins}\n")
        if not header_only:
            _write_d_peak_lines(ms1, peaks, mz_decimals, intensity_decimals)
        return 1, 0
    if order == 2:
        activation_center_text = _format_float(activation_center if activation_center > 0 else None, mz_decimals)
        ms2.write(f"S\t{scan_id}\t{scan_id}\t{activation_center_text}\n")
        ms2.write(f"I\tNativeID\tframe={frame_id} window_group={window_group} scan_begin={scan_begin:g} scan_end={scan_end:g}\n")
        ms2.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
        ms2.write(f"I\tRetTime\t{rt:.6f}\n")
        ms2.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
        ms2.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
        ms2.write("I\tInstrumentType\tBruker timsTOF MS2\n")
        ms2.write(f"I\tPrecursorScan\t{last_ms1_frame}\n")
        ms2.write(f"I\tFrameNo\t{frame_id}\n")
        ms2.write(f"I\tActivationCenter\t{activation_center_text}\n")
        ms2.write(f"I\tIsolationWidth\t{isolation_width:.6f}\n")
        ms2.write("I\tMonoisotopicMz\t\n")
        ms2.write(f"I\tWindowGroup\t{window_group}\n")
        ms2.write(f"I\tScanNumBegin\t{scan_begin:g}\n")
        ms2.write(f"I\tScanNumEnd\t{scan_end:g}\n")
        ms2.write(f"I\tIonMobilityBins\t{ion_mobility_bins}\n")
        ms2.write("Z\t0\t\n")
        if not header_only:
            _write_d_peak_lines(ms2, peaks, mz_decimals, intensity_decimals)
        return 0, 1
    return 0, 0


def _build_d_export_plan(data: BrukerD) -> List[Tuple[int, int, int, int, int, float, float, float, float]]:
    plan: List[Tuple[int, int, int, int, int, float, float, float, float]] = []
    spectrum_id = 1
    last_ms1_spectrum_id = 0
    frames = sorted(data.frame_ids())
    total = len(frames)
    for idx, frame_id in enumerate(frames, start=1):
        if idx == 1 or idx % 200 == 0 or idx == total:
            print_progress("Export plan progress", idx, total, final=(idx == total))
        order = data.ms_order(frame_id)
        if order == 1:
            last_ms1_spectrum_id = spectrum_id

            plan.append((spectrum_id, frame_id, order, last_ms1_spectrum_id, 0, 0.0, 0.0, 0.0, 0.0))
            spectrum_id += 1
        elif order == 2:
            windows = data.windows_for_frame(frame_id)
            if not windows:
                windows = [(0, 0.0, 0.0, 0.0, 0.0)]
            for window_group, isolation_mz, isolation_width, scan_begin, scan_end in windows:
                plan.append(
                    (
                        spectrum_id,
                        frame_id,
                        order,
                        last_ms1_spectrum_id,
                        window_group,
                        isolation_mz,
                        isolation_width,
                        scan_begin,
                        scan_end,
                    )
                )
                spectrum_id += 1
    return plan


def _export_d_worker(
    d_path: str,
    tmp_dir: str,
    stem: str,
    width: int,
    mz_decimals: int,
    intensity_decimals: int,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int, int, float, float, float, float]],
    header_only: bool,
) -> Tuple[int, str, str, int, int]:
    data = BrukerD(d_path)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_ms1 = part_dir / f"{chunk_id:04d}.ms1.part"
    part_ms2 = part_dir / f"{chunk_id:04d}.ms2.part"
    n_ms1 = 0
    n_ms2 = 0
    try:
        with part_ms1.open("w", encoding="utf-8", newline="\n") as ms1, part_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
            for spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in chunk:
                add_ms1, add_ms2 = _write_d_export_frame(
                    data,
                    ms1,
                    ms2,
                    spectrum_id,
                    frame_id,
                    order,
                    last_ms1_frame,
                    window_group,
                    activation_center,
                    isolation_width,
                    scan_begin,
                    scan_end,
                    width,
                    mz_decimals,
                    intensity_decimals,
                    header_only,
                )
                n_ms1 += add_ms1
                n_ms2 += add_ms2
    finally:
        data.close()
    return chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2


def export_d_ms_single(data: BrukerD, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False) -> Tuple[Path, Path, int, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    plan = _build_d_export_plan(data)
    max_spectrum_id = max((row[0] for row in plan), default=1)
    width = _zfill_width(max_spectrum_id)
    n_ms1 = 0
    n_ms2 = 0
    with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
        _write_d_export_headers(data, (ms1, ms2))
        total = len(plan)
        for idx, (spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan, start=1):
            if idx == 1 or idx % 200 == 0 or idx == total:
                print_progress("Export .d .ms1/.ms2 progress", idx, total, final=(idx == total))
            add_ms1, add_ms2 = _write_d_export_frame(
                data,
                ms1,
                ms2,
                spectrum_id,
                frame_id,
                order,
                last_ms1_frame,
                window_group,
                activation_center,
                isolation_width,
                scan_begin,
                scan_end,
                width,
                mz_decimals,
                intensity_decimals,
                header_only,
            )
            n_ms1 += add_ms1
            n_ms2 += add_ms2
    return ms1_path, ms2_path, n_ms1, n_ms2


def export_d_ms_parallel(data: BrukerD, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    plan = _build_d_export_plan(data)
    max_spectrum_id = max((row[0] for row in plan), default=1)
    width = _zfill_width(max_spectrum_id)
    chunks = _chunk_items_by_size(plan, export_chunk_size)
    if not chunks:
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_d_export_headers(data, (ms1, ms2))
        return ms1_path, ms2_path, 0, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan(".d MS1/MS2 export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_ms_", dir=str(out)))
    try:
        results: List[Tuple[int, str, str, int, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_d_worker,
                    str(data.path),
                    str(tmp_dir),
                    stem,
                    width,
                    mz_decimals,
                    intensity_decimals,
                    chunk_id,
                    chunk,
                    header_only,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        n_ms1 = sum(item[3] for item in results)
        n_ms2 = sum(item[4] for item in results)
        tmp_ms1 = tmp_dir / f"{stem}.ms1"
        tmp_ms2 = tmp_dir / f"{stem}.ms2"
        with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_d_export_headers(data, (ms1, ms2))
            for _, part_ms1, part_ms2, _, _ in results:
                _append_file(ms1, part_ms1)
                _append_file(ms2, part_ms2)
        os.replace(str(tmp_ms1), str(ms1_path))
        os.replace(str(tmp_ms2), str(ms2_path))
        return ms1_path, ms2_path, n_ms1, n_ms2
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_d_ms(data: BrukerD, out_dir: str, workers: int = 1, mz_decimals: int = 5, intensity_decimals: int = 1, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:
    _print_export_start("MS1/MS2 header-only" if header_only else "MS1/MS2")
    if workers <= 1:
        return export_d_ms_single(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
    return export_d_ms_parallel(data, out_dir, workers, mz_decimals, intensity_decimals, header_only=header_only, export_chunk_size=export_chunk_size)


def _dotnet_len(values) -> int:
    try:
        return int(values.Length)
    except Exception:
        return len(values)


def _safe_float_attr(obj: object, name: str) -> Optional[float]:
    try:
        value = getattr(obj, name)
        if value is None:
            return None
        return float(value)
    except Exception:
        return None


def _safe_parent_mz(info: object, details: object) -> Optional[float]:
    parent = _safe_float_attr(info, "ParentMZ")
    if parent and parent > 0:
        return parent
    match = re.search(r"\bPI\s+of\s+([0-9]+(?:\.[0-9]+)?)", safe_text(getattr(details, "Name", "")), flags=re.IGNORECASE)
    if match:
        return float(match.group(1))
    return None


def _write_wiff_peak_lines(handle, mzs, intensities, mz_decimals: int, intensity_decimals: int) -> int:
    count = min(_dotnet_len(mzs), _dotnet_len(intensities))
    mz_fmt = f"{{:.{mz_decimals}f}}"
    intensity_fmt = f"{{:.{intensity_decimals}f}}"
    for idx in range(count):
        handle.write(f"{mz_fmt.format(float(mzs[idx]))} {intensity_fmt.format(float(intensities[idx]))}\n")
    return count


def _wiff_native_id(data: WiffFile, experiment_index: int, scan_index: int) -> str:
    return f"sample={data.sample_index} experiment={experiment_index} cycle={scan_index}"


def _wiff_acquisition_type(data: WiffFile) -> str:
    for experiment_index in range(data.experiment_count):
        details = data.experiment_details(experiment_index)
        if _is_truthy(getattr(details, "IsSwath", False)):
            return "DIA"
        name = safe_text(getattr(details, "Name", "")).lower()
        if "swath" in name or " dia" in f" {name}":
            return "DIA"
    return "DDA"


def _wiff_duration_seconds(data: WiffFile) -> str:
    candidate = None
    for experiment_index in range(data.experiment_count):
        if data.experiment_scan_count(experiment_index) <= 0:
            continue
        candidate = experiment_index
        if data.ms_order(experiment_index) == 1:
            break
    if candidate is None:
        return "0"
    experiment = data.experiment(candidate)
    try:
        last_index = data.experiment_scan_count(candidate) - 1
        first_info = experiment.GetMassSpectrumInfo(0)
        last_info = experiment.GetMassSpectrumInfo(last_index)
        first_rt = _wiff_rt_seconds(first_info)
        end_rt_min = _safe_float_attr(last_info, "EndRT")
        last_rt = end_rt_min * 60.0 if end_rt_min is not None else _wiff_rt_seconds(last_info)
        return _header_duration_seconds(first_rt, last_rt)
    finally:
        dispose = getattr(experiment, "Dispose", None)
        if dispose is not None:
            try:
                dispose()
            except Exception:
                pass


def _write_wiff_export_headers(data: WiffFile, handles: Sequence[object]) -> None:
    _write_standard_export_headers(
        handles,
        data.creation_date(),
        data.path.name,
        _header_instrument_name("SCIEX", data.instrument_name(), "SCIEX_WIFF"),
        _wiff_duration_seconds(data),
        _wiff_acquisition_type(data),
    )


def _write_wiff_export_spectrum(
    data: WiffFile,
    experiment,
    ms1,
    ms2,
    global_scan: int,
    scan_index: int,
    experiment_index: int,
    order: int,
    precursor_scan: int,
    width: int,
    mz_decimals: int,
    intensity_decimals: int,
    header_only: bool = False,
) -> Tuple[int, int]:
    scan_id = str(global_scan).zfill(width)
    details = data.experiment_details(experiment_index)
    info = experiment.GetMassSpectrumInfo(int(scan_index))
    _, mzs, intensities = data.spectrum_arrays(experiment, scan_index)
    number_of_peaks, bpi, bpm, tic = _sequence_peak_stats(mzs, intensities)
    rt_text = f"{_wiff_rt_seconds(info):.6f}"
    fill_time = _safe_float_attr(info, "GetActuallFillTime")
    fill_text = _format_float(fill_time, 6) if fill_time is not None else ""
    instrument_text = data.instrument_name() or safe_text(getattr(details, "Name", ""))
    native_id = _wiff_native_id(data, experiment_index, scan_index)

    if order == 1:
        ms1.write(f"S\t{scan_id}\t{scan_id}\n")
        ms1.write(f"I\tNativeID\t{native_id}\n")
        ms1.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
        ms1.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
        ms1.write(f"I\tBPM\t{_format_float(bpm, mz_decimals)}\n")
        ms1.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
        ms1.write(f"I\tRetTime\t{rt_text}\n")
        ms1.write(f"I\tIonInjectionTime\t{fill_text}\n")
        ms1.write(f"I\tInstrumentType\t{instrument_text}\n")
        if not header_only:
            _write_wiff_peak_lines(ms1, mzs, intensities, mz_decimals, intensity_decimals)
        return 1, 0

    if order == 2:
        parent_mz = _safe_parent_mz(info, details)
        parent_text = _format_float(parent_mz, mz_decimals)
        collision_energy = _safe_float_attr(info, "CollisionEnergy")
        ms2.write(f"S\t{scan_id}\t{scan_id}\t{parent_text}\n")
        ms2.write(f"I\tNativeID\t{native_id}\n")
        ms2.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
        ms2.write(f"I\tBPI\t{_format_float(bpi, intensity_decimals)}\n")
        ms2.write(f"I\tBPM\t{_format_float(bpm, mz_decimals)}\n")
        ms2.write(f"I\tTIC\t{_format_float(tic, intensity_decimals)}\n")
        ms2.write(f"I\tRetTime\t{rt_text}\n")
        ms2.write(f"I\tIonInjectionTime\t{fill_text}\n")
        ms2.write("I\tActivationType\tCID\n")
        ms2.write(f"I\tInstrumentType\t{instrument_text}\n")
        ms2.write(f"I\tPrecursorScan\t{precursor_scan}\n")
        ms2.write(f"I\tActivationCenter\t{parent_text}\n")
        ms2.write(f"I\tMonoisotopicMz\t{parent_text}\n")
        if collision_energy is not None:
            ms2.write(f"I\tCollisionEnergy\t{_format_float(collision_energy, 6)}\n")
        ms2.write("Z\t0\t\n")
        if not header_only:
            _write_wiff_peak_lines(ms2, mzs, intensities, mz_decimals, intensity_decimals)
        return 0, 1

    return 0, 0


def _build_wiff_export_plan(data: WiffFile) -> List[Tuple[int, int, int, int, int]]:
    plan: List[Tuple[int, int, int, int, int]] = []
    experiment_count = data.experiment_count
    max_scan_count = data.max_scan_count()
    total = max_scan_count * max(1, experiment_count)
    for scan_index in range(max_scan_count):
        last_ms1_scan = 0
        for experiment_index in range(experiment_count):
            if scan_index >= data.experiment_scan_count(experiment_index):
                continue
            global_scan = scan_index * experiment_count + experiment_index + 1
            order = data.ms_order(experiment_index)
            if order == 1:
                last_ms1_scan = global_scan
                plan.append((global_scan, scan_index, experiment_index, order, last_ms1_scan))
            elif order == 2:
                plan.append((global_scan, scan_index, experiment_index, order, last_ms1_scan))
        current = min(total, (scan_index + 1) * experiment_count)
        if scan_index == 0 or (scan_index + 1) % 20 == 0 or scan_index == max_scan_count - 1:
            print_progress("Export plan progress", current, total, final=(scan_index == max_scan_count - 1))
    return plan


def _export_wiff_ms_worker(
    wiff_path: str,
    dll_dir: Optional[str],
    tmp_dir: str,
    stem: str,
    width: int,
    mz_decimals: int,
    intensity_decimals: int,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int, int]],
    header_only: bool,
) -> Tuple[int, str, str, int, int]:
    data = WiffFile(wiff_path, dll_dir)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_ms1 = part_dir / f"{chunk_id:04d}.ms1.part"
    part_ms2 = part_dir / f"{chunk_id:04d}.ms2.part"
    experiments: Dict[int, object] = {}
    n_ms1 = 0
    n_ms2 = 0
    try:
        with part_ms1.open("w", encoding="utf-8", newline="\n") as ms1, part_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
            for global_scan, scan_index, experiment_index, order, precursor_scan in chunk:
                if experiment_index not in experiments:
                    experiments[experiment_index] = data.experiment(experiment_index)
                add_ms1, add_ms2 = _write_wiff_export_spectrum(
                    data,
                    experiments[experiment_index],
                    ms1,
                    ms2,
                    global_scan,
                    scan_index,
                    experiment_index,
                    order,
                    precursor_scan,
                    width,
                    mz_decimals,
                    intensity_decimals,
                    header_only,
                )
                n_ms1 += add_ms1
                n_ms2 += add_ms2
    finally:
        for exp in experiments.values():
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass
        data.close()
    return chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2


def export_wiff_ms_single(data: WiffFile, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False) -> Tuple[Path, Path, int, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    width = _zfill_width(max(1, data.max_scan_count() * max(1, data.experiment_count)))
    plan = _build_wiff_export_plan(data)
    n_ms1 = 0
    n_ms2 = 0
    experiments: Dict[int, object] = {}
    try:
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_wiff_export_headers(data, (ms1, ms2))
            total = len(plan)
            for idx, (global_scan, scan_index, experiment_index, order, precursor_scan) in enumerate(plan, start=1):
                if idx == 1 or idx % 1000 == 0 or idx == total:
                    print_progress("Export WIFF .ms1/.ms2 progress", idx, total, final=(idx == total))
                if experiment_index not in experiments:
                    experiments[experiment_index] = data.experiment(experiment_index)
                add_ms1, add_ms2 = _write_wiff_export_spectrum(
                    data,
                    experiments[experiment_index],
                    ms1,
                    ms2,
                    global_scan,
                    scan_index,
                    experiment_index,
                    order,
                    precursor_scan,
                    width,
                    mz_decimals,
                    intensity_decimals,
                    header_only,
                )
                n_ms1 += add_ms1
                n_ms2 += add_ms2
    finally:
        for exp in experiments.values():
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass
    return ms1_path, ms2_path, n_ms1, n_ms2


def export_wiff_ms_parallel(data: WiffFile, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    ms1_path = out / f"{stem}.ms1"
    ms2_path = out / f"{stem}.ms2"
    width = _zfill_width(max(1, data.max_scan_count() * max(1, data.experiment_count)))
    plan = _build_wiff_export_plan(data)
    chunks = _chunk_items_by_size(plan, export_chunk_size)
    if not chunks:
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_wiff_export_headers(data, (ms1, ms2))
        return ms1_path, ms2_path, 0, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan("WIFF MS1/MS2 export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_wms_", dir=str(out)))
    try:
        results: List[Tuple[int, str, str, int, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_wiff_ms_worker,
                    data.wiff_path,
                    safe_text(data.dll_dir),
                    str(tmp_dir),
                    stem,
                    width,
                    mz_decimals,
                    intensity_decimals,
                    chunk_id,
                    chunk,
                    header_only,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export WIFF worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        n_ms1 = sum(item[3] for item in results)
        n_ms2 = sum(item[4] for item in results)
        tmp_ms1 = tmp_dir / f"{stem}.ms1"
        tmp_ms2 = tmp_dir / f"{stem}.ms2"
        with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
            _write_wiff_export_headers(data, (ms1, ms2))
            for _, part_ms1, part_ms2, _, _ in results:
                _append_file(ms1, part_ms1)
                _append_file(ms2, part_ms2)
        os.replace(str(tmp_ms1), str(ms1_path))
        os.replace(str(tmp_ms2), str(ms2_path))
        return ms1_path, ms2_path, n_ms1, n_ms2
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_wiff_ms(data: WiffFile, out_dir: str, workers: int = 1, mz_decimals: int = 5, intensity_decimals: int = 1, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:
    _print_export_start("MS1/MS2 header-only" if header_only else "MS1/MS2")
    if workers <= 1:
        return export_wiff_ms_single(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
    return export_wiff_ms_parallel(data, out_dir, workers, mz_decimals, intensity_decimals, header_only=header_only, export_chunk_size=export_chunk_size)


def _wiff_spectrum_id(data: WiffFile, experiment_index: int, scan_index: int) -> str:
    return _wiff_native_id(data, experiment_index, scan_index)


def _wiff_rt_seconds(info: object) -> float:
    rt_min = _safe_float_attr(info, "StartRT")
    if rt_min is None:
        return 0.0
    return rt_min * 60.0


def _wiff_parent_charge(info: object) -> int:
    try:
        charge = int(getattr(info, "ParentChargeState"))
        return charge if charge > 0 else 0
    except Exception:
        return 0


def _wiff_custom_field_float(data: WiffFile, name: str) -> Optional[float]:
    name_lower = name.lower()
    for field in wiff_sample_custom_fields(data):
        if safe_text(field.get("name", "")).lower() == name_lower:
            return _parse_float(safe_text(field.get("value", "")))
    return None


def _wiff_isolation_width(data: WiffFile) -> Optional[float]:
    return _wiff_custom_field_float(data, "Q1 Transmission Window Width (Da)")


def _wiff_precursor_ref(data: WiffFile, experiment_index: int, scan_index: int) -> Optional[str]:
    for idx in range(experiment_index - 1, -1, -1):
        if data.ms_order(idx) == 1 and scan_index < data.experiment_scan_count(idx):
            return _wiff_spectrum_id(data, idx, scan_index)
    return None


def _wiff_arrays_as_lists(mzs, intensities) -> Tuple[List[float], List[float]]:
    count = min(_dotnet_len(mzs), _dotnet_len(intensities))
    return [float(mzs[i]) for i in range(count)], [float(intensities[i]) for i in range(count)]


def _write_wiff_mzml_spectrum(
    data: WiffFile,
    experiment,
    handle,
    index: int,
    global_scan: int,
    scan_index: int,
    experiment_index: int,
    order: int,
    precursor_scan: int,
    spectrum_offsets: Optional[List[Tuple[str, int]]] = None,
) -> None:
    details = data.experiment_details(experiment_index)
    info = experiment.GetMassSpectrumInfo(int(scan_index))
    _, mzs, intensities = data.spectrum_arrays(experiment, scan_index)
    mz_values, intensity_values = _wiff_arrays_as_lists(mzs, intensities)
    precursor_mz = _safe_parent_mz(info, details) if order == 2 else None
    isolation_width = _wiff_isolation_width(data) if order == 2 else None
    collision_energy = _safe_float_attr(info, "CollisionEnergy")
    _write_mzml_spectrum(
        handle,
        index,
        _wiff_spectrum_id(data, experiment_index, scan_index),
        order,
        _wiff_rt_seconds(info),
        mz_values,
        intensity_values,
        scan_filter=safe_text(getattr(details, "Name", "")),
        precursor_mz=precursor_mz,
        isolation_width=isolation_width,
        precursor_ref=_wiff_precursor_ref(data, experiment_index, scan_index) if order == 2 else None,
        user_params={
            "sample": data.sample_index,
            "experiment": experiment_index,
            "cycle": scan_index,
            "global scan": global_scan,
            "precursor scan": precursor_scan if order == 2 else "",
            "experiment type": getattr(details, "ExperimentType", ""),
            "spectrum type": getattr(details, "SpectrumType", ""),
            "is SWATH": getattr(details, "IsSwath", ""),
            "collision energy": collision_energy if order == 2 else "",
            "Q1 transmission window width": isolation_width if order == 2 else "",
        },
        spectrum_offsets=spectrum_offsets,
    )


def export_wiff_mzml_single(data: WiffFile, out_dir: str) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    mzml_path = out / f"{stem}.mzML"
    plan = _build_wiff_export_plan(data)
    experiments: Dict[int, object] = {}
    try:
        spectrum_offsets: List[Tuple[str, int]] = []
        with mzml_path.open("wb") as raw_handle:
            handle = _CountingUtf8Writer(raw_handle)
            _write_mzml_header(handle, stem, data.path, len(plan))
            total = len(plan)
            for index, (global_scan, scan_index, experiment_index, order, precursor_scan) in enumerate(plan):
                if index == 0 or (index + 1) % 1000 == 0 or index + 1 == total:
                    print_progress("Export WIFF mzML progress", index + 1, total, final=(index + 1 == total))
                if experiment_index not in experiments:
                    experiments[experiment_index] = data.experiment(experiment_index)
                _write_wiff_mzml_spectrum(data, experiments[experiment_index], handle, index, global_scan, scan_index, experiment_index, order, precursor_scan, spectrum_offsets)
            _write_mzml_footer(handle, spectrum_offsets)
    finally:
        for exp in experiments.values():
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass
    return mzml_path, len(plan)


def _export_wiff_mzml_worker(
    wiff_path: str,
    dll_dir: Optional[str],
    tmp_dir: str,
    stem: str,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int, int, int]],
) -> Tuple[int, str, int]:
    data = WiffFile(wiff_path, dll_dir)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_path = part_dir / f"{chunk_id:04d}.mzML.part"
    experiments: Dict[int, object] = {}
    try:
        with part_path.open("w", encoding="utf-8", newline="\n") as handle:
            for index, global_scan, scan_index, experiment_index, order, precursor_scan in chunk:
                if experiment_index not in experiments:
                    experiments[experiment_index] = data.experiment(experiment_index)
                _write_wiff_mzml_spectrum(data, experiments[experiment_index], handle, index, global_scan, scan_index, experiment_index, order, precursor_scan)
    finally:
        for exp in experiments.values():
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass
        data.close()
    return chunk_id, str(part_path), len(chunk)


def export_wiff_mzml_parallel(data: WiffFile, out_dir: str, workers: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    mzml_path = out / f"{stem}.mzML"
    plan = _build_wiff_export_plan(data)
    indexed_plan = [(index, global_scan, scan_index, experiment_index, order, precursor_scan) for index, (global_scan, scan_index, experiment_index, order, precursor_scan) in enumerate(plan)]
    chunks = _chunk_items_by_size(indexed_plan, export_chunk_size)
    if not chunks:
        with mzml_path.open("wb") as raw_handle:
            handle = _CountingUtf8Writer(raw_handle)
            _write_mzml_header(handle, stem, data.path, 0)
            _write_mzml_footer(handle, [])
        return mzml_path, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan("WIFF mzML export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_wmzml_", dir=str(out)))
    try:
        results: List[Tuple[int, str, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_wiff_mzml_worker,
                    data.wiff_path,
                    safe_text(data.dll_dir),
                    str(tmp_dir),
                    stem,
                    chunk_id,
                    chunk,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export WIFF mzML worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        tmp_mzml = tmp_dir / f"{stem}.mzML"
        spectrum_offsets: List[Tuple[str, int]] = []
        with tmp_mzml.open("wb") as raw_handle:
            handle = _CountingUtf8Writer(raw_handle)
            _write_mzml_header(handle, stem, data.path, len(plan))
            for _, part_path, _ in results:
                _append_mzml_part(handle, part_path, spectrum_offsets)
            _write_mzml_footer(handle, spectrum_offsets)
        os.replace(str(tmp_mzml), str(mzml_path))
        return mzml_path, len(plan)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_wiff_mzml(data: WiffFile, out_dir: str, workers: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    _print_export_start("mzML")
    if workers <= 1:
        return export_wiff_mzml_single(data, out_dir)
    return export_wiff_mzml_parallel(data, out_dir, workers, export_chunk_size=export_chunk_size)


def _write_wiff_mgf_spectrum(
    data: WiffFile,
    experiment,
    handle,
    global_scan: int,
    scan_index: int,
    experiment_index: int,
    precursor_scan: int,
    mz_decimals: int,
    intensity_decimals: int,
) -> None:
    details = data.experiment_details(experiment_index)
    info = experiment.GetMassSpectrumInfo(int(scan_index))
    _, mzs, intensities = data.spectrum_arrays(experiment, scan_index)
    pepmass = _safe_parent_mz(info, details)
    isolation_width = _wiff_isolation_width(data)
    _write_mgf_spectrum(
        handle,
        f"{data.path.name} sample={data.sample_index} experiment={experiment_index} cycle={scan_index}",
        _wiff_rt_seconds(info),
        mzs,
        intensities,
        mz_decimals,
        intensity_decimals,
        pepmass=pepmass,
        charge=_wiff_parent_charge(info),
        params={
            "SCANS": global_scan,
            "NATIVEID": _wiff_spectrum_id(data, experiment_index, scan_index),
            "PRECURSOR_SCAN": precursor_scan,
            "EXPERIMENT": experiment_index,
            "CYCLE": scan_index,
            "EXPERIMENT_NAME": getattr(details, "Name", ""),
            "COLLISION_ENERGY": _safe_float_attr(info, "CollisionEnergy"),
            "ISOLATION_WIDTH": f"{isolation_width:.6f}" if isolation_width else "",
        },
    )


def _wiff_mgf_plan(data: WiffFile) -> List[Tuple[int, int, int, int]]:
    return [
        (global_scan, scan_index, experiment_index, precursor_scan)
        for global_scan, scan_index, experiment_index, order, precursor_scan in _build_wiff_export_plan(data)
        if order == 2
    ]


def export_wiff_mgf_single(data: WiffFile, out_dir: str, mz_decimals: int, intensity_decimals: int) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    mgf_path = out / f"{stem}.mgf"
    plan = _wiff_mgf_plan(data)
    experiments: Dict[int, object] = {}
    try:
        with mgf_path.open("w", encoding="utf-8", newline="\n") as handle:
            total = len(plan)
            for idx, (global_scan, scan_index, experiment_index, precursor_scan) in enumerate(plan, start=1):
                if idx == 1 or idx % 1000 == 0 or idx == total:
                    print_progress("Export WIFF MGF progress", idx, total, final=(idx == total))
                if experiment_index not in experiments:
                    experiments[experiment_index] = data.experiment(experiment_index)
                _write_wiff_mgf_spectrum(data, experiments[experiment_index], handle, global_scan, scan_index, experiment_index, precursor_scan, mz_decimals, intensity_decimals)
    finally:
        for exp in experiments.values():
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass
    return mgf_path, len(plan)


def _export_wiff_mgf_worker(
    wiff_path: str,
    dll_dir: Optional[str],
    tmp_dir: str,
    stem: str,
    mz_decimals: int,
    intensity_decimals: int,
    chunk_id: int,
    chunk: List[Tuple[int, int, int, int]],
) -> Tuple[int, str, int]:
    data = WiffFile(wiff_path, dll_dir)
    part_dir = _ensure_worker_tmp_dir(tmp_dir)
    part_path = part_dir / f"{chunk_id:04d}.mgf.part"
    experiments: Dict[int, object] = {}
    try:
        with part_path.open("w", encoding="utf-8", newline="\n") as handle:
            for global_scan, scan_index, experiment_index, precursor_scan in chunk:
                if experiment_index not in experiments:
                    experiments[experiment_index] = data.experiment(experiment_index)
                _write_wiff_mgf_spectrum(data, experiments[experiment_index], handle, global_scan, scan_index, experiment_index, precursor_scan, mz_decimals, intensity_decimals)
    finally:
        for exp in experiments.values():
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass
        data.close()
    return chunk_id, str(part_path), len(chunk)


def export_wiff_mgf_parallel(data: WiffFile, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    mgf_path = out / f"{stem}.mgf"
    plan = _wiff_mgf_plan(data)
    chunks = _chunk_items_by_size(plan, export_chunk_size)
    if not chunks:
        mgf_path.write_text("", encoding="utf-8")
        return mgf_path, 0

    worker_count = _parallel_worker_count(workers, chunks)
    _print_chunk_plan("WIFF MGF export plan", chunks, export_chunk_size, worker_count)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".apu_wmgf_", dir=str(out)))
    try:
        results: List[Tuple[int, str, int]] = []
        with ProcessPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(
                    _export_wiff_mgf_worker,
                    data.wiff_path,
                    safe_text(data.dll_dir),
                    str(tmp_dir),
                    stem,
                    mz_decimals,
                    intensity_decimals,
                    chunk_id,
                    chunk,
                )
                for chunk_id, chunk in enumerate(chunks)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done = len(results)
                print_progress("Export WIFF MGF worker progress", done, len(chunks), final=(done == len(chunks)))

        results.sort(key=lambda item: item[0])
        tmp_mgf = tmp_dir / f"{stem}.mgf"
        with tmp_mgf.open("w", encoding="utf-8", newline="\n") as handle:
            for _, part_path, _ in results:
                _append_file(handle, part_path)
        os.replace(str(tmp_mgf), str(mgf_path))
        return mgf_path, len(plan)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_wiff_mgf(data: WiffFile, out_dir: str, workers: int = 1, mz_decimals: int = 5, intensity_decimals: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:
    _print_export_start("MGF")
    if workers <= 1:
        return export_wiff_mgf_single(data, out_dir, mz_decimals, intensity_decimals)
    return export_wiff_mgf_parallel(data, out_dir, workers, mz_decimals, intensity_decimals, export_chunk_size=export_chunk_size)


def _safe_attr(obj: object, name: str) -> Any:
    try:
        return getattr(obj, name)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {safe_text(exc)}"}


def _wiff_parent_mz_from_name(details: object) -> Optional[float]:
    match = re.search(r"\bPI\s+of\s+([0-9]+(?:\.[0-9]+)?)", safe_text(getattr(details, "Name", "")), flags=re.IGNORECASE)
    if match:
        return float(match.group(1))
    return None


def wiff_sidecar_records(wiff_path: Path) -> List[Dict[str, Any]]:
    stem = wiff_path.stem
    names = [
        wiff_path.name + ".scan",
        wiff_path.name + ".quant",
        f"{stem}.wiff2",
        f"{stem}.wiff2-journal",
        f"{stem}.Locus2Scan",
        f"{stem}.timeseries.data",
    ]
    records: List[Dict[str, Any]] = []
    seen = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        path = wiff_path.with_name(name)
        if not path.exists():
            continue
        records.append(
            {
                "name": path.name,
                "path": str(path),
                "size_bytes": path.stat().st_size,
            }
        )
    return records


def dotnet_object_record(obj: object, max_value_len: int = 8000) -> Dict[str, Any]:
    if obj is None:
        return {}
    return {
        "type": dotnet_type_name(obj),
        "text": text_value(obj, max_len=max_value_len),
        "properties": dump_dotnet_properties(obj, max_value_len=max_value_len),
    }


def dotnet_collection_records(value: object, max_items: int = 5000, max_value_len: int = 4000) -> List[Dict[str, Any]]:
    if value is None:
        return []
    records: List[Dict[str, Any]] = []
    try:
        length = int(value.Length)
        for idx in range(min(length, max_items)):
            item = value[idx]
            record = dotnet_object_record(item, max_value_len=max_value_len)
            record["index"] = idx
            records.append(record)
        return records
    except Exception:
        pass
    try:
        for idx, item in zip(range(max_items), value):
            record = dotnet_object_record(item, max_value_len=max_value_len)
            record["index"] = idx
            records.append(record)
    except Exception:
        return []
    return records


def dotnet_dictionary_records(value: object, max_items: int = 10000, max_value_len: int = 4000) -> List[Dict[str, Any]]:
    if value is None:
        return []
    records: List[Dict[str, Any]] = []
    try:
        iterator = iter(value)
    except Exception:
        return records
    for idx, item in zip(range(max_items), iterator):
        try:
            key = getattr(item, "Key")
            val = getattr(item, "Value")
        except Exception:
            records.append({"index": idx, "text": text_value(item, max_len=max_value_len), "properties": dump_dotnet_properties(item, max_value_len=max_value_len)})
            continue
        records.append(
            {
                "index": idx,
                "key": safe_text(key),
                "value": text_value(val, max_len=max_value_len),
                "value_type": dotnet_type_name(val),
                "value_properties": dump_dotnet_properties(val, max_value_len=max_value_len),
            }
        )
    return records


def call_wiff_text_method(obj: object, name: str, *args) -> Dict[str, Any]:
    try:
        value = getattr(obj, name)(*args)
        return {"available": True, "value": "" if value is None else str(value)}
    except Exception as exc:
        return {"available": False, "error": f"{type(exc).__name__}: {safe_text(exc)}"}


def wiff_sample_xml_blocks(data: WiffFile) -> Dict[str, Any]:
    blocks: Dict[str, Any] = {
        "method_xml": call_wiff_text_method(data.sample, "GetMethodXml"),
    }
    try:
        import System  # type: ignore

        culture = System.Globalization.CultureInfo.InvariantCulture
        blocks["sample_info_xml"] = call_wiff_text_method(data.sample, "GetXmlSampleInfo", culture)
        blocks["sample_info_xml_with_extended_fields"] = call_wiff_text_method(data.sample, "GetXmlSampleInfo", culture, True)
    except Exception as exc:
        blocks["sample_info_xml"] = {"available": False, "error": f"{type(exc).__name__}: {safe_text(exc)}"}
        blocks["sample_info_xml_with_extended_fields"] = {"available": False, "error": f"{type(exc).__name__}: {safe_text(exc)}"}
    return blocks


def wiff_sample_custom_fields(data: WiffFile) -> List[Dict[str, Any]]:
    details = _safe_attr(data.sample, "Details")
    if isinstance(details, dict):
        return []
    count = int_property(details, "NumCustomFields", 0)
    fields: List[Dict[str, Any]] = []
    for idx in range(count):
        try:
            name = safe_text(details.GetCustomFieldName(idx))
        except Exception as exc:
            name = f"<error: {type(exc).__name__}: {safe_text(exc)}>"
        try:
            value = safe_text(details.GetCustomFieldValue(idx))
        except Exception as exc:
            value = f"<error: {type(exc).__name__}: {safe_text(exc)}>"
        fields.append(
            {
                "index": idx,
                "name": name,
                "value": value,
            }
        )
    return fields


def wiff_basic_sample_infos(data: WiffFile) -> List[Dict[str, Any]]:
    try:
        return dotnet_collection_records(data.provider.GetBasicSampleInfos(data.wiff_path), max_items=1000, max_value_len=8000)
    except Exception:
        return []


def wiff_provider_checks(data: WiffFile) -> Dict[str, Any]:
    checks: Dict[str, Any] = {}
    for name in ("CheckDataFileIntegrity", "CheckScanIndexIntegrity", "IsAcquiredSampleAvailable", "IsMdDataFile", "GetWiffFolderLocation"):
        try:
            if name == "GetWiffFolderLocation":
                value = getattr(data.provider, name)()
            else:
                value = getattr(data.provider, name)(data.wiff_path)
            checks[name] = json_safe_value(value)
        except Exception as exc:
            checks[name] = {"error": f"{type(exc).__name__}: {safe_text(exc)}"}
    return checks


def wiff_full_vendor_metadata(data: WiffFile) -> Dict[str, Any]:
    return {
        "provider": dotnet_object_record(data.provider),
        "provider_checks": wiff_provider_checks(data),
        "basic_sample_infos": wiff_basic_sample_infos(data),
        "sample": dotnet_object_record(data.sample),
        "sample_details": dotnet_object_record(_safe_attr(data.sample, "Details")),
        "sample_custom_fields": wiff_sample_custom_fields(data),
        "sample_locator": dotnet_object_record(_safe_attr(data.sample, "SampleLocator")),
        "mass_spectrometer_sample": dotnet_object_record(data.ms_sample),
        "sample_xml": wiff_sample_xml_blocks(data),
    }


def wiff_first_spectrum_info_record(data: WiffFile, experiment_index: int) -> Dict[str, Any]:
    if data.experiment_scan_count(experiment_index) <= 0:
        return {}
    details = data.experiment_details(experiment_index)
    exp = data.experiment(experiment_index)
    try:
        info = exp.GetMassSpectrumInfo(0)
        parent_mz = _safe_parent_mz(info, details)
        return {
            "type": dotnet_type_name(info),
            "properties": dump_dotnet_properties(info, max_value_len=8000),
            "selected": {
                "MSLevel": json_safe_value(_safe_attr(info, "MSLevel")),
                "StartRT": json_safe_value(_safe_attr(info, "StartRT")),
                "EndRT": json_safe_value(_safe_attr(info, "EndRT")),
                "ParentMZ": parent_mz,
                "ParentChargeState": json_safe_value(_safe_attr(info, "ParentChargeState")) if parent_mz is not None else None,
                "CollisionEnergy": json_safe_value(_safe_attr(info, "CollisionEnergy")),
                "CentroidMode": json_safe_value(_safe_attr(info, "CentroidMode")),
                "IsProductSpectrum": json_safe_value(_safe_attr(info, "IsProductSpectrum")),
                "GetActuallFillTime": json_safe_value(_safe_attr(info, "GetActuallFillTime")),
            },
        }
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {safe_text(exc)}"}
    finally:
        dispose = getattr(exp, "Dispose", None)
        if dispose is not None:
            try:
                dispose()
            except Exception:
                pass


def wiff_experiment_record(data: WiffFile, experiment_index: int, full: bool = False) -> Dict[str, Any]:
    details = data.experiment_details(experiment_index)
    record: Dict[str, Any] = {
        "index": experiment_index,
        "ms_level": data.ms_order(experiment_index),
        "name": json_safe_value(_safe_attr(details, "Name")),
        "experiment_type": json_safe_value(_safe_attr(details, "ExperimentType")),
        "spectrum_type": json_safe_value(_safe_attr(details, "SpectrumType")),
        "number_of_scans": json_safe_value(_safe_attr(details, "NumberOfScans")),
        "start_mass": json_safe_value(_safe_attr(details, "StartMass")),
        "end_mass": json_safe_value(_safe_attr(details, "EndMass")),
        "is_swath": json_safe_value(_safe_attr(details, "IsSwath")),
        "method_fill_time": json_safe_value(_safe_attr(details, "MethodFillTime")),
        "source_type": json_safe_value(_safe_attr(details, "SourceType")),
        "raw_data_type": json_safe_value(_safe_attr(details, "RawDataType")),
        "polarity": json_safe_value(_safe_attr(details, "Polarity")),
    }
    parent = _wiff_parent_mz_from_name(details)
    if parent is not None:
        record["parent_mz_from_experiment_name"] = parent
    if not full:
        return record
    record["properties"] = dump_dotnet_properties(details, max_value_len=8000)
    record["parameters"] = dotnet_dictionary_records(_safe_attr(details, "Parameters"), max_items=10000, max_value_len=8000)
    record["mass_range_info"] = dotnet_collection_records(_safe_attr(details, "MassRangeInfo"), max_items=1000, max_value_len=8000)
    record["targeted_compound_info"] = dotnet_object_record(_safe_attr(details, "TargetedCompoundInfo"))
    try:
        record["fixed_mass_description"] = safe_text(details.GetFixedMassDescription())
    except Exception as exc:
        record["fixed_mass_description"] = {"error": f"{type(exc).__name__}: {safe_text(exc)}"}
    try:
        record["dwell_time_scan0"] = json_safe_value(details.GetDwellTime(0))
    except Exception as exc:
        record["dwell_time_scan0"] = {"error": f"{type(exc).__name__}: {safe_text(exc)}"}
    record["first_spectrum_info"] = wiff_first_spectrum_info_record(data, experiment_index)
    return record


def wiff_representative_spectrum(data: WiffFile, experiment_index: Optional[int], scan_index: int = 0) -> Optional[Dict[str, Any]]:
    if experiment_index is None:
        return None
    if scan_index >= data.experiment_scan_count(experiment_index):
        return None
    details = data.experiment_details(experiment_index)
    exp = data.experiment(experiment_index)
    try:
        info = exp.GetMassSpectrumInfo(scan_index)
        spectrum = exp.GetMassSpectrum(scan_index)
        parent_mz = _safe_parent_mz(info, details)
        parent_charge = _safe_attr(info, "ParentChargeState") if parent_mz is not None else None
        global_scan = scan_index * data.experiment_count + experiment_index + 1
        return {
            "global_scan": global_scan,
            "native_id": _wiff_native_id(data, experiment_index, scan_index),
            "sample_index": data.sample_index,
            "experiment_index": experiment_index,
            "cycle": scan_index,
            "experiment": wiff_experiment_record(data, experiment_index, full=True),
            "spectrum_info": {
                "MSLevel": json_safe_value(_safe_attr(info, "MSLevel")),
                "StartRT": json_safe_value(_safe_attr(info, "StartRT")),
                "EndRT": json_safe_value(_safe_attr(info, "EndRT")),
                "ParentMZ": parent_mz,
                "ParentChargeState": json_safe_value(parent_charge),
                "CollisionEnergy": json_safe_value(_safe_attr(info, "CollisionEnergy")),
                "CentroidMode": json_safe_value(_safe_attr(info, "CentroidMode")),
                "IsProductSpectrum": json_safe_value(_safe_attr(info, "IsProductSpectrum")),
                "GetActuallFillTime": json_safe_value(_safe_attr(info, "GetActuallFillTime")),
            },
            "spectrum": {
                "NumDataPoints": json_safe_value(_safe_attr(spectrum, "NumDataPoints")),
                "MinimumXValue": json_safe_value(_safe_attr(spectrum, "MinimumXValue")),
                "MaximumXValue": json_safe_value(_safe_attr(spectrum, "MaximumXValue")),
                "MinimumYValue": json_safe_value(_safe_attr(spectrum, "MinimumYValue")),
                "MaximumYValue": json_safe_value(_safe_attr(spectrum, "MaximumYValue")),
                "XName": json_safe_value(_safe_attr(spectrum, "XName")),
                "XUnits": json_safe_value(_safe_attr(spectrum, "XUnits")),
                "YName": json_safe_value(_safe_attr(spectrum, "YName")),
                "YUnits": json_safe_value(_safe_attr(spectrum, "YUnits")),
            },
        }
    finally:
        dispose = getattr(exp, "Dispose", None)
        if dispose is not None:
            try:
                dispose()
            except Exception:
                pass


def write_wiff_spectrum_summary(handle, title: str, record: Optional[Dict[str, Any]]) -> None:
    write_block(handle, title)
    if record is None:
        handle.write("<unavailable>\n")
        return
    handle.write(f"GlobalScan\t{record.get('global_scan', '')}\n")
    handle.write(f"NativeID\t{record.get('native_id', '')}\n")
    handle.write(f"ExperimentIndex\t{record.get('experiment_index', '')}\n")
    handle.write(f"Cycle\t{record.get('cycle', '')}\n")
    exp = record.get("experiment", {})
    if isinstance(exp, dict):
        handle.write("\n[Experiment]\n")
        for key in ("name", "experiment_type", "spectrum_type", "number_of_scans", "start_mass", "end_mass", "is_swath", "method_fill_time"):
            handle.write(f"{key}\t{exp.get(key, '')}\n")
        props = exp.get("properties", {})
        if isinstance(props, dict):
            write_wiff_properties(handle, "Experiment Details Properties", props)
        write_wiff_dictionary_records(handle, "Experiment Parameters", exp.get("parameters", []))
        write_wiff_collection_records(handle, "Experiment MassRangeInfo", exp.get("mass_range_info", []))
        targeted = exp.get("targeted_compound_info", {})
        if isinstance(targeted, dict):
            write_wiff_object_record(handle, "Experiment TargetedCompoundInfo", targeted)
        first_info = exp.get("first_spectrum_info", {})
        if isinstance(first_info, dict):
            selected = first_info.get("selected", {})
            if isinstance(selected, dict):
                write_wiff_properties(handle, "Experiment FirstSpectrumInfo Selected", selected)
            props = first_info.get("properties", {})
            if isinstance(props, dict):
                write_wiff_properties(handle, "Experiment FirstSpectrumInfo Properties", props)
    for section in ("spectrum_info", "spectrum"):
        values = record.get(section, {})
        handle.write(f"\n[{section}]\n")
        if isinstance(values, dict):
            for key, value in values.items():
                handle.write(f"{key}\t{value}\n")


def write_wiff_properties(handle, title: str, values: Dict[str, Any]) -> None:
    handle.write(f"\n[{title}]\n")
    if not values:
        handle.write("<empty>\n")
        return
    for key in sorted(values):
        handle.write(f"{key}\t{values[key]}\n")


def write_wiff_object_record(handle, title: str, record: Dict[str, Any]) -> None:
    handle.write(f"\n[{title}]\n")
    if not record:
        handle.write("<empty>\n")
        return
    handle.write(f"Type\t{record.get('type', '')}\n")
    text = record.get("text", "")
    if text:
        handle.write(f"Text\t{text}\n")
    props = record.get("properties", {})
    if isinstance(props, dict):
        for key in sorted(props):
            handle.write(f"{key}\t{props[key]}\n")


def write_wiff_collection_records(handle, title: str, records: Sequence[Dict[str, Any]]) -> None:
    handle.write(f"\n[{title}]\n")
    if not records:
        handle.write("<empty>\n")
        return
    for record in records:
        handle.write(f"\nItem\t{record.get('index', '')}\n")
        handle.write(f"Type\t{record.get('type', '')}\n")
        text = record.get("text", "")
        if text:
            handle.write(f"Text\t{text}\n")
        props = record.get("properties", {})
        if isinstance(props, dict):
            for key in sorted(props):
                handle.write(f"{key}\t{props[key]}\n")


def write_wiff_dictionary_records(handle, title: str, records: Sequence[Dict[str, Any]]) -> None:
    handle.write(f"\n[{title}]\n")
    if not records:
        handle.write("<empty>\n")
        return
    for record in records:
        handle.write(f"\nKey\t{record.get('key', record.get('index', ''))}\n")
        if "value" in record:
            handle.write(f"Value\t{record.get('value', '')}\n")
        if "value_type" in record:
            handle.write(f"ValueType\t{record.get('value_type', '')}\n")
        props = record.get("value_properties", record.get("properties", {}))
        if isinstance(props, dict):
            for key in sorted(props):
                handle.write(f"{key}\t{props[key]}\n")


def write_wiff_xml_blocks(handle, title: str, blocks: Dict[str, Any]) -> None:
    write_block(handle, title)
    for name, record in blocks.items():
        handle.write(f"\n[{name}]\n")
        if not isinstance(record, dict):
            handle.write(safe_text(record) + "\n")
            continue
        if not record.get("available"):
            handle.write(f"<unavailable>\t{record.get('error', '')}\n")
            continue
        handle.write(str(record.get("value", "")) + "\n")


def write_wiff_vendor_metadata(handle, metadata: Dict[str, Any]) -> None:
    write_block(handle, "WIFF VENDOR METADATA")
    write_wiff_object_record(handle, "Provider Properties", metadata.get("provider", {}))
    provider_checks = metadata.get("provider_checks", {})
    if isinstance(provider_checks, dict):
        write_wiff_properties(handle, "Provider Checks", provider_checks)
    write_wiff_collection_records(handle, "Basic Sample Infos", metadata.get("basic_sample_infos", []))
    write_wiff_object_record(handle, "Sample Properties", metadata.get("sample", {}))
    write_wiff_object_record(handle, "Sample Details Properties", metadata.get("sample_details", {}))
    custom_fields = metadata.get("sample_custom_fields", [])
    handle.write("\n[Sample Custom Fields]\n")
    if custom_fields:
        handle.write("Index\tName\tValue\n")
        for field in custom_fields:
            handle.write(f"{field.get('index', '')}\t{field.get('name', '')}\t{field.get('value', '')}\n")
    else:
        handle.write("<empty>\n")
    write_wiff_object_record(handle, "Sample Locator Properties", metadata.get("sample_locator", {}))
    write_wiff_object_record(handle, "Mass Spectrometer Sample Properties", metadata.get("mass_spectrometer_sample", {}))
    sample_xml = metadata.get("sample_xml", {})
    if isinstance(sample_xml, dict):
        write_wiff_xml_blocks(handle, "WIFF SAMPLE XML / METHOD XML", sample_xml)


def write_wiff_experiment_full_metadata(handle, experiments: Sequence[Dict[str, Any]]) -> None:
    write_block(handle, "EXPERIMENT FULL METADATA")
    for row in experiments:
        handle.write(f"\n[Experiment {row.get('index', '')}]\n")
        handle.write(f"MSLevel\t{row.get('ms_level', '')}\n")
        handle.write(f"Name\t{row.get('name', '')}\n")
        handle.write(f"ExperimentType\t{row.get('experiment_type', '')}\n")
        handle.write(f"SpectrumType\t{row.get('spectrum_type', '')}\n")
        handle.write(f"NumberOfScans\t{row.get('number_of_scans', '')}\n")
        handle.write(f"StartMass\t{row.get('start_mass', '')}\n")
        handle.write(f"EndMass\t{row.get('end_mass', '')}\n")
        handle.write(f"IsSwath\t{row.get('is_swath', '')}\n")
        handle.write(f"MethodFillTime\t{row.get('method_fill_time', '')}\n")
        handle.write(f"ParentMZFromName\t{row.get('parent_mz_from_experiment_name', '')}\n")
        props = row.get("properties", {})
        if isinstance(props, dict):
            write_wiff_properties(handle, f"Experiment {row.get('index', '')} Details Properties", props)
        write_wiff_dictionary_records(handle, f"Experiment {row.get('index', '')} Parameters", row.get("parameters", []))
        write_wiff_collection_records(handle, f"Experiment {row.get('index', '')} MassRangeInfo", row.get("mass_range_info", []))
        targeted = row.get("targeted_compound_info", {})
        if isinstance(targeted, dict):
            write_wiff_object_record(handle, f"Experiment {row.get('index', '')} TargetedCompoundInfo", targeted)
        first_info = row.get("first_spectrum_info", {})
        if isinstance(first_info, dict):
            selected = first_info.get("selected", {})
            if isinstance(selected, dict):
                write_wiff_properties(handle, f"Experiment {row.get('index', '')} FirstSpectrumInfo Selected", selected)
            props = first_info.get("properties", {})
            if isinstance(props, dict):
                write_wiff_properties(handle, f"Experiment {row.get('index', '')} FirstSpectrumInfo Properties", props)


def write_wiff_summary(data: WiffFile, output_dir: str) -> Tuple[Path, Path]:
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    stem = data.path.stem
    summary_txt_path = out / f"{stem}.summary.txt"
    summary_json_path = out / f"{stem}.summary.json"

    experiments = [wiff_experiment_record(data, idx) for idx in range(data.experiment_count)]
    ms1_experiments = [row for row in experiments if row.get("ms_level") == 1]
    ms2_experiments = [row for row in experiments if row.get("ms_level") == 2]
    first_ms1 = int(ms1_experiments[0]["index"]) if ms1_experiments else None
    first_ms2 = int(ms2_experiments[0]["index"]) if ms2_experiments else None
    representative_ms1 = wiff_representative_spectrum(data, first_ms1)
    representative_ms2 = wiff_representative_spectrum(data, first_ms2)
    sidecars = wiff_sidecar_records(data.path)
    max_cycle_count = data.max_scan_count()
    custom_fields = wiff_sample_custom_fields(data)
    sample_details_properties = dump_dotnet_properties(_safe_attr(data.sample, "Details"), max_value_len=8000)
    basic_sample_infos = wiff_basic_sample_infos(data)

    summary_json = {
        "schema": {
            "name": "apu_export_wiff_summary",
            "version": "1.0",
            "source_type": "sciex_wiff",
        },
        "input": {
            "wiff_path": data.wiff_path,
            "dll_dir": str(data.dll_dir),
            "sidecar_files": sidecars,
        },
        "summary": {
            "creation_date": data.creation_date(),
            "sample_count": data.sample_count,
            "selected_sample_index": data.sample_index,
            "instrument_name": data.instrument_name(),
            "experiment_count": data.experiment_count,
            "ms1_experiment_count": len(ms1_experiments),
            "ms2_experiment_count": len(ms2_experiments),
            "max_cycle_count": max_cycle_count,
            "total_spectrum_slots": data.experiment_count * max_cycle_count,
        },
        "sample": {
            "has_mass_spectrometer_data": json_safe_value(_safe_attr(data.sample, "HasMassSpectrometerData")),
            "sample_state": json_safe_value(_safe_attr(data.sample, "SampleState")),
            "has_adc_data": json_safe_value(_safe_attr(data.sample, "HasADCData")),
            "has_dad_data": json_safe_value(_safe_attr(data.sample, "HasDADData")),
            "custom_fields": custom_fields,
            "details_properties": sample_details_properties,
            "basic_sample_infos": basic_sample_infos,
        },
        "experiments": experiments,
        "representative_spectra": {
            "ms1": representative_ms1,
            "ms2": representative_ms2,
        },
    }

    with summary_json_path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(summary_json, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    with summary_txt_path.open("w", encoding="utf-8", newline="\n") as handle:
        write_block(handle, "WIFF FILE COMMON INFORMATION")
        handle.write(f"Path\t{data.wiff_path}\n")
        handle.write(f"DLLDir\t{data.dll_dir}\n")
        handle.write(f"CreationDate\t{data.creation_date()}\n")
        handle.write(f"SampleCount\t{data.sample_count}\n")
        handle.write(f"SelectedSampleIndex\t{data.sample_index}\n")
        handle.write(f"InstrumentName\t{data.instrument_name()}\n")
        handle.write(f"ExperimentCount\t{data.experiment_count}\n")
        handle.write(f"MS1ExperimentCount\t{len(ms1_experiments)}\n")
        handle.write(f"MS2ExperimentCount\t{len(ms2_experiments)}\n")
        handle.write(f"MaxCycleCount\t{max_cycle_count}\n")
        handle.write(f"TotalSpectrumSlots\t{data.experiment_count * max_cycle_count}\n")

        write_block(handle, "WIFF SIDE FILES")
        if sidecars:
            handle.write("SizeBytes\tName\tPath\n")
            for item in sidecars:
                handle.write(f"{item['size_bytes']}\t{item['name']}\t{item['path']}\n")
        else:
            handle.write("<none found>\n")

        write_block(handle, "SAMPLE INFORMATION")
        handle.write(f"HasMassSpectrometerData\t{_safe_attr(data.sample, 'HasMassSpectrometerData')}\n")
        handle.write(f"SampleState\t{_safe_attr(data.sample, 'SampleState')}\n")
        handle.write(f"HasADCData\t{_safe_attr(data.sample, 'HasADCData')}\n")
        handle.write(f"HasDADData\t{_safe_attr(data.sample, 'HasDADData')}\n")

        write_block(handle, "SAMPLE CUSTOM FIELDS")
        if custom_fields:
            handle.write("Index\tName\tValue\n")
            for field in custom_fields:
                handle.write(f"{field.get('index', '')}\t{field.get('name', '')}\t{field.get('value', '')}\n")
        else:
            handle.write("<empty>\n")

        write_block(handle, "SAMPLE DETAILS PROPERTIES")
        if sample_details_properties:
            for key in sorted(sample_details_properties):
                handle.write(f"{key}\t{sample_details_properties[key]}\n")
        else:
            handle.write("<empty>\n")

        write_block(handle, "EXPERIMENT OVERVIEW")
        handle.write("Index\tMSLevel\tName\tExperimentType\tSpectrumType\tNumberOfScans\tStartMass\tEndMass\tIsSwath\tMethodFillTime\tParentMZFromName\n")
        for row in experiments:
            handle.write(
                f"{row.get('index', '')}\t{row.get('ms_level', '')}\t{row.get('name', '')}\t{row.get('experiment_type', '')}\t"
                f"{row.get('spectrum_type', '')}\t{row.get('number_of_scans', '')}\t{row.get('start_mass', '')}\t"
                f"{row.get('end_mass', '')}\t{row.get('is_swath', '')}\t{row.get('method_fill_time', '')}\t"
                f"{row.get('parent_mz_from_experiment_name', '')}\n"
            )

        write_wiff_spectrum_summary(handle, "REPRESENTATIVE MS1 SPECTRUM", representative_ms1)
        write_wiff_spectrum_summary(handle, "REPRESENTATIVE MS2 SPECTRUM", representative_ms2)

    return summary_txt_path, summary_json_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ApuExport: Thermo RAW / Bruker timsTOF .d / SCIEX WIFF / mzML / existing MS1-MS2 pair summary and exporter.")
    parser.add_argument("--input", required=True, help="Input Thermo .raw, Bruker .d, SCIEX .wiff, mzML, or existing .ms1/.ms2 file")
    parser.add_argument("--output-dir", help="Output directory; default is the input file/directory parent")
    parser.add_argument("--summary", action="store_true", help="Write <inputname>.summary.txt and <inputname>.summary.json")
    parser.add_argument("--export-ms", action="store_true", help="Export centroid peak arrays to <inputname>.ms1 and <inputname>.ms2")
    parser.add_argument("--header-only", action="store_true", help="With --export-ms, write only scan headers/statistics and skip peak lists")
    parser.add_argument("--export-mzml", action="store_true", help="Export spectra to <inputname>.mzML")
    parser.add_argument("--export-mgf", action="store_true", help="Export MS/MS spectra to <inputname>.mgf")
    parser.add_argument("--workers", type=int, default=1, help="Worker processes for --export-ms, --export-mzml, and --export-mgf; default: 1")
    parser.add_argument("--export-chunk-size", type=int, default=3000, help="Spectra per parallel export chunk; default: 3000")
    parser.add_argument("--mz-decimals", type=int, default=5, help="Decimal places for exported peak m/z values; default: 5")
    parser.add_argument("--intensity-decimals", type=int, default=1, help="Decimal places for exported peak intensity values; default: 1")
    return parser


def input_kind(input_path: Path) -> str:
    if input_path.is_file() and input_path.suffix.lower() == ".raw":
        return "raw"
    if input_path.is_file() and input_path.suffix.lower() == ".wiff":
        return "wiff"
    if input_path.is_file() and input_path.suffix.lower() == ".mzml":
        return "mzml"
    if input_path.is_file() and input_path.suffix.lower() in (".ms1", ".ms2"):
        return "ms_pair"
    if input_path.is_dir() and input_path.suffix.lower() == ".d":
        return "d"
    raise ValueError(f"Input must be a Thermo .raw file, Bruker .d directory, SCIEX .wiff file, mzML file, or existing .ms1/.ms2 file: {input_path}")


def resolve_ms_pair_input(input_path: Path) -> Tuple[Path, Path]:
    suffix = input_path.suffix.lower()
    if suffix == ".ms1":
        ms1_path = input_path
        ms2_path = input_path.with_suffix(".ms2")
    elif suffix == ".ms2":
        ms1_path = input_path.with_suffix(".ms1")
        ms2_path = input_path
    else:
        raise ValueError(f"Input must be an .ms1 or .ms2 file: {input_path}")
    missing = [str(path) for path in (ms1_path, ms2_path) if not path.is_file()]
    if missing:
        raise FileNotFoundError("MS1/MS2 input requires paired files in the same directory. Missing: " + "; ".join(missing))
    return ms1_path, ms2_path


def count_ms_text_scans(path: Path) -> int:
    count = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if line.startswith("S\t"):
                count += 1
    return count


def write_ms_pair_summary(ms1_path: Path, ms2_path: Path, output_dir: str) -> Tuple[Path, Path]:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = ms1_path.stem
    n_ms1 = count_ms_text_scans(ms1_path)
    n_ms2 = count_ms_text_scans(ms2_path)
    summary_txt_path = out / f"{stem}.summary.txt"
    summary_json_path = out / f"{stem}.summary.json"
    summary_json = {
        "schema_version": 1,
        "source": {
            "type": "ms_pair",
            "ms1_path": str(ms1_path),
            "ms2_path": str(ms2_path),
        },
        "ms": {
            "ms1_scans": n_ms1,
            "ms2_scans": n_ms2,
        },
    }
    with summary_json_path.open("w", encoding="utf-8") as handle:
        json.dump(summary_json, handle, ensure_ascii=False, indent=2)
    with summary_txt_path.open("w", encoding="utf-8") as handle:
        write_block(handle, "MS1/MS2 PAIR SUMMARY")
        handle.write(f"MS1Path\t{ms1_path}\n")
        handle.write(f"MS2Path\t{ms2_path}\n")
        handle.write(f"MS1Scans\t{n_ms1}\n")
        handle.write(f"MS2Scans\t{n_ms2}\n")
    return summary_txt_path, summary_json_path


def export_ms_pair(ms1_path: Path, ms2_path: Path, output_dir: str) -> Tuple[Path, Path, int, int]:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    target_ms1 = out / ms1_path.name
    target_ms2 = out / ms2_path.name
    if ms1_path.resolve() != target_ms1.resolve():
        shutil.copy2(ms1_path, target_ms1)
    if ms2_path.resolve() != target_ms2.resolve():
        shutil.copy2(ms2_path, target_ms2)
    return target_ms1, target_ms2, count_ms_text_scans(target_ms1), count_ms_text_scans(target_ms2)

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not (args.summary or args.export_ms or args.export_mzml or args.export_mgf):
        parser.error("choose at least one action: --summary, --export-ms, --export-mzml, or --export-mgf")
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.export_chunk_size < 1:
        parser.error("--export-chunk-size must be >= 1")
    if args.mz_decimals < 0:
        parser.error("--mz-decimals must be >= 0")
    if args.intensity_decimals < 0:
        parser.error("--intensity-decimals must be >= 0")
    input_path = Path(args.input).resolve()
    if not input_path.exists():
        raise FileNotFoundError(input_path)
    kind = input_kind(input_path)
    output_dir = Path(args.output_dir).resolve() if args.output_dir else input_path.parent

    if kind == "mzml":
        if args.summary or args.export_mzml or args.export_mgf:
            raise ValueError("mzML input currently supports --export-ms only")
        data = MzmlFile(str(input_path))
        try:
            ms1_path, ms2_path, n_ms1, n_ms2 = export_mzml_ms(
                data,
                str(output_dir),
                workers=args.workers,
                mz_decimals=args.mz_decimals,
                intensity_decimals=args.intensity_decimals,
                header_only=args.header_only,
                export_chunk_size=args.export_chunk_size,
            )
            print(f"Exported MS1: {ms1_path} ({n_ms1} scans)")
            print(f"Exported MS2: {ms2_path} ({n_ms2} scans)")
        finally:
            data.close()
        return 0
    if kind == "ms_pair":
        ms1_path, ms2_path = resolve_ms_pair_input(input_path)
        if args.header_only:
            print("Existing MS1/MS2 input is already exported; --header-only is ignored.")
        if args.summary:
            summary_txt_path, summary_json_path = write_ms_pair_summary(ms1_path, ms2_path, str(output_dir))
            print(f"Wrote MS1/MS2 summary text: {summary_txt_path}")
            print(f"Wrote MS1/MS2 summary json: {summary_json_path}")
        if args.export_ms:
            out_ms1, out_ms2, n_ms1, n_ms2 = export_ms_pair(ms1_path, ms2_path, str(output_dir))
            print(f"Using MS1: {out_ms1} ({n_ms1} scans)")
            print(f"Using MS2: {out_ms2} ({n_ms2} scans)")
        if args.export_mzml or args.export_mgf:
            raise ValueError("--export-mzml and --export-mgf are not supported for existing .ms1/.ms2 input")
        return 0
    if kind == "raw":
        raw = ThermoRaw(str(input_path))
        try:
            if args.summary:
                summary_txt_path, summary_json_path = write_summary(raw, str(output_dir))
                print(f"Wrote summary text: {summary_txt_path}")
                print(f"Wrote summary json: {summary_json_path}")
            if args.export_ms:
                ms1_path, ms2_path, n_ms1, n_ms2 = export_ms(
                    raw,
                    str(output_dir),
                    workers=args.workers,
                    mz_decimals=args.mz_decimals,
                    intensity_decimals=args.intensity_decimals,
                    header_only=args.header_only,
                    export_chunk_size=args.export_chunk_size,
                )
                print(f"Exported MS1: {ms1_path} ({n_ms1} scans)")
                print(f"Exported MS2: {ms2_path} ({n_ms2} scans)")
            if args.export_mzml:
                mzml_path, n_spectra = export_raw_mzml(raw, str(output_dir), workers=args.workers, export_chunk_size=args.export_chunk_size)
                print(f"Exported mzML: {mzml_path} ({n_spectra} spectra)")
            if args.export_mgf:
                mgf_path, n_spectra = export_raw_mgf(
                    raw,
                    str(output_dir),
                    workers=args.workers,
                    mz_decimals=args.mz_decimals,
                    intensity_decimals=args.intensity_decimals,
                    export_chunk_size=args.export_chunk_size,
                )
                print(f"Exported MGF: {mgf_path} ({n_spectra} spectra)")
        finally:
            raw.close()
    elif kind == "d":
        data = BrukerD(str(input_path), load_reader=args.export_ms or args.export_mzml or args.export_mgf)
        try:
            if args.summary:
                summary_txt_path, summary_json_path = write_d_summary(data, str(output_dir))
                print(f"Wrote summary text: {summary_txt_path}")
                print(f"Wrote summary json: {summary_json_path}")
            if args.export_ms:
                ms1_path, ms2_path, n_ms1, n_ms2 = export_d_ms(
                    data,
                    str(output_dir),
                    workers=args.workers,
                    mz_decimals=args.mz_decimals,
                    intensity_decimals=args.intensity_decimals,
                    header_only=args.header_only,
                    export_chunk_size=args.export_chunk_size,
                )
                print(f"Exported MS1: {ms1_path} ({n_ms1} frames)")
                print(f"Exported MS2: {ms2_path} ({n_ms2} frames)")
            if args.export_mzml:
                mzml_path, n_spectra = export_d_mzml(data, str(output_dir), workers=args.workers, export_chunk_size=args.export_chunk_size)
                print(f"Exported mzML: {mzml_path} ({n_spectra} spectra)")
            if args.export_mgf:
                mgf_path, n_spectra = export_d_mgf(
                    data,
                    str(output_dir),
                    workers=args.workers,
                    mz_decimals=args.mz_decimals,
                    intensity_decimals=args.intensity_decimals,
                    export_chunk_size=args.export_chunk_size,
                )
                print(f"Exported MGF: {mgf_path} ({n_spectra} spectra)")
        finally:
            data.close()
    elif kind == "wiff":
        data = WiffFile(str(input_path))
        try:
            if args.summary:
                summary_txt_path, summary_json_path = write_wiff_summary(data, str(output_dir))
                print(f"Wrote WIFF summary text: {summary_txt_path}")
                print(f"Wrote WIFF summary json: {summary_json_path}")
            if args.export_ms:
                ms1_path, ms2_path, n_ms1, n_ms2 = export_wiff_ms(
                    data,
                    str(output_dir),
                    workers=args.workers,
                    mz_decimals=args.mz_decimals,
                    intensity_decimals=args.intensity_decimals,
                    header_only=args.header_only,
                    export_chunk_size=args.export_chunk_size,
                )
                print(f"Exported WIFF MS1: {ms1_path} ({n_ms1} scans)")
                print(f"Exported WIFF MS2: {ms2_path} ({n_ms2} scans)")
            if args.export_mzml:
                mzml_path, n_spectra = export_wiff_mzml(data, str(output_dir), workers=args.workers, export_chunk_size=args.export_chunk_size)
                print(f"Exported WIFF mzML: {mzml_path} ({n_spectra} spectra)")
            if args.export_mgf:
                mgf_path, n_spectra = export_wiff_mgf(
                    data,
                    str(output_dir),
                    workers=args.workers,
                    mz_decimals=args.mz_decimals,
                    intensity_decimals=args.intensity_decimals,
                    export_chunk_size=args.export_chunk_size,
                )
                print(f"Exported WIFF MGF: {mgf_path} ({n_spectra} spectra)")
        finally:
            data.close()
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())

