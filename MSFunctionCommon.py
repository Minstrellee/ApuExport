
from __future__ import annotations

import array
import base64
import binascii
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from MSData import CDataMsXSpectrum, CDataMzmlSpectrum
from MSLogging import logGetWarning, logProgress, logToUser
from MSSystem import (DEFAULT_AUTO_WORKER_CAP, IO_SUFFIX_MGF, IO_SUFFIX_MS1,
                       IO_SUFFIX_MS2, IO_SUFFIX_MZML, IO_SUFFIX_MS_X,
                       MASS_PROTON, MS_X_FORMAT_VERSION)
from MSTool import (toolAppendTextFile, toolConvertSafeText,
                     toolCreateTemporaryDir, toolEscapeXmlAttribute)

_USE_PRECURSOR_MZ = object()


class CFunctionMzmlParser:

    @staticmethod
    def mzmlLocalName(tag: object) -> str:

        # 读取 XML 元素的本地名称，忽略命名空间前缀。
        text = toolConvertSafeText(tag)
        return text.rsplit("}", 1)[-1]


    @staticmethod
    def mzmlCVParams(element: object) -> List[Dict[str, str]]:

        # 提取 mzML 元素中的 CV 参数。
        params: List[Dict[str, str]] = []
        if not isinstance(element, ET.Element):
            return params
        for node in element.iter():
            if CFunctionMzmlParser.mzmlLocalName(node.tag) != "cvParam":
                continue
            params.append({
                "accession": toolConvertSafeText(node.attrib.get("accession")),
                "name": toolConvertSafeText(node.attrib.get("name")),
                "value": toolConvertSafeText(node.attrib.get("value")),
                "unit_accession": toolConvertSafeText(node.attrib.get("unitAccession")),
                "unit_name": toolConvertSafeText(node.attrib.get("unitName")),
            })
        return params


    @staticmethod
    def mzmlFirstParam(params: Sequence[Dict[str, str]], accession: str) -> Optional[Dict[str, str]]:

        # 查找参数。
        for param in params:
            if param.get("accession") == accession:
                return param
        return None


    @staticmethod
    def mzmlParamFloat(param: Optional[Dict[str, str]]) -> Optional[float]:

        # 读取 mzML 参数并转换为浮点数。
        if not param:
            return None
        try:
            return float(param.get("value", ""))
        except (TypeError, ValueError):
            return None


class CFunctionMzmlReader:

    def __init__(self, inputDP):

        self.dp = inputDP

    def __getattr__(self, name):

        return getattr(self.dp.myMZML, name)

    @property
    def path(self) -> Path:

        return Path(self.dp.myRUN.path_input)

    def open(self, mzml_path: str):

        data = self.dp.myMZML
        path = Path(mzml_path).resolve()
        if not path.is_file() or path.suffix.lower() != IO_SUFFIX_MZML.lower():
            raise FileNotFoundError(f"Input must be an mzML file: {path}")
        spectrum_offsets, index_list_offset = self.__captainReadIndexedSpectrumOffsets(path)
        self.dp.myRUN.path_input = path
        data.spectrum_offsets = spectrum_offsets
        data.index_list_offset = index_list_offset
        data.spectrum_count = 0
        data.max_scan_number = 0
        data.export_plan = []
        data.width = 6
        centroid_states = set()
        has_unknown_centroid_state = False
        last_ms1_scan = 0
        indexed_total = len(data.spectrum_offsets)
        for spectrum in self.iterSpectra(decode_arrays=False):
            data.spectrum_count += 1
            data.max_scan_number = max(data.max_scan_number, spectrum.scan_number)
            if spectrum.spectrum_type == "centroid":
                centroid_states.add(True)
            elif spectrum.spectrum_type == "profile":
                centroid_states.add(False)
            else:
                has_unknown_centroid_state = True
            if indexed_total and (data.spectrum_count == 1 or data.spectrum_count % 1000 == 0 or data.spectrum_count == indexed_total):
                logProgress("mzML metadata", data.spectrum_count, indexed_total, final=(data.spectrum_count == indexed_total))
            if spectrum.ms_level == 1:
                last_ms1_scan = spectrum.scan_number
                data.export_plan.append((spectrum.index, last_ms1_scan))
            elif spectrum.ms_level == 2:
                data.export_plan.append((spectrum.index, last_ms1_scan))
        if indexed_total != data.spectrum_count:
            data.spectrum_offsets = []
            data.index_list_offset = 0
        if not has_unknown_centroid_state and len(centroid_states) == 1:
            data.centroid_state = centroid_states.pop()
        else:
            data.centroid_state = None
        data.width = max(6, len(str(max(1, data.max_scan_number))))

    @classmethod
    def parseSpectrum(cls, index: int, element: ET.Element, decode_arrays: bool) -> CDataMzmlSpectrum:

        # 解析谱图。
        params = CFunctionMzmlParser.mzmlCVParams(element)
        if CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000127") is not None:
            spectrum_type = "centroid"
        elif CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000128") is not None:
            spectrum_type = "profile"
        else:
            spectrum_type = None
        ms_level_value = CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000511"))
        ms_level = int(ms_level_value) if ms_level_value is not None else 0
        rt_param = CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000016")
        rt_seconds = CFunctionMzmlParser.mzmlParamFloat(rt_param) or 0.0
        if rt_param and (rt_param.get("unit_accession") == "UO:0000031" or "minute" in rt_param.get("unit_name", "").lower()):
            rt_seconds *= 60.0

        precursor_node = next((node for node in element.iter() if CFunctionMzmlParser.mzmlLocalName(node.tag) == "precursor"), None)
        precursor_ref = toolConvertSafeText(precursor_node.attrib.get("spectrumRef")) if precursor_node is not None else ""
        precursor_params = CFunctionMzmlParser.mzmlCVParams(precursor_node) if precursor_node is not None else []
        precursor_mz = CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(precursor_params, "MS:1000744"))
        if precursor_mz is None:
            precursor_mz = CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(precursor_params, "MS:1000827"))
        lower = CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(precursor_params, "MS:1000828"))
        upper = CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(precursor_params, "MS:1000829"))
        isolation_width = lower + upper if lower is not None and upper is not None else None
        charge_value = CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(precursor_params, "MS:1000041"))
        charge = int(charge_value) if charge_value is not None else 0
        precursor_match = re.search(r"(?:^|\s)scan=(\d+)", precursor_ref, flags=re.IGNORECASE)
        precursor_scan = int(precursor_match.group(1)) if precursor_match else None

        activation_node = next((node for node in element.iter() if CFunctionMzmlParser.mzmlLocalName(node.tag) == "activation"), None)
        activation_params = CFunctionMzmlParser.mzmlCVParams(activation_node) if activation_node is not None else []
        activation_type = next((param.get("name", "") for param in activation_params if param.get("accession") != "MS:1000045"), "")
        collision_energy = CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(activation_params, "MS:1000045"))

        mzs: List[float] = []
        intensities: List[float] = []
        if decode_arrays:
            for binary_array in element.iter():
                if CFunctionMzmlParser.mzmlLocalName(binary_array.tag) != "binaryDataArray":
                    continue
                array_type, values = cls.__soldierDecodeBinaryArray(binary_array)
                if array_type == "mz":
                    mzs = values
                elif array_type == "intensity":
                    intensities = values

        filter_param = CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000512")
        spectrum_id = toolConvertSafeText(element.attrib.get("id")) or f"scan={index + 1}"
        scan_match = re.search(r"(?:^|\s)scan=(\d+)", spectrum_id, flags=re.IGNORECASE)
        return CDataMzmlSpectrum(
            index=index,
            spectrum_id=spectrum_id,
            scan_number=int(scan_match.group(1)) if scan_match else index + 1,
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
            ion_injection_time_milliseconds=CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000927")),
            base_peak_intensity=CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000505")),
            base_peak_mz=CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000504")),
            total_ion_current=CFunctionMzmlParser.mzmlParamFloat(CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000285")),
            collision_energy=collision_energy,
            activation_type=activation_type,
            spectrum_type=spectrum_type,
        )

    @staticmethod
    def __soldierScanSpectrumOffsets(path: Path, file_size: int) -> Tuple[List[int], int]:

        # 扫描普通 mzML 字节流中的 spectrum 起始偏移，不解码峰数组。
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
    def __captainReadIndexedSpectrumOffsets(path: Path) -> Tuple[List[int], int]:

        # 读取 indexed mzML 索引；没有索引时扫描普通 mzML 并构造等价偏移。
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
        return CFunctionMzmlReader.__soldierScanSpectrumOffsets(path, file_size)

    @staticmethod
    def __soldierDecodeBinaryArray(binary_array: ET.Element) -> Tuple[Optional[str], List[float]]:

        # 解码二进制数组。
        params = CFunctionMzmlParser.mzmlCVParams(binary_array)
        if CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000514"):
            array_type = "mz"
        elif CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000515"):
            array_type = "intensity"
        else:
            return None, []
        binary_node = next((node for node in binary_array.iter() if CFunctionMzmlParser.mzmlLocalName(node.tag) == "binary"), None)
        encoded = "".join((binary_node.text or "").split()) if binary_node is not None else ""
        if not encoded:
            return array_type, []
        try:
            raw = base64.b64decode(encoded)
            if CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000574"):
                raw = zlib.decompress(raw)
            typecode = "d" if CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000523") else "f"
            values = array.array(typecode)
            values.frombytes(raw)
            file_is_little_endian = not bool(CFunctionMzmlParser.mzmlFirstParam(params, "MS:1000140"))
            if file_is_little_endian != (sys.byteorder == "little"):
                values.byteswap()
            return array_type, [float(value) for value in values]
        except (ValueError, TypeError, zlib.error, binascii.Error) as exc:
            raise ValueError(f"Cannot decode mzML binary array: {exc}") from exc

    def iterSpectra(self, decode_arrays: bool = True):

        context = ET.iterparse(str(self.path), events=("end",))
        index = 0
        for _, element in context:
            if CFunctionMzmlParser.mzmlLocalName(element.tag) != "spectrum":
                continue
            yield self.parseSpectrum(index, element, decode_arrays)
            index += 1
            element.clear()


class CFunctionMgfReader:

    def __init__(self, inputDP):

        self.dp = inputDP

    def __getattr__(self, name):

        return getattr(self.dp.myMGF, name)

    @property
    def path(self) -> Path:

        return Path(self.dp.myRUN.path_input)

    def open(self, mgf_path: str):

        path = Path(mgf_path).expanduser().resolve()
        if not path.is_file() or path.suffix.lower() != IO_SUFFIX_MGF:
            raise FileNotFoundError(f"Input must be an MGF file: {path}")
        spectrum_count, max_scan_number = self.__captainScanMetadata(path)
        data = self.dp.myMGF
        self.dp.myRUN.path_input = path
        data.spectrum_count = spectrum_count
        data.max_scan_number = max_scan_number
        data.width = max(6, len(str(max(1, max_scan_number))))

    @staticmethod
    def __captainScanMetadata(path: Path) -> Tuple[int, int]:

        count = 0
        max_scan = 0
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                if raw_line.strip().upper() == "BEGIN IONS":
                    count += 1
        return count, max(max_scan, count)

    def iterSpectra(self) -> Iterator[CDataMsXSpectrum]:

        headers: Dict[str, str] = {}
        mzs: List[float] = []
        intensities: List[float] = []
        active = False
        ordinal = 0
        with self.path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                line_upper = line.upper()
                if line_upper == "BEGIN IONS":
                    active = True
                    headers = {}
                    mzs = []
                    intensities = []
                    continue
                if not active:
                    continue
                if line_upper == "END IONS":
                    ordinal += 1
                    yield self.__soldierMakeSpectrum(ordinal, headers, mzs, intensities)
                    active = False
                    continue
                if not line or line.startswith(("#", ";")):
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    headers[key.strip().upper()] = value.strip()
                    continue
                values = line.split()
                if len(values) < 2:
                    continue
                try:
                    mzs.append(float(values[0]))
                    intensities.append(float(values[1]))
                except ValueError:
                    continue
        if active:
            raise ValueError(f"MGF spectrum is missing END IONS: {self.path}")

    @staticmethod
    def __soldierFirstFloat(value: str) -> Optional[float]:

        match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", value or "")
        return float(match.group(0)) if match else None

    @staticmethod
    def __soldierCharge(value: str) -> int:

        match = re.search(r"([-+]?\d+)", value or "")
        return abs(int(match.group(1))) if match else 0

    def __soldierMakeSpectrum(
        self,
        ordinal: int,
        headers: Dict[str, str],
        mzs: List[float],
        intensities: List[float],
    ) -> CDataMsXSpectrum:

        return CDataMsXSpectrum(
            scan=ordinal,
            ms_level=2,
            rt_seconds=self.__soldierFirstFloat(headers.get("RTINSECONDS", "")) or 0.0,
            precursor_mz=self.__soldierFirstFloat(headers.get("PEPMASS", "")),
            mzs=mzs,
            intensities=intensities,
            charge=self.__soldierCharge(headers.get("CHARGE", "")),
        )


class CFunctionMsPairReader:

    def __init__(self, inputDP):

        self.dp = inputDP

    def __getattr__(self, name):

        return getattr(self.dp.myMSPAIR, name)

    @property
    def path_ms1(self) -> Path:

        return self.__soldierPairPaths(Path(self.dp.myRUN.path_input))[0]

    @property
    def path_ms2(self) -> Path:

        return self.__soldierPairPaths(Path(self.dp.myRUN.path_input))[1]

    def open(self, input_path: str):

        path_input = Path(input_path).expanduser().resolve()
        path_ms1, path_ms2 = self.__soldierPairPaths(path_input)
        missing = [str(path) for path in (path_ms1, path_ms2) if not path.is_file()]
        if missing:
            raise FileNotFoundError(
                "MS1/MS2 input requires paired files in the same directory. Missing: " + "; ".join(missing)
            )
        spectrum_count, max_scan_number = self.__captainScanMetadata(path_ms1, path_ms2)
        data = self.dp.myMSPAIR
        self.dp.myRUN.path_input = path_input
        data.spectrum_count = spectrum_count
        data.max_scan_number = max_scan_number
        data.width = max(6, len(str(max(1, max_scan_number))))

    @property
    def path(self) -> Path:

        return self.path_ms1

    @staticmethod
    def __soldierPairPaths(path_input: Path) -> Tuple[Path, Path]:

        if path_input.suffix.lower() == IO_SUFFIX_MS1:
            return path_input, path_input.with_suffix(IO_SUFFIX_MS2)
        if path_input.suffix.lower() == IO_SUFFIX_MS2:
            return path_input.with_suffix(IO_SUFFIX_MS1), path_input
        raise ValueError(f"Input must be an .ms1 or .ms2 file: {path_input}")

    @staticmethod
    def __captainScanMetadata(path_ms1: Path, path_ms2: Path) -> Tuple[int, int]:

        count = 0
        max_scan = 0
        for path in (path_ms1, path_ms2):
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not line.startswith("S\t"):
                        continue
                    count += 1
                    values = line.rstrip("\r\n").split("\t")
                    try:
                        max_scan = max(max_scan, int(values[1]))
                    except (IndexError, ValueError):
                        continue
        return count, max_scan

    def iterSpectra(self) -> Iterator[CDataMsXSpectrum]:

        # 按保留时间顺序逐个读取配对的 MS1/MS2 谱图。
        iterator_ms1 = self.__soldierIterFile(self.path_ms1, 1)
        iterator_ms2 = self.__soldierIterFile(self.path_ms2, 2)
        spectrum_ms1 = next(iterator_ms1, None)
        spectrum_ms2 = next(iterator_ms2, None)
        while spectrum_ms1 is not None or spectrum_ms2 is not None:
            if spectrum_ms2 is None or (
                spectrum_ms1 is not None and spectrum_ms1.rt_seconds <= spectrum_ms2.rt_seconds
            ):
                yield spectrum_ms1
                spectrum_ms1 = next(iterator_ms1, None)
            else:
                yield spectrum_ms2
                spectrum_ms2 = next(iterator_ms2, None)

    def __soldierIterFile(self, path: Path, ms_level: int) -> Iterator[CDataMsXSpectrum]:

        scan: Optional[int] = None
        precursor_mz: Optional[float] = None
        headers: Dict[str, str] = {}
        mzs: List[float] = []
        intensities: List[float] = []
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.rstrip("\r\n")
                if line.startswith("S\t"):
                    if scan is not None:
                        yield self.__soldierMakePairSpectrum(scan, ms_level, precursor_mz, headers, mzs, intensities)
                    values = line.split("\t")
                    try:
                        scan = int(values[1])
                    except (IndexError, ValueError):
                        scan = None
                    precursor_mz = self.__soldierFloat(values[3]) if ms_level == 2 and len(values) > 3 else None
                    headers = {}
                    mzs = []
                    intensities = []
                    continue
                if scan is None:
                    continue
                if line.startswith("I\t"):
                    values = line.split("\t", 2)
                    if len(values) == 3:
                        headers[values[1]] = values[2]
                    continue
                if line.startswith("Z\t"):
                    values = line.split("\t")
                    if len(values) > 1:
                        headers["Charge"] = values[1]
                    continue
                values = line.split()
                if len(values) < 2:
                    continue
                try:
                    mzs.append(float(values[0]))
                    intensities.append(float(values[1]))
                except ValueError:
                    continue
        if scan is not None:
            yield self.__soldierMakePairSpectrum(scan, ms_level, precursor_mz, headers, mzs, intensities)

    @staticmethod
    def __soldierFloat(value: str) -> Optional[float]:

        try:
            return float(value) if value not in ("", None) else None
        except (TypeError, ValueError):
            return None

    def __soldierMakePairSpectrum(
        self,
        scan: int,
        ms_level: int,
        precursor_mz: Optional[float],
        headers: Dict[str, str],
        mzs: List[float],
        intensities: List[float],
    ) -> CDataMsXSpectrum:

        # 根据当前记录构建一对 MS1/MS2 谱图。
        activation_center = self.__soldierFloat(headers.get("ActivationCenter", ""))
        return CDataMsXSpectrum(
            scan=scan,
            ms_level=ms_level,
            rt_seconds=self.__soldierFloat(headers.get("RetTime", "")) or 0.0,
            precursor_mz=activation_center or precursor_mz,
            mzs=mzs,
            intensities=intensities,
            isolation_center=activation_center or precursor_mz,
            isolation_width=self.__soldierFloat(headers.get("IsolationWidth", "")),
            precursor_scan=self.__soldierInt(headers.get("PrecursorScan", "")),
            charge=self.__soldierInt(headers.get("Charge", "")),
        )

    @staticmethod
    def __soldierInt(value: str) -> int:

        try:
            return int(str(value).rstrip("+"))
        except (TypeError, ValueError):
            return 0


class CFunctionSpectrumExport:

    @staticmethod
    def resolveWorkerCount(workers: int | None, auto_cap: int = DEFAULT_AUTO_WORKER_CAP) -> int:

        # 确定导出工作进程数；未指定或无效时按 CPU 数量取值，并受默认上限约束。
        try:
            requested = int(workers or 0)
        except (TypeError, ValueError):
            requested = 0
        if requested > 0:
            return requested
        return max(1, min(max(1, int(auto_cap)), os.cpu_count() or 1))

    @staticmethod
    def chunkItemsBySize(items: Sequence[Any], chunk_size: int) -> List[List[Any]]:

        # 拆分数据项大小。
        if not items:
            return []
        size = max(1, int(chunk_size))
        return [list(items[i : i + size]) for i in range(0, len(items), size)]

    @staticmethod
    def assignChunksToWorkers(chunks: Sequence[Sequence[Any]], worker_count: int) -> List[List[Tuple[int, List[Any]]]]:

        # 将分片轮转分配给固定数量的工作进程，使每个进程只需打开一次厂商 Reader。
        if not chunks:
            return []
        count = max(1, min(int(worker_count), len(chunks)))
        assignments: List[List[Tuple[int, List[Any]]]] = [[] for _ in range(count)]
        for chunk_id, chunk in enumerate(chunks):
            assignments[chunk_id % count].append((chunk_id, list(chunk)))
        return assignments

    @staticmethod
    def sequencePeakStats(mzs, intensities) -> Tuple[int, Optional[float], Optional[float], float]:

        # 直接遍历厂商数组，统计峰数、最高峰及总离子流。
        try:
            mz_count = len(mzs)
        except Exception:
            try:
                mz_count = int(mzs.Length)
            except Exception:
                mz_count = 0
        try:
            intensity_count = len(intensities)
        except Exception:
            try:
                intensity_count = int(intensities.Length)
            except Exception:
                intensity_count = 0
        count = min(mz_count, intensity_count)
        tic = 0.0
        best_intensity = None
        best_mz = None
        for peak_index in range(count):
            try:
                intensity_exp = float(intensities[peak_index])
            except Exception:
                continue
            tic += intensity_exp
            if best_intensity is None or intensity_exp > best_intensity:
                best_intensity = intensity_exp
                try:
                    best_mz = float(mzs[peak_index])
                except Exception:
                    best_mz = None
        return count, best_intensity, best_mz, tic

    @staticmethod
    def spectrumArrayStats(mzs, intensities, count: int) -> Dict[str, Optional[float]]:

        # 计算谱图数组。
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

    @staticmethod
    def headerInstrumentName(vendor: str, instrument: object, fallback: str) -> str:

        # 处理文件头仪器名称。
        name = " ".join(toolConvertSafeText(instrument).replace("->", " ").split())
        if not name:
            return fallback
        if vendor.lower() in name.lower():
            return name
        return f"{vendor}_{name}"

    @staticmethod
    def headerDurationSeconds(first_rt_seconds: Optional[float], last_rt_seconds: Optional[float]) -> str:

        # 计算文件头采集时长。
        try:
            first = float(first_rt_seconds or 0.0)
            last = float(last_rt_seconds or 0.0)
        except (TypeError, ValueError):
            return "0"
        return str(max(0, int(round(last - first))))

    @staticmethod
    def acquisitionTypeFromMS2Samples(samples: Sequence[Tuple[str, Optional[float]]]) -> str:

        # 根据多条 MS2 扫描的元数据判断采集模式。
        if not samples:
            return "DDA"
        wide_windows = 0
        checked = 0
        for scan_filter, isolation_width in samples:
            text = toolConvertSafeText(scan_filter).lower()
            if any(token in text for token in ("dia", "swath", "all ion", "aif", "wideband")):
                return "DIA"
            checked += 1
            try:
                if isolation_width is not None and float(isolation_width) >= 5.0:
                    wide_windows += 1
            except (TypeError, ValueError):
                pass
        return "DIA" if checked and wide_windows * 2 >= checked else "DDA"

    @staticmethod
    def writeStandardExportHeaders(
        handles: Sequence[object],
        creation_date: str,
        source_name: str,
        instrument_name: str,
        duration_seconds: str,
        acquisition_type: str,
        comment: str = "",
    ) -> None:

        # 写入各谱图格式共用的标准文件头。
        for handle in handles:
            handle.write(f"H\tCreationDate\t{creation_date}\n")
            handle.write("H\tExtractor\tApuExport\n")
            handle.write(f"H\tSource file\t{source_name}\n")
            handle.write("H\tDataType\tCentroided\n")
            handle.write(f"H\tInstrument\t{instrument_name}\n")
            handle.write(f"H\tDuration\t{duration_seconds}\n")
            handle.write(f"H\t{acquisition_type}\n")
            handle.write(f"H\tComments\t{comment}\n")

    @staticmethod
    def writePeakLines(handle, mzs: Sequence[float], intensities: Sequence[float], mz_decimals: int, intensity_decimals: int) -> None:

        # 写入峰文本行。
        mz_fmt = f"{{:.{mz_decimals}f}}"
        intensity_fmt = f"{{:.{intensity_decimals}f}}"
        for mz, intensity in zip(mzs, intensities):
            handle.write(f"{mz_fmt.format(mz)} {intensity_fmt.format(intensity)}\n")

    @staticmethod
    def writeMzMLHeader(handle, mzml_id: str, source_path: Path, spectrum_count: int) -> None:

        # 写入mzML文件头。
        handle.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        handle.write('<indexedmzML xmlns="http://psi.hupo.org/ms/mzml" ')
        handle.write('xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" ')
        handle.write('xsi:schemaLocation="http://psi.hupo.org/ms/mzml http://psidev.info/files/ms/mzML/xsd/mzML1.1.2_idx.xsd">\n')
        handle.write('  <mzML xmlns="http://psi.hupo.org/ms/mzml" ')
        handle.write('xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" ')
        handle.write('xsi:schemaLocation="http://psi.hupo.org/ms/mzml http://psidev.info/files/ms/mzML/xsd/mzML1.1.0.xsd" ')
        handle.write(f'id="{toolEscapeXmlAttribute(mzml_id)}" version="1.1.0">\n')
        handle.write('    <cvList count="2">\n')
        handle.write('      <cv id="MS" fullName="Proteomics Standards Initiative Mass Spectrometry Ontology" version="4.1.249" URI="https://raw.githubusercontent.com/HUPO-PSI/psi-ms-CV/master/psi-ms.obo"/>\n')
        handle.write('      <cv id="UO" fullName="Unit Ontology" version="unknown" URI="http://purl.obolibrary.org/obo/uo.obo"/>\n')
        handle.write('    </cvList>\n')
        handle.write('    <fileDescription>\n')
        handle.write('      <fileContent>\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000579", "MS1 spectrum")}\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000580", "MSn spectrum")}\n')
        handle.write('      </fileContent>\n')
        handle.write('      <sourceFileList count="1">\n')
        try:
            source_location = source_path.parent.resolve().as_uri()
        except Exception:
            source_location = "file:///" + str(source_path.parent.resolve()).replace("\\", "/")
        handle.write(f'        <sourceFile id="SF1" name="{toolEscapeXmlAttribute(source_path.name)}" location="{toolEscapeXmlAttribute(source_location)}">\n')
        handle.write(f'          <userParam name="{toolEscapeXmlAttribute("source file path")}" value="{toolEscapeXmlAttribute(source_path)}"/>\n')
        handle.write('        </sourceFile>\n')
        handle.write('      </sourceFileList>\n')
        handle.write('    </fileDescription>\n')
        handle.write('    <softwareList count="1">\n')
        handle.write('      <software id="ApuExport" version="1.0">\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000799", "custom unreleased software tool")}\n')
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
        handle.write(f'          {CFunctionSpectrumExport.cvParam("MS:1000544", "Conversion to mzML")}\n')
        handle.write(f'          {CFunctionSpectrumExport.cvParam("MS:1000035", "peak picking")}\n')
        handle.write('        </processingMethod>\n')
        handle.write('      </dataProcessing>\n')
        handle.write('    </dataProcessingList>\n')
        handle.write(f'    <run id="{toolEscapeXmlAttribute(mzml_id)}" defaultInstrumentConfigurationRef="IC1">\n')
        handle.write(f'      <spectrumList count="{spectrum_count}" defaultDataProcessingRef="DP1">\n')

    @staticmethod
    def writeMzMLSpectrum(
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
        isolation_center=_USE_PRECURSOR_MZ,
        precursor_charge: Optional[int] = None,
    ) -> None:

        # 写入mzML谱图。
        count = min(len(mzs), len(intensities))
        if mobility is not None:
            count = min(count, len(mobility))
        mz_values = CFunctionSpectrumExport.sliceValues(mzs, count)
        intensity_values = CFunctionSpectrumExport.sliceValues(intensities, count)
        mobility_values = CFunctionSpectrumExport.sliceValues(mobility, count) if mobility is not None else None
        stats = CFunctionSpectrumExport.spectrumArrayStats(mz_values, intensity_values, count)

        if spectrum_offsets is not None and hasattr(handle, "tell"):
            spectrum_offsets.append((spectrum_id, handle.tell() + 6))
        handle.write(f'      <spectrum index="{index}" id="{toolEscapeXmlAttribute(spectrum_id)}" defaultArrayLength="{count}" dataProcessingRef="DP1">\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000796", "spectrum title", spectrum_id)}\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000511", "ms level", ms_level)}\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000579", "MS1 spectrum") if ms_level == 1 else CFunctionSpectrumExport.cvParam("MS:1000580", "MSn spectrum")}\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000130", "positive scan")}\n')
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000127", "centroid spectrum")}\n')
        if stats["low_mz"] is not None:
            low_mz_text = f"{stats['low_mz']:.10g}"
            handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000528", "lowest observed m/z", low_mz_text, "MS", "MS:1000040", "m/z")}\n')
        if stats["high_mz"] is not None:
            high_mz_text = f"{stats['high_mz']:.10g}"
            handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000527", "highest observed m/z", high_mz_text, "MS", "MS:1000040", "m/z")}\n')
        if stats["bpm"] is not None:
            bpm_text = f"{stats['bpm']:.10g}"
            handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000504", "base peak m/z", bpm_text, "MS", "MS:1000040", "m/z")}\n')
        if stats["bpi"] is not None:
            bpi_text = f"{stats['bpi']:.10g}"
            handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000505", "base peak intensity", bpi_text, "MS", "MS:1000131", "number of detector counts")}\n')
        tic_text = f"{stats['tic']:.10g}"
        handle.write(f'        {CFunctionSpectrumExport.cvParam("MS:1000285", "total ion current", tic_text, "MS", "MS:1000131", "number of detector counts")}\n')
        handle.write('        <scanList count="1">\n')
        handle.write(f'          {CFunctionSpectrumExport.cvParam("MS:1000795", "no combination")}\n')
        handle.write('          <scan>\n')
        handle.write(f'            {CFunctionSpectrumExport.cvParam("MS:1000016", "scan start time", f"{rt_sec:.10g}", "UO", "UO:0000010", "second")}\n')
        handle.write(f'            {CFunctionSpectrumExport.cvParam("MS:1000616", "preset scan configuration", ms_level)}\n')
        if scan_filter:
            handle.write(f'            {CFunctionSpectrumExport.cvParam("MS:1000512", "filter string", scan_filter)}\n')
        if user_params:
            for name, value in user_params.items():
                if value not in (None, ""):
                    handle.write(f'            <userParam name="{toolEscapeXmlAttribute(name)}" value="{toolEscapeXmlAttribute(value)}"/>\n')
        if stats["low_mz"] is not None and stats["high_mz"] is not None:
            low_mz_text = f"{stats['low_mz']:.10g}"
            high_mz_text = f"{stats['high_mz']:.10g}"
            handle.write('            <scanWindowList count="1">\n')
            handle.write('              <scanWindow>\n')
            handle.write(f'                {CFunctionSpectrumExport.cvParam("MS:1000501", "scan window lower limit", low_mz_text, "MS", "MS:1000040", "m/z")}\n')
            handle.write(f'                {CFunctionSpectrumExport.cvParam("MS:1000500", "scan window upper limit", high_mz_text, "MS", "MS:1000040", "m/z")}\n')
            handle.write('              </scanWindow>\n')
            handle.write('            </scanWindowList>\n')
        handle.write('          </scan>\n')
        handle.write('        </scanList>\n')
        isolation_mz = precursor_mz if isolation_center is _USE_PRECURSOR_MZ else isolation_center
        if ms_level > 1 and (precursor_mz is not None or isolation_mz is not None):
            ref_attr = f' spectrumRef="{toolEscapeXmlAttribute(precursor_ref)}"' if precursor_ref else ""
            handle.write('        <precursorList count="1">\n')
            handle.write(f'          <precursor{ref_attr}>\n')
            if isolation_mz is not None and isolation_width and isolation_width > 0:
                half_width = isolation_width / 2.0
                isolation_mz_text = f"{isolation_mz:.10g}"
                half_width_text = f"{half_width:.10g}"
                handle.write('            <isolationWindow>\n')
                handle.write(f'              {CFunctionSpectrumExport.cvParam("MS:1000827", "isolation window target m/z", isolation_mz_text, "MS", "MS:1000040", "m/z")}\n')
                handle.write(f'              {CFunctionSpectrumExport.cvParam("MS:1000828", "isolation window lower offset", half_width_text, "MS", "MS:1000040", "m/z")}\n')
                handle.write(f'              {CFunctionSpectrumExport.cvParam("MS:1000829", "isolation window upper offset", half_width_text, "MS", "MS:1000040", "m/z")}\n')
                handle.write(f'              <userParam name="{toolEscapeXmlAttribute("ms level")}" value="{toolEscapeXmlAttribute(1)}"/>\n')
                handle.write('            </isolationWindow>\n')
            if precursor_mz is not None:
                handle.write('            <selectedIonList count="1">\n')
                handle.write('              <selectedIon>\n')
                precursor_mz_text = f"{precursor_mz:.10g}"
                handle.write(f'                {CFunctionSpectrumExport.cvParam("MS:1000744", "selected ion m/z", precursor_mz_text, "MS", "MS:1000040", "m/z")}\n')
                if precursor_charge and precursor_charge > 0:
                    handle.write(f'                {CFunctionSpectrumExport.cvParam("MS:1000041", "charge state", precursor_charge)}\n')
                handle.write('              </selectedIon>\n')
                handle.write('            </selectedIonList>\n')
            handle.write('            <activation>\n')
            handle.write(f'              {CFunctionSpectrumExport.cvParam("MS:1000422", "beam-type collision-induced dissociation")}\n')
            collision_value = user_params.get("collision energy") if user_params else None
            if collision_value not in (None, ""):
                handle.write(f'              {CFunctionSpectrumExport.cvParam("MS:1000045", "collision energy", collision_value, "UO", "UO:0000266", "electronvolt")}\n')
            handle.write('            </activation>\n')
            handle.write('          </precursor>\n')
            handle.write('        </precursorList>\n')
        array_count = 3 if mobility_values is not None else 2
        handle.write(f'        <binaryDataArrayList count="{array_count}">\n')
        CFunctionSpectrumExport.writeMzMLBinaryDataArray(
            handle,
            CFunctionSpectrumExport.binaryFloatArray(mz_values, "f"),
            "MS:1000521",
            "32-bit float",
            "MS:1000514",
            "m/z array",
            "MS",
            "MS:1000040",
            "m/z",
        )
        CFunctionSpectrumExport.writeMzMLBinaryDataArray(
            handle,
            CFunctionSpectrumExport.binaryFloatArray(intensity_values, "f"),
            "MS:1000521",
            "32-bit float",
            "MS:1000515",
            "intensity array",
            "MS",
            "MS:1000131",
            "number of detector counts",
        )
        if mobility_values is not None:
            CFunctionSpectrumExport.writeMzMLBinaryDataArray(
                handle,
                CFunctionSpectrumExport.binaryFloatArray(mobility_values, "f"),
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

    @staticmethod
    def writeMzMLBinaryDataArray(handle, encoded: str, precision_accession: str, precision_name: str, array_accession: str, array_name: str, unit_cv: Optional[str] = None, unit_accession: Optional[str] = None, unit_name: Optional[str] = None) -> None:

        # 写入 mzML 二进制数据数组。
        handle.write(f'          <binaryDataArray encodedLength="{len(encoded)}">\n')
        handle.write(f'            {CFunctionSpectrumExport.cvParam(precision_accession, precision_name)}\n')
        handle.write(f'            {CFunctionSpectrumExport.cvParam("MS:1000574", "zlib compression")}\n')
        handle.write(f'            {CFunctionSpectrumExport.cvParam(array_accession, array_name, unit_cv=unit_cv, unit_accession=unit_accession, unit_name=unit_name)}\n')
        handle.write(f'            <binary>{encoded}</binary>\n')
        handle.write('          </binaryDataArray>\n')

    @staticmethod
    def binaryFloatArray(values: Sequence[float], typecode: str) -> str:

        # 处理二进制浮点数数组。
        data = array.array(typecode, (float(value) for value in values))
        if sys.byteorder != "little":
            data.byteswap()
        return base64.b64encode(zlib.compress(data.tobytes())).decode("ascii")

    @staticmethod
    def sliceValues(values, count: int):

        # 处理切片数值。
        try:
            return values[:count]
        except Exception:
            return list(values)[:count]

    @staticmethod
    def cvParam(
        accession: str,
        name: str,
        value: Optional[object] = None,
        unit_cv: Optional[str] = None,
        unit_accession: Optional[str] = None,
        unit_name: Optional[str] = None,
    ) -> str:

        # 处理CV参数。
        attrs = [f'cvRef="MS"', f'accession="{accession}"', f'name="{toolEscapeXmlAttribute(name)}"']
        if value is not None:
            attrs.append(f'value="{toolEscapeXmlAttribute(value)}"')
        if unit_cv and unit_accession and unit_name:
            attrs.extend([f'unitCvRef="{unit_cv}"', f'unitAccession="{unit_accession}"', f'unitName="{toolEscapeXmlAttribute(unit_name)}"'])
        return "<cvParam " + " ".join(attrs) + "/>"

    @staticmethod
    def writeMzMLFooter(handle, spectrum_offsets: Sequence[Tuple[str, int]]) -> None:

        # 写入mzML文件尾。
        handle.write('      </spectrumList>\n')
        handle.write('    </run>\n')
        handle.write('  </mzML>\n')
        index_offset = handle.tell() + 2 if hasattr(handle, "tell") else 0
        handle.write('  <indexList count="1">\n')
        handle.write('    <index name="spectrum">\n')
        for spectrum_id, offset in spectrum_offsets:
            handle.write(f'      <offset idRef="{toolEscapeXmlAttribute(spectrum_id)}">{offset}</offset>\n')
        handle.write('    </index>\n')
        handle.write('  </indexList>\n')
        handle.write(f'  <indexListOffset>{index_offset}</indexListOffset>\n')
        checksum = handle.checksum() if hasattr(handle, "checksum") else ""
        handle.write(f'  <fileChecksum>{checksum}</fileChecksum>\n')
        handle.write('</indexedmzML>\n')

    @staticmethod
    def appendMzMLPart(dst, src_path: str, spectrum_offsets: List[Tuple[str, int]]) -> None:

        # 将一个已完成的 mzML 分片追加到目标文件。
        with open(src_path, "r", encoding="utf-8", newline="") as src:
            for line in src:
                pos = line.find("<spectrum ")
                if pos >= 0:
                    match = re.search(r'\bid="([^"]+)"', line)
                    if match:
                        spectrum_offsets.append((match.group(1), dst.tell() + pos))
                dst.write(line)

    @staticmethod
    def publishFile(path_temp: str | Path, path_output: str | Path) -> None:

        # 发布临时结果文件；跨 Windows 卷时改用移动。
        source = Path(path_temp)
        target = Path(path_output)
        try:
            os.replace(str(source), str(target))
        except OSError as error:
            if getattr(error, "winerror", None) != 17:
                raise
            shutil.move(str(source), str(target))

    @staticmethod
    def writeMGFSpectrum(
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

        # 写入MGF谱图。
        handle.write("BEGIN IONS\n")
        headers = [("TITLE", title)]
        if pepmass is not None and pepmass > 0:
            headers.append(("PEPMASS", format(pepmass, f'.{mz_decimals}f')))
        headers.append(("RTINSECONDS", f"{rt_sec:.6f}"))
        charge_text = f"{charge}+" if charge > 0 else ""
        if charge_text:
            headers.append(("CHARGE", charge_text))
        headers.append(("MSLEVEL", 2))
        if params:
            headers.extend(params.items())
        for key, value in headers:
            if value in (None, ""):
                continue
            value_text = toolConvertSafeText(value).replace("\r", " ").replace("\n", " ").strip()
            handle.write(f"{key}={value_text}\n")
        CFunctionSpectrumExport.writePeakLines(handle, mzs, intensities, mz_decimals, intensity_decimals)
        handle.write("END IONS\n\n")


class CFunctionSpectrumExportConvert:


    @staticmethod
    def exportMSPair(
        data,
        path_output: str | Path,
        stem: str,
        mz_decimals: int,
        intensity_decimals: int,
        header_only: bool = False,
    ) -> Tuple[Path, Path, int, int]:

        # 将实验谱写入 MS1 和 MS2 文件。
        path_output = Path(path_output)
        path_output.mkdir(parents=True, exist_ok=True)
        path_ms1 = path_output / f"{stem}{IO_SUFFIX_MS1}"
        path_ms2 = path_output / f"{stem}{IO_SUFFIX_MS2}"
        count_ms1 = 0
        count_ms2 = 0
        previous_ms1_scan = 0
        total = max(1, int(getattr(data, "spectrum_count", 0)))
        width = max(6, int(getattr(data, "width", 6)))
        with path_ms1.open("w", encoding="utf-8", newline="\n") as handle_ms1, path_ms2.open("w", encoding="utf-8", newline="\n") as handle_ms2:
            CFunctionSpectrumExportConvert.__soldierWriteMSHeaders(data, (handle_ms1, handle_ms2))
            for ordinal, spectrum in enumerate(CFunctionSpectrumExportConvert.iterCanonicalSpectra(data), start=1):
                if ordinal == 1 or ordinal % 1000 == 0 or ordinal == total:
                    logProgress("Convert MS1/MS2", ordinal, total, final=(ordinal == total))
                if spectrum.ms_level == 1:
                    CFunctionSpectrumExportConvert.__soldierWriteMS1(
                        handle_ms1,
                        spectrum,
                        width,
                        header_only,
                        mz_decimals,
                        intensity_decimals,
                    )
                    previous_ms1_scan = spectrum.scan
                    count_ms1 += 1
                elif spectrum.ms_level == 2:
                    CFunctionSpectrumExportConvert.__soldierWriteMS2(
                        handle_ms2,
                        spectrum,
                        previous_ms1_scan,
                        width,
                        header_only,
                        mz_decimals,
                        intensity_decimals,
                    )
                    count_ms2 += 1
        return path_ms1, path_ms2, count_ms1, count_ms2

    @staticmethod
    def exportMzML(data, path_output: str | Path, stem: str) -> Tuple[Path, int]:

        # 把读取器提供的实验谱写入 mzML 文件。
        path_output = Path(path_output)
        path_output.mkdir(parents=True, exist_ok=True)
        path_mzml = path_output / f"{stem}{IO_SUFFIX_MZML}"
        total = max(0, int(getattr(data, "spectrum_count", 0)))
        offsets = []
        count = 0
        with path_mzml.open("w", encoding="utf-8", newline="\n") as handle:
            CFunctionSpectrumExport.writeMzMLHeader(handle, stem, Path(getattr(data, "path", path_mzml)), total)
            for index, spectrum in enumerate(CFunctionSpectrumExportConvert.iterCanonicalSpectra(data)):
                ordinal = index + 1
                if ordinal == 1 or ordinal % 1000 == 0 or ordinal == max(1, total):
                    logProgress("Convert mzML", ordinal, max(1, total), final=(ordinal == total))
                precursor_ref = f"scan={spectrum.precursor_scan}" if spectrum.precursor_scan else None
                CFunctionSpectrumExport.writeMzMLSpectrum(
                    handle,
                    index=index,
                    spectrum_id=f"scan={spectrum.scan}",
                    ms_level=spectrum.ms_level,
                    rt_sec=spectrum.rt_seconds,
                    mzs=spectrum.mzs,
                    intensities=spectrum.intensities,
                    precursor_mz=spectrum.precursor_mz,
                    isolation_center=spectrum.isolation_center,
                    isolation_width=spectrum.isolation_width,
                    precursor_ref=precursor_ref,
                    precursor_charge=spectrum.charge,
                    user_params={"charge state": spectrum.charge} if spectrum.charge else None,
                    spectrum_offsets=offsets,
                )
                count += 1
            CFunctionSpectrumExport.writeMzMLFooter(handle, offsets)
        return path_mzml, count

    @staticmethod
    def exportMGF(
        data,
        path_output: str | Path,
        stem: str,
        mz_decimals: int,
        intensity_decimals: int,
    ) -> Tuple[Path, int]:

        # 把读取器提供的实验谱写入 MGF 文件。
        path_output = Path(path_output)
        path_output.mkdir(parents=True, exist_ok=True)
        path_mgf = path_output / f"{stem}{IO_SUFFIX_MGF}"
        count = 0
        total = max(1, int(getattr(data, "spectrum_count", 0)))
        with path_mgf.open("w", encoding="utf-8", newline="\n") as handle:
            for ordinal, spectrum in enumerate(CFunctionSpectrumExportConvert.iterCanonicalSpectra(data), start=1):
                if ordinal == 1 or ordinal % 1000 == 0 or ordinal == total:
                    logProgress("Convert MGF", ordinal, total, final=(ordinal == total))
                if spectrum.ms_level != 2:
                    continue
                params = {}
                if spectrum.precursor_scan is not None:
                    params["PRECURSORSCAN"] = spectrum.precursor_scan
                if spectrum.isolation_width is not None:
                    params["ISOLATIONWIDTH"] = format(spectrum.isolation_width, f'.{mz_decimals}f') if spectrum.isolation_width is not None else ''
                CFunctionSpectrumExport.writeMGFSpectrum(
                    handle,
                    title=f"scan={spectrum.scan}",
                    rt_sec=spectrum.rt_seconds,
                    mzs=spectrum.mzs,
                    intensities=spectrum.intensities,
                    mz_decimals=mz_decimals,
                    intensity_decimals=intensity_decimals,
                    pepmass=spectrum.precursor_mz,
                    charge=spectrum.charge,
                    params=params,
                )
                count += 1
        return path_mgf, count

    @staticmethod
    def buildMSX(data, path_output: str | Path, stem: str, source_kind: str) -> Path:

        # 把读取器提供的实验谱写入 .ms.x 容器。
        destination_dir = Path(path_output).expanduser().resolve()
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / f"{stem}{IO_SUFFIX_MS_X}"
        centroid_state = (
            True
            if source_kind.upper() in {"MGF", "MS1/MS2"}
            else getattr(data, "centroid_state", None)
        )
        metadata = {
            "format": {"name": "apux_ms_x", "version": MS_X_FORMAT_VERSION},
            "source": {"vendor": source_kind, "path": str(getattr(data, "path", ""))},
            "processing": {
                "centroid": centroid_state,
                "method": "source arrays",
            },
        }
        from MSFunctionMsX import CFunctionMsX

        return CFunctionMsX.build(destination, metadata, CFunctionSpectrumExportConvert.iterCanonicalSpectra(data))

    @staticmethod
    def iterCanonicalSpectra(data) -> Iterator[CDataMsXSpectrum]:

        # 这里只统一实验谱记录的字段，不生成或混入理论碎片离子。
        for source_spectrum in data.iterSpectra():
            if isinstance(source_spectrum, CDataMsXSpectrum):
                yield source_spectrum
            elif isinstance(source_spectrum, CDataMzmlSpectrum):
                yield CDataMsXSpectrum(
                    scan=source_spectrum.scan_number,
                    ms_level=source_spectrum.ms_level,
                    rt_seconds=source_spectrum.rt_seconds,
                    precursor_mz=source_spectrum.precursor_mz,
                    mzs=source_spectrum.mzs,
                    intensities=source_spectrum.intensities,
                    isolation_center=source_spectrum.precursor_mz,
                    isolation_width=source_spectrum.isolation_width,
                    precursor_scan=source_spectrum.precursor_scan,
                    charge=source_spectrum.charge,
                )
            else:
                raise TypeError(f"Unsupported spectrum record for conversion: {type(source_spectrum).__name__}")

    @staticmethod
    def copyFile(path_input: str | Path, path_output: str | Path) -> Path:

        # 复制文件。
        source = Path(path_input).expanduser().resolve()
        destination_dir = Path(path_output).expanduser().resolve()
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / source.name
        if source != destination:
            shutil.copy2(source, destination)
        return destination

    @staticmethod
    def __soldierWriteMSHeaders(data, handles) -> None:

        # 写入 MS1/MS2 文件的来源、时间和仪器信息。
        try:
            creation_date = datetime.fromtimestamp(Path(data.path).stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except OSError:
            creation_date = ""
        for handle in handles:
            handle.write(f"H\tCreationDate\t{creation_date}\n")
            handle.write("H\tExtractor\tApuExport\n")
            handle.write(f"H\tSource file\t{Path(data.path).name}\n")
            handle.write("H\tDataType\tCentroided\n")
            handle.write("H\tComments\t\n")

    @staticmethod
    def __soldierWriteMS1(handle, spectrum, width: int, header_only: bool, mz_decimals: int, intensity_decimals: int) -> None:

        # 将一张 MS1 实验谱写入 .ms1 文件。
        scan_id = str(spectrum.scan).zfill(width)
        count, bpi, bpm, tic = CFunctionSpectrumExport.sequencePeakStats(spectrum.mzs, spectrum.intensities)
        handle.write(f"S\t{scan_id}\t{scan_id}\n")
        handle.write(f"I\tNumberOfPeaks\t{count}\n")
        handle.write(f"I\tRetTime\t{spectrum.rt_seconds:.6f}\n")
        handle.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
        handle.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
        handle.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
        if not header_only:
            CFunctionSpectrumExport.writePeakLines(handle, spectrum.mzs, spectrum.intensities, mz_decimals, intensity_decimals)

    @staticmethod
    def __soldierWriteMS2(
        handle,
        spectrum,
        previous_ms1_scan: int,
        width: int,
        header_only: bool,
        mz_decimals: int,
        intensity_decimals: int,
    ) -> None:

        # 将一张 MS2 实验谱写入 .ms2 文件。
        scan_id = str(spectrum.scan).zfill(width)
        precursor_mz = spectrum.precursor_mz
        precursor_text = format(precursor_mz, f'.{mz_decimals}f') if precursor_mz is not None else ''
        center_text = format(spectrum.isolation_center, f'.{mz_decimals}f') if spectrum.isolation_center is not None else ''
        precursor_scan = spectrum.precursor_scan if spectrum.precursor_scan is not None else previous_ms1_scan
        precursor_mh = ""
        if precursor_mz is not None and spectrum.charge > 0:
            precursor_mh = f"{precursor_mz * spectrum.charge - (spectrum.charge - 1) * MASS_PROTON:.7f}"
        count, bpi, bpm, tic = CFunctionSpectrumExport.sequencePeakStats(spectrum.mzs, spectrum.intensities)
        handle.write(f"S\t{scan_id}\t{scan_id}\t{precursor_text}\n")
        handle.write(f"I\tNumberOfPeaks\t{count}\n")
        handle.write(f"I\tRetTime\t{spectrum.rt_seconds:.6f}\n")
        handle.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
        handle.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
        handle.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
        handle.write(f"I\tPrecursorScan\t{precursor_scan}\n")
        handle.write(f"I\tActivationCenter\t{center_text}\n")
        handle.write(f"I\tIsolationWidth\t{format(spectrum.isolation_width, f'.{mz_decimals}f') if spectrum.isolation_width is not None else ''}\n")
        handle.write(f"Z\t{spectrum.charge}\t{precursor_mh}\n")
        if not header_only:
            CFunctionSpectrumExport.writePeakLines(handle, spectrum.mzs, spectrum.intensities, mz_decimals, intensity_decimals)


class CFunctionMzmlWorker:

    @staticmethod
    def run(
        mzml_path: str,
        tmp_dir: str,
        stem: str,
        width: int,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int]]]],
        header_only: bool,
    ) -> List[Tuple[int, str, str, int, int]]:

        # 执行mzML 并行工作进程。
        return CFunctionSpectrumExportMzml._CFunctionSpectrumExportMzml__soldierExportMzMLMSWorker(
            mzml_path,
            tmp_dir,
            stem,
            width,
            mz_decimals,
            intensity_decimals,
            jobs,
            header_only,
        )


class CFunctionSpectrumExportMzml:

    @staticmethod
    def exportMzMLMS(
        data: CFunctionMzmlReader,
        out_dir: str,
        workers: int = 0,
        mz_decimals: int = 5,
        intensity_decimals: int = 1,
        header_only: bool = False,
        export_chunk_size: int = 1000,
    ) -> Tuple[Path, Path, int, int]:

        # 将 mzML 中的实验谱导出为 MS1/MS2 文件。
        workers = CFunctionSpectrumExport.resolveWorkerCount(workers)
        if workers <= 1:
            return CFunctionSpectrumExportMzml.__captainExportMzMLMSSingle(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
        # 没有可靠的谱图偏移索引时，无法把 mzML 安全地切给多个工作进程。
        if not CFunctionSpectrumExportMzml.__soldierBuildMzMLParallelPlan(data):
            logGetWarning("<TaskExportMzml> mzML has no usable spectrum index; using streaming export with one worker.")
            return CFunctionSpectrumExportMzml.__captainExportMzMLMSSingle(data, out_dir, mz_decimals, intensity_decimals, header_only=header_only)
        return CFunctionSpectrumExportMzml.__captainExportMzMLMSParallel(
            data,
            out_dir,
            workers,
            mz_decimals,
            intensity_decimals,
            header_only=header_only,
            export_chunk_size=export_chunk_size,
        )

    @staticmethod
    def __soldierWriteMzMLExportHeaders(data: CFunctionMzmlReader, handles: Sequence[object]) -> None:

        # 写入mzML导出headers。
        try:
            creation_date = datetime.fromtimestamp(data.path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except OSError:
            creation_date = ""
        for handle in handles:
            handle.write(f"H\tCreationDate\t{creation_date}\n")
            handle.write("H\tExtractor\tApuExport\n")
            handle.write(f"H\tSource file\t{data.path.name}\n")
            handle.write("H\tComments\t\n")

    @staticmethod
    def __soldierWriteMzMLExportSpectrum(
        width: int,
        ms1,
        ms2,
        spectrum: CDataMzmlSpectrum,
        last_ms1_scan: int,
        header_only: bool,
        mz_decimals: int,
        intensity_decimals: int,
    ) -> Tuple[int, int, int]:

        # 写入mzML导出谱图。
        if spectrum.ms_level not in (1, 2):
            return 0, 0, last_ms1_scan
        count, calc_bpi, calc_bpm, calc_tic = CFunctionSpectrumExport.sequencePeakStats(spectrum.mzs, spectrum.intensities)
        bpi = spectrum.base_peak_intensity if spectrum.base_peak_intensity is not None else calc_bpi
        bpm = spectrum.base_peak_mz if spectrum.base_peak_mz is not None else calc_bpm
        tic = spectrum.total_ion_current if spectrum.total_ion_current is not None else calc_tic
        scan = spectrum.scan_number
        scan_id = str(spectrum.scan_number).zfill(width)
        native_id = spectrum.spectrum_id
        if spectrum.ms_level == 1:
            ms1.write(f"S\t{scan_id}\t{scan_id}\n")
            ms1.write(f"I\tNativeID\t{native_id}\n")
            ms1.write(f"I\tNumberOfPeaks\t{count}\n")
            ms1.write(f"I\tRetTime\t{spectrum.rt_seconds:.6f}\n")
            ms1.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
            ms1.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
            ms1.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
            ms1.write(f"I\tIonInjectionTime\t{format(spectrum.ion_injection_time_milliseconds, f'.{6}f') if spectrum.ion_injection_time_milliseconds is not None else ''}\n")
            ms1.write(f"I\tInstrumentType\t{spectrum.scan_filter}\n")
            if not header_only:
                CFunctionSpectrumExport.writePeakLines(ms1, spectrum.mzs, spectrum.intensities, mz_decimals, intensity_decimals)
            return 1, 0, scan

        precursor_mz = spectrum.precursor_mz
        precursor_text = format(precursor_mz, f'.{mz_decimals}f') if precursor_mz is not None else ''
        precursor_scan = spectrum.precursor_scan or last_ms1_scan
        charge = spectrum.charge
        precursor_mh = ""
        if precursor_mz and charge:
            precursor_mh = f"{precursor_mz * charge - (charge - 1) * MASS_PROTON:.7f}"
        ms2.write(f"S\t{scan_id}\t{scan_id}\t{precursor_text}\n")
        ms2.write(f"I\tNativeID\t{native_id}\n")
        ms2.write(f"I\tNumberOfPeaks\t{count}\n")
        ms2.write(f"I\tRetTime\t{spectrum.rt_seconds:.6f}\n")
        ms2.write(f"I\tBPI\t{format(bpi, f'.{intensity_decimals}f') if bpi is not None else ''}\n")
        ms2.write(f"I\tBPM\t{format(bpm, f'.{mz_decimals}f') if bpm is not None else ''}\n")
        ms2.write(f"I\tTIC\t{format(tic, f'.{intensity_decimals}f') if tic is not None else ''}\n")
        ms2.write(f"I\tIonInjectionTime\t{format(spectrum.ion_injection_time_milliseconds, f'.{6}f') if spectrum.ion_injection_time_milliseconds is not None else ''}\n")
        ms2.write(f"I\tActivationType\t{spectrum.activation_type}\n")
        ms2.write(f"I\tInstrumentType\t{spectrum.scan_filter}\n")
        ms2.write(f"I\tPrecursorScan\t{precursor_scan}\n")
        ms2.write(f"I\tActivationCenter\t{precursor_text}\n")
        ms2.write(f"I\tIsolationWidth\t{format(spectrum.isolation_width, f'.{mz_decimals}f') if spectrum.isolation_width is not None else ''}\n")
        ms2.write("I\tMonoisotopicMz\t\n")
        ms2.write(f"Z\t{charge}\t{precursor_mh}\n")
        if not header_only:
            CFunctionSpectrumExport.writePeakLines(ms2, spectrum.mzs, spectrum.intensities, mz_decimals, intensity_decimals)
        return 0, 1, last_ms1_scan

    @staticmethod
    def __captainExportMzMLMSSingle(data: CFunctionMzmlReader, out_dir: str, mz_decimals: int, intensity_decimals: int, header_only: bool = False) -> Tuple[Path, Path, int, int]:

        # 协调导出mzMLmssingle相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        n_ms1 = 0
        n_ms2 = 0
        last_ms1_scan = 0
        with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
            CFunctionSpectrumExportMzml.__soldierWriteMzMLExportHeaders(data, (ms1, ms2))
            for index, spectrum in enumerate(data.iterSpectra(), start=1):
                if index == 1 or index % 1000 == 0 or index == data.spectrum_count:
                    logProgress("mzML MS1/MS2", index, data.spectrum_count, final=(index == data.spectrum_count))
                add_ms1, add_ms2, last_ms1_scan = CFunctionSpectrumExportMzml.__soldierWriteMzMLExportSpectrum(data.width, ms1, ms2, spectrum, last_ms1_scan, header_only, mz_decimals, intensity_decimals)
                n_ms1 += add_ms1
                n_ms2 += add_ms2
        return ms1_path, ms2_path, n_ms1, n_ms2

    @staticmethod
    def __soldierReadMzMLSpectrumAt(handle, start_offset: int, end_offset: int, index: int) -> CDataMzmlSpectrum:

        # 读取mzML谱图at。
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
        return CFunctionMzmlReader.parseSpectrum(index, element, decode_arrays=True)

    @staticmethod
    def __soldierBuildMzMLParallelPlan(data: CFunctionMzmlReader) -> List[Tuple[int, int, int, int]]:

        # 构建mzML并行导出计划。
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

    @staticmethod
    def __soldierExportMzMLMSWorker(
        mzml_path: str,
        tmp_dir: str,
        stem: str,
        width: int,
        mz_decimals: int,
        intensity_decimals: int,
        jobs: List[Tuple[int, List[Tuple[int, int, int, int]]]],
        header_only: bool,
    ) -> List[Tuple[int, str, str, int, int]]:

        # 在工作进程中将 mzML 分片导出为 MS1/MS2。
        part_dir = Path(tmp_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        results: List[Tuple[int, str, str, int, int]] = []
        with open(mzml_path, "rb") as source:
            for chunk_id, chunk in jobs:
                part_ms1 = part_dir / f"{chunk_id:04d}.ms1.part"
                part_ms2 = part_dir / f"{chunk_id:04d}.ms2.part"
                n_ms1 = 0
                n_ms2 = 0
                with part_ms1.open("w", encoding="utf-8", newline="\n") as ms1, part_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
                    for index, last_ms1_scan, start_offset, end_offset in chunk:
                        spectrum = CFunctionSpectrumExportMzml.__soldierReadMzMLSpectrumAt(source, start_offset, end_offset, index)
                        add_ms1, add_ms2, _ = CFunctionSpectrumExportMzml.__soldierWriteMzMLExportSpectrum(
                            width, ms1, ms2, spectrum, last_ms1_scan, header_only,
                            mz_decimals, intensity_decimals,
                        )
                        n_ms1 += add_ms1
                        n_ms2 += add_ms2
                results.append((chunk_id, str(part_ms1), str(part_ms2), n_ms1, n_ms2))
        return results

    @staticmethod
    def __captainExportMzMLMSParallel(
        data: CFunctionMzmlReader,
        out_dir: str,
        workers: int,
        mz_decimals: int,
        intensity_decimals: int,
        header_only: bool = False,
        export_chunk_size: int = 1000,
    ) -> Tuple[Path, Path, int, int]:

        # 协调导出mzMLmsparallel相关流程。
        out = Path(out_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        stem = data.path.stem
        ms1_path = out / f"{stem}{IO_SUFFIX_MS1}"
        ms2_path = out / f"{stem}{IO_SUFFIX_MS2}"
        plan = CFunctionSpectrumExportMzml.__soldierBuildMzMLParallelPlan(data)
        chunks = CFunctionSpectrumExport.chunkItemsBySize(plan, export_chunk_size)
        if not chunks:
            with ms1_path.open("w", encoding="utf-8", newline="\n") as ms1, ms2_path.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionSpectrumExportMzml.__soldierWriteMzMLExportHeaders(data, (ms1, ms2))
            return ms1_path, ms2_path, 0, 0

        worker_count = max(1, min(CFunctionSpectrumExport.resolveWorkerCount(workers), len(chunks)))
        if worker_count <= 1:
            return CFunctionSpectrumExportMzml.__captainExportMzMLMSSingle(
                data,
                out_dir,
                mz_decimals,
                intensity_decimals,
                header_only=header_only,
            )
        assignments = CFunctionSpectrumExport.assignChunksToWorkers(chunks, worker_count)
        logToUser(f"Planned {len(plan)} spectra in {len(chunks)} chunks across {worker_count} workers.")
        tmp_dir = toolCreateTemporaryDir("apu_mzml_ms_", data.dp.myRUN.path_runtime or None)
        try:
            results: List[Tuple[int, str, str, int, int]] = []
            with ProcessPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(
                        CFunctionMzmlWorker.run,
                        str(data.path),
                        str(tmp_dir),
                        stem,
                        data.width,
                        mz_decimals,
                        intensity_decimals,
                        jobs,
                        header_only,
                    )
                    for jobs in assignments
                ]
                for future in as_completed(futures):
                    results.extend(future.result())
                    done = len(results)
                    logProgress("mzML MS1/MS2", done, len(chunks), final=(done == len(chunks)))

            results.sort(key=lambda item: item[0])
            n_ms1 = sum(item[3] for item in results)
            n_ms2 = sum(item[4] for item in results)
            tmp_ms1 = tmp_dir / f"{stem}{IO_SUFFIX_MS1}"
            tmp_ms2 = tmp_dir / f"{stem}{IO_SUFFIX_MS2}"
            with tmp_ms1.open("w", encoding="utf-8", newline="\n") as ms1, tmp_ms2.open("w", encoding="utf-8", newline="\n") as ms2:
                CFunctionSpectrumExportMzml.__soldierWriteMzMLExportHeaders(data, (ms1, ms2))
                for _, part_ms1, part_ms2, _, _ in results:
                    toolAppendTextFile(ms1, part_ms1)
                    toolAppendTextFile(ms2, part_ms2)
            CFunctionSpectrumExport.publishFile(tmp_ms1, ms1_path)
            CFunctionSpectrumExport.publishFile(tmp_ms2, ms2_path)
            return ms1_path, ms2_path, n_ms1, n_ms2
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
