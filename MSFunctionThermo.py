

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
from contextlib import suppress
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from MSData import CDataMsXSpectrum, CDataPack, CDataThermoReader
try:
    from native._centroid2d_accel import centroid2d as _thermo_raw_centroid_2d_native
except ImportError:
    _thermo_raw_centroid_2d_native = None
from MSFunctionCommon import CFunctionSpectrumExport
from MSLogging import logProgress, logToUser
from MSSystem import (DEFAULT_MS_X_WORKER_CAP, IO_SUFFIX_MGF, IO_SUFFIX_MS1, IO_SUFFIX_MS2,
                       IO_SUFFIX_MZML, IO_SUFFIX_SUMMARY_JSON,
                       IO_SUFFIX_SUMMARY_TEXT, MASS_PROTON)
from MSTool import (CToolCountingUtf8Writer, toolAppendTextFile,
                     toolCallMethod, toolConvertFloatValue,
                     toolConvertSafeText, toolCreateTemporaryDir,
                     toolFindVendorLibDirs,
                     toolGetDotNetCollectionItems, toolGetDotNetProperties,
                     toolGetIntProperty, toolGetProgramDir, toolWriteBlock,
                     toolWriteKeyValues)


class CFunctionThermoReader:
    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def __getattr__(self, name):

        return getattr(self.dp.myTHERMO, name)

    @property
    def raw_path(self) -> str:

        return str(self.dp.myRUN.path_input)

    @property
    def centroid_enabled(self) -> bool:

        return bool(self.dp.myCFG.centroid)

    def open(self, raw_path: str, dll_dir: Optional[str] = None, centroid: bool = False):

        # 打开 Thermo RAW 文件并初始化读取器。
        raw_path = str(Path(raw_path).resolve())
        thermo_fisher, scan_event_base, raw_file_reader_adapter, dll_dir = self.__soldierLoadVendorAPI(dll_dir)
        source = raw_file_reader_adapter.FileFactory(raw_path)
        if not source.IsOpen:
            raise RuntimeError(f"Cannot open RAW file: {raw_path}")
        source.SelectInstrument(thermo_fisher.CommonCore.Data.Business.Device.MS, 1)
        first_scan = int(source.RunHeaderEx.FirstSpectrum)
        last_scan = int(source.RunHeaderEx.LastSpectrum)
        try:
            creation_date = toolConvertSafeText(source.CreationDate)
        except Exception:
            creation_date = ""
        try:
            comment = toolConvertSafeText(source.FileHeader.Comment1)
        except Exception:
            comment = ""
        try:
            names = source.GetAllInstrumentNamesFromInstrumentMethod()
            instrument_names = " -> ".join(toolConvertSafeText(names[i]) for i in range(names.Length))
        except Exception:
            instrument_names = ""
        self.dp.myRUN.path_input = Path(raw_path)
        self.dp.myCFG.centroid = int(bool(centroid))
        self.dp.myTHERMO = CDataThermoReader(
            dll_dir=dll_dir,
            thermo_fisher=thermo_fisher,
            scan_event_base=scan_event_base,
            source=source,
            first_scan=first_scan,
            last_scan=last_scan,
            creation_date=creation_date,
            comment=comment,
            instrument_names=instrument_names,
        )

    def msOrder(self, scan: int) -> int:

        # 读取指定扫描或实验的 MS 级别。
        scan = int(scan)
        if scan not in self.ms_order_cache:
            self.ms_order_cache[scan] = int(self.scan_event_base(self.source.GetScanEventForScanNumber(scan)).MSOrder)
        return self.ms_order_cache[scan]

    def trailer(self, scan: int) -> Dict[str, str]:

        # 处理扫描附加信息。
        data = self.source.GetTrailerExtraInformation(scan)
        out: Dict[str, str] = {}
        for i in range(data.Length):
            out[toolConvertSafeText(data.Labels[i]).strip()] = toolConvertSafeText(data.Values[i]).strip()
        return out

    def thermoRawScanPeaks(self, scan: int, scan_stats: Optional[object] = None) -> Tuple[List[float], List[float]]:

        # 获取 Thermo RAW 扫描的质心峰，并复用调用方提供的扫描统计信息。
        
        stats = scan_stats if scan_stats is not None else self.source.GetScanStatsForScanNumber(scan)
        if stats.IsCentroidScan:
            seg = self.source.GetSegmentedScanFromScanNumber(scan, stats)
            return [float(seg.Positions[index]) for index in range(seg.Positions.Length)], [float(seg.Intensities[index]) for index in range(seg.Intensities.Length)]
        if self.centroid_enabled:
            seg = self.source.GetSegmentedScanFromScanNumber(scan, stats)
            mzs = [float(seg.Positions[index]) for index in range(seg.Positions.Length)]
            intensities = [float(seg.Intensities[index]) for index in range(seg.Intensities.Length)]
            return CFunctionThermoCentroid.centroidThermoRawProfile2D(mzs, intensities)
        scan_obj = self.thermo_fisher.CommonCore.Data.Business.Scan.FromFile(self.source, scan)
        if scan_obj.HasCentroidStream:
            stream = self.source.GetCentroidStream(scan, False)
            return [float(stream.Masses[index]) for index in range(stream.Masses.Length)], [float(stream.Intensities[index]) for index in range(stream.Intensities.Length)]
        seg = self.source.GetSegmentedScanFromScanNumber(scan, stats)
        return [float(seg.Positions[index]) for index in range(seg.Positions.Length)], [float(seg.Intensities[index]) for index in range(seg.Intensities.Length)]

    def isolationWidth(self, scan: int, scan_event: Optional[object] = None) -> Optional[float]:

        # 处理隔离宽度。
        try:
            event = scan_event if scan_event is not None else self.scan_event_base(self.source.GetScanEventForScanNumber(scan))
            return float(event.GetIsolationWidth(0))
        except Exception:
            return None

    def activationType(self, scan: int, scan_event: Optional[object] = None) -> str:

        # 判断活化。
        try:
            event = scan_event if scan_event is not None else self.scan_event_base(self.source.GetScanEventForScanNumber(scan))
            return toolConvertSafeText(event.GetActivationType(0))
        except Exception:
            return ""

    @staticmethod
    def __soldierLoadVendorAPI(dll_dir: Optional[str] = None):

        # 加载当前厂商文件读取所需的 SDK 接口。
        last_error: Optional[Exception] = None
        for folder in toolFindVendorLibDirs(toolGetProgramDir(), dll_dir):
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
                from ThermoFisher.CommonCore.Data.Interfaces import \
                    IScanEventBase  # type: ignore
                from ThermoFisher.CommonCore.RawFileReader import \
                    RawFileReaderAdapter  # type: ignore
                return ThermoFisher, IScanEventBase, RawFileReaderAdapter, folder
            except Exception as error:  # pragma: no cover - depends on local DLL runtime
                last_error = error
        detail = f" Last error: {last_error}" if last_error else ""
        searched_dirs = "; ".join(str(folder) for folder in toolFindVendorLibDirs(toolGetProgramDir(), dll_dir))
        raise RuntimeError("Cannot load Thermo RawFileReader DLLs. Searched DLL directories: " + searched_dirs + "." + detail)



class CFunctionRawExport:

    @staticmethod
    def exportMS(raw: CFunctionThermoReader, out_dir: str, workers: int = 0, mz_decimals: int = 5, intensity_decimals: int = 1, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:

        # 将 Thermo RAW 中的实验谱导出为 MS1/MS2 文件。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionRawExport.__captainExportMSSingle(raw, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
        return CFunctionRawExport.__captainExportMSParallel(raw, out_dir, workers, mz_decimals, intensity_decimals, header_only=header_only, export_chunk_size=export_chunk_size)

    @staticmethod
    def exportThermoMzML(raw: CFunctionThermoReader, out_dir: str, workers: int = 0, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 将 Thermo RAW 中的实验谱导出为 mzML。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionRawExport.__captainExportThermoMzMLSingle(raw, out_dir)
        return CFunctionRawExport.__captainExportThermoMzMLParallel(raw, out_dir, workers, export_chunk_size=export_chunk_size)

    @staticmethod
    def exportThermoMGF(raw: CFunctionThermoReader, out_dir: str, workers: int = 0, mz_decimals: int = 5, intensity_decimals: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 将 Thermo RAW 中的实验谱导出为 MGF。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionRawExport.__captainExportThermoMGFSingle(raw, out_dir, mz_decimals, intensity_decimals)
        return CFunctionRawExport.__captainExportThermoMGFParallel(raw, out_dir, workers, mz_decimals, intensity_decimals, export_chunk_size=export_chunk_size)

    @staticmethod
    def buildMSX(
        raw: CFunctionThermoReader,
        workers: int = 0,
        export_chunk_size: int = 1000,
        out_dir: str | Path | None = None,
    ) -> Path:

        # 把 Thermo RAW 实验谱转换为 .ms.x 缓存。
        from MSFunctionMsX import CFunctionMsX

        path_default = CFunctionMsX.defaultPath(raw.raw_path)
        path_output = (
            Path(out_dir).expanduser().resolve() / path_default.name
            if out_dir is not None and str(out_dir).strip()
            else path_default
        )
        metadata = {
            "source": {"vendor": "Thermo", "path": str(raw.raw_path),
                       "size_bytes": Path(raw.raw_path).stat().st_size,
                       "mtime_ns": Path(raw.raw_path).stat().st_mtime_ns},
            "processing": {"centroid": bool(raw.centroid_enabled)},
            "raw_precursors": {"schema": "thermo_raw_precursors/1",
                               "basis": "selected_ion_mz", "hypotheses_enumerated": False},
        }
        chunk_size = max(1, int(export_chunk_size))
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers, auto_cap=DEFAULT_MS_X_WORKER_CAP)
        scan_count = max(0, int(raw.last_scan) - int(raw.first_scan) + 1)

        if workers > 1 and scan_count > chunk_size:
            options = {"dll_dir": str(raw.dll_dir or ""), "centroid": bool(raw.centroid_enabled)}
            jobs = [
                ((
                    str(raw.raw_path),
                    options,
                    (first_scan, min(first_scan + chunk_size - 1, int(raw.last_scan))),
                ), min(chunk_size, int(raw.last_scan) - first_scan + 1))
                for first_scan in range(int(raw.first_scan), int(raw.last_scan) + 1, chunk_size)
            ]
            return CFunctionMsX.buildParallelParts(
                path_output, metadata, jobs, workers, CFunctionRawExport.buildMSXParts
            )

        return CFunctionMsX.build(path_output, metadata, CFunctionRawExport.__captainIterMsx(raw))

    @staticmethod
    def buildMSXParts(jobs) -> List[Tuple[int, Dict[str, Any]]]:

        # 每个子进程只打开一次 RAW Reader，连续生成分配到的容器分片。
        from MSFunctionMsX import CFunctionMsXV5

        if not jobs:
            return []
        raw_path, options, _, _, _ = jobs[0][1]
        workerDP = CDataPack()
        functionThermoReader = CFunctionThermoReader(workerDP)
        functionThermoReader.open(raw_path, options.get("dll_dir") or None, centroid=options["centroid"])
        results: List[Tuple[int, Dict[str, Any]]] = []
        try:
            for index, (_, _, selection, part_path, context_start) in jobs:
                first_scan, last_scan = selection
                spectra = CFunctionRawExport.__captainIterMsx(
                    functionThermoReader, first_scan, last_scan, report_progress=False)
                results.append((index, CFunctionMsXV5.buildPart(Path(part_path), spectra, context_start)))
        finally:
            with suppress(Exception):
                functionThermoReader.source.Dispose()
        return results

    @staticmethod
    def __soldierFirstExisting(trailer: Dict[str, str], names: Sequence[str]) -> Optional[str]:

        # 查找存在。
        lower = {k.lower(): v for k, v in trailer.items()}
        for name in names:
            if name.lower() in lower:
                return lower[name.lower()]
        for key, value in lower.items():
            if any(name.lower() in key for name in names):
                return value
        return None

    @staticmethod
    def __soldierFirstExact(trailer: Dict[str, str], names: Sequence[str]) -> Optional[str]:

        # 查找精确匹配。
        normalized = {k.rstrip(":").strip().lower(): v for k, v in trailer.items()}
        for name in names:
            key = name.rstrip(":").strip().lower()
            if key in normalized:
                return normalized[key]
        return None

    @staticmethod
    def __soldierActivationCenterFromFilter(scan_filter: str) -> Optional[float]:

        # 处理活化中心筛选条件。
        match = re.search(r"ms2\s+([0-9]+(?:\.[0-9]+)?)@", scan_filter, flags=re.IGNORECASE)
        if match:
            return toolConvertFloatValue(match.group(1))
        return None

    @staticmethod
    def __soldierScanStatFloat(stats: object, name: str) -> Optional[float]:

        # 处理扫描统计信息浮点数。
        try:
            return float(getattr(stats, name))
        except Exception:
            return None

    @staticmethod
    def __soldierThermoAcquisitionType(raw: CFunctionThermoReader, max_ms2_samples: int = 250) -> str:

        # 判断Thermo采集模式。
        samples: List[Tuple[str, Optional[float]]] = []
        for scan in range(raw.first_scan, raw.last_scan + 1):
            if raw.msOrder(scan) != 2:
                continue
            samples.append((toolConvertSafeText(raw.source.GetScanEventStringForScanNumber(scan)), raw.isolationWidth(scan)))
            if len(samples) >= max_ms2_samples:
                break
        return CFunctionSpectrumExport.acquisitionTypeFromMS2Samples(samples)

    @staticmethod
    def __soldierWriteExportHeaders(raw: CFunctionThermoReader, handles: Sequence[object]) -> None:

        # 写入导出headers。
        CFunctionSpectrumExport.writeStandardExportHeaders(
            handles,
            raw.creation_date,
            Path(raw.raw_path).name,
            CFunctionSpectrumExport.headerInstrumentName("Thermo", raw.instrument_names, "Thermo_RAW"),
            CFunctionSpectrumExport.headerDurationSeconds(
                (float(raw.source.RetentionTimeFromScanNumber(raw.first_scan)) * 60.0),
                (float(raw.source.RetentionTimeFromScanNumber(raw.last_scan)) * 60.0),
            ),
            CFunctionRawExport.__soldierThermoAcquisitionType(raw),
            raw.comment,
        )

    @staticmethod
    def __soldierWriteExportScan(
        raw: CFunctionThermoReader,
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

        # 写入导出扫描。
        scan_id = str(scan).zfill(width)
        rt = (float(raw.source.RetentionTimeFromScanNumber(scan)) * 60.0)
        trailer = raw.trailer(scan)
        stats = raw.source.GetScanStatsForScanNumber(scan)
        mzs, intensities = raw.thermoRawScanPeaks(scan, scan_stats=stats)
        number_of_peaks, calc_bpi, calc_bpm, calc_tic = CFunctionSpectrumExport.sequencePeakStats(mzs, intensities)
        bpi = CFunctionRawExport.__soldierScanStatFloat(stats, "BasePeakIntensity")
        if bpi is None:
            bpi = calc_bpi
        bpm = CFunctionRawExport.__soldierScanStatFloat(stats, "BasePeakMass")
        if bpm is None:
            bpm = calc_bpm
        tic = CFunctionRawExport.__soldierScanStatFloat(stats, "TIC")
        if tic is None:
            tic = calc_tic
        ion_injection_time_milliseconds = CFunctionRawExport.__soldierFirstExact(trailer, ["Ion Injection Time (ms)", "Ion Injection Time"])
        if order == 1:
            ms1.write(f"S\t{scan_id}\t{scan_id}\n")
            ms1.write(f"I\tNativeID\tcontrollerType=0 controllerNumber=1 scan={scan}\n")
            ms1.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
            ms1.write(f"I\tRetTime\t{rt:.6f}\n")
            ms1.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
            ms1.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
            ms1.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
            ms1.write(f"I\tIonInjectionTime\t{ion_injection_time_milliseconds or ''}\n")
            ms1.write(f"I\tInstrumentType\t{toolConvertSafeText(raw.source.GetScanEventStringForScanNumber(scan))}\n")
            if not header_only:
                CFunctionSpectrumExport.writePeakLines(ms1, mzs, intensities, mz_decimals, intensity_decimals)
            return 1, 0
        if order == 2:
            scan_filter = toolConvertSafeText(raw.source.GetScanEventStringForScanNumber(scan))
            scan_event = raw.scan_event_base(raw.source.GetScanEventForScanNumber(scan))
            activation_center = CFunctionRawExport.__soldierActivationCenterFromFilter(scan_filter)
            activation_center_text = format(activation_center, f'.{mz_decimals}f') if activation_center is not None else ''
            charge = int(toolConvertFloatValue(CFunctionRawExport.__soldierFirstExisting(trailer, ["Charge State", "Charge"])) or 0)
            mono_mz = toolConvertFloatValue(CFunctionRawExport.__soldierFirstExact(trailer, ["Monoisotopic M/Z", "Monoisotopic Mass", "Precursor Mass"]))
            mono_mz_text = format(mono_mz, f'.{mz_decimals}f') if mono_mz is not None and mono_mz > 0 else ""
            precursor_mh = ""
            if mono_mz and charge:
                precursor_mh = f"{mono_mz * charge - (charge - 1) * MASS_PROTON:.7f}"
            ms2.write(f"S\t{scan_id}\t{scan_id}\t{activation_center_text}\n")
            ms2.write(f"I\tNativeID\tcontrollerType=0 controllerNumber=1 scan={scan}\n")
            ms2.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
            ms2.write(f"I\tRetTime\t{rt:.6f}\n")
            ms2.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
            ms2.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
            ms2.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
            ms2.write(f"I\tIonInjectionTime\t{ion_injection_time_milliseconds or ''}\n")
            ms2.write(f"I\tActivationType\t{raw.activationType(scan, scan_event=scan_event)}\n")
            ms2.write(f"I\tInstrumentType\t{scan_filter}\n")
            ms2.write(f"I\tPrecursorScan\t{last_ms1_scan}\n")
            ms2.write(f"I\tActivationCenter\t{activation_center_text}\n")
            ms2.write(f"I\tIsolationWidth\t{raw.isolationWidth(scan, scan_event=scan_event)}\n")
            ms2.write(f"I\tMonoisotopicMz\t{mono_mz_text}\n")
            ms2.write(f"Z\t{charge}\t{precursor_mh}\n")
            if not header_only:
                CFunctionSpectrumExport.writePeakLines(ms2, mzs, intensities, mz_decimals, intensity_decimals)
            return 0, 1
        return 0, 0

    @staticmethod
    def __soldierBuildExportPlan(raw: CFunctionThermoReader) -> List[Tuple[int, int, int]]:

        # 保留仪器原始扫描号，并为每张 MS2 记录最近的实验 MS1 扫描。
        # 按 Thermo 扫描号和 MS 级别生成导出计划。
        plan: List[Tuple[int, int, int]] = []
        last_ms1_scan = raw.first_scan
        total = raw.last_scan - raw.first_scan + 1
        for idx, scan in enumerate(range(raw.first_scan, raw.last_scan + 1), start=1):
            if idx == 1 or idx % 1000 == 0 or idx == total:
                logProgress("Thermo plan", idx, total, final=(idx == total))
            order = raw.msOrder(scan)
            if order == 1:
                last_ms1_scan = scan
                plan.append((scan, order, last_ms1_scan))
            elif order == 2:
                plan.append((scan, order, last_ms1_scan))
        return plan

    @staticmethod
    def runExportMSWorker(
        raw_path: str,
        dll_dir: Optional[str],
        tmp_dir: str,
        stem: str,
        width: int,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int, int]]]],
        header_only: bool,
        centroid: bool,
    ) -> List[Tuple[int, str, str, int, int]]:

        # 在工作进程中导出分配到的 Thermo 扫描分片。
        workerDP = CDataPack()
        functionThermoReader = CFunctionThermoReader(workerDP)
        functionThermoReader.open(raw_path, dll_dir, centroid=centroid)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        results: List[Tuple[int, str, str, int, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_ms1 = part_dir / f"{chunk_id:04d}.ms1.part"
                part_ms2 = part_dir / f"{chunk_id:04d}.ms2.part"
                n_ms1 = 0
                n_ms2 = 0
                with part_ms1.open("w", encoding="utf-8", newline="\n") as ms1, part_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
                    for scan, order, last_ms1_scan in chunk:
                        add_ms1, add_ms2 = CFunctionRawExport.__soldierWriteExportScan(functionThermoReader, ms1, ms2, scan, order, last_ms1_scan, width, mz_decimals, intensity_decimals, header_only)
                        n_ms1 += add_ms1
                        n_ms2 += add_ms2
                results.append((chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2))
        finally:
            with suppress(Exception):
                functionThermoReader.source.Dispose()
        return results

    @staticmethod
    def __captainExportMSSingle(raw: CFunctionThermoReader, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False) -> Tuple[Path, Path, int, int]:

        # 协调导出mssingle相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(raw.raw_path).stem
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        width = max(6, len(str(raw.last_scan)))
        n_ms1 = 0
        n_ms2 = 0
        last_ms1_scan = raw.first_scan
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            CFunctionRawExport.__soldierWriteExportHeaders(raw, (ms1, ms2))
            total = raw.last_scan - raw.first_scan + 1
            for idx, scan in enumerate(range(raw.first_scan, raw.last_scan + 1), start=1):
                order = raw.msOrder(scan)
                if idx == 1 or idx % 1000 == 0 or idx == total:
                    logProgress("Thermo MS1/MS2", idx, total, final=(idx == total))
                if order not in (1, 2):
                    continue
                if order == 1:
                    last_ms1_scan = scan
                add_ms1, add_ms2 = CFunctionRawExport.__soldierWriteExportScan(raw, ms1, ms2, scan, order, last_ms1_scan, width, mz_decimals, intensity_decimals, header_only)
                n_ms1 += add_ms1
                n_ms2 += add_ms2
        return ms1_path, ms2_path, n_ms1, n_ms2

    @staticmethod
    def __captainExportMSParallel(raw: CFunctionThermoReader, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:

        # 协调导出msparallel相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(raw.raw_path).stem
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        width = max(6, len(str(raw.last_scan)))

        plan = CFunctionRawExport.__soldierBuildExportPlan(raw)
        chunks = CFunctionSpectrumExport.chunkItemsBySize(plan, export_chunk_size)
        if not chunks:
            with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionRawExport.__soldierWriteExportHeaders(raw, (ms1, ms2))
            return ms1_path, ms2_path, 0, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_ms_", raw.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, str, int, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionRawExport.runExportMSWorker,
                        raw.raw_path,
                        toolConvertSafeText(raw.dll_dir),
                        str(tmp_dir),
                        stem,
                        width,
                        mz_decimals,
                        intensity_decimals,
                        jobs,
                        header_only,
                        raw.centroid_enabled,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("Thermo MS1/MS2", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            n_ms1 = sum(item[3] for item in results)
            n_ms2 = sum(item[4] for item in results)
            tmp_ms1 = tmp_dir / f"{stem}{IO_SUFFIX_MS1}"
            tmp_ms2 = tmp_dir / f"{stem}{IO_SUFFIX_MS2}"
            with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionRawExport.__soldierWriteExportHeaders(raw, (ms1, ms2))
                for _, part_ms1, part_ms2, _, _ in results:
                    toolAppendTextFile(ms1, part_ms1)
                    toolAppendTextFile(ms2, part_ms2)
            CFunctionSpectrumExport.publishFile(tmp_ms1, ms1_path)
            CFunctionSpectrumExport.publishFile(tmp_ms2, ms2_path)
            return ms1_path, ms2_path, n_ms1, n_ms2
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def __soldierWriteThermoMzMLSpectrum(raw: CFunctionThermoReader, handle, index: int, scan: int, order: int, last_ms1_scan: int, spectrum_offsets: Optional[List[Tuple[str, int]]] = None) -> None:

        # 将一张 Thermo 实验谱写成 mzML 谱图记录。
        scan_filter = toolConvertSafeText(raw.source.GetScanEventStringForScanNumber(scan))
        trailer = raw.trailer(scan)
        stats = raw.source.GetScanStatsForScanNumber(scan)
        mzs, intensities = raw.thermoRawScanPeaks(scan, scan_stats=stats)
        precursor_mz = None
        isolation_width = None
        precursor_ref = None
        activation_type = ""
        if order == 2:
            scan_event = raw.scan_event_base(raw.source.GetScanEventForScanNumber(scan))
            precursor_mz = CFunctionRawExport.__soldierActivationCenterFromFilter(scan_filter)
            if precursor_mz is None:
                precursor_mz = toolConvertFloatValue(CFunctionRawExport.__soldierFirstExact(trailer, ["Monoisotopic M/Z", "Monoisotopic Mass", "Precursor Mass"]))
            isolation_width = raw.isolationWidth(scan, scan_event=scan_event)
            activation_type = raw.activationType(scan, scan_event=scan_event)
            precursor_ref = f"controllerType=0 controllerNumber=1 scan={last_ms1_scan}" if last_ms1_scan else None
        CFunctionSpectrumExport.writeMzMLSpectrum(
            handle,
            index,
            f"controllerType=0 controllerNumber=1 scan={scan}",
            order,
            (float(raw.source.RetentionTimeFromScanNumber(scan)) * 60.0),
            mzs,
            intensities,
            scan_filter=scan_filter,
            precursor_mz=precursor_mz,
            isolation_width=isolation_width,
            precursor_ref=precursor_ref,
            user_params={"scan number": scan, "activation type": activation_type},
            spectrum_offsets=spectrum_offsets,
        )

    @staticmethod
    def __captainExportThermoMzMLSingle(raw: CFunctionThermoReader, out_dir: str) -> Tuple[Path, int]:

        # 协调导出ThermomzML单进程相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(raw.raw_path).stem
        mzml_path = out / f"{stem}{IO_SUFFIX_MZML}"
        plan = CFunctionRawExport.__soldierBuildExportPlan(raw)
        spectrum_offsets: List[Tuple[str, int]] = []
        with mzml_path.open("wb") as raw_handle:
            handle = CToolCountingUtf8Writer(raw_handle)
            CFunctionSpectrumExport.writeMzMLHeader(handle, stem, Path(raw.raw_path), len(plan))
            total = len(plan)
            for index, (scan, order, last_ms1_scan) in enumerate(plan):
                if index == 0 or (index + 1) % 1000 == 0 or index + 1 == total:
                    logProgress("Thermo mzML", index + 1, total, final=(index + 1 == total))
                CFunctionRawExport.__soldierWriteThermoMzMLSpectrum(raw, handle, index, scan, order, last_ms1_scan, spectrum_offsets)
            CFunctionSpectrumExport.writeMzMLFooter(handle, spectrum_offsets)
        return mzml_path, len(plan)

    @staticmethod
    def runExportThermoMzMLWorker(
        raw_path: str,
        dll_dir: Optional[str],
        tmp_dir: str,
        stem: str,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int]]]],
        centroid: bool,
    ) -> List[Tuple[int, str, int]]:

        # 导出ThermomzML工作进程。
        workerDP = CDataPack()
        functionThermoReader = CFunctionThermoReader(workerDP)
        functionThermoReader.open(raw_path, dll_dir, centroid=centroid)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        results: List[Tuple[int, str, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_path = part_dir / f"{chunk_id:04d}.mzML.part"
                with part_path.open("w", encoding="utf-8", newline="\n") as handle:
                    for index, scan, order, last_ms1_scan in chunk:
                        CFunctionRawExport.__soldierWriteThermoMzMLSpectrum(functionThermoReader, handle, index, scan, order, last_ms1_scan)
                results.append((chunk_id, str(part_path), len(chunk)))
        finally:
            with suppress(Exception):
                functionThermoReader.source.Dispose()
        return results

    @staticmethod
    def __captainExportThermoMzMLParallel(raw: CFunctionThermoReader, out_dir: str, workers: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 协调导出ThermomzML并行相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(raw.raw_path).stem
        mzml_path = out / f"{stem}{IO_SUFFIX_MZML}"
        plan = CFunctionRawExport.__soldierBuildExportPlan(raw)
        indexed_plan = [(index, scan, order, last_ms1_scan) for index, (scan, order, last_ms1_scan) in enumerate(plan)]
        chunks = CFunctionSpectrumExport.chunkItemsBySize(indexed_plan, export_chunk_size)
        if not chunks:
            with mzml_path.open("wb") as raw_handle:
                handle = CToolCountingUtf8Writer(raw_handle)
                CFunctionSpectrumExport.writeMzMLHeader(handle, stem, Path(raw.raw_path), 0)
                CFunctionSpectrumExport.writeMzMLFooter(handle, [])
            return mzml_path, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_mzml_", raw.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionRawExport.runExportThermoMzMLWorker,
                        raw.raw_path,
                        toolConvertSafeText(raw.dll_dir),
                        str(tmp_dir),
                        stem,
                        jobs,
                        raw.centroid_enabled,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("Thermo mzML", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            tmp_mzml = tmp_dir / f"{stem}{IO_SUFFIX_MZML}"
            spectrum_offsets: List[Tuple[str, int]] = []
            with tmp_mzml.open("wb") as raw_handle:
                handle = CToolCountingUtf8Writer(raw_handle)
                CFunctionSpectrumExport.writeMzMLHeader(handle, stem, Path(raw.raw_path), len(plan))
                for _, part_path, _ in results:
                    CFunctionSpectrumExport.appendMzMLPart(handle, part_path, spectrum_offsets)
                CFunctionSpectrumExport.writeMzMLFooter(handle, spectrum_offsets)
            CFunctionSpectrumExport.publishFile(tmp_mzml, mzml_path)
            return mzml_path, len(plan)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def __soldierWriteThermoMGFSpectrum(
        raw: CFunctionThermoReader,
        handle,
        scan: int,
        last_ms1_scan: int,
        mz_decimals: int,
        intensity_decimals: int,
    ) -> None:

        # 将一张 Thermo 实验谱写成 MGF 谱图记录。
        scan_filter = toolConvertSafeText(raw.source.GetScanEventStringForScanNumber(scan))
        trailer = raw.trailer(scan)
        stats = raw.source.GetScanStatsForScanNumber(scan)
        mzs, intensities = raw.thermoRawScanPeaks(scan, scan_stats=stats)
        scan_event = raw.scan_event_base(raw.source.GetScanEventForScanNumber(scan))
        pepmass = CFunctionRawExport.__soldierActivationCenterFromFilter(scan_filter)
        if pepmass is None:
            pepmass = toolConvertFloatValue(CFunctionRawExport.__soldierFirstExact(trailer, ["Monoisotopic M/Z", "Monoisotopic Mass", "Precursor Mass"]))
        charge = int(toolConvertFloatValue(CFunctionRawExport.__soldierFirstExisting(trailer, ["Charge State", "Charge"])) or 0)
        CFunctionSpectrumExport.writeMGFSpectrum(
            handle,
            f"{Path(raw.raw_path).name} scan={scan}",
            (float(raw.source.RetentionTimeFromScanNumber(scan)) * 60.0),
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
                "ISOLATION_WIDTH": raw.isolationWidth(scan, scan_event=scan_event),
                "ACTIVATION": raw.activationType(scan, scan_event=scan_event),
            },
        )

    @staticmethod
    def __soldierThermoMGFPlan(raw: CFunctionThermoReader) -> List[Tuple[int, int]]:

        # 按 Thermo 扫描号和 MS 级别生成 MGF 谱图清单。
        return [(scan, last_ms1_scan) for scan, order, last_ms1_scan in CFunctionRawExport.__soldierBuildExportPlan(raw) if order == 2]

    @staticmethod
    def __captainExportThermoMGFSingle(raw: CFunctionThermoReader, out_dir: str, mz_decimals: int, intensity_decimals: int) -> Tuple[Path, int]:

        # 协调导出ThermoMGF单进程相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(raw.raw_path).stem
        mgf_path = out / f"{stem}{IO_SUFFIX_MGF}"
        plan = CFunctionRawExport.__soldierThermoMGFPlan(raw)
        total = len(plan)
        with mgf_path.open("w", encoding="utf-8", newline="\n") as handle:
            for idx, (scan, last_ms1_scan) in enumerate(plan, start=1):
                if idx == 1 or idx % 1000 == 0 or idx == total:
                    logProgress("Thermo MGF", idx, total, final=(idx == total))
                CFunctionRawExport.__soldierWriteThermoMGFSpectrum(raw, handle, scan, last_ms1_scan, mz_decimals, intensity_decimals)
        return mgf_path, total

    @staticmethod
    def runExportThermoMGFWorker(
        raw_path: str,
        dll_dir: Optional[str],
        tmp_dir: str,
        stem: str,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int]]]],
        centroid: bool,
    ) -> List[Tuple[int, str, int]]:

        # 导出ThermoMGF工作进程。
        workerDP = CDataPack()
        functionThermoReader = CFunctionThermoReader(workerDP)
        functionThermoReader.open(raw_path, dll_dir, centroid=centroid)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        results: List[Tuple[int, str, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_path = part_dir / f"{chunk_id:04d}.mgf.part"
                with part_path.open("w", encoding="utf-8", newline="\n") as handle:
                    for scan, last_ms1_scan in chunk:
                        CFunctionRawExport.__soldierWriteThermoMGFSpectrum(functionThermoReader, handle, scan, last_ms1_scan, mz_decimals, intensity_decimals)
                results.append((chunk_id, str(part_path), len(chunk)))
        finally:
            with suppress(Exception):
                functionThermoReader.source.Dispose()
        return results

    @staticmethod
    def __captainExportThermoMGFParallel(raw: CFunctionThermoReader, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 协调导出ThermoMGF并行相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(raw.raw_path).stem
        mgf_path = out / f"{stem}{IO_SUFFIX_MGF}"
        plan = CFunctionRawExport.__soldierThermoMGFPlan(raw)
        chunks = CFunctionSpectrumExport.chunkItemsBySize(plan, export_chunk_size)
        if not chunks:
            mgf_path.write_text("", encoding="utf-8")
            return mgf_path, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_mgf_", raw.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionRawExport.runExportThermoMGFWorker,
                        raw.raw_path,
                        toolConvertSafeText(raw.dll_dir),
                        str(tmp_dir),
                        stem,
                        mz_decimals,
                        intensity_decimals,
                        jobs,
                        raw.centroid_enabled,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("Thermo MGF", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            tmp_mgf = tmp_dir / f"{stem}{IO_SUFFIX_MGF}"
            with tmp_mgf.open("w", encoding="utf-8", newline="\n") as handle:
                for _, part_path, _ in results:
                    toolAppendTextFile(handle, part_path)
            CFunctionSpectrumExport.publishFile(tmp_mgf, mgf_path)
            return mgf_path, len(plan)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def __captainIterMsx(raw: CFunctionThermoReader, first_scan=None, last_scan=None,
                         report_progress=True) -> Iterator[CDataMsXSpectrum]:

        # 按扫描顺序读取 RAW 实验谱，供 .ms.x 写入器逐条编码。
        first_scan = int(raw.first_scan if first_scan is None else first_scan)
        last_scan = int(raw.last_scan if last_scan is None else last_scan)
        # 分片可能从 MS2 开始，只向前查找一次，不能丢失跨分片的关联 MS1。
        precursor_scan = None
        for previous in range(first_scan - 1, int(raw.first_scan) - 1, -1):
            if raw.msOrder(previous) == 1:
                precursor_scan = previous
                break
        total = max(0, last_scan - first_scan + 1)
        for ordinal, scan in enumerate(range(first_scan, last_scan + 1), start=1):
            if raw.msOrder(scan) == 1:
                precursor_scan = scan
            if report_progress and (ordinal == 1 or ordinal % 1000 == 0 or ordinal == total):
                logProgress("Build MSX", ordinal, total, final=ordinal == total)
            yield CFunctionRawExport.__soldierMsxSpectrum(raw, scan, precursor_scan)

    @staticmethod
    def __soldierMsxSpectrum(raw: CFunctionThermoReader, scan: int, precursor_scan=None) -> CDataMsXSpectrum:

        # 从一条 RAW 扫描中提取实验峰及其采集信息。
        order = int(raw.msOrder(scan))
        stats = raw.source.GetScanStatsForScanNumber(scan)
        mzs, intensities = raw.thermoRawScanPeaks(scan, scan_stats=stats)
        trailer = raw.trailer(scan)
        injection = toolConvertFloatValue(CFunctionRawExport.__soldierFirstExact(trailer, ['Ion Injection Time (ms)']))
        if injection is not None and (not math.isfinite(injection) or injection < 0):
            injection = None
        filter_text = str(toolConvertSafeText(raw.source.GetScanEventStringForScanNumber(scan))) if order > 1 else ""
        match = re.search(r"(?:ms2|ms3)\s+([0-9]+(?:\.[0-9]+)?)@", filter_text, flags=re.IGNORECASE)
        precursor = float(match.group(1)) if match else None
        isolation_width = raw.isolationWidth(scan)
        isolation_center = precursor
        charge = 0
        context = None
        if order > 1:
            precursor_source = 'scan_filter' if precursor is not None else 'unavailable'
            offset = None
            try:
                event = raw.scan_event_base(raw.source.GetScanEventForScanNumber(scan))
                reaction = event.GetReaction(order - 2)
                selected = float(reaction.PrecursorMass)
                if math.isfinite(selected) and selected > 0:
                    precursor, precursor_source = selected, 'scan_event'
                offset = float(reaction.IsolationWidthOffset)
                if not math.isfinite(offset):
                    offset = None
            except (AttributeError, IndexError, TypeError, ValueError):
                pass
            # 非零 offset 的方向尚未验证，不擅自把目标位置当成实际窗口中心。
            isolation_center = precursor if offset in (None, 0.0) else None
            charge_value = toolConvertFloatValue(CFunctionRawExport.__soldierFirstExact(trailer, ['Charge State', 'Charge']))
            if charge_value is not None and math.isfinite(charge_value) and charge_value > 0 and charge_value.is_integer():
                charge = int(charge_value)
            mono = toolConvertFloatValue(CFunctionRawExport.__soldierFirstExact(trailer, ['Monoisotopic M/Z']))
            if mono is not None and (not math.isfinite(mono) or mono <= 0):
                mono = None
            # v5 固定记录布局不变；额外原厂数值用既有上下文按 float64 保存。
            context = {'vendor': 'Thermo', 'native_spectrum_id': str(scan), 'coordinates': {
                'schema': 'thermo_raw_precursors/1', 'selected_ion_mz': precursor,
                'selected_ion_source': precursor_source, 'instrument_monoisotopic_mz': mono,
                'isolation_center_mz': isolation_center, 'isolation_offset_mz': offset}}
        activation_type = None
        nce = None
        instrument_type = None
        if order > 1 and filter_text:
            match_activation = re.search(r"(HCD|EThcD|ETD|CID|ECD|UVPD)", filter_text, flags=re.IGNORECASE)
            if match_activation:
                activation_type = match_activation.group(1)
            match_nce = re.search(r"@\s*[a-z]*\s*([0-9]+(?:\.[0-9]+)?)", filter_text, flags=re.IGNORECASE)
            if match_nce:
                try:
                    nce = float(match_nce.group(1))
                except ValueError:
                    nce = None
            match_instrument = re.match(r"\s*([A-Za-z]+)", filter_text)
            if match_instrument:
                instrument_type = match_instrument.group(1).upper()
        return CDataMsXSpectrum(
            scan, order, float((float(raw.source.RetentionTimeFromScanNumber(scan)) * 60.0)), precursor, list(mzs), list(intensities),
            isolation_center, isolation_width,
            precursor_scan=precursor_scan if order > 1 else None,
            charge=charge,
            activation_center=isolation_center,
            activation_type=activation_type,
            nce=nce,
            instrument_type=instrument_type,
            ion_injection_time=injection,
            vendor_context=context,
        )


class CFunctionThermoMetadata:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    @property
    def data(self) -> CFunctionThermoReader:

        return CFunctionThermoReader(self.dp)

    def collectMetadata(self) -> Dict[str, Any]:

        # 读取并汇总原始文件的仪器元数据。
        ms1_count = 0
        ms2_count = 0
        other_count = 0
        first_ms1: Optional[int] = None
        first_ms2: Optional[int] = None
        scan_filter_counts: Dict[str, int] = {}
        total = self.data.last_scan - self.data.first_scan + 1
        for index, scan in enumerate(range(self.data.first_scan, self.data.last_scan + 1), start=1):
            if index == 1 or index % 1000 == 0 or index == total:
                logProgress("Thermo metadata", index, total, final=(index == total))
            order = self.data.msOrder(scan)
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
            scan_filter = toolConvertSafeText(self.data.source.GetScanEventStringForScanNumber(scan))
            scan_filter_counts[scan_filter] = scan_filter_counts.get(scan_filter, 0) + 1
        sorted_scan_filter_counts = [
            {"count": count, "ms_order": self.__soldierInferMSOrder(scan_filter), "scanFilter": scan_filter}
            for scan_filter, count in sorted(scan_filter_counts.items(), key=lambda item: (-item[1], item[0]))
        ]
        file_header = toolGetDotNetProperties(getattr(self.data.source, "FileHeader", None))
        run_header = toolGetDotNetProperties(getattr(self.data.source, "RunHeaderEx", None))
        sample_information = toolGetDotNetProperties(getattr(self.data.source, "SampleInformation", None))
        autosampler_information = toolGetDotNetProperties(getattr(self.data.source, "AutoSamplerInformation", None))
        selected_instrument = toolGetDotNetProperties(getattr(self.data.source, "SelectedInstrument", None))
        return {
            "input": {"raw_path": self.data.raw_path, "dll_dir": toolConvertSafeText(self.data.dll_dir)},
            "summary": {"creationDate": self.data.creation_date, "comment": self.data.comment, "instrumentNames": self.data.instrument_names, "first_scan": self.data.first_scan, "last_scan": self.data.last_scan, "rt_start_sec": (float(self.data.source.RetentionTimeFromScanNumber(self.data.first_scan)) * 60.0), "rt_end_sec": (float(self.data.source.RetentionTimeFromScanNumber(self.data.last_scan)) * 60.0), "ms1_count": ms1_count, "ms2_count": ms2_count, "other_scan_count": other_count, "number_of_scan_events": len(scan_filter_counts)},
            "ms1_count": ms1_count, "ms2_count": ms2_count, "other_count": other_count,
            "first_ms1": first_ms1, "first_ms2": first_ms2,
            "scan_filter_counts": scan_filter_counts, "sorted_scan_filter_counts": sorted_scan_filter_counts,
            "file_header": file_header, "run_header": run_header,
            "sample_information": sample_information, "autosampler_information": autosampler_information,
            "selected_instrument": selected_instrument,
            "instrument": {"names": [part.strip() for part in self.data.instrument_names.split("->") if part.strip()], "methods": self.__soldierInstrumentMethods()},
            "representative_scans": {"ms1": self.__soldierRepresentativeScan(first_ms1), "ms2": self.__soldierRepresentativeScan(first_ms2)},
        }

    @staticmethod
    def __soldierInferMSOrder(scan_filter: str) -> Optional[int]:

        # 根据扫描元数据推断 MS 级别。
        lower = scan_filter.lower()
        if " ms2 " in lower or "full ms2" in lower:
            return 2
        if " ms " in lower or "full ms " in lower:
            return 1
        return None

    @staticmethod
    def __soldierOrderedProperties(values: Dict[str, str], preferred: Sequence[str]) -> Dict[str, str]:

        result: Dict[str, str] = {}
        for key in preferred:
            if key in values:
                result[key] = values[key]
        for key in sorted(values):
            if key not in result:
                result[key] = values[key]
        return result

    def __soldierInstrumentMethods(self) -> List[Dict[str, object]]:

        # 处理仪器methods。
        methods: List[Dict[str, object]] = []
        for index in range(toolGetIntProperty(self.data.source, "InstrumentMethodsCount", 0)):
            value, error = toolCallMethod(self.data.source, "GetInstrumentMethod", index)
            if error is not None:
                methods.append({"index": index, "error": toolConvertSafeText(error)})
            else:
                methods.append({"index": index, "lines": toolGetDotNetCollectionItems(value, max_items=50000)})
        return methods

    def __soldierRepresentativeScan(self, scan: Optional[int]) -> Optional[Dict[str, object]]:

        # 选择扫描。
        if scan is None:
            return None
        return {
            "scan": scan,
            "msOrder": self.data.msOrder(scan),
            "rt_sec": (float(self.data.source.RetentionTimeFromScanNumber(scan)) * 60.0),
            "scanFilter": toolConvertSafeText(self.data.source.GetScanEventStringForScanNumber(scan)),
            "activationType": self.data.activationType(scan),
            "isolationWidth": self.data.isolationWidth(scan),
            "scanEvent": toolGetDotNetProperties(self.data.scan_event_base(self.data.source.GetScanEventForScanNumber(scan))),
            "scan_statistics": toolGetDotNetProperties(self.data.source.GetScanStatsForScanNumber(scan)),
            "trailer_extra": self.data.trailer(scan),
        }


class CFunctionThermoSummary:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def writeSummary(self, path_output: str) -> Tuple[Path, Path]:

        # 生成原始文件的文本和 JSON 摘要。
        context = CFunctionThermoMetadata(self.dp).collectMetadata()
        out = Path(path_output).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = Path(context["input"]["raw_path"]).stem
        path_txt = out / f"{stem}{IO_SUFFIX_SUMMARY_TEXT}"
        path_json = out / f"{stem}{IO_SUFFIX_SUMMARY_JSON}"
        self.__captainWriteJSON(path_json, context)
        self.__captainWriteText(path_txt, context)
        return path_txt, path_json

    @staticmethod
    def __soldierOrderedProperties(values: Dict[str, Any], preferred: Sequence[str]) -> Dict[str, Any]:

        result: Dict[str, Any] = {}
        for key in preferred:
            if key in values:
                result[key] = values[key]
        for key in sorted(values):
            if key not in result:
                result[key] = values[key]
        return result

    def __captainWriteJSON(self, path_json: Path, context: Dict[str, Any]) -> None:

        # 协调写入json相关流程。
        summary_json = {
            "schema": {"name": "apu_export_raw_summary", "version": "1.0", "source_type": "thermo_raw"},
            "input": context["input"],
            "summary": context["summary"],
            "run": {
                "file_header": self.__soldierOrderedProperties(context["file_header"], ["FileType", "CreationDate", "ModifiedDate", "Revision", "CheckSum", "WhoCreatedId", "WhoCreatedLogon", "WhoModifiedId", "WhoModifiedLogon"]),
                "run_header": self.__soldierOrderedProperties(context["run_header"], ["FirstSpectrum", "LastSpectrum", "SpectraCount", "StartTime", "EndTime", "ExpectedRunTime", "LowMass", "HighMass", "MassResolution", "StatusLogCount", "ErrorLogCount", "TuneDataCount", "TrailerExtraCount", "TrailerScanEventCount"]),
            },
            "sample": {
                "sample_information": self.__soldierOrderedProperties(context["sample_information"], ["RawFileName", "SampleName", "SampleId", "SampleType", "InstrumentMethodFile", "ProcessingMethodFile", "CalibrationFile", "Path", "Vial", "InjectionVolume", "DilutionFactor", "SampleVolume", "SampleWeight", "Comment"]),
                "autosampler_information": self.__soldierOrderedProperties(context["autosampler_information"], ["TrayName", "TrayIndex", "VialIndex", "TrayShape", "VialsPerTray", "VialsPerTrayX", "VialsPerTrayY"]),
            },
            "instrument": {"names": context["instrument"]["names"], "selected": self.__soldierOrderedProperties(context["selected_instrument"], ["DeviceType", "InstrumentIndex"]), "methods": context["instrument"]["methods"]},
            "scan_events": {"counts": context["sorted_scan_filter_counts"]},
            "representative_scans": context["representative_scans"],
        }
        with path_json.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(summary_json, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    @staticmethod
    def __soldierWriteScanDetail(handle, title: str, record: Optional[Dict[str, Any]]) -> None:

        # 写入扫描详情。
        toolWriteBlock(handle, title)
        if not record:
            handle.write("No scan found.\n")
            return
        for key in ("scan", "msOrder", "rt_sec", "scanFilter", "activationType", "isolationWidth"):
            handle.write(f"{key}\t{record.get(key, '')}\n")
        toolWriteKeyValues(handle, "Scan Event", record.get("scanEvent", {}))
        toolWriteKeyValues(handle, "Scan Statistics", record.get("scan_statistics", {}))
        toolWriteKeyValues(handle, "Trailer Extra", record.get("trailer_extra", {}))

    @staticmethod
    def __soldierWriteAPIReports(handle, context: Dict[str, Any]) -> None:

        # 写入接口报告。
        toolWriteBlock(handle, "RAW API REPORTS")
        toolWriteKeyValues(handle, "Sample Information", context["sample_information"])
        toolWriteKeyValues(handle, "AutoSampler Information", context["autosampler_information"])
        toolWriteKeyValues(handle, "Selected Instrument", context["selected_instrument"])
        handle.write("\n[Instrument Names]\n")
        for index, name in enumerate(context["instrument"]["names"]):
            handle.write(f"{index}\t{name}\n")
        handle.write("\n[Instrument Methods]\n")
        for method in context["instrument"]["methods"]:
            handle.write(f"Index\t{method.get('index', '')}\n")
            if "error" in method:
                handle.write(f"Error\t{method['error']}\n")
            else:
                for line in method.get("lines", []):
                    handle.write(f"{line}\n")

    def __captainWriteText(self, path_txt: Path, context: Dict[str, Any]) -> None:

        # 协调写入文本相关流程。
        summary = context["summary"]
        with path_txt.open("w", encoding="utf-8", newline="\n") as handle:
            toolWriteBlock(handle, "RAW FILE COMMON INFORMATION")
            handle.write(f"Path\t{context['input']['raw_path']}\nDLLDir\t{context['input']['dll_dir']}\n")
            for key in ("creationDate", "comment", "instrumentNames", "first_scan", "last_scan", "rt_start_sec", "rt_end_sec", "ms1_count", "ms2_count", "other_scan_count", "number_of_scan_events"):
                handle.write(f"{key}\t{summary.get(key, '')}\n")
            toolWriteKeyValues(handle, "File Header", context["file_header"])
            toolWriteKeyValues(handle, "Run Header Ex", context["run_header"])
            self.__soldierWriteAPIReports(handle, context)
            toolWriteBlock(handle, "SCAN FILTER / SCAN EVENT COUNTS")
            handle.write("Count\tScanFilter\n")
            for row in context["sorted_scan_filter_counts"]:
                handle.write(f"{row['count']}\t{row['scanFilter']}\n")
            self.__soldierWriteScanDetail(handle, "REPRESENTATIVE MS1 SCAN", context["representative_scans"]["ms1"])
            self.__soldierWriteScanDetail(handle, "REPRESENTATIVE MS2 SCAN", context["representative_scans"]["ms2"])


class CFunctionThermoCentroid:

    @classmethod
    def centroidThermoRawProfile2D(cls, mzs: Sequence[float], intensities: Sequence[float]) -> Tuple[List[float], List[float]]:

        # 按二维峰段边界计算质心；峰中心用峰顶附近三点的对数高斯插值，不按 m/z 间隔切峰。
        count = min(len(mzs), len(intensities))
        if count <= 0:
            return [], []
        if _thermo_raw_centroid_2d_native is not None:
            try:
                native = _thermo_raw_centroid_2d_native(mzs, intensities)
                return [float(item[0]) for item in native], [float(item[1]) for item in native]
            except (TypeError, ValueError, OverflowError):
                pass
        mz = [float(mzs[index]) for index in range(count)]
        intensity = [float(intensities[index]) for index in range(count)]
        peaks: List[Tuple[float, float]] = []
        index = 0
        while index < count:
            if intensity[index] <= 0.0:
                index += 1
                continue
            previous = intensity[index - 1] if index > 0 else 0.0
            following = intensity[index + 1] if index + 1 < count else 0.0
            if intensity[index] < previous or intensity[index] < following:
                index += 1
                continue
            plateau_end = index
            while plateau_end + 1 < count and intensity[plateau_end + 1] == intensity[index]:
                plateau_end += 1
            following = intensity[plateau_end + 1] if plateau_end + 1 < count else 0.0
            if intensity[index] <= previous or intensity[index] <= following:
                index = plateau_end + 1
                continue
            apex = (index + plateau_end) // 2
            left = apex
            while left > 0 and intensity[left - 1] > 0.0 and intensity[left - 1] <= intensity[left]:
                left -= 1
            right = apex
            while right + 1 < count and intensity[right + 1] > 0.0 and intensity[right + 1] <= intensity[right]:
                right += 1
            area = sum(value for value in intensity[left : right + 1] if value > 0.0)
            point_count = sum(1 for value in intensity[left : right + 1] if value > 0.0)
            if area <= 0.0:
                index = max(index + 1, right + 1)
                continue
            if point_count == 1:
                center = mz[apex]
            elif point_count == 2:
                center = sum(mz[pos] * intensity[pos] for pos in range(left, right + 1) if intensity[pos] > 0.0) / area
            elif left < apex < right:
                center = cls.__soldierThermoLogCenter(mz, intensity, apex)
                if center is None:
                    center = sum(mz[pos] * intensity[pos] for pos in range(left, right + 1) if intensity[pos] > 0.0) / area
            else:
                center = sum(mz[pos] * intensity[pos] for pos in range(left, right + 1) if intensity[pos] > 0.0) / area
            peaks.append((center, area))
            index = max(index + 1, right + 1)
        return [item[0] for item in peaks], [item[1] for item in peaks]

    @staticmethod
    def __soldierThermoLogCenter(mz: Sequence[float], intensity: Sequence[float], apex: int) -> float | None:

        # 用峰顶及左右相邻点的三点对数高斯插值估算 Thermo RAW 峰中心。
        x_minus, x_zero, x_plus = mz[apex - 1], mz[apex], mz[apex + 1]
        y_minus, y_zero, y_plus = intensity[apex - 1], intensity[apex], intensity[apex + 1]
        if min(y_minus, y_zero, y_plus) <= 0.0 or len({x_minus, x_zero, x_plus}) != 3:
            return None
        l_minus, l_zero, l_plus = math.log(y_minus), math.log(y_zero), math.log(y_plus)
        a = l_zero - l_minus
        b = l_minus - l_plus
        c = l_plus - l_zero
        denominator = 2.0 * (a * x_minus + b * x_zero + c * x_plus)
        if denominator == 0.0:
            return None
        center = (a * x_minus * x_minus + b * x_zero * x_zero + c * x_plus * x_plus) / denominator
        return center if min(x_minus, x_plus) <= center <= max(x_minus, x_plus) else None
