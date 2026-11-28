

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from MSData import CDataBrukerReader, CDataMsXSpectrum, CDataPack
from MSFunctionCommon import CFunctionSpectrumExport
from MSLogging import logProgress, logToUser
from MSSystem import (DEFAULT_MS_X_WORKER_CAP, D_FRAME_SUMMARY_KEYS, D_GLOBAL_METADATA_KEYS,
                       D_METHOD_PARAMETER_KEYS, D_MOBILITY_DECIMALS,
                       IO_SUFFIX_BRUKER, IO_SUFFIX_MGF, IO_SUFFIX_MS1,
                       IO_SUFFIX_MS2, IO_SUFFIX_MZML, IO_SUFFIX_SUMMARY_JSON,
                       IO_SUFFIX_SUMMARY_TEXT)
from MSTool import (CToolCountingUtf8Writer, toolAppendTextFile,
                     toolConvertJsonSafeValue, toolConvertSafeText,
                     toolCreateTemporaryDir, toolFindVendorLibDirs,
                     toolFormatTextValue, toolGetProgramDir, toolWriteBlock)


class CFunctionBrukerReader:
    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def __getattr__(self, name):

        return getattr(self.dp.myBRUKER, name)

    @property
    def path(self) -> Path:

        return Path(self.dp.myRUN.path_input)

    def open(self, d_path: str, load_reader: bool = True):

        _, pd_local = self.loadNumericLibs()
        path = Path(d_path).resolve()
        if not path.exists() or not path.is_dir() or path.suffix.lower() != IO_SUFFIX_BRUKER:
            raise FileNotFoundError(f"Input must be a Bruker .d directory: {path}")
        reader = None
        if load_reader:
            open_tims = self.__captainLoadTimsReader()
            reader = open_tims(str(path))
        frames = self.__soldierReadSQLTable(path, "Frames")
        dia_frame_info = self.__soldierReadSQLTable(path, "DiaFrameMsMsInfo") if self.tableExists(path, "DiaFrameMsMsInfo") else pd_local.DataFrame()
        dia_windows = self.__soldierReadSQLTable(path, "DiaFrameMsMsWindows") if self.tableExists(path, "DiaFrameMsMsWindows") else pd_local.DataFrame()
        pasef_frame_msms_info = self.__soldierReadSQLTable(path, "PasefFrameMsMsInfo") if self.tableExists(path, "PasefFrameMsMsInfo") else pd_local.DataFrame()
        global_metadata = self.__soldierReadSQLTable(path, "GlobalMetadata") if self.tableExists(path, "GlobalMetadata") else pd_local.DataFrame()
        creation_date = ""
        if not global_metadata.empty:
            key_col = "Key" if "Key" in global_metadata.columns else "Name" if "Name" in global_metadata.columns else None
            if key_col is not None and "Value" in global_metadata.columns:
                date_keys = {"AcquisitionDateTime", "AcquisitionDate", "AcquisitionTime", "AcquisitionDateTimeIso", "Date"}
                for _, row in global_metadata.iterrows():
                    if toolConvertSafeText(row.get(key_col, "")) in date_keys:
                        creation_date = toolConvertSafeText(row.get("Value", ""))
                        break
        self.dp.myRUN.path_input = path
        self.dp.myBRUKER = CDataBrukerReader(
            reader=reader,
            frames=frames,
            creation_date=creation_date,
            dia_frame_info=dia_frame_info,
            dia_windows=dia_windows,
            pasef_frame_msms_info=pasef_frame_msms_info,
            global_metadata=global_metadata,
        )

    @staticmethod
    def analysisDB(path_d: Path) -> Path:

        # 处理分析db。
        path_db = path_d / "analysis.tdf"
        if not path_db.exists():
            raise FileNotFoundError(f"analysis.tdf not found under {path_d}")
        return path_db

    @staticmethod
    def tableExists(path_d: Path, name_table: str) -> bool:

        # 检查指定数据表是否存在。
        with sqlite3.connect(str(CFunctionBrukerReader.analysisDB(path_d))) as connection:
            row = connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name_table,)).fetchone()
        return row is not None

    @staticmethod
    def loadNumericLibs():

        # 加载数值依赖库。
        try:
            import numpy as np_local  # type: ignore
            import pandas as pd_local  # type: ignore
        except Exception as error:
            raise RuntimeError("Reading Bruker .d files requires numpy and pandas.") from error
        return np_local, pd_local

    def close(self) -> None:

        # 关闭Bruker .d 读取器。
        if self.reader is None:
            return
        close = getattr(self.reader, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:
            pass

    def msOrder(self, frame_id: int) -> int:

        # 读取指定扫描或实验的 MS 级别。
        row = self.frames.loc[self.frames["Id"] == frame_id]
        if row.empty or "MsMsType" not in row.columns:
            return 1
        return 1 if int(row.iloc[0]["MsMsType"]) == 0 else 2

    def rtSeconds(self, frame_id: int) -> float:

        # 计算保留时间。
        row = self.frames.loc[self.frames["Id"] == frame_id]
        if row.empty:
            return 0.0
        if "Time" in row.columns:
            return float(row.iloc[0]["Time"])
        if "Rt" in row.columns:
            return float(row.iloc[0]["Rt"])
        return 0.0

    def frameRecordedStats(self, frame_id: int) -> Tuple[int, Optional[float], Optional[float], Optional[float], int]:

        # 计算帧原始记录。
        row = self.frames.loc[self.frames["Id"] == frame_id]
        if row.empty:
            return 0, None, None, None, 0
        record = row.iloc[0]

        def int_field(name: str) -> int:

            # 处理整数字段。
            if name not in self.frames.columns:
                return 0
            try:
                return int(record[name])
            except Exception:
                return 0

        def float_field(name: str) -> Optional[float]:

            # 处理浮点数字段。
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

    def framePeaks(self, frame_id: int):

        # 读取指定帧中的实验峰 m/z 和强度。
        if self.reader is None:
            raise RuntimeError("Bruker peak reader is not loaded. Use load_reader=True for MS export.")
        if self.cached_peak_frame_id == frame_id and self.cached_peak_frame_data is not None:
            return self.cached_peak_frame_data
        _, pd_local = self.loadNumericLibs()
        df = self.reader.query([frame_id])
        if not isinstance(df, pd_local.DataFrame):
            df = pd_local.DataFrame(df)
        self.dp.myBRUKER.cached_peak_frame_id = frame_id
        self.dp.myBRUKER.cached_peak_frame_data = df
        return df

    def windowsForFrame(self, frame_id: int) -> List[Tuple[int, float, float, float, float]]:

        # 处理窗口帧。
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

    def pasefEventsForFrame(self, frame_id: int) -> List[Tuple[int, float, float, float, float]]:

        # 按扫描号顺序读取指定帧关联的 DDA PASEF 隔离事件。
        if self.pasef_frame_msms_info.empty:
            return []
        events = self.pasef_frame_msms_info.loc[self.pasef_frame_msms_info["Frame"] == frame_id]
        if events.empty:
            return []
        sort_columns = [name for name in ("ScanNumBegin", "ScanNumEnd", "Precursor") if name in events.columns]
        if sort_columns:
            events = events.sort_values(sort_columns, kind="mergesort")
        result: List[Tuple[int, float, float, float, float]] = []
        for event_index, (_, row) in enumerate(events.iterrows(), start=1):
            isolation_mz = float(row.get("IsolationMz", 0.0))
            isolation_width = float(row.get("IsolationWidth", 0.0))
            scan_begin = float(row.get("ScanNumBegin", 0.0))
            scan_end = float(row.get("ScanNumEnd", 0.0))
            result.append((event_index, isolation_mz, isolation_width, scan_begin, scan_end))
        return result

    @staticmethod
    def __soldierReadSQLTable(path_d: Path, name_table: str):

        # 读取SQL数据表。
        _, pd_local = CFunctionBrukerReader.loadNumericLibs()
        with sqlite3.connect(str(CFunctionBrukerReader.analysisDB(path_d))) as connection:
            return pd_local.read_sql_query(f"SELECT * FROM {name_table}", connection)

    @staticmethod
    def __soldierPatchPandasIndexing() -> None:

        # 兼容新旧 Pandas 的行索引访问方式。
        _, pd_local = CFunctionBrukerReader.loadNumericLibs()
        if getattr(pd_local.Series, "_ms_negative_index_patch", False):
            return
        original_getitem = pd_local.Series.__getitem__

        def patched_getitem(series, key):

        # 从经过兼容处理的表格中读取单元格值。
            if isinstance(key, int) and key < 0:
                try:
                    return original_getitem(series, key)
                except KeyError:
                    return series.iloc[key]
            return original_getitem(series, key)

        pd_local.Series.__getitem__ = patched_getitem
        pd_local.Series._ms_negative_index_patch = True

    @staticmethod
    def __soldierPrependDLLDirs() -> None:

        # 将厂商动态链接库目录加入搜索路径。
        paths = [folder for folder in toolFindVendorLibDirs(toolGetProgramDir()) if folder.exists()]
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

    @staticmethod
    def __captainLoadTimsReader():

        # 加载 Bruker timsTOF 读取接口并准备数据库读取器。
        CFunctionBrukerReader.loadNumericLibs()
        CFunctionBrukerReader.__soldierPatchPandasIndexing()
        CFunctionBrukerReader.__soldierPrependDLLDirs()
        try:
            from opentimspy.opentims import OpenTIMS  # type: ignore
            return OpenTIMS
        except Exception as error:
            raise RuntimeError("Cannot import opentimspy.opentims.OpenTIMS. Install opentimspy and Bruker DLLs.") from error



class CFunctionDExport:

    @staticmethod
    def exportDMS(data: CFunctionBrukerReader, out_dir: str, workers: int = 0, mz_decimals: int = 5, intensity_decimals: int = 1, header_only: bool = False, pasef_level: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:

        # 将 Bruker .d 中的实验谱导出为 MS1/MS2 文件。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionDExport.__captainExportDMSSingle(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only, pasef_level=pasef_level)
        return CFunctionDExport.__captainExportDMSParallel(data, out_dir, workers, mz_decimals, intensity_decimals, header_only=header_only, pasef_level=pasef_level, export_chunk_size=export_chunk_size)

    @staticmethod
    def exportDMzML(data: CFunctionBrukerReader, out_dir: str, workers: int = 0, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 将 Bruker .d 中的实验谱导出为 mzML。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionDExport.__captainExportDMzMLSingle(data, out_dir)
        return CFunctionDExport.__captainExportDMzMLParallel(data, out_dir, workers, export_chunk_size=export_chunk_size)

    @staticmethod
    def exportDMGF(data: CFunctionBrukerReader, out_dir: str, workers: int = 0, mz_decimals: int = 5, intensity_decimals: int = 1, pasef_level: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 将 Bruker .d 中的实验谱导出为 MGF。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionDExport.__captainExportDMGFSingle(data, out_dir, mz_decimals, intensity_decimals, pasef_level=pasef_level)
        return CFunctionDExport.__captainExportDMGFParallel(data, out_dir, workers, mz_decimals, intensity_decimals, pasef_level=pasef_level, export_chunk_size=export_chunk_size)

    @classmethod
    def buildMSX(
        cls,
        data,
        workers: int = 0,
        export_chunk_size: int = 1000,
        out_dir: str | Path | None = None,
    ) -> Path:
        from MSFunctionMsX import CFunctionMsX

        # 读取 Bruker .d 实验谱并写入 .ms.x 文件。
        path_default = CFunctionMsX.defaultPath(data.path)
        path = (
            Path(out_dir).expanduser().resolve() / path_default.name
            if out_dir is not None and str(out_dir).strip()
            else path_default
        )
        metadata = {"source": {"vendor": "Bruker", "path": str(data.path)}}
        frames = [int(value) for value in data.frames["Id"].tolist()] if "Id" in data.frames.columns else []
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers, auto_cap=DEFAULT_MS_X_WORKER_CAP)
        chunk = max(1, int(export_chunk_size))
        if workers > 1 and len(frames) > chunk:
            jobs = [
                ((str(data.path), {}, frames[start:start + chunk]), len(frames[start:start + chunk]))
                for start in range(0, len(frames), chunk)
            ]
            return CFunctionMsX.buildParallelParts(
                path, metadata, jobs, workers, CFunctionDExport.buildMSXParts
            )
        return CFunctionMsX.build(path, metadata, CFunctionDExport.__captainIterMsx(data))

    @staticmethod
    def buildMSXParts(jobs) -> List[Tuple[int, Dict[str, Any]]]:

        # 每个子进程只打开一次 Bruker Reader，连续生成分配到的容器分片。
        from MSFunctionMsX import CFunctionMsXV5

        if not jobs:
            return []
        source_path, _, _, _, _ = jobs[0][1]
        workerDP = CDataPack()
        functionReader = CFunctionBrukerReader(workerDP)
        functionReader.open(source_path)
        results: List[Tuple[int, Dict[str, Any]]] = []
        try:
            for index, (_, _, selection, part_path, context_start) in jobs:
                spectra = (
                    CFunctionDExport.__soldierMsxSpectrum(functionReader, frame_id)
                    for frame_id in selection
                )
                results.append((index, CFunctionMsXV5.buildPart(Path(part_path), spectra, context_start)))
        finally:
            functionReader.close()
        return results

    @staticmethod
    def __soldierBrukerHeaderMetadataValue(data: CFunctionBrukerReader, names: Sequence[str]) -> str:

        # 处理Bruker文件头元数据数值。
        if data.global_metadata.empty or "Key" not in data.global_metadata.columns or "Value" not in data.global_metadata.columns:
            return ""
        metadata = {
            toolConvertSafeText(row.get("Key", "")): row.get("Value")
            for _, row in data.global_metadata.iterrows()
        }
        for name in names:
            value = toolConvertSafeText(metadata.get(name, "")).strip()
            if value:
                return value
        return ""

    @staticmethod
    def __soldierBrukerDurationSeconds(data: CFunctionBrukerReader) -> str:

        # 计算Bruker采集时长。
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
                return CFunctionSpectrumExport.headerDurationSeconds(min(values), max(values))
        return "0"

    @staticmethod
    def __soldierWriteDExportHeaders(data: CFunctionBrukerReader, handles: Sequence[object]) -> None:

        # 写入 Bruker 导出的实验条件、仪器和时间信息。
        model = CFunctionDExport.__soldierBrukerHeaderMetadataValue(data, ("InstrumentName", "InstrumentFamily"))
        vendor = CFunctionDExport.__soldierBrukerHeaderMetadataValue(data, ("InstrumentVendor",)) or "Bruker"
        CFunctionSpectrumExport.writeStandardExportHeaders(
            handles,
            data.creation_date,
            data.path.name,
            CFunctionSpectrumExport.headerInstrumentName(vendor, model, "Bruker_timsTOF"),
            CFunctionDExport.__soldierBrukerDurationSeconds(data),
            "DIA" if not data.dia_frame_info.empty and not data.dia_windows.empty else "DDA",
        )

    @staticmethod
    def __soldierBrukerMobilityColumn(peaks) -> Optional[str]:

        # 从 Bruker 峰表中选择离子迁移率列。
        for col in ("inv_ion_mobility", "mobility"):
            if col in peaks.columns:
                return col
        return None

    @staticmethod
    def __soldierWriteDPeakLines(handle, peaks, mz_decimals: int, intensity_decimals: int) -> None:

        # 写入dpeak文本行。
        if "mz" not in peaks.columns or "intensity" not in peaks.columns:
            return
        mz_fmt = f"{{:.{mz_decimals}f}}"
        intensity_fmt = f"{{:.{intensity_decimals}f}}"
        mobility_fmt = f"{{:.{D_MOBILITY_DECIMALS}f}}"
        mobility_col = CFunctionDExport.__soldierBrukerMobilityColumn(peaks)
        if mobility_col:
            for mz, intensity, mobility in zip(peaks["mz"].to_numpy(), peaks["intensity"].to_numpy(), peaks[mobility_col].to_numpy()):
                handle.write(f"{mz_fmt.format(float(mz))} {intensity_fmt.format(float(intensity))} {mobility_fmt.format(float(mobility))}\n")
        else:
            for mz, intensity in zip(peaks["mz"].to_numpy(), peaks["intensity"].to_numpy()):
                handle.write(f"{mz_fmt.format(float(mz))} {intensity_fmt.format(float(intensity))}\n")

    @staticmethod
    def __soldierBrukerPeakTableStats(peaks) -> Tuple[int, Optional[float], Optional[float], float]:

        # 计算Bruker峰数据表。
        count = int(len(peaks))
        if count == 0 or "intensity" not in peaks.columns:
            return count, None, None, 0.0
        intensities = peaks["intensity"]
        tic = float(intensities.sum())
        if "mz" not in peaks.columns:
            return count, float(intensities.max()) if count else None, None, tic
        max_idx = intensities.idxmax()
        bpi = float(peaks.loc[max_idx, "intensity"])
        bpm = float(peaks.loc[max_idx, "mz"])
        return count, bpi, bpm, tic

    @staticmethod
    def __soldierBuildDExportPlan(data: CFunctionBrukerReader, pasef_level: bool = False) -> List[Tuple[int, int, int, int, int, float, float, float, float]]:

        # 同一 Bruker 帧可对应多个导出谱：普通模式取窗口，PASEF 模式取隔离事件。
        # 按 Bruker 帧和隔离窗口生成导出谱计划。
        plan: List[Tuple[int, int, int, int, int, float, float, float, float]] = []
        spectrum_id = 1
        last_ms1_spectrum_id = 0
        frames = sorted([int(value) for value in data.frames["Id"].tolist()] if "Id" in data.frames.columns else [])
        total = len(frames)
        for idx, frame_id in enumerate(frames, start=1):
            if idx == 1 or idx % 200 == 0 or idx == total:
                logProgress("Bruker plan", idx, total, final=(idx == total))
            order = data.msOrder(frame_id)
            if order == 1:
                last_ms1_spectrum_id = spectrum_id

                plan.append((spectrum_id, frame_id, order, last_ms1_spectrum_id, 0, 0.0, 0.0, 0.0, 0.0))
                spectrum_id += 1
            elif order == 2:
                windows = data.pasefEventsForFrame(frame_id) if pasef_level else data.windowsForFrame(frame_id)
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

    @staticmethod
    def __soldierWriteDExportFrame(
        data: CFunctionBrukerReader,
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

        # 将一个 Bruker 帧及其实验峰写入 MS 输出。
        scan_id = str(spectrum_id).zfill(width)
        rt = data.rtSeconds(frame_id)
        peaks = data.framePeaks(frame_id)
        if order == 2 and scan_begin > 0 and scan_end > 0 and "scan" in peaks.columns:
            peaks = peaks.loc[(peaks["scan"] >= scan_begin) & (peaks["scan"] <= scan_end)]
        number_of_peaks, bpi, _, tic, ion_mobility_bins = data.frameRecordedStats(frame_id)
        calc_number_of_peaks, calc_bpi, _, calc_tic = CFunctionDExport.__soldierBrukerPeakTableStats(peaks)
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
            ms1.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
            ms1.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
            ms1.write("I\tInstrumentType\tBruker timsTOF MS1\n")
            ms1.write(f"I\tIonMobilityBins\t{ion_mobility_bins}\n")
            if not header_only:
                CFunctionDExport.__soldierWriteDPeakLines(ms1, peaks, mz_decimals, intensity_decimals)
            return 1, 0
        if order == 2:
            activation_center_text = format(activation_center, f'.{mz_decimals}f') if activation_center > 0 else ""
            ms2.write(f"S\t{scan_id}\t{scan_id}\t{activation_center_text}\n")
            ms2.write(f"I\tSourceScanId\t{spectrum_id}\n")
            ms2.write(f"I\tNativeID\tframe={frame_id} window_group={window_group} scan_begin={scan_begin:g} scan_end={scan_end:g}\n")
            ms2.write(f"I\tNumberOfPeaks\t{number_of_peaks}\n")
            ms2.write(f"I\tRetTime\t{rt:.6f}\n")
            ms2.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
            ms2.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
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
                CFunctionDExport.__soldierWriteDPeakLines(ms2, peaks, mz_decimals, intensity_decimals)
            return 0, 1
        return 0, 0

    @staticmethod
    def __captainExportDMSSingle(data: CFunctionBrukerReader, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False, pasef_level: bool = False) -> Tuple[Path, Path, int, int]:

        # 协调导出dmssingle相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        plan = CFunctionDExport.__soldierBuildDExportPlan(data, pasef_level=pasef_level)
        max_spectrum_id = max((row[0] for row in plan), default=1)
        width = max(6, len(str(max_spectrum_id)))
        n_ms1 = 0
        n_ms2 = 0
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            CFunctionDExport.__soldierWriteDExportHeaders(data, (ms1, ms2))
            total = len(plan)
            for idx, (spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan, start=1):
                if idx == 1 or idx % 200 == 0 or idx == total:
                    logProgress("Bruker MS1/MS2", idx, total, final=(idx == total))
                add_ms1, add_ms2 = CFunctionDExport.__soldierWriteDExportFrame(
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

    @staticmethod
    def runExportDWorker(
        d_path: str,
        tmp_dir: str,
        stem: str,
        width: int,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int, int, float, float, float, float]]]],
        header_only: bool,
    ) -> List[Tuple[int, str, str, int, int]]:

        # 在工作进程中导出分配到的 Bruker 帧分片。
        workerDP = CDataPack()
        functionBrukerReader = CFunctionBrukerReader(workerDP)
        functionBrukerReader.open(d_path)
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
                    for spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in chunk:
                        add_ms1, add_ms2 = CFunctionDExport.__soldierWriteDExportFrame(
                            functionBrukerReader, ms1, ms2, spectrum_id, frame_id, order, last_ms1_frame,
                            window_group, activation_center, isolation_width, scan_begin, scan_end, width,
                            mz_decimals, intensity_decimals, header_only,
                        )
                        n_ms1 += add_ms1
                        n_ms2 += add_ms2
                results.append((chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2))
        finally:
            functionBrukerReader.close()
        return results

    @staticmethod
    def __captainExportDMSParallel(data: CFunctionBrukerReader, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, header_only: bool = False, pasef_level: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, Path, int, int]:

        # 协调导出dmsparallel相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        plan = CFunctionDExport.__soldierBuildDExportPlan(data, pasef_level=pasef_level)
        max_spectrum_id = max((row[0] for row in plan), default=1)
        width = max(6, len(str(max_spectrum_id)))
        chunks = CFunctionSpectrumExport.chunkItemsBySize(plan, export_chunk_size)
        if not chunks:
            with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionDExport.__soldierWriteDExportHeaders(data, (ms1, ms2))
            return ms1_path, ms2_path, 0, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_ms_", data.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, str, int, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionDExport.runExportDWorker,
                        str(data.path),
                        str(tmp_dir),
                        stem,
                        width,
                        mz_decimals,
                        intensity_decimals,
                        jobs,
                        header_only,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("Bruker MS1/MS2", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            n_ms1 = sum(item[3] for item in results)
            n_ms2 = sum(item[4] for item in results)
            tmp_ms1 = tmp_dir / f"{stem}{IO_SUFFIX_MS1}"
            tmp_ms2 = tmp_dir / f"{stem}{IO_SUFFIX_MS2}"
            with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionDExport.__soldierWriteDExportHeaders(data, (ms1, ms2))
                for _, part_ms1, part_ms2, _, _ in results:
                    toolAppendTextFile(ms1, part_ms1)
                    toolAppendTextFile(ms2, part_ms2)
            CFunctionSpectrumExport.publishFile(tmp_ms1, ms1_path)
            CFunctionSpectrumExport.publishFile(tmp_ms2, ms2_path)
            return ms1_path, ms2_path, n_ms1, n_ms2
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def __soldierWriteDMzMLSpectrum(
        data: CFunctionBrukerReader,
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

        # 将一张 Bruker 实验谱写成 mzML 谱图记录。
        peaks = data.framePeaks(frame_id)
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
        mobility_col = CFunctionDExport.__soldierBrukerMobilityColumn(peaks)
        mobility = peaks[mobility_col].to_numpy() if mobility_col else None
        if order == 1:
            spectrum_id_text = f"frame={frame_id}"
            precursor_mz = None
            isolation = None
        else:
            spectrum_id_text = f"frame={frame_id} windowGroup={window_group} scanBegin={scan_begin:g} scanEnd={scan_end:g}"
            precursor_mz = activation_center if activation_center > 0 else None
            isolation = isolation_width if isolation_width > 0 else None
        CFunctionSpectrumExport.writeMzMLSpectrum(
            handle,
            index,
            spectrum_id_text,
            order,
            data.rtSeconds(frame_id),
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

    @staticmethod
    def __captainExportDMzMLSingle(data: CFunctionBrukerReader, out_dir: str) -> Tuple[Path, int]:

        # 协调导出Bruker .dmzML单进程相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
        mzml_path = out / f"{stem}{IO_SUFFIX_MZML}"
        plan = CFunctionDExport.__soldierBuildDExportPlan(data)
        spectrum_offsets: List[Tuple[str, int]] = []
        with mzml_path.open("wb") as raw_handle:
            handle = CToolCountingUtf8Writer(raw_handle)
            CFunctionSpectrumExport.writeMzMLHeader(handle, stem, data.path, len(plan))
            total = len(plan)
            for index, (spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan):
                if index == 0 or (index + 1) % 200 == 0 or index + 1 == total:
                    logProgress("Bruker mzML", index + 1, total, final=(index + 1 == total))
                CFunctionDExport.__soldierWriteDMzMLSpectrum(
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
            CFunctionSpectrumExport.writeMzMLFooter(handle, spectrum_offsets)
        return mzml_path, len(plan)

    @staticmethod
    def runExportDMzMLWorker(
        d_path: str,
        tmp_dir: str,
        stem: str,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int, int, int, float, float, float, float]]]],
    ) -> List[Tuple[int, str, int]]:

        # 导出Bruker .dmzML工作进程。
        workerDP = CDataPack()
        functionBrukerReader = CFunctionBrukerReader(workerDP)
        functionBrukerReader.open(d_path)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        results: List[Tuple[int, str, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_path = part_dir / f"{chunk_id:04d}.mzML.part"
                with part_path.open("w", encoding="utf-8", newline="\n") as handle:
                    for index, spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in chunk:
                        CFunctionDExport.__soldierWriteDMzMLSpectrum(
                            functionBrukerReader, handle, index, spectrum_id, frame_id, order, last_ms1_frame,
                            window_group, activation_center, isolation_width, scan_begin, scan_end,
                        )
                results.append((chunk_id, str(part_path), len(chunk)))
        finally:
            functionBrukerReader.close()
        return results

    @staticmethod
    def __captainExportDMzMLParallel(data: CFunctionBrukerReader, out_dir: str, workers: int, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 协调导出Bruker .dmzML并行相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
        mzml_path = out / f"{stem}{IO_SUFFIX_MZML}"
        plan = CFunctionDExport.__soldierBuildDExportPlan(data)
        indexed_plan = [
            (index, spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end)
            for index, (spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan)
        ]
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
        tmp_dir = toolCreateTemporaryDir("apu_mzml_", data.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionDExport.runExportDMzMLWorker,
                        str(data.path),
                        str(tmp_dir),
                        stem,
                        jobs,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("Bruker mzML", done, len(chunks), final=(done == len(chunks)))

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
    def __soldierBrukerMGFPlan(data: CFunctionBrukerReader, pasef_level: bool = False) -> List[Tuple[int, int, int, int, float, float, float, float]]:

        # 按 Bruker 帧及隔离窗口生成 MGF 谱图清单。
        return [
            (spectrum_id, frame_id, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end)
            for spectrum_id, frame_id, order, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in CFunctionDExport.__soldierBuildDExportPlan(data, pasef_level=pasef_level)
            if order == 2
        ]

    @staticmethod
    def __soldierWriteDMGFSpectrum(
        data: CFunctionBrukerReader,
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

        # 将一张 Bruker 实验谱写成 MGF 谱图记录。
        peaks = data.framePeaks(frame_id)
        if scan_begin > 0 and scan_end > 0 and "scan" in peaks.columns:
            peaks = peaks.loc[(peaks["scan"] >= scan_begin) & (peaks["scan"] <= scan_end)]
        mzs = peaks["mz"].to_numpy() if "mz" in peaks.columns else []
        intensities = peaks["intensity"].to_numpy() if "intensity" in peaks.columns else []
        CFunctionSpectrumExport.writeMGFSpectrum(
            handle,
            f"{data.path.name} scan={spectrum_id} frame={frame_id} pasef_event={window_group}",
            data.rtSeconds(frame_id),
            mzs,
            intensities,
            mz_decimals,
            intensity_decimals,
            pepmass=activation_center if activation_center > 0 else None,
            charge=0,
            params={
                "SCANS": spectrum_id,
                "SOURCE_SCAN_ID": spectrum_id,
                "FRAME": frame_id,
                "NATIVEID": f"frame={frame_id} window_group={window_group} scan_begin={scan_begin:g} scan_end={scan_end:g}",
                "PRECURSOR_SCAN": last_ms1_frame,
                "WINDOW_GROUP": window_group,
                "ISOLATION_WIDTH": f"{isolation_width:.6f}" if isolation_width > 0 else "",
                "SCAN_BEGIN": f"{scan_begin:g}",
                "SCAN_END": f"{scan_end:g}",
            },
        )

    @staticmethod
    def __captainExportDMGFSingle(data: CFunctionBrukerReader, out_dir: str, mz_decimals: int, intensity_decimals: int, pasef_level: bool = False) -> Tuple[Path, int]:

        # 协调导出Bruker .dMGF单进程相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
        mgf_path = out / f"{stem}{IO_SUFFIX_MGF}"
        plan = CFunctionDExport.__soldierBrukerMGFPlan(data, pasef_level=pasef_level)
        total = len(plan)
        with mgf_path.open("w", encoding="utf-8", newline="\n") as handle:
            for idx, (spectrum_id, frame_id, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end) in enumerate(plan, start=1):
                if idx == 1 or idx % 200 == 0 or idx == total:
                    logProgress("Bruker MGF", idx, total, final=(idx == total))
                CFunctionDExport.__soldierWriteDMGFSpectrum(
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

    @staticmethod
    def runExportDMGFWorker(
        d_path: str,
        tmp_dir: str,
        stem: str,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int, float, float, float, float]]]],
    ) -> List[Tuple[int, str, int]]:

        # 导出Bruker .dMGF工作进程。
        workerDP = CDataPack()
        functionBrukerReader = CFunctionBrukerReader(workerDP)
        functionBrukerReader.open(d_path)
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        results: List[Tuple[int, str, int]] = []
        try:
            for chunk_id, chunk in jobs:
                part_path = part_dir / f"{chunk_id:04d}.mgf.part"
                with part_path.open("w", encoding="utf-8", newline="\n") as handle:
                    for spectrum_id, frame_id, last_ms1_frame, window_group, activation_center, isolation_width, scan_begin, scan_end in chunk:
                        CFunctionDExport.__soldierWriteDMGFSpectrum(
                            functionBrukerReader, handle, spectrum_id, frame_id, last_ms1_frame, window_group,
                            activation_center, isolation_width, scan_begin, scan_end, mz_decimals, intensity_decimals,
                        )
                results.append((chunk_id, str(part_path), len(chunk)))
        finally:
            functionBrukerReader.close()
        return results

    @staticmethod
    def __captainExportDMGFParallel(data: CFunctionBrukerReader, out_dir: str, workers: int, mz_decimals: int, intensity_decimals: int, pasef_level: bool = False, export_chunk_size: int = 1000) -> Tuple[Path, int]:

        # 协调导出Bruker .dMGF并行相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.name[:-2] if data.path.name.lower().endswith(".d") else data.path.name
        mgf_path = out / f"{stem}{IO_SUFFIX_MGF}"
        plan = CFunctionDExport.__soldierBrukerMGFPlan(data, pasef_level=pasef_level)
        chunks = CFunctionSpectrumExport.chunkItemsBySize(plan, export_chunk_size)
        if not chunks:
            mgf_path.write_text("", encoding="utf-8")
            return mgf_path, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_mgf_", data.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionDExport.runExportDMGFWorker,
                        str(data.path),
                        str(tmp_dir),
                        stem,
                        mz_decimals,
                        intensity_decimals,
                        jobs,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    batch_results = future.result()
                    results.extend(batch_results)
                    done = len(results)
                    logProgress("Bruker MGF", done, len(chunks), final=(done == len(chunks)))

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

        # 协调逐项读取Bruker相关流程。
        frames = [int(value) for value in data.frames["Id"].tolist()] if "Id" in data.frames.columns else []
        total = len(frames)
        for ordinal, frame_id in enumerate(frames, start=1):
            if ordinal == 1 or ordinal % 200 == 0 or ordinal == total:
                logProgress("Build MSX", ordinal, total, final=(ordinal == total))
            yield CFunctionDExport.__soldierMsxSpectrum(data, frame_id)

    @staticmethod
    def __soldierMsxSpectrum(data, frame_id: int) -> CDataMsXSpectrum:

        # 处理Bruker谱图。
        peaks = data.framePeaks(frame_id)
        mzs = [float(item) for item in peaks["mz"].tolist()] if "mz" in peaks.columns else []
        intensities = [float(item) for item in peaks["intensity"].tolist()] if "intensity" in peaks.columns else []
        order = int(data.msOrder(frame_id))
        windows = data.windowsForFrame(frame_id) if order > 1 else []
        precursor = float(windows[0][1]) if windows and float(windows[0][1]) > 0 else None
        isolation_width = float(windows[0][2]) if windows and float(windows[0][2]) > 0 else None
        isolation_center = precursor
        return CDataMsXSpectrum(
            int(frame_id), order, float(data.rtSeconds(frame_id)), precursor, mzs, intensities,
            isolation_center, isolation_width,
            activation_type=("CID" if order > 1 else None),
            instrument_type="Bruker timsTOF",
        )


class CFunctionBrukerMetadata:

    @staticmethod
    def collectMetadata(data: CFunctionBrukerReader) -> Dict[str, Any]:

        # 从 analysis.tdf 提取仪器元数据；代表帧只用于摘要，不代替全量帧统计。
        # 读取并汇总原始文件的仪器元数据。
        db_path = CFunctionBrukerReader.analysisDB(data.path)
        bin_path = data.path / "analysis.tdf_bin"
        global_metadata = {}
        if not data.global_metadata.empty and "Key" in data.global_metadata.columns and "Value" in data.global_metadata.columns:
            metadata = {
                toolConvertSafeText(row.get("Key", "")): toolConvertJsonSafeValue(row.get("Value"))
                for _, row in data.global_metadata.iterrows()
            }
            global_metadata = {key: metadata[key] for key in D_GLOBAL_METADATA_KEYS if key in metadata}
        windows = CFunctionBrukerMetadata.__soldierBrukerWindowsRecords(data)
        first_ms1 = CFunctionBrukerMetadata.__soldierFirstFrameID(data, 1)
        first_ms2 = CFunctionBrukerMetadata.__soldierFirstFrameID(data, 2)
        representative = {
            "ms1": {"frame_id": first_ms1, "frame": CFunctionBrukerMetadata.__captainCompactFrameRecord(data, first_ms1)},
            "ms2": {"frame_id": first_ms2, "frame": CFunctionBrukerMetadata.__captainCompactFrameRecord(data, first_ms2), "windows": [
                {"WindowGroup": group, "IsolationMz": mz, "IsolationWidth": width, "MzLeft": mz - width / 2.0, "MzRight": mz + width / 2.0, "ScanNumBegin": scan_begin, "ScanNumEnd": scan_end}
                for group, mz, width, scan_begin, scan_end in data.windowsForFrame(first_ms2)
            ] if first_ms2 is not None else []},
        }
        error_count = CFunctionBrukerMetadata.__soldierBrukerTableCount(data.path, "ErrorLog") if CFunctionBrukerReader.tableExists(data.path, "ErrorLog") else 0
        logs: Dict[str, Any] = {"ErrorLog": {"row_count": error_count}}
        if error_count:
            logs["ErrorLog"]["records"] = CFunctionBrukerMetadata.__captainBrukerTableRecordsIfExists(data.path, "ErrorLog", limit=200)
        return {
            "schema": {"name": "apu_export_d_summary", "version": "1.0", "source_type": "bruker_tdf"},
            "input": {"d_path": str(data.path), "analysis_tdf": str(db_path), "analysis_tdf_bin": str(bin_path)},
            "files": {"analysis_tdf_bytes": db_path.stat().st_size if db_path.exists() else None, "analysis_tdf_bin_bytes": bin_path.stat().st_size if bin_path.exists() else None},
            "global_metadata": global_metadata,
            "frames": {"overview": CFunctionBrukerMetadata.__captainBrukerFramesOverview(data)},
            "dia": {"frame_msms_info_count": int(len(data.dia_frame_info)), "window_count": len(windows), "windows": windows},
            "method_parameters": CFunctionBrukerMetadata.__soldierMethodParametersByGroup(CFunctionBrukerMetadata.__captainGroupPropertiesRecords(data.path)),
            "representative_frames": representative,
            "logs": logs,
            "tables": {"row_counts": {table: CFunctionBrukerMetadata.__soldierBrukerTableCount(data.path, table) for table in CFunctionBrukerMetadata.__soldierBrukerTableNames(data.path)}},
        }

    @staticmethod
    def __soldierBrukerTableNames(d_path: Path) -> List[str]:

        # 读取Bruker数据表。
        with sqlite3.connect(str(CFunctionBrukerReader.analysisDB(d_path))) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return [toolConvertSafeText(row[0]) for row in rows]

    @staticmethod
    def __soldierBrukerTableCount(d_path: Path, table: str) -> int:

        # 统计Bruker数据表。
        with sqlite3.connect(str(CFunctionBrukerReader.analysisDB(d_path))) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    @staticmethod
    def __soldierBrukerQueryRecords(d_path: Path, query: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:

        # 读取Bruker查询。
        with sqlite3.connect(str(CFunctionBrukerReader.analysisDB(d_path))) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(query, tuple(params)).fetchall()
        return [{toolConvertSafeText(key): toolConvertJsonSafeValue(row[key]) for key in row.keys()} for row in rows]

    @staticmethod
    def __soldierNumericColumnSummary(df, column: str) -> Dict[str, Any]:

        # 汇总数值列。
        if df is None or df.empty or column not in df.columns:
            return {}
        series = df[column].dropna()
        if series.empty:
            return {}
        return {
            "min": toolConvertJsonSafeValue(series.min()),
            "max": toolConvertJsonSafeValue(series.max()),
            "sum": toolConvertJsonSafeValue(series.sum()),
            "mean": toolConvertJsonSafeValue(series.mean()),
        }

    @staticmethod
    def __soldierFirstFrameID(data: CFunctionBrukerReader, order: int) -> Optional[int]:

        # 查找帧标识。
        if data.frames.empty or "Id" not in data.frames.columns or "MsMsType" not in data.frames.columns:
            return None
        if order == 1:
            rows = data.frames.loc[data.frames["MsMsType"] == 0]
        else:
            rows = data.frames.loc[data.frames["MsMsType"] != 0]
        if rows.empty:
            return None
        return int(rows.iloc[0]["Id"])

    @staticmethod
    def __soldierFrameRowRecord(data: CFunctionBrukerReader, frame_id: Optional[int]) -> Dict[str, Any]:

        # 处理帧数据行记录。
        if frame_id is None or data.frames.empty or "Id" not in data.frames.columns:
            return {}
        rows = data.frames.loc[data.frames["Id"] == frame_id]
        if rows.empty:
            return {}
        return {toolConvertSafeText(col): toolConvertJsonSafeValue(rows.iloc[0][col]) for col in rows.columns}

    @staticmethod
    def __soldierBrukerWindowsRecords(data: CFunctionBrukerReader) -> List[Dict[str, Any]]:

        # 读取Bruker窗口。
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
            record = {toolConvertSafeText(col): toolConvertJsonSafeValue(row[col]) for col in rows.columns}
            try:
                mz = float(row.get("IsolationMz"))
                width = float(row.get("IsolationWidth"))
                record["MzLeft"] = mz - width / 2.0
                record["MzRight"] = mz + width / 2.0
            except (TypeError, ValueError):
                pass
            records.append(record)
        return records

    @staticmethod
    def __captainGroupPropertiesRecords(d_path: Path, limit: int = 2000) -> List[Dict[str, Any]]:

        # 协调读取分组属性相关流程。
        if not CFunctionBrukerReader.tableExists(d_path, "GroupProperties"):
            return []
        return CFunctionBrukerMetadata.__soldierBrukerQueryRecords(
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

    @staticmethod
    def __captainBrukerTableRecordsIfExists(d_path: Path, table: str, limit: int = 200) -> List[Dict[str, Any]]:

        # 协调读取exists相关流程。
        if not CFunctionBrukerReader.tableExists(d_path, table):
            return []
        return CFunctionBrukerMetadata.__soldierBrukerQueryRecords(d_path, f"SELECT * FROM {table} LIMIT ?", (limit,))

    @staticmethod
    def __captainCompactFrameRecord(data: CFunctionBrukerReader, frame_id: Optional[int]) -> Dict[str, Any]:

        record = CFunctionBrukerMetadata.__soldierFrameRowRecord(data, frame_id)
        return {key: record[key] for key in D_FRAME_SUMMARY_KEYS if key in record}

    @staticmethod
    def __soldierCalibrationInfoEntries(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:

        # 读取校准信息条目并整理成可写入摘要的记录。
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

    @staticmethod
    def __soldierCalibrationModelSummary(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:

        # 汇总校准模型。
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

    @staticmethod
    def __soldierMethodParametersByGroup(group_properties: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:

        # 处理方法参数分组。
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for record in group_properties:
            group = toolConvertSafeText(record.get("DisplayGroupName"))
            key = toolConvertSafeText(record.get("PermanentName"))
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

    @staticmethod
    def __captainBrukerFramesOverview(data: CFunctionBrukerReader) -> Dict[str, Any]:

        # 协调生成Bruker帧相关流程。
        frames = data.frames
        if frames.empty:
            return {}
        msms_counts: Dict[str, int] = {}
        if "MsMsType" in frames.columns:
            counts = frames["MsMsType"].value_counts().sort_index()
            msms_counts = {toolConvertSafeText(key): int(value) for key, value in counts.items()}
        overview: Dict[str, Any] = {
            "frame_count": int(len(frames)),
            "msms_type_counts": msms_counts,
            "ms1_frame_count": int((frames["MsMsType"] == 0).sum()) if "MsMsType" in frames.columns else 0,
            "ms2_frame_count": int((frames["MsMsType"] != 0).sum()) if "MsMsType" in frames.columns else 0,
            "rt_start_sec": toolConvertJsonSafeValue(frames["Time"].min()) if "Time" in frames.columns else None,
            "rt_end_sec": toolConvertJsonSafeValue(frames["Time"].max()) if "Time" in frames.columns else None,
        }
        for column in ["NumScans", "NumPeaks", "MaxIntensity", "SummedIntensities", "AccumulationTime", "RampTime", "Pressure"]:
            summary = CFunctionBrukerMetadata.__soldierNumericColumnSummary(frames, column)
            if summary:
                overview[column] = summary
        return overview


class CFunctionBrukerSummary:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def writeSummary(self, path_output: str) -> Tuple[Path, Path]:

        # 生成原始文件的文本和 JSON 摘要。
        out = Path(path_output).resolve()
        out.mkdir(parents=True, exist_ok=True)
        data = CFunctionBrukerReader(self.dp)
        context = CFunctionBrukerMetadata.collectMetadata(data)
        stem = data.path.name
        if stem.lower().endswith(".d"):
            stem = stem[:-2]
        path_txt = out / f"{stem}{IO_SUFFIX_SUMMARY_TEXT}"
        path_json = out / f"{stem}{IO_SUFFIX_SUMMARY_JSON}"
        with path_json.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(context, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        with path_txt.open("w", encoding="utf-8", newline="\n") as handle:
            toolWriteBlock(handle, "BRUKER .D COMMON INFORMATION")
            handle.write(f"Path\t{context['input']['d_path']}\n")
            handle.write(f"AnalysisTDF\t{context['input']['analysis_tdf']}\n")
            handle.write(f"AnalysisTDFBytes\t{context['files']['analysis_tdf_bytes'] or ''}\n")
            handle.write(f"AnalysisTDFBin\t{context['input']['analysis_tdf_bin']}\n")
            handle.write(f"AnalysisTDFBinBytes\t{context['files']['analysis_tdf_bin_bytes'] or ''}\n")
            for key in ("AcquisitionDateTime", "SampleName", "MethodName", "InstrumentName", "InstrumentSerialNumber", "AcquisitionSoftware", "AcquisitionSoftwareVersion", "MzAcqRangeLower", "MzAcqRangeUpper", "OneOverK0AcqRangeLower", "OneOverK0AcqRangeUpper"):
                if key in context["global_metadata"]:
                    handle.write(f"{key}\t{toolFormatTextValue(context['global_metadata'][key])}\n")
            toolWriteBlock(handle, "FRAMES OVERVIEW")
            for key, value in context["frames"]["overview"].items():
                handle.write(f"{key}\t{json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else toolFormatTextValue(value)}\n")
            toolWriteBlock(handle, "DIA WINDOWS")
            self.__soldierWriteDRecords(handle, "DiaFrameMsMsWindows", context["dia"]["windows"], ["WindowGroup", "ScanNumBegin", "ScanNumEnd", "IsolationMz", "IsolationWidth", "MzLeft", "MzRight", "CollisionEnergy"], limit=500)
            toolWriteBlock(handle, "REPRESENTATIVE FRAMES")
            representative = context["representative_frames"]
            self.__soldierWriteDRecords(handle, "Representative MS1 Frame", [representative["ms1"]["frame"]], limit=1)
            self.__soldierWriteDRecords(handle, "Representative MS2 Frame", [representative["ms2"]["frame"]], limit=1)
            self.__soldierWriteDRecords(handle, "Representative MS2 Windows", representative["ms2"]["windows"], ["WindowGroup", "ScanNumBegin", "ScanNumEnd", "IsolationMz", "IsolationWidth", "MzLeft", "MzRight"], limit=100)
            toolWriteBlock(handle, "METHOD PARAMETERS")
            if not context["method_parameters"]:
                handle.write("<unavailable>\n")
            for group, records in context["method_parameters"].items():
                self.__soldierWriteDRecords(handle, group, records, ["key", "name", "value", "unit"], limit=300)
            toolWriteBlock(handle, "LOGS")
            error_log = context["logs"]["ErrorLog"]
            handle.write(f"ErrorLogCount\t{error_log['row_count']}\n")
            if error_log.get("records"):
                self.__soldierWriteDRecords(handle, "ErrorLog", error_log["records"], limit=200)
            toolWriteBlock(handle, "SQLITE TABLES")
            for table, row_count in sorted(context["tables"]["row_counts"].items()):
                handle.write(f"{table}\trows={row_count}\n")
        return path_txt, path_json

    @staticmethod
    def __soldierWriteDRecords(handle, title: str, records: Sequence[Dict[str, Any]], columns: Optional[Sequence[str]] = None, limit: int = 100) -> None:

        # 把 Bruker 数据库表记录写入摘要文件。
        handle.write(f"\n[{title}]\n")
        if not records:
            handle.write("<unavailable>\n")
            return
        shown = list(records[:limit])
        shown_columns = list(columns) if columns is not None else list(shown[0].keys())
        handle.write("\t".join(shown_columns) + "\n")
        for record in shown:
            handle.write("\t".join(toolFormatTextValue(record.get(column, "")) for column in shown_columns) + "\n")
        if len(records) > limit:
            handle.write(f"... truncated {len(records) - limit} rows\n")

