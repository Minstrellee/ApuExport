

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from MSData import CDataMsXSpectrum, CDataPack, CDataSciexReader
try:
    from native._centroid_accel import centroid_profile as _sciex_wiff_centroid_profile_native
except ImportError:
    _sciex_wiff_centroid_profile_native = None
from MSFunctionCommon import CFunctionSpectrumExport
from MSLogging import logProgress, logToUser
from MSSystem import (DEFAULT_MS_X_WORKER_CAP, IO_SUFFIX_MGF, IO_SUFFIX_MS1, IO_SUFFIX_MS2,
                       IO_SUFFIX_MZML, IO_SUFFIX_SUMMARY_JSON,
                       IO_SUFFIX_SUMMARY_TEXT, IO_SUFFIX_WIFF, SCIEX_DLLS,
                       WIFF_CENTROID_GAP_BIN_SIZE_DA, WIFF_CENTROID_GAP_PPM)
from MSTool import (CToolCountingUtf8Writer, toolAppendTextFile,
                     toolConvertFloatValue, toolConvertJsonSafeValue,
                     toolConvertSafeText, toolCreateTemporaryDir,
                     toolFindVendorLibDirs, toolFormatTextValue,
                     toolGetDotNetProperties, toolGetDotNetTypeName,
                     toolGetIntProperty, toolGetProgramDir, toolWriteBlock)


class CFunctionSciexReader:
    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def __getattr__(self, name):

        return getattr(self.dp.mySCIEX, name)

    @property
    def path(self) -> Path:

        return Path(self.dp.myRUN.path_input)

    @property
    def wiff_path(self) -> str:

        return str(self.dp.myRUN.path_input)

    @property
    def centroid_enabled(self) -> bool:

        return bool(self.dp.myCFG.centroid)

    def open(self, wiff_path: str, dll_dir: Optional[str] = None, sample_index: int = 0, centroid: bool = False):

        wiff_path = str(Path(wiff_path).resolve())
        path = Path(wiff_path)
        if not path.exists() or not path.is_file() or path.suffix.lower() != IO_SUFFIX_WIFF:
            raise FileNotFoundError(f"Input must be a SCIEX .wiff file: {path}")
        analyst_wiff_data_provider, analyst_data_provider_factory, folder = self.__soldierLoadVendorAPI(dll_dir)
        provider = analyst_wiff_data_provider()
        sample_count = int(provider.GetNumberOfSamples(wiff_path))
        if sample_index < 0 or sample_index >= sample_count:
            raise ValueError(f"WIFF sample index {sample_index} is out of range; sample count is {sample_count}")
        sample = analyst_data_provider_factory.CreateSample(wiff_path, sample_index, provider)
        if not sample.HasMassSpectrometerData:
            raise RuntimeError(f"WIFF sample {sample_index} has no mass spectrometer data")
        ms_sample = sample.MassSpectrometerSample
        try:
            creation_date = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            creation_date = ""
        self.dp.myRUN.path_input = path
        self.dp.myCFG.centroid = int(bool(centroid))
        self.dp.mySCIEX = CDataSciexReader(
            dll_dir=folder,
            sample_index=sample_index,
            provider=provider,
            sample_count=sample_count,
            sample=sample,
            ms_sample=ms_sample,
            experiment_count=int(ms_sample.ExperimentCount),
            creation_date=creation_date,
            instrument_name=toolConvertSafeText(getattr(ms_sample, "InstrumentName", "")),
        )

    def close(self) -> None:

        # 关闭SCIEX WIFF 读取器。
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

    def sampleCustomFields(self) -> List[Dict[str, Any]]:

        # 读取 SCIEX 样本自定义字段，供 WIFF 元数据导出使用。
        try:
            details = self.sample.Details
        except Exception:
            return []
        count = toolGetIntProperty(details, "NumCustomFields", 0)
        fields: List[Dict[str, Any]] = []
        for index in range(count):
            try:
                name = toolConvertSafeText(details.GetCustomFieldName(index))
            except Exception as error:
                name = f"<error: {type(error).__name__}: {toolConvertSafeText(error)}>"
            try:
                value = toolConvertSafeText(details.GetCustomFieldValue(index))
            except Exception as error:
                value = f"<error: {type(error).__name__}: {toolConvertSafeText(error)}>"
            fields.append({"index": index, "name": name, "value": value})
        return fields

    def experimentDetails(self, experiment_index: int):

        # 读取 SCIEX 实验的详细信息。
        experiment_index = int(experiment_index)
        if experiment_index not in self.details_cache:
            exp = self.ms_sample.GetMSExperiment(experiment_index)
            try:
                self.details_cache[experiment_index] = exp.Details
            finally:
                dispose = getattr(exp, "Dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
        return self.details_cache[experiment_index]

    def experimentScanCount(self, experiment_index: int) -> int:

        # 统计指定 SCIEX 实验的扫描数。
        try:
            return int(self.experimentDetails(experiment_index).NumberOfScans)
        except Exception:
            return 0

    def maxScanCount(self) -> int:

        # 统计所有 SCIEX 实验中的最大扫描数。
        if self.experiment_count <= 0:
            return 0
        return max(self.experimentScanCount(i) for i in range(self.experiment_count))

    def msOrder(self, experiment_index: int) -> int:

        # 读取指定扫描或实验的 MS 级别。
        experiment_index = int(experiment_index)
        if experiment_index not in self.ms_order_cache:
            details = self.experimentDetails(experiment_index)
            exp_type = toolConvertSafeText(getattr(details, "ExperimentType", "")).lower()
            name = toolConvertSafeText(getattr(details, "Name", "")).lower()
            if "product" in exp_type or "msms" in exp_type or " pi " in f" {name} ":
                order = 2
            elif exp_type == "ms" or "tof ms" in name:
                order = 1
            else:
                exp = self.ms_sample.GetMSExperiment(experiment_index)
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
            self.ms_order_cache[experiment_index] = 1 if order <= 1 else 2
        return self.ms_order_cache[experiment_index]

    @staticmethod
    def __soldierLoadVendorAPI(dll_dir: Optional[str] = None):

        last_error: Optional[Exception] = None
        folders = toolFindVendorLibDirs(toolGetProgramDir(), dll_dir)
        for folder in folders:
            if not (folder / "Clearcore2.Data.AnalystDataProvider.dll").exists():
                continue
            try:
                if hasattr(os, "add_dll_directory"):
                    os.add_dll_directory(str(folder))
                if str(folder) not in sys.path:
                    sys.path.insert(0, str(folder))
                try:
                    import clr  # type: ignore
                except Exception as error:
                    raise RuntimeError("pythonnet is required to read SCIEX WIFF files.") from error
                for dll_name in SCIEX_DLLS:
                    path_dll = folder / dll_name
                    if path_dll.exists():
                        clr.AddReference(str(path_dll))
                from Clearcore2.Data.AnalystDataProvider import (  # type: ignore
                    AnalystDataProviderFactory,
                    AnalystWiffDataProvider,
                )
                return AnalystWiffDataProvider, AnalystDataProviderFactory, folder
            except Exception as error:  # pragma: no cover - depends on local DLL runtime
                last_error = error
        searched_dirs = "; ".join(str(folder) for folder in folders)
        detail = f" Last error: {last_error}" if last_error else ""
        raise RuntimeError(
            "Cannot load SCIEX WIFF DLLs. Searched DLL directories: "
            + searched_dirs
            + "."
            + detail
        )



class CFunctionWiffExport:

    @staticmethod
    def exportSciexMS(data: CFunctionSciexReader, out_dir: str, workers: int = 0, mz_decimals: int = 5, intensity_decimals: int = 1, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:

        # 将 SCIEX WIFF 中的实验谱导出为 MS1/MS2 文件。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionWiffExport.__captainExportSciexMSSingle(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
        return CFunctionWiffExport.__captainExportSciexMSParallel(data, out_dir, workers, mz_decimals, intensity_decimals, header_only=header_only, export_chunk_size=export_chunk_size)

    @staticmethod
    def exportSciexMzML(data: CFunctionSciexReader, out_dir: str, workers: int = 0, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 将 SCIEX WIFF 中的实验谱导出为 mzML。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionWiffExport.__captainExportSciexMzMLSingle(data, out_dir)
        return CFunctionWiffExport.__captainExportSciexMzMLParallel(data, out_dir, workers, export_chunk_size=export_chunk_size)

    @staticmethod
    def exportSciexMGF(data: CFunctionSciexReader, out_dir: str, workers: int = 0, mz_decimals: int = 5, intensity_decimals: int = 1, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 将 SCIEX WIFF 中的实验谱导出为 MGF。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionWiffExport.__captainExportSciexMGFSingle(data, out_dir, mz_decimals, intensity_decimals)
        return CFunctionWiffExport.__captainExportSciexMGFParallel(data, out_dir, workers, mz_decimals, intensity_decimals, export_chunk_size=export_chunk_size)

    @classmethod
    def buildMSX(
        cls,
        data,
        workers: int = 0,
        export_chunk_size: int = 1000,
        out_dir: str | Path | None = None,
    ) -> Path:
        from MSFunctionMsX import CFunctionMsX

        # 读取 SCIEX WIFF 实验谱并写入 .ms.x 文件。
        path_default = CFunctionMsX.defaultPath(data.path)
        path = (
            Path(out_dir).expanduser().resolve() / path_default.name
            if out_dir is not None and str(out_dir).strip()
            else path_default
        )
        metadata = {"source": {"vendor": "SCIEX", "path": str(data.path),
                               "sample_index": int(getattr(data, "sample_index", 0))},
                    "processing": {"centroid": bool(getattr(data, "centroid_enabled", False))}}
        counts = [int(data.experimentScanCount(index)) for index in range(int(data.experiment_count))]
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers, auto_cap=DEFAULT_MS_X_WORKER_CAP)
        chunk = max(1, int(export_chunk_size))
        options = {
            "dll_dir": str(getattr(data, "dll_dir", None) or ""),
            "sample_index": int(getattr(data, "sample_index", 0)),
            "centroid": bool(getattr(data, "centroid_enabled", False)),
        }
        jobs = [
            ((str(data.path), options, (index, start, min(start + chunk, count))), min(chunk, count - start))
            for index, count in enumerate(counts)
            for start in range(0, count, chunk)
        ]
        if workers > 1 and len(jobs) > 1:
            return CFunctionMsX.buildParallelParts(
                path, metadata, jobs, workers, CFunctionWiffExport.buildMSXParts
            )
        return CFunctionMsX.build(path, metadata, CFunctionWiffExport.__captainIterMsx(data))

    @staticmethod
    def buildMSXParts(jobs) -> List[Tuple[int, Dict[str, Any]]]:

        # 每个子进程只打开一次 SCIEX Reader，并复用实验句柄生成多个容器分片。
        from MSFunctionMsX import CFunctionMsXV5

        if not jobs:
            return []
        source_path, options, _, _, _ = jobs[0][1]
        workerDP = CDataPack()
        functionReader = CFunctionSciexReader(workerDP)
        functionReader.open(
            source_path,
            options.get("dll_dir") or None,
            sample_index=options["sample_index"],
            centroid=options["centroid"],
        )
        results: List[Tuple[int, Dict[str, Any]]] = []
        experiment = None
        current_experiment_index = -1
        try:
            for index, (_, _, selection, part_path, context_start) in jobs:
                experiment_index, first_scan_index, end_scan_index = selection
                if experiment_index != current_experiment_index:
                    dispose = getattr(experiment, "Dispose", None)
                    if callable(dispose):
                        dispose()
                    experiment = functionReader.ms_sample.GetMSExperiment(int(experiment_index))
                    current_experiment_index = experiment_index
                ms_level = int(functionReader.msOrder(experiment_index))
                spectra = (
                    CFunctionWiffExport.__soldierMsxSpectrum(
                        functionReader, experiment, experiment_index, scan_index, ms_level
                    )
                    for scan_index in range(first_scan_index, end_scan_index)
                )
                results.append((index, CFunctionMsXV5.buildPart(Path(part_path), spectra, context_start)))
        finally:
            dispose = getattr(experiment, "Dispose", None)
            if callable(dispose):
                dispose()
            functionReader.close()
        return results

    @staticmethod
    def __soldierDotnetLen(values) -> int:

        # 读取 .NET 集合的元素数量。
        try:
            return int(values.Length)
        except Exception:
            return len(values)

    @staticmethod
    def __soldierSafeFloatAttr(obj: object, name: str) -> Optional[float]:

        # 安全获取浮点数属性。
        try:
            value = getattr(obj, name)
            if value is None:
                return None
            return float(value)
        except Exception:
            return None

    @staticmethod
    def __soldierSafeParentMZ(info: object, details: object) -> Optional[float]:

        # 安全获取母离子mz。
        parent = CFunctionWiffExport.__soldierSafeFloatAttr(info, "ParentMZ")
        if parent and parent > 0:
            return parent
        match = re.search(r"\bPI\s+of\s+([0-9]+(?:\.[0-9]+)?)", toolConvertSafeText(getattr(details, "Name", "")), flags=re.IGNORECASE)
        if match:
            return float(match.group(1))
        return None

    @staticmethod
    def __soldierWriteSciexPeakLines(handle, mzs, intensities, mz_decimals: int, intensity_decimals: int) -> int:

        # 写入SCIEX峰文本行。
        count = min(CFunctionWiffExport.__soldierDotnetLen(mzs), CFunctionWiffExport.__soldierDotnetLen(intensities))
        mz_fmt = f"{{:.{mz_decimals}f}}"
        intensity_fmt = f"{{:.{intensity_decimals}f}}"
        for idx in range(count):
            handle.write(f"{mz_fmt.format(float(mzs[idx]))} {intensity_fmt.format(float(intensities[idx]))}\n")
        return count

    @staticmethod
    def __soldierSciexAcquisitionType(data: CFunctionSciexReader) -> str:

        # 判断SCIEX采集模式。
        for experiment_index in range(data.experiment_count):
            details = data.experimentDetails(experiment_index)
            if toolConvertSafeText(getattr(details, "IsSwath", False)).strip().lower() in {"1", "true", "yes", "on"}:
                return "DIA"
            name = toolConvertSafeText(getattr(details, "Name", "")).lower()
            if "swath" in name or " dia" in f" {name}":
                return "DIA"
        return "DDA"

    @staticmethod
    def __soldierSciexDurationSeconds(data: CFunctionSciexReader) -> str:

        # 计算SCIEX采集时长。
        candidate = None
        for experiment_index in range(data.experiment_count):
            if data.experimentScanCount(experiment_index) <= 0:
                continue
            candidate = experiment_index
            if data.msOrder(experiment_index) == 1:
                break
        if candidate is None:
            return "0"
        experiment = data.ms_sample.GetMSExperiment(int(candidate))
        try:
            last_index = data.experimentScanCount(candidate) - 1
            first_info = experiment.GetMassSpectrumInfo(0)
            last_info = experiment.GetMassSpectrumInfo(last_index)
            first_rt = CFunctionWiffExport.__soldierSciexRTSeconds(first_info)
            end_rt_min = CFunctionWiffExport.__soldierSafeFloatAttr(last_info, "EndRT")
            last_rt = end_rt_min * 60.0 if end_rt_min is not None else CFunctionWiffExport.__soldierSciexRTSeconds(last_info)
            return CFunctionSpectrumExport.headerDurationSeconds(first_rt, last_rt)
        finally:
            dispose = getattr(experiment, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass

    @staticmethod
    def __soldierWriteSciexExportHeaders(data: CFunctionSciexReader, handles: Sequence[object]) -> None:

        # 写入SCIEX导出headers。
        CFunctionSpectrumExport.writeStandardExportHeaders(
            handles,
            data.creation_date,
            data.path.name,
            CFunctionSpectrumExport.headerInstrumentName("SCIEX", data.instrument_name, "SCIEX_WIFF"),
            CFunctionWiffExport.__soldierSciexDurationSeconds(data),
            CFunctionWiffExport.__soldierSciexAcquisitionType(data),
        )

    @staticmethod
    def __soldierWriteSciexExportSpectrum(
        data: CFunctionSciexReader,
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

        # 写入SCIEX导出谱图。
        scan_id = str(global_scan).zfill(width)
        details = data.experimentDetails(experiment_index)
        info = experiment.GetMassSpectrumInfo(int(scan_index))
        spectrum = experiment.GetMassSpectrum(int(scan_index))
        mzs = spectrum.GetCopyOfXValues()
        intensities = spectrum.GetCopyOfYValues()
        mzs, intensities = CFunctionWiffExport.__soldierPrepareArrays(data, mzs, intensities)
        number_of_peaks, bpi, bpm, tic = CFunctionSpectrumExport.sequencePeakStats(mzs, intensities)
        rt_text = f"{CFunctionWiffExport.__soldierSciexRTSeconds(info):.6f}"
        fill_time = CFunctionWiffExport.__soldierSafeFloatAttr(info, "GetActuallFillTime")
        fill_text = format(fill_time, '.6f') if fill_time is not None else ""
        instrument_text = data.instrument_name or toolConvertSafeText(getattr(details, "Name", ""))
        native_id = f"sample={data.sample_index} experiment={experiment_index} cycle={scan_index}"

        if order == 1:
            ms1.write(f"S\t{scan_id}\t{scan_id}\n")
            ms1.write(f"I\tNativeID\t{native_id}\n")
            ms1.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
            ms1.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
            ms1.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
            ms1.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
            ms1.write(f"I\tRetTime\t{rt_text}\n")
            ms1.write(f"I\tIonInjectionTime\t{fill_text}\n")
            ms1.write(f"I\tInstrumentType\t{instrument_text}\n")
            if not header_only:
                CFunctionWiffExport.__soldierWriteSciexPeakLines(ms1, mzs, intensities, mz_decimals, intensity_decimals)
            return 1, 0

        if order == 2:
            parent_mz = CFunctionWiffExport.__soldierSafeParentMZ(info, details)
            parent_text = format(parent_mz, f'.{mz_decimals}f') if parent_mz is not None else ''
            collision_energy = CFunctionWiffExport.__soldierSafeFloatAttr(info, "CollisionEnergy")
            ms2.write(f"S\t{scan_id}\t{scan_id}\t{parent_text}\n")
            ms2.write(f"I\tNativeID\t{native_id}\n")
            ms2.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
            ms2.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
            ms2.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
            ms2.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
            ms2.write(f"I\tRetTime\t{rt_text}\n")
            ms2.write(f"I\tIonInjectionTime\t{fill_text}\n")
            ms2.write("I\tActivationType\tCID\n")
            ms2.write(f"I\tInstrumentType\t{instrument_text}\n")
            ms2.write(f"I\tPrecursorScan\t{precursor_scan}\n")
            ms2.write(f"I\tActivationCenter\t{parent_text}\n")
            ms2.write(f"I\tMonoisotopicMz\t{parent_text}\n")
            if collision_energy is not None:
                ms2.write(f"I\tCollisionEnergy\t{format(collision_energy, f'.{6}f') if collision_energy is not None else ''}\n")
            ms2.write("Z\t0\t\n")
            if not header_only:
                CFunctionWiffExport.__soldierWriteSciexPeakLines(ms2, mzs, intensities, mz_decimals, intensity_decimals)
            return 0, 1

        return 0, 0

    @staticmethod
    def __soldierBuildSciexExportPlan(data: CFunctionSciexReader) -> List[Tuple[int, int, int, int, int]]:

        # WIFF 的扫描位置和实验索引是两级坐标；导出时另编全局扫描号。
        # 按 SCIEX 扫描位置和实验索引生成导出计划。
        plan: List[Tuple[int, int, int, int, int]] = []
        experiment_count = data.experiment_count
        maxScanCount = data.maxScanCount()
        total = sum(data.experimentScanCount(index) for index in range(experiment_count))
        current = 0
        for scan_index in range(maxScanCount):
            last_ms1_scan = 0
            for experiment_index in range(experiment_count):
                if scan_index >= data.experimentScanCount(experiment_index):
                    continue
                current += 1
                global_scan = scan_index * experiment_count + experiment_index + 1
                order = data.msOrder(experiment_index)
                if order == 1:
                    last_ms1_scan = global_scan
                    plan.append((global_scan, scan_index, experiment_index, order, last_ms1_scan))
                elif order == 2:
                    plan.append((global_scan, scan_index, experiment_index, order, last_ms1_scan))
            if scan_index == 0 or (scan_index + 1) % 20 == 0 or scan_index == maxScanCount - 1:
                logProgress("SCIEX plan", current, total, final=(scan_index == maxScanCount - 1))
        return plan

    @staticmethod
    def runExportSciexMSWorker(
        wiff_path: str,
        dll_dir: Optional[str],
        tmp_dir: str,
        stem: str,
        width: int,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int, int]]]],
        header_only: bool,
        centroid: bool,
    ) -> List[Tuple[int, str, str, int, int]]:

        # 在工作进程中导出指定分片的 SCIEX 实验谱。
        workerDP = CDataPack()
        functionSciexReader = CFunctionSciexReader(workerDP)
        functionSciexReader.open(wiff_path, dll_dir, centroid=centroid)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        experiments: Dict[int, object] = {}
        results: List[Tuple[int, str, str, int, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_ms1 = part_dir / f"{chunk_id:04d}.ms1.part"
                part_ms2 = part_dir / f"{chunk_id:04d}.ms2.part"
                n_ms1 = 0
                n_ms2 = 0
                with part_ms1.open("w", encoding="utf-8", newline="\n") as ms1, part_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
                    for global_scan, scan_index, experiment_index, order, precursor_scan in chunk:
                        if experiment_index not in experiments:
                            experiments[experiment_index] = functionSciexReader.ms_sample.GetMSExperiment(int(experiment_index))
                        add_ms1, add_ms2 = CFunctionWiffExport.__soldierWriteSciexExportSpectrum(
                            functionSciexReader, experiments[experiment_index], ms1, ms2, global_scan,
                            scan_index, experiment_index, order, precursor_scan, width, mz_decimals,
                            intensity_decimals, header_only,
                        )
                        n_ms1 += add_ms1
                        n_ms2 += add_ms2
                results.append((chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2))
        finally:
            for exp in experiments.values():
                dispose = getattr(exp, "Dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
            functionSciexReader.close()
        return results

    @staticmethod
    def __captainExportSciexMSSingle(data: CFunctionSciexReader, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False) -> Tuple[Path, Path, int, int]:

        # 协调导出SCIEXmssingle相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        width = max(6, len(str(max(1, data.maxScanCount() * max(1, data.experiment_count)))))
        plan = CFunctionWiffExport.__soldierBuildSciexExportPlan(data)
        n_ms1 = 0
        n_ms2 = 0
        experiments: Dict[int, object] = {}
        try:
            with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionWiffExport.__soldierWriteSciexExportHeaders(data, (ms1, ms2))
                total = len(plan)
                for idx, (global_scan, scan_index, experiment_index, order, precursor_scan) in enumerate(plan, start=1):
                    if idx == 1 or idx % 1000 == 0 or idx == total:
                        logProgress("SCIEX MS1/MS2", idx, total, final=(idx == total))
                    if experiment_index not in experiments:
                        experiments[experiment_index] = data.ms_sample.GetMSExperiment(int(experiment_index))
                    add_ms1, add_ms2 = CFunctionWiffExport.__soldierWriteSciexExportSpectrum(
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

    @staticmethod
    def __captainExportSciexMSParallel(data: CFunctionSciexReader, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, header_only: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:

        # 协调导出SCIEXmsparallel相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        width = max(6, len(str(max(1, data.maxScanCount() * max(1, data.experiment_count)))))
        plan = CFunctionWiffExport.__soldierBuildSciexExportPlan(data)
        chunks = CFunctionSpectrumExport.chunkItemsBySize(plan, export_chunk_size)
        if not chunks:
            with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionWiffExport.__soldierWriteSciexExportHeaders(data, (ms1, ms2))
            return ms1_path, ms2_path, 0, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_wms_", data.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, str, int, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionWiffExport.runExportSciexMSWorker,
                        data.wiff_path,
                        toolConvertSafeText(data.dll_dir),
                        str(tmp_dir),
                        stem,
                        width,
                        mz_decimals,
                        intensity_decimals,
                        jobs,
                        header_only,
                        data.centroid_enabled,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("SCIEX MS1/MS2", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            n_ms1 = sum(item[3] for item in results)
            n_ms2 = sum(item[4] for item in results)
            tmp_ms1 = tmp_dir / f"{stem}{IO_SUFFIX_MS1}"
            tmp_ms2 = tmp_dir / f"{stem}{IO_SUFFIX_MS2}"
            with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionWiffExport.__soldierWriteSciexExportHeaders(data, (ms1, ms2))
                for _, part_ms1, part_ms2, _, _ in results:
                    toolAppendTextFile(ms1, part_ms1)
                    toolAppendTextFile(ms2, part_ms2)
            CFunctionSpectrumExport.publishFile(tmp_ms1, ms1_path)
            CFunctionSpectrumExport.publishFile(tmp_ms2, ms2_path)
            return ms1_path, ms2_path, n_ms1, n_ms2
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def __soldierSciexRTSeconds(info: object) -> float:

        # 计算SCIEX保留时间。
        rt_min = CFunctionWiffExport.__soldierSafeFloatAttr(info, "StartRT")
        if rt_min is None:
            return 0.0
        return rt_min * 60.0

    @staticmethod
    def __soldierSciexParentCharge(info: object) -> int:

        # 处理SCIEX母离子电荷。
        try:
            charge = int(getattr(info, "ParentChargeState"))
            return charge if charge > 0 else 0
        except Exception:
            return 0

    @staticmethod
    def __soldierSciexCustomFieldFloat(data: CFunctionSciexReader, name: str) -> Optional[float]:

        # 处理SCIEXcustom字段浮点数。
        name_lower = name.lower()
        for field in data.sampleCustomFields():
            if toolConvertSafeText(field.get("name", "")).lower() == name_lower:
                return toolConvertFloatValue(toolConvertSafeText(field.get("value", "")))
        return None

    @staticmethod
    def __soldierSciexPrecursorRef(data: CFunctionSciexReader, experiment_index: int, scan_index: int) -> Optional[str]:

        # 从 SCIEX 实验谱信息中取得可用的前体谱图引用。
        for idx in range(experiment_index - 1, -1, -1):
            if data.msOrder(idx) == 1 and scan_index < data.experimentScanCount(idx):
                return f"sample={data.sample_index} experiment={idx} cycle={scan_index}"
        return None

    @staticmethod
    def __soldierPrepareArrays(data: CFunctionSciexReader, mzs, intensities) -> Tuple[List[float], List[float]]:

        # 解码并整理 SCIEX 谱图的 m/z 和强度数组。
        count = min(CFunctionWiffExport.__soldierDotnetLen(mzs), CFunctionWiffExport.__soldierDotnetLen(intensities))
        mz_values = [float(mzs[index]) for index in range(count)]
        intensity_values = [float(intensities[index]) for index in range(count)]
        if not data.centroid_enabled:
            return mz_values, intensity_values
        return CFunctionSciexCentroid.centroidSciexWiffProfile(
            mz_values,
            intensity_values,
        )

    @staticmethod
    def __soldierWriteSciexMzMLSpectrum(
        data: CFunctionSciexReader,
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

        # 将一张 SCIEX 实验谱写成 mzML 谱图记录。
        details = data.experimentDetails(experiment_index)
        info = experiment.GetMassSpectrumInfo(int(scan_index))
        spectrum = experiment.GetMassSpectrum(int(scan_index))
        mzs = spectrum.GetCopyOfXValues()
        intensities = spectrum.GetCopyOfYValues()
        mz_values, intensity_values = CFunctionWiffExport.__soldierPrepareArrays(data, mzs, intensities)
        precursor_mz = CFunctionWiffExport.__soldierSafeParentMZ(info, details) if order == 2 else None
        isolation_width = CFunctionWiffExport.__soldierSciexCustomFieldFloat(
            data, "Q1 Transmission Window Width (Da)"
        ) if order == 2 else None
        collision_energy = CFunctionWiffExport.__soldierSafeFloatAttr(info, "CollisionEnergy")
        CFunctionSpectrumExport.writeMzMLSpectrum(
            handle,
            index,
            f"sample={data.sample_index} experiment={experiment_index} cycle={scan_index}",
            order,
            CFunctionWiffExport.__soldierSciexRTSeconds(info),
            mz_values,
            intensity_values,
            scan_filter=toolConvertSafeText(getattr(details, "Name", "")),
            precursor_mz=precursor_mz,
            isolation_width=isolation_width,
            precursor_ref=CFunctionWiffExport.__soldierSciexPrecursorRef(data, experiment_index, scan_index) if order == 2 else None,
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

    @staticmethod
    def __captainExportSciexMzMLSingle(data: CFunctionSciexReader, out_dir: str) -> Tuple[Path, int]:

        # 协调导出SCIEXmzML单进程相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        mzml_path = out / f"{stem}{IO_SUFFIX_MZML}"
        plan = CFunctionWiffExport.__soldierBuildSciexExportPlan(data)
        experiments: Dict[int, object] = {}
        try:
            spectrum_offsets: List[Tuple[str, int]] = []
            with mzml_path.open("wb") as raw_handle:
                handle = CToolCountingUtf8Writer(raw_handle)
                CFunctionSpectrumExport.writeMzMLHeader(handle, stem, data.path, len(plan))
                total = len(plan)
                for index, (global_scan, scan_index, experiment_index, order, precursor_scan) in enumerate(plan):
                    if index == 0 or (index + 1) % 1000 == 0 or index + 1 == total:
                        logProgress("SCIEX mzML", index + 1, total, final=(index + 1 == total))
                    if experiment_index not in experiments:
                        experiments[experiment_index] = data.ms_sample.GetMSExperiment(int(experiment_index))
                    CFunctionWiffExport.__soldierWriteSciexMzMLSpectrum(data, experiments[experiment_index], handle, index, global_scan, scan_index, experiment_index, order, precursor_scan, spectrum_offsets)
                CFunctionSpectrumExport.writeMzMLFooter(handle, spectrum_offsets)
        finally:
            for exp in experiments.values():
                dispose = getattr(exp, "Dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
        return mzml_path, len(plan)

    @staticmethod
    def runExportSciexMzMLWorker(
        wiff_path: str,
        dll_dir: Optional[str],
        tmp_dir: str,
        stem: str,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int, int, int]]]],
        centroid: bool,
    ) -> List[Tuple[int, str, int]]:

        # 导出SCIEXmzML工作进程。
        workerDP = CDataPack()
        functionSciexReader = CFunctionSciexReader(workerDP)
        functionSciexReader.open(wiff_path, dll_dir, centroid=centroid)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        experiments: Dict[int, object] = {}
        results: List[Tuple[int, str, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_path = part_dir / f"{chunk_id:04d}.mzML.part"
                with part_path.open("w", encoding="utf-8", newline="\n") as handle:
                    for index, global_scan, scan_index, experiment_index, order, precursor_scan in chunk:
                        if experiment_index not in experiments:
                            experiments[experiment_index] = functionSciexReader.ms_sample.GetMSExperiment(int(experiment_index))
                        CFunctionWiffExport.__soldierWriteSciexMzMLSpectrum(functionSciexReader, experiments[experiment_index], handle, index, global_scan, scan_index, experiment_index, order, precursor_scan)
                results.append((chunk_id, str(part_path), len(chunk)))
        finally:
            for exp in experiments.values():
                dispose = getattr(exp, "Dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
            functionSciexReader.close()
        return results

    @staticmethod
    def __captainExportSciexMzMLParallel(data: CFunctionSciexReader, out_dir: str, workers: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 协调导出SCIEXmzML并行相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        mzml_path = out / f"{stem}{IO_SUFFIX_MZML}"
        plan = CFunctionWiffExport.__soldierBuildSciexExportPlan(data)
        indexed_plan = [(index, global_scan, scan_index, experiment_index, order, precursor_scan) for index, (global_scan, scan_index, experiment_index, order, precursor_scan) in enumerate(plan)]
        chunks = CFunctionSpectrumExport.chunkItemsBySize(indexed_plan, export_chunk_size)
        if not chunks:
            with mzml_path.open("wb") as raw_handle:
                handle = CToolCountingUtf8Writer(raw_handle)
                CFunctionSpectrumExport.writeMzMLHeader(handle, stem, data.path, 0)
                CFunctionSpectrumExport.writeMzMLFooter(handle, [])
            return mzml_path, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_wmzml_", data.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionWiffExport.runExportSciexMzMLWorker,
                        data.wiff_path,
                        toolConvertSafeText(data.dll_dir),
                        str(tmp_dir),
                        stem,
                        jobs,
                        data.centroid_enabled,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("SCIEX mzML", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            tmp_mzml = tmp_dir / f"{stem}{IO_SUFFIX_MZML}"
            spectrum_offsets: List[Tuple[str, int]] = []
            with tmp_mzml.open("wb") as raw_handle:
                handle = CToolCountingUtf8Writer(raw_handle)
                CFunctionSpectrumExport.writeMzMLHeader(handle, stem, data.path, len(plan))
                for _, part_path, _ in results:
                    CFunctionSpectrumExport.appendMzMLPart(handle, part_path, spectrum_offsets)
                CFunctionSpectrumExport.writeMzMLFooter(handle, spectrum_offsets)
            CFunctionSpectrumExport.publishFile(tmp_mzml, mzml_path)
            return mzml_path, len(plan)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def __soldierWriteSciexMGFSpectrum(
        data: CFunctionSciexReader,
        experiment,
        handle,
        global_scan: int,
        scan_index: int,
        experiment_index: int,
        precursor_scan: int,
        mz_decimals: int,
        intensity_decimals: int,
    ) -> None:

        # 将一张 SCIEX 实验谱写成 MGF 谱图记录。
        details = data.experimentDetails(experiment_index)
        info = experiment.GetMassSpectrumInfo(int(scan_index))
        spectrum = experiment.GetMassSpectrum(int(scan_index))
        mzs = spectrum.GetCopyOfXValues()
        intensities = spectrum.GetCopyOfYValues()
        mzs, intensities = CFunctionWiffExport.__soldierPrepareArrays(data, mzs, intensities)
        pepmass = CFunctionWiffExport.__soldierSafeParentMZ(info, details)
        isolation_width = CFunctionWiffExport.__soldierSciexCustomFieldFloat(
            data, "Q1 Transmission Window Width (Da)"
        )
        CFunctionSpectrumExport.writeMGFSpectrum(
            handle,
            f"{data.path.name} sample={data.sample_index} experiment={experiment_index} cycle={scan_index}",
            CFunctionWiffExport.__soldierSciexRTSeconds(info),
            mzs,
            intensities,
            mz_decimals,
            intensity_decimals,
            pepmass=pepmass,
            charge=CFunctionWiffExport.__soldierSciexParentCharge(info),
            params={
                "SCANS": global_scan,
                "NATIVEID": f"sample={data.sample_index} experiment={experiment_index} cycle={scan_index}",
                "PRECURSOR_SCAN": precursor_scan,
                "EXPERIMENT": experiment_index,
                "CYCLE": scan_index,
                "EXPERIMENT_NAME": getattr(details, "Name", ""),
                "COLLISION_ENERGY": CFunctionWiffExport.__soldierSafeFloatAttr(info, "CollisionEnergy"),
                "ISOLATION_WIDTH": f"{isolation_width:.6f}" if isolation_width else "",
            },
        )

    @staticmethod
    def __soldierSciexMGFPlan(data: CFunctionSciexReader) -> List[Tuple[int, int, int, int]]:

        # 按 SCIEX 扫描和实验索引生成 MGF 谱图清单。
        return [
            (global_scan, scan_index, experiment_index, precursor_scan)
            for global_scan, scan_index, experiment_index, order, precursor_scan in CFunctionWiffExport.__soldierBuildSciexExportPlan(data)
            if order == 2
        ]

    @staticmethod
    def __captainExportSciexMGFSingle(data: CFunctionSciexReader, out_dir: str, mz_decimals: int, intensity_decimals: int) -> Tuple[Path, int]:

        # 协调导出SCIEXMGF单进程相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        mgf_path = out / f"{stem}{IO_SUFFIX_MGF}"
        plan = CFunctionWiffExport.__soldierSciexMGFPlan(data)
        experiments: Dict[int, object] = {}
        try:
            with mgf_path.open("w", encoding="utf-8", newline="\n") as handle:
                total = len(plan)
                for idx, (global_scan, scan_index, experiment_index, precursor_scan) in enumerate(plan, start=1):
                    if idx == 1 or idx % 1000 == 0 or idx == total:
                        logProgress("SCIEX MGF", idx, total, final=(idx == total))
                    if experiment_index not in experiments:
                        experiments[experiment_index] = data.ms_sample.GetMSExperiment(int(experiment_index))
                    CFunctionWiffExport.__soldierWriteSciexMGFSpectrum(data, experiments[experiment_index], handle, global_scan, scan_index, experiment_index, precursor_scan, mz_decimals, intensity_decimals)
        finally:
            for exp in experiments.values():
                dispose = getattr(exp, "Dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
        return mgf_path, len(plan)

    @staticmethod
    def runExportSciexMGFWorker(
        wiff_path: str,
        dll_dir: Optional[str],
        tmp_dir: str,
        stem: str,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int]]]],
        centroid: bool,
    ) -> List[Tuple[int, str, int]]:

        # 导出SCIEXMGF工作进程。
        workerDP = CDataPack()
        functionSciexReader = CFunctionSciexReader(workerDP)
        functionSciexReader.open(wiff_path, dll_dir, centroid=centroid)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        experiments: Dict[int, object] = {}
        results: List[Tuple[int, str, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_path = part_dir / f"{chunk_id:04d}.mgf.part"
                with part_path.open("w", encoding="utf-8", newline="\n") as handle:
                    for global_scan, scan_index, experiment_index, precursor_scan in chunk:
                        if experiment_index not in experiments:
                            experiments[experiment_index] = functionSciexReader.ms_sample.GetMSExperiment(int(experiment_index))
                        CFunctionWiffExport.__soldierWriteSciexMGFSpectrum(functionSciexReader, experiments[experiment_index], handle, global_scan, scan_index, experiment_index, precursor_scan, mz_decimals, intensity_decimals)
                results.append((chunk_id, str(part_path), len(chunk)))
        finally:
            for exp in experiments.values():
                dispose = getattr(exp, "Dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
            functionSciexReader.close()
        return results

    @staticmethod
    def __captainExportSciexMGFParallel(data: CFunctionSciexReader, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 协调导出SCIEXMGF并行相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        mgf_path = out / f"{stem}{IO_SUFFIX_MGF}"
        plan = CFunctionWiffExport.__soldierSciexMGFPlan(data)
        chunks = CFunctionSpectrumExport.chunkItemsBySize(plan, export_chunk_size)
        if not chunks:
            mgf_path.write_text("", encoding="utf-8")
            return mgf_path, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_wmgf_", data.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionWiffExport.runExportSciexMGFWorker,
                        data.wiff_path,
                        toolConvertSafeText(data.dll_dir),
                        str(tmp_dir),
                        stem,
                        mz_decimals,
                        intensity_decimals,
                        jobs,
                        data.centroid_enabled,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("SCIEX MGF", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            tmp_mgf = tmp_dir / f"{stem}{IO_SUFFIX_MGF}"
            with tmp_mgf.open("w", encoding="utf-8", newline="\n") as handle:
                for _, part_path, _ in results:
                    toolAppendTextFile(handle, part_path)
            CFunctionSpectrumExport.publishFile(tmp_mgf, mgf_path)
            return mgf_path, len(plan)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @classmethod
    def __captainIterMsx(cls, data) -> Iterator[CDataMsXSpectrum]:

        # 协调逐项读取SCIEX相关流程。
        total = sum(int(data.experimentScanCount(index)) for index in range(int(data.experiment_count)))
        ordinal = 0
        for experiment_index in range(int(data.experiment_count)):
            order = int(data.msOrder(experiment_index))
            experiment = data.ms_sample.GetMSExperiment(int(experiment_index))
            try:
                for scan_index in range(int(data.experimentScanCount(experiment_index))):
                    ordinal += 1
                    if ordinal == 1 or ordinal % 1000 == 0 or ordinal == total:
                        logProgress("Build MSX", ordinal, total, final=(ordinal == total))
                    yield CFunctionWiffExport.__soldierMsxSpectrum(data, experiment, experiment_index, scan_index, order)
            finally:
                dispose = getattr(experiment, "Dispose", None)
                if callable(dispose):
                    try:
                        dispose()
                    except Exception:
                        pass

    @staticmethod
    def __soldierMsxSpectrum(data, experiment, experiment_index: int, scan_index: int, order: int) -> CDataMsXSpectrum:

        # 处理SCIEX谱图。
        spectrum = experiment.GetMassSpectrum(int(scan_index))
        mzs = spectrum.GetCopyOfXValues()
        intensities = spectrum.GetCopyOfYValues()
        info = experiment.GetMassSpectrumInfo(scan_index)
        precursor = None
        charge = 0
        for name in ("Q1", "PrecursorMZ", "PrecursorMz"):
            try:
                value = float(getattr(info, name))
                if value > 0:
                    precursor = value
                    break
            except Exception:
                pass
        rt = 0.0
        for name in ("RetentionTime", "RT", "Time"):
            try:
                rt = float(getattr(info, name))
                break
            except Exception:
                pass
        for name in ("ParentChargeState", "ChargeState", "Charge"):
            try:
                value = int(getattr(info, name))
                if value > 0:
                    charge = value
                    break
            except Exception:
                pass
        scan = int(scan_index) * int(data.experiment_count) + int(experiment_index) + 1
        mz_values = [float(item) for item in mzs]
        intensity_values = [float(item) for item in intensities]
        if data.centroid_enabled:
            mz_values, intensity_values = CFunctionSciexCentroid.centroidSciexWiffProfile(
                mz_values,
                intensity_values,
            )
        activation_type = None
        nce = None
        for attribute_name in ("ActivationType", "ActivationTypeName", "MsMsType"):
            try:
                candidate = getattr(info, attribute_name)
                if candidate is not None and str(candidate).strip():
                    activation_type = str(candidate).strip()
                    break
            except Exception:
                pass
        for attribute_name in ("CollisionEnergy", "NCE", "CE"):
            try:
                candidate = float(getattr(info, attribute_name))
                if candidate != 0:
                    nce = candidate
                    break
            except Exception:
                pass
        precursor_value = precursor if order > 1 else None
        return CDataMsXSpectrum(
            scan=scan,
            ms_level=order,
            rt_seconds=rt,
            precursor_mz=precursor_value,
            mzs=mz_values,
            intensities=intensity_values,
            isolation_center=precursor_value,
            charge=charge,
            cycle=int(scan_index),
            q_experiment=int(experiment_index),
            activation_type=activation_type,
            nce=nce,
            instrument_type="SCIEX",
        )


class CFunctionSciexMetadata:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    @property
    def data(self) -> CFunctionSciexReader:

        return CFunctionSciexReader(self.dp)

    def collectMetadata(self) -> Dict[str, Any]:

        # 读取并汇总原始文件的仪器元数据。
        data = self.data
        experiments = [self.__captainSciexExperimentRecord(data, index) for index in range(data.experiment_count)]
        ms1_experiments = [row for row in experiments if row.get("ms_level") == 1]
        ms2_experiments = [row for row in experiments if row.get("ms_level") == 2]
        first_ms1 = int(ms1_experiments[0]["index"]) if ms1_experiments else None
        first_ms2 = int(ms2_experiments[0]["index"]) if ms2_experiments else None
        return {
            "schema": {"name": "apu_export_wiff_summary", "version": "1.0", "source_type": "sciex_wiff"},
            "input": {"wiff_path": data.wiff_path, "dll_dir": str(data.dll_dir), "sidecar_files": self.__soldierSciexSidecarRecords(data.path)},
            "summary": {
                "creationDate": data.creation_date, "sample_count": data.sample_count,
                "selected_sample_index": data.sample_index, "instrumentName": data.instrument_name,
                "experiment_count": data.experiment_count, "ms1_experiment_count": len(ms1_experiments),
                "ms2_experiment_count": len(ms2_experiments), "max_cycle_count": data.maxScanCount(),
                "total_spectrum_slots": data.experiment_count * data.maxScanCount(),
            },
            "sample": {
                "has_mass_spectrometer_data": toolConvertJsonSafeValue(self.__soldierSafeAttr(data.sample, "HasMassSpectrometerData")),
                "sample_state": toolConvertJsonSafeValue(self.__soldierSafeAttr(data.sample, "SampleState")),
                "has_adc_data": toolConvertJsonSafeValue(self.__soldierSafeAttr(data.sample, "HasADCData")),
                "has_dad_data": toolConvertJsonSafeValue(self.__soldierSafeAttr(data.sample, "HasDADData")),
                "custom_fields": data.sampleCustomFields(),
                "details_properties": toolGetDotNetProperties(self.__soldierSafeAttr(data.sample, "Details"), max_value_len=8000),
                "basic_sample_infos": self.__captainSciexBasicSampleInfos(data),
            },
            "experiments": experiments,
            "representative_spectra": {"ms1": self.__captainSciexRepresentativeSpectrum(data, first_ms1), "ms2": self.__captainSciexRepresentativeSpectrum(data, first_ms2)},
        }

    @staticmethod
    def __soldierSafeParentMZ(info: object, details: object) -> Optional[float]:

        # 安全获取母离子mz。
        try:
            value = getattr(info, "ParentMZ")
            if value is not None and float(value) > 0:
                return float(value)
        except Exception:
            pass
        return CFunctionSciexMetadata.__soldierSciexParentMZFromName(details)

    @staticmethod
    def __soldierSafeAttr(obj: object, name: str) -> Any:

        # 安全获取属性。
        try:
            return getattr(obj, name)
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {toolConvertSafeText(exc)}"}

    @staticmethod
    def __soldierSciexParentMZFromName(details: object) -> Optional[float]:

        # 处理SCIEX母离子mz名称。
        match = re.search(r"\bPI\s+of\s+([0-9]+(?:\.[0-9]+)?)", toolConvertSafeText(getattr(details, "Name", "")), flags=re.IGNORECASE)
        if match:
            return float(match.group(1))
        return None

    @staticmethod
    def __soldierSciexSidecarRecords(wiff_path: Path) -> List[Dict[str, Any]]:

        # 读取SCIEX配套。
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

    @staticmethod
    def __soldierDotnetObjectRecord(obj: object, max_value_len: int = 8000) -> Dict[str, Any]:

        # 处理.NET对象记录。
        if obj is None:
            return {}
        return {
            "type": toolGetDotNetTypeName(obj),
            "text": toolFormatTextValue(obj, max_len=max_value_len),
            "properties": toolGetDotNetProperties(obj, max_value_len=max_value_len),
        }

    @staticmethod
    def __soldierDotnetCollectionRecords(value: object, max_items: int = 5000, max_value_len: int = 4000) -> List[Dict[str, Any]]:

        # 读取.NET集合。
        if value is None:
            return []
        records: List[Dict[str, Any]] = []
        try:
            length = int(value.Length)
            for idx in range(min(length, max_items)):
                item = value[idx]
                record = CFunctionSciexMetadata.__soldierDotnetObjectRecord(item, max_value_len=max_value_len)
                record["index"] = idx
                records.append(record)
            return records
        except Exception:
            pass
        try:
            for idx, item in zip(range(max_items), value):
                record = CFunctionSciexMetadata.__soldierDotnetObjectRecord(item, max_value_len=max_value_len)
                record["index"] = idx
                records.append(record)
        except Exception:
            return []
        return records

    @staticmethod
    def __soldierDotnetDictionaryRecords(value: object, max_items: int = 10000, max_value_len: int = 4000) -> List[Dict[str, Any]]:

        # 读取.NET字典。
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
                records.append({"index": idx, "text": toolFormatTextValue(item, max_len=max_value_len), "properties": toolGetDotNetProperties(item, max_value_len=max_value_len)})
                continue
            records.append(
                {
                    "index": idx,
                    "key": toolConvertSafeText(key),
                    "value": toolFormatTextValue(val, max_len=max_value_len),
                    "value_type": toolGetDotNetTypeName(val),
                    "value_properties": toolGetDotNetProperties(val, max_value_len=max_value_len),
                }
            )
        return records

    @staticmethod
    def __captainSciexBasicSampleInfos(data: CFunctionSciexReader) -> List[Dict[str, Any]]:

        try:
            return CFunctionSciexMetadata.__soldierDotnetCollectionRecords(data.provider.GetBasicSampleInfos(data.wiff_path), max_items=1000, max_value_len=8000)
        except Exception:
            return []

    @staticmethod
    def __captainSciexFirstSpectrumInfoRecord(data: CFunctionSciexReader, experiment_index: int) -> Dict[str, Any]:

        # 协调查找谱图信息记录相关流程。
        if data.experimentScanCount(experiment_index) <= 0:
            return {}
        details = data.experimentDetails(experiment_index)
        exp = data.ms_sample.GetMSExperiment(int(experiment_index))
        try:
            info = exp.GetMassSpectrumInfo(0)
            parent_mz = CFunctionSciexMetadata.__soldierSafeParentMZ(info, details)
            return {
                "type": toolGetDotNetTypeName(info),
                "properties": toolGetDotNetProperties(info, max_value_len=8000),
                "selected": {
                    "MSLevel": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "MSLevel")),
                    "StartRT": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "StartRT")),
                    "EndRT": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "EndRT")),
                    "ParentMZ": parent_mz,
                    "ParentChargeState": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "ParentChargeState")) if parent_mz is not None else None,
                    "CollisionEnergy": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "CollisionEnergy")),
                    "CentroidMode": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "CentroidMode")),
                    "IsProductSpectrum": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "IsProductSpectrum")),
                    "GetActuallFillTime": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "GetActuallFillTime")),
                },
            }
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {toolConvertSafeText(exc)}"}
        finally:
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass

    @staticmethod
    def __captainSciexExperimentRecord(data: CFunctionSciexReader, experiment_index: int, full: bool = False) -> Dict[str, Any]:

        details = data.experimentDetails(experiment_index)
        record: Dict[str, Any] = {
            "index": experiment_index,
            "ms_level": data.msOrder(experiment_index),
            "name": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "Name")),
            "experiment_type": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "ExperimentType")),
            "spectrum_type": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "SpectrumType")),
            "number_of_scans": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "NumberOfScans")),
            "start_mass": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "StartMass")),
            "end_mass": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "EndMass")),
            "is_swath": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "IsSwath")),
            "method_fill_time": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "MethodFillTime")),
            "source_type": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "SourceType")),
            "raw_data_type": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "RawDataType")),
            "polarity": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(details, "Polarity")),
        }
        parent = CFunctionSciexMetadata.__soldierSciexParentMZFromName(details)
        if parent is not None:
            record["parent_mz_from_experiment_name"] = parent
        if not full:
            return record
        record["properties"] = toolGetDotNetProperties(details, max_value_len=8000)
        record["parameters"] = CFunctionSciexMetadata.__soldierDotnetDictionaryRecords(CFunctionSciexMetadata.__soldierSafeAttr(details, "Parameters"), max_items=10000, max_value_len=8000)
        record["mass_range_info"] = CFunctionSciexMetadata.__soldierDotnetCollectionRecords(CFunctionSciexMetadata.__soldierSafeAttr(details, "MassRangeInfo"), max_items=1000, max_value_len=8000)
        record["targeted_compound_info"] = CFunctionSciexMetadata.__soldierDotnetObjectRecord(CFunctionSciexMetadata.__soldierSafeAttr(details, "TargetedCompoundInfo"))
        try:
            record["fixed_mass_description"] = toolConvertSafeText(details.GetFixedMassDescription())
        except Exception as exc:
            record["fixed_mass_description"] = {"error": f"{type(exc).__name__}: {toolConvertSafeText(exc)}"}
        try:
            record["dwell_time_scan0"] = toolConvertJsonSafeValue(details.GetDwellTime(0))
        except Exception as exc:
            record["dwell_time_scan0"] = {"error": f"{type(exc).__name__}: {toolConvertSafeText(exc)}"}
        record["first_spectrum_info"] = CFunctionSciexMetadata.__captainSciexFirstSpectrumInfoRecord(data, experiment_index)
        return record

    @staticmethod
    def __captainSciexRepresentativeSpectrum(data: CFunctionSciexReader, experiment_index: Optional[int], scan_index: int = 0) -> Optional[Dict[str, Any]]:

        # 协调选择谱图相关流程。
        if experiment_index is None:
            return None
        if scan_index >= data.experimentScanCount(experiment_index):
            return None
        details = data.experimentDetails(experiment_index)
        exp = data.ms_sample.GetMSExperiment(int(experiment_index))
        try:
            info = exp.GetMassSpectrumInfo(scan_index)
            spectrum = exp.GetMassSpectrum(scan_index)
            parent_mz = CFunctionSciexMetadata.__soldierSafeParentMZ(info, details)
            parent_charge = CFunctionSciexMetadata.__soldierSafeAttr(info, "ParentChargeState") if parent_mz is not None else None
            global_scan = scan_index * data.experiment_count + experiment_index + 1
            return {
                "global_scan": global_scan,
                "native_id": f"sample={data.sample_index} experiment={experiment_index} cycle={scan_index}",
                "sample_index": data.sample_index,
                "experiment_index": experiment_index,
                "cycle": scan_index,
                "experiment": CFunctionSciexMetadata.__captainSciexExperimentRecord(data, experiment_index, full=True),
                "spectrum_info": {
                    "MSLevel": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "MSLevel")),
                    "StartRT": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "StartRT")),
                    "EndRT": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "EndRT")),
                    "ParentMZ": parent_mz,
                    "ParentChargeState": toolConvertJsonSafeValue(parent_charge),
                    "CollisionEnergy": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "CollisionEnergy")),
                    "CentroidMode": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "CentroidMode")),
                    "IsProductSpectrum": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "IsProductSpectrum")),
                    "GetActuallFillTime": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(info, "GetActuallFillTime")),
                },
                "spectrum": {
                    "NumDataPoints": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "NumDataPoints")),
                    "MinimumXValue": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "MinimumXValue")),
                    "MaximumXValue": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "MaximumXValue")),
                    "MinimumYValue": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "MinimumYValue")),
                    "MaximumYValue": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "MaximumYValue")),
                    "XName": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "XName")),
                    "XUnits": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "XUnits")),
                    "YName": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "YName")),
                    "YUnits": toolConvertJsonSafeValue(CFunctionSciexMetadata.__soldierSafeAttr(spectrum, "YUnits")),
                },
            }
        finally:
            dispose = getattr(exp, "Dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass


class CFunctionSciexSummary:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def writeSummary(self, path_output: str) -> Tuple[Path, Path]:

        # 生成原始文件的文本和 JSON 摘要。
        data = CFunctionSciexReader(self.dp)
        out = Path(path_output).resolve()
        out.mkdir(parents=True, exist_ok=True)
        summary_txt_path = out / f"{data.path.stem}{IO_SUFFIX_SUMMARY_TEXT}"
        summary_json_path = out / f"{data.path.stem}{IO_SUFFIX_SUMMARY_JSON}"
        functionMetadata = CFunctionSciexMetadata(self.dp)
        context = functionMetadata.collectMetadata()
        summary = context["summary"]
        sample = context["sample"]
        experiments = context["experiments"]
        representative = context["representative_spectra"]
        sidecars = context["input"]["sidecar_files"]

        with summary_json_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(context, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

        with summary_txt_path.open("w", encoding="utf-8", newline="\n") as handle:
            toolWriteBlock(handle, "WIFF FILE COMMON INFORMATION")
            handle.write(f"Path\t{context['input']['wiff_path']}\n")
            handle.write(f"DLLDir\t{context['input']['dll_dir']}\n")
            for key, title in (
                ("creationDate", "CreationDate"), ("sample_count", "SampleCount"),
                ("selected_sample_index", "SelectedSampleIndex"), ("instrumentName", "InstrumentName"),
                ("experiment_count", "ExperimentCount"), ("ms1_experiment_count", "MS1ExperimentCount"),
                ("ms2_experiment_count", "MS2ExperimentCount"), ("max_cycle_count", "MaxCycleCount"),
                ("total_spectrum_slots", "TotalSpectrumSlots"),
            ):
                handle.write(f"{title}\t{summary.get(key, '')}\n")

            toolWriteBlock(handle, "WIFF SIDE FILES")
            if sidecars:
                handle.write("SizeBytes\tName\tPath\n")
                for item in sidecars:
                    handle.write(f"{item['size_bytes']}\t{item['name']}\t{item['path']}\n")
            else:
                handle.write("<none found>\n")

            toolWriteBlock(handle, "SAMPLE INFORMATION")
            for key, title in (
                ("has_mass_spectrometer_data", "HasMassSpectrometerData"),
                ("sample_state", "SampleState"), ("has_adc_data", "HasADCData"),
                ("has_dad_data", "HasDADData"),
            ):
                handle.write(f"{title}\t{sample.get(key, '')}\n")

            toolWriteBlock(handle, "SAMPLE CUSTOM FIELDS")
            custom_fields = sample.get("custom_fields", [])
            if custom_fields:
                handle.write("Index\tName\tValue\n")
                for field in custom_fields:
                    handle.write(f"{field.get('index', '')}\t{field.get('name', '')}\t{field.get('value', '')}\n")
            else:
                handle.write("<empty>\n")

            toolWriteBlock(handle, "SAMPLE DETAILS PROPERTIES")
            details = sample.get("details_properties", {})
            if details:
                for key in sorted(details):
                    handle.write(f"{key}\t{details[key]}\n")
            else:
                handle.write("<empty>\n")

            toolWriteBlock(handle, "EXPERIMENT OVERVIEW")
            handle.write("Index\tMSLevel\tName\tExperimentType\tSpectrumType\tNumberOfScans\tStartMass\tEndMass\tIsSwath\tMethodFillTime\tParentMZFromName\n")
            for row in experiments:
                handle.write(
                    f"{row.get('index', '')}\t{row.get('ms_level', '')}\t{row.get('name', '')}\t{row.get('experiment_type', '')}\t"
                    f"{row.get('spectrum_type', '')}\t{row.get('number_of_scans', '')}\t{row.get('start_mass', '')}\t"
                    f"{row.get('end_mass', '')}\t{row.get('is_swath', '')}\t{row.get('method_fill_time', '')}\t"
                    f"{row.get('parent_mz_from_experiment_name', '')}\n"
                )
            self.__captainWriteSciexSpectrumSummary(handle, "REPRESENTATIVE MS1 SPECTRUM", representative.get("ms1"))
            self.__captainWriteSciexSpectrumSummary(handle, "REPRESENTATIVE MS2 SPECTRUM", representative.get("ms2"))
        return summary_txt_path, summary_json_path

    @staticmethod
    def __captainWriteSciexSpectrumSummary(handle, title: str, record: Optional[Dict[str, Any]]) -> None:

        # 协调写入SCIEX谱图摘要相关流程。
        toolWriteBlock(handle, title)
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
                CFunctionSciexSummary.__soldierWriteSciexProperties(handle, "Experiment Details Properties", props)
            CFunctionSciexSummary.__soldierWriteSciexDictionaryRecords(handle, "Experiment Parameters", exp.get("parameters", []))
            CFunctionSciexSummary.__soldierWriteSciexCollectionRecords(handle, "Experiment MassRangeInfo", exp.get("mass_range_info", []))
            targeted = exp.get("targeted_compound_info", {})
            if isinstance(targeted, dict):
                CFunctionSciexSummary.__soldierWriteSciexObjectRecord(handle, "Experiment TargetedCompoundInfo", targeted)
            first_info = exp.get("first_spectrum_info", {})
            if isinstance(first_info, dict):
                selected = first_info.get("selected", {})
                if isinstance(selected, dict):
                    CFunctionSciexSummary.__soldierWriteSciexProperties(handle, "Experiment FirstSpectrumInfo Selected", selected)
                props = first_info.get("properties", {})
                if isinstance(props, dict):
                    CFunctionSciexSummary.__soldierWriteSciexProperties(handle, "Experiment FirstSpectrumInfo Properties", props)
        for section in ("spectrum_info", "spectrum"):
            values = record.get(section, {})
            handle.write(f"\n[{section}]\n")
            if isinstance(values, dict):
                for key, value in values.items():
                    handle.write(f"{key}\t{value}\n")

    @staticmethod
    def __soldierWriteSciexProperties(handle, title: str, values: Dict[str, Any]) -> None:

        # 写入SCIEX属性。
        handle.write(f"\n[{title}]\n")
        if not values:
            handle.write("<empty>\n")
            return
        for key in sorted(values):
            handle.write(f"{key}\t{values[key]}\n")

    @staticmethod
    def __soldierWriteSciexObjectRecord(handle, title: str, record: Dict[str, Any]) -> None:

        # 写入SCIEX对象记录。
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

    @staticmethod
    def __soldierWriteSciexCollectionRecords(handle, title: str, records: Sequence[Dict[str, Any]]) -> None:

        # 写入SCIEX集合记录。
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

    @staticmethod
    def __soldierWriteSciexDictionaryRecords(handle, title: str, records: Sequence[Dict[str, Any]]) -> None:

        # 写入SCIEX字典记录。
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


class CFunctionSciexCentroid:

    @classmethod
    def centroidSciexWiffProfile(
        cls,
        mzs: Sequence[float],
        intensities: Sequence[float],
    ) -> Tuple[List[float], List[float]]:

        # 按 WIFF 的 ppm 间隔阈值分段并计算质心，避免合并稀疏轮廓空档两侧的峰。
        count = min(len(mzs), len(intensities))
        if count <= 0:
            return [], []
        mz = [float(mzs[index]) for index in range(count)]
        intensity = [float(intensities[index]) for index in range(count)]
        if _sciex_wiff_centroid_profile_native is not None:
            try:
                import numpy

                native_mz, native_intensity = _sciex_wiff_centroid_profile_native(
                    numpy.asarray(mz, dtype=numpy.float64),
                    numpy.asarray(intensity, dtype=numpy.float64),
                    0.0,  # 原生接口保留固定 Da 阈值参数；当前路径只使用 ppm 阈值。
                    WIFF_CENTROID_GAP_PPM,
                    WIFF_CENTROID_GAP_BIN_SIZE_DA,
                )
                return native_mz.tolist(), native_intensity.tolist()
            except (ImportError, TypeError, ValueError, OverflowError):
                pass
        start = 0
        while start < count and intensity[start] <= 0.0:
            start += 1
        if start >= count:
            return [], []
        peaks: List[Tuple[float, float]] = []
        current_bin = None
        current_threshold_da = 0.0
        index = start + 1
        while index < count:
            if intensity[index] <= 0.0:
                peaks.extend(cls.__captainCentroidWiffRange(mz, intensity, start, index))
                while index < count and intensity[index] <= 0.0:
                    index += 1
                if index >= count:
                    start = count
                    break
                start = index
                current_bin = None
                continue
            midpoint_mz = (mz[index - 1] + mz[index]) * 0.5
            bin_index = math.floor(midpoint_mz / WIFF_CENTROID_GAP_BIN_SIZE_DA)
            if bin_index != current_bin:
                current_bin = bin_index
                bin_center_mz = (bin_index + 0.5) * WIFF_CENTROID_GAP_BIN_SIZE_DA
                current_threshold_da = bin_center_mz * WIFF_CENTROID_GAP_PPM * 1e-6
            if current_threshold_da > 0.0 and mz[index] - mz[index - 1] > current_threshold_da:
                peaks.extend(cls.__captainCentroidWiffRange(mz, intensity, start, index))
                start = index
                current_bin = None
            index += 1
        if start < count:
            peaks.extend(cls.__captainCentroidWiffRange(mz, intensity, start, count))
        return [item[0] for item in peaks], [item[1] for item in peaks]

    @classmethod
    def __captainCentroidWiffRange(
        cls, mz: Sequence[float], intensity: Sequence[float], start: int, end: int
    ) -> List[Tuple[float, float]]:

        # 在 WIFF 已分段的范围内识别局部峰并计算质心 m/z 与峰强度。
        if end <= start:
            return []
        if end - start == 1:
            return [(mz[start], intensity[start])] if intensity[start] > 0.0 else []
        peaks: List[Tuple[float, float]] = []
        last = end - 1
        index = start
        while index <= last:
            apex_y = intensity[index]
            if apex_y <= 0.0:
                index += 1
                continue
            previous_y = intensity[index - 1] if index > start else 0.0
            next_y = intensity[index + 1] if index < last else 0.0
            if apex_y < previous_y or apex_y < next_y:
                index += 1
                continue
            plateau_end = index
            while plateau_end < last and intensity[plateau_end + 1] == apex_y:
                plateau_end += 1
            next_y = intensity[plateau_end + 1] if plateau_end < last else 0.0
            if apex_y <= previous_y or apex_y <= next_y:
                index = plateau_end + 1
                continue
            apex = (index + plateau_end) // 2
            left = apex
            while left > start and intensity[left - 1] <= intensity[left] and intensity[left - 1] > 0.0:
                left -= 1
            right = apex
            while right < last and intensity[right + 1] <= intensity[right] and intensity[right + 1] > 0.0:
                right += 1
            area = 0.0
            weighted_mz = 0.0
            point_count = 0
            for point in range(left, right + 1):
                value = intensity[point]
                if value > 0.0:
                    area += value
                    weighted_mz += mz[point] * value
                    point_count += 1
            if area <= 0.0:
                index = max(index + 1, right + 1)
                continue
            centroid_mz = weighted_mz / area
            if point_count == 1:
                centroid_mz = mz[apex]
            elif point_count >= 3 and start < apex < last:
                refined = cls.__soldierWiffParabolicCenter(mz, intensity, apex)
                if refined is not None:
                    centroid_mz = refined
            peaks.append((centroid_mz, area))
            index = max(index + 1, right + 1)
        return peaks

    @staticmethod
    def __soldierWiffParabolicCenter(mz: Sequence[float], intensity: Sequence[float], apex: int) -> float | None:

        # 用 WIFF 峰顶附近的三个轮廓点拟合抛物线，估算峰中心 m/z。
        x1, x2, x3 = mz[apex - 1], mz[apex], mz[apex + 1]
        y1, y2, y3 = intensity[apex - 1], intensity[apex], intensity[apex + 1]
        if min(y1, y2, y3) <= 0.0 or len({x1, x2, x3}) != 3:
            return None
        log1, log2, log3 = math.log(y1), math.log(y2), math.log(y3)
        denominator = (x1 - x2) * (x1 - x3) * (x2 - x3)
        if denominator == 0.0:
            return None
        coefficient_a = (x3 * (log2 - log1) + x2 * (log1 - log3) + x1 * (log3 - log2)) / denominator
        if coefficient_a >= 0.0:
            return None
        coefficient_b = (x3 * x3 * (log1 - log2) + x2 * x2 * (log3 - log1) + x1 * x1 * (log2 - log3)) / denominator
        center = -coefficient_b / (2.0 * coefficient_a)
        return center if min(x1, x3) <= center <= max(x1, x3) else None
