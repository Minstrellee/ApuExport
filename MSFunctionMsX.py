
from __future__ import annotations

import hashlib
import math
import os
import struct
import sys
import tempfile
import uuid
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import numpy as np
import zstandard
from MSData import CDataMsXSpectrum, CDataPack
from MSLogging import logProgress, logToUser
from MSSystem import (ENV_STORAGE_KEY, ENV_STORAGE_KEY_FILE,
                       IO_FILENAME_STORAGE_KEY, IO_SUFFIX_MS_X,
                       MS_X_BYTES_MAGIC, MS_X_FORMAT_VERSION,
                       MS_X_TARGET_PLAINTEXT_BYTES, MS_X_V5_MAGIC_FOOTER,
                       MS_X_V5_PAYLOAD_BLOCK, MS_X_V5_PAYLOAD_FOOTER,
                       MS_X_V5_READER_CACHE_BYTES, MS_X_V5_UINT32_MISSING,
                       PATH_DIR_LIB)
from MSTool import toolFindVendorLibDirs, toolGetProgramDir, toolGetSharedDirs
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


class CFunctionMsXV5:
    RECORD = struct.Struct("<dIIIIIIiIffHHhB9x")
    BLOCK_HEADER = struct.Struct("<IIBxH")
    HEADER = struct.Struct("<8sHH16sQ")
    TRAILER = struct.Struct("<QQ")
    FOOTER_HEAD = struct.Struct("<4sIII")
    BLOCK_ENTRY = struct.Struct("<QQI")
    INDEX_ENTRY = struct.Struct("<IIIB3xdfffiiI")

    @staticmethod
    def createFile(master_key: bytes) -> Tuple[bytes, bytes]:

        # 创建文件。
        file_id = uuid.uuid4().bytes
        return file_id, CFunctionMsXV5.__soldierFileKey(master_key, file_id)

    @staticmethod
    def writeHeader(handle, file_id: bytes, footer_offset: int = 0) -> None:

        # 写入文件头。
        handle.write(CFunctionMsXV5.HEADER.pack(
            MS_X_BYTES_MAGIC, MS_X_FORMAT_VERSION, 0, file_id, int(footer_offset)
        ))

    @staticmethod
    def buildPart(
        path_part: Path,
        spectra: Iterable[CDataMsXSpectrum],
        context_start: int,
        target_plaintext_bytes: int = MS_X_TARGET_PLAINTEXT_BYTES,
    ) -> Dict[str, Any]:

        # 把实验谱写成压缩但未加密的分片数据块。
        # 工作进程只压缩分片；父进程按最终块编号加密，保证索引与密文顺序一致。
        contexts: List[Optional[Dict[str, Any]]] = []
        blocks = []
        entries: List[Tuple[int, int, int, int, float, float, float, float, int, int, int]] = []
        buffer = []
        buffer_bytes = CFunctionMsXV5.BLOCK_HEADER.size
        buffer_peaks = 0
        buffer_u64 = False
        path_part = Path(path_part)
        path_writing = path_part.with_suffix(path_part.suffix + ".writing")
        try:
            with path_writing.open("wb") as handle:
                for spectrum in spectra:
                    context = getattr(spectrum, 'vendor_context', None)
                    contexts.append(context if context is None or isinstance(context, dict) else {
                        "vendor": context.vendor,
                        "native_spectrum_id": context.native_spectrum_id,
                        "coordinates": context.coordinates,
                    })
                    context_id = 0 if context is None else int(context_start) + len(contexts)
                    spectrum_u64 = any(round(value * 10) > 0xFFFFFFFF for value in spectrum.intensities)
                    estimated = CFunctionMsXV5.RECORD.size + len(spectrum.mzs) * (12 if buffer_u64 or spectrum_u64 else 8)
                    if spectrum_u64 and not buffer_u64:
                        estimated += buffer_peaks * 4
                    if buffer and buffer_bytes + estimated > int(target_plaintext_bytes):
                        local_block = len(blocks)
                        payload = CFunctionMsXV5.__soldierBlockPayload(buffer, local_block, entries)
                        compressed = zstandard.ZstdCompressor(level=3).compress(payload)
                        offset = handle.tell()
                        handle.write(compressed)
                        blocks.append((offset, len(compressed), len(buffer)))
                        buffer, buffer_bytes = [], CFunctionMsXV5.BLOCK_HEADER.size
                        buffer_peaks, buffer_u64 = 0, False
                        estimated = CFunctionMsXV5.RECORD.size + len(spectrum.mzs) * (12 if spectrum_u64 else 8)
                    buffer.append((spectrum, context_id))
                    buffer_bytes += estimated
                    buffer_peaks += len(spectrum.mzs)
                    buffer_u64 = buffer_u64 or spectrum_u64
                if buffer:
                    local_block = len(blocks)
                    payload = CFunctionMsXV5.__soldierBlockPayload(buffer, local_block, entries)
                    compressed = zstandard.ZstdCompressor(level=3).compress(payload)
                    offset = handle.tell()
                    handle.write(compressed)
                    blocks.append((offset, len(compressed), len(buffer)))
            os.replace(path_writing, path_part)
        except Exception:
            path_writing.unlink(missing_ok=True)
            raise
        return {
            "pathPart": str(path_part),
            "blocks": blocks,
            "entries": entries,
            "contexts": contexts,
        }

    @staticmethod
    def writeCompressedBlock(handle, key: bytes, file_id: bytes, block_id: int, compressed: bytes) -> int:

        # 写入压缩数据块。
        encrypted = CFunctionMsXV5.__soldierEncryptCompressed(
            key, file_id, MS_X_V5_PAYLOAD_BLOCK, int(block_id), compressed
        )
        handle.write(encrypted)
        return len(encrypted)

    @staticmethod
    def finishFile(handle, key: bytes, file_id: bytes, metadata, blocks, entries, contexts) -> None:

        # 处理完成文件。
        footer_offset = handle.tell()
        footer_plain = CFunctionMsXV5.__soldierFooter(metadata, blocks, entries, contexts)
        encrypted = CFunctionMsXV5.__soldierEncrypt(
            key, file_id, MS_X_V5_PAYLOAD_FOOTER, footer_offset, footer_plain
        )
        handle.write(encrypted)
        handle.write(CFunctionMsXV5.TRAILER.pack(len(encrypted), footer_offset))
        handle.seek(0)
        handle.write(CFunctionMsXV5.HEADER.pack(
            MS_X_BYTES_MAGIC, MS_X_FORMAT_VERSION, 0, file_id, footer_offset
        ))

    @staticmethod
    def build(path_output: Path, metadata: Dict[str, Any], spectra: Iterable[CDataMsXSpectrum], master_key: bytes) -> Path:

        # 将实验谱及元数据写入 .ms.x v5 文件。
        path_output.parent.mkdir(parents=True, exist_ok=True)
        path_temp = path_output.with_name(path_output.name + ".writing")
        file_id, key = CFunctionMsXV5.createFile(master_key)
        blocks: List[Tuple[int, int, int]] = []
        entries: List[Tuple[int, int, int, int, float, float, float, float, int, int, int]] = []
        contexts: List[Dict[str, Any]] = []
        context_ids: Dict[bytes, int] = {}
        buffer: List[Tuple[CDataMsXSpectrum, int]] = []
        buffer_bytes = CFunctionMsXV5.BLOCK_HEADER.size
        buffer_peaks = 0
        buffer_u64 = False
        block_id = 0
        try:
            with path_temp.open("wb") as handle:
                CFunctionMsXV5.writeHeader(handle, file_id)
                for spectrum in spectra:
                    context_id = CFunctionMsXV5.__soldierContextID(spectrum, contexts, context_ids)
                    spectrum_u64 = any(round(value * 10) > 0xFFFFFFFF for value in spectrum.intensities)
                    estimated = CFunctionMsXV5.RECORD.size + len(spectrum.mzs) * (12 if buffer_u64 or spectrum_u64 else 8)
                    if spectrum_u64 and not buffer_u64:
                        estimated += buffer_peaks * 4
                    if buffer and buffer_bytes + estimated > MS_X_TARGET_PLAINTEXT_BYTES:
                        CFunctionMsXV5.__captainWriteBlock(handle, key, file_id, block_id, buffer, blocks, entries)
                        block_id += 1
                        buffer, buffer_bytes = [], CFunctionMsXV5.BLOCK_HEADER.size
                        buffer_peaks, buffer_u64 = 0, False
                        estimated = CFunctionMsXV5.RECORD.size + len(spectrum.mzs) * (12 if spectrum_u64 else 8)
                    buffer.append((spectrum, context_id))
                    buffer_bytes += estimated
                    buffer_peaks += len(spectrum.mzs)
                    buffer_u64 = buffer_u64 or spectrum_u64
                if buffer:
                    CFunctionMsXV5.__captainWriteBlock(handle, key, file_id, block_id, buffer, blocks, entries)
                CFunctionMsXV5.finishFile(handle, key, file_id, metadata, blocks, entries, contexts)
            os.replace(path_temp, path_output)
        except Exception:
            if path_temp.exists():
                path_temp.unlink()
            raise
        return path_output

    @staticmethod
    def __captainWriteBlock(handle, key, file_id, block_id, spectra, blocks, entries) -> None:

        # 协调写入数据块相关流程。
        offset = handle.tell()
        payload = CFunctionMsXV5.__soldierBlockPayload(spectra, block_id, entries)
        encrypted = CFunctionMsXV5.__soldierEncrypt(key, file_id, MS_X_V5_PAYLOAD_BLOCK, block_id, payload)
        handle.write(encrypted)
        blocks.append((offset, len(encrypted), len(spectra)))

    @staticmethod
    def __soldierBlockPayload(spectra, block_id, entries) -> bytes:

        # 处理数据块配置内容。
        peak_count = sum(len(spectrum.mzs) for spectrum, _ in spectra)
        use_u64 = any(
            round(intensity * 10) > 0xFFFFFFFF
            for spectrum, _ in spectra
            for intensity in spectrum.intensities
        )
        mz_values = array('I')
        intensity_values = array('Q' if use_u64 else 'I')
        records = bytearray()
        for spectrum_index, (spectrum_exp, context_id) in enumerate(spectra):
            if len(spectrum_exp.mzs) != len(spectrum_exp.intensities):
                raise ValueError(
                    f"MSX spectrum {spectrum_exp.scan} has {len(spectrum_exp.mzs)} m/z values "
                    f"but {len(spectrum_exp.intensities)} intensity values"
                )
            peak_start_index = len(mz_values)
            if all(spectrum_exp.mzs[i - 1] <= spectrum_exp.mzs[i] for i in range(1, len(spectrum_exp.mzs))):
                mz_values.extend(round(mz * 100000) for mz in spectrum_exp.mzs)
                intensity_values.extend(round(intensity * 10) for intensity in spectrum_exp.intensities)
            else:
                peaks_exp = sorted(zip(spectrum_exp.mzs, spectrum_exp.intensities), key=lambda pair: pair[0])
                mz_values.extend(round(mz * 100000) for mz, _ in peaks_exp)
                intensity_values.extend(round(intensity * 10) for _, intensity in peaks_exp)
            records.extend(CFunctionMsXV5.RECORD.pack(
                float(spectrum_exp.rt_seconds),
                int(spectrum_exp.scan),
                peak_start_index,
                len(spectrum_exp.mzs),
                (MS_X_V5_UINT32_MISSING if spectrum_exp.precursor_mz is None else int(round(float(spectrum_exp.precursor_mz) * 100000))),
                (MS_X_V5_UINT32_MISSING if spectrum_exp.isolation_center is None else int(round(float(spectrum_exp.isolation_center) * 100000))),
                (MS_X_V5_UINT32_MISSING if spectrum_exp.isolation_width is None else int(round(float(spectrum_exp.isolation_width) * 100000))),
                int(spectrum_exp.precursor_scan) if spectrum_exp.precursor_scan is not None else -1,
                context_id,
                float(spectrum_exp.nce) if spectrum_exp.nce is not None else math.nan,
                float(spectrum_exp.ion_injection_time) if spectrum_exp.ion_injection_time is not None else math.nan,
                0, 0, int(spectrum_exp.charge or 0), int(spectrum_exp.ms_level),
            ))
            entries.append((
                int(spectrum_exp.scan), block_id, spectrum_index, int(spectrum_exp.ms_level),
                float(spectrum_exp.rt_seconds),
                float(spectrum_exp.precursor_mz) if spectrum_exp.precursor_mz is not None else math.nan,
                float(spectrum_exp.isolation_center) if spectrum_exp.isolation_center is not None else math.nan,
                float(spectrum_exp.isolation_width) if spectrum_exp.isolation_width is not None else math.nan,
                int(getattr(spectrum_exp, "cycle", getattr(spectrum_exp, "q_cycle", -1))),
                int(spectrum_exp.q_experiment), context_id,
            ))
        payload = bytearray(CFunctionMsXV5.BLOCK_HEADER.pack(len(spectra), peak_count, 8 if use_u64 else 4, CFunctionMsXV5.RECORD.size))
        payload.extend(records)
        if sys.byteorder != 'little':
            mz_values.byteswap()
            intensity_values.byteswap()
        payload.extend(mz_values.tobytes())
        payload.extend(intensity_values.tobytes())
        return bytes(payload)

    @staticmethod
    def __soldierFooter(metadata, blocks, entries, contexts) -> bytes:

        # 处理文件尾。
        result = bytearray(CFunctionMsXV5.FOOTER_HEAD.pack(MS_X_V5_MAGIC_FOOTER, len(blocks), len(entries), len(contexts)))
        result.extend(CFunctionMsXV5.__soldierValue(metadata))
        for context in contexts:
            result.extend(CFunctionMsXV5.__soldierValue(context))
        for offset, length, count in blocks:
            result.extend(CFunctionMsXV5.BLOCK_ENTRY.pack(offset, length, count))
        for entry in entries:
            result.extend(CFunctionMsXV5.INDEX_ENTRY.pack(*entry))
        return bytes(result)

    @staticmethod
    def __soldierContextID(item, contexts, context_ids) -> int:

        # 为厂商上下文分配文件内的数字标识。
        context = getattr(item, "vendor_context", None)
        if context is None:
            return 0
        value = context if isinstance(context, dict) else {
            "vendor": context.vendor, "native_spectrum_id": context.native_spectrum_id,
            "coordinates": context.coordinates}
        encoded = CFunctionMsXV5.__soldierValue(value)
        if encoded not in context_ids:
            context_ids[encoded] = len(contexts) + 1
            contexts.append(value)
        return context_ids[encoded]

    @staticmethod
    def __soldierFileKey(master_key: bytes, file_id: bytes) -> bytes:

        # 处理文件密钥。
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=file_id, info=b"APUXMSX1/v5 file key").derive(master_key)

    @staticmethod
    def __soldierEncrypt(key: bytes, file_id: bytes, kind: int, identifier: int, value: bytes) -> bytes:

        # 加密.ms.x v5 文件。
        compressed = zstandard.ZstdCompressor(level=3).compress(value)
        return CFunctionMsXV5.__soldierEncryptCompressed(key, file_id, kind, identifier, compressed)

    @staticmethod
    def __soldierEncryptCompressed(key: bytes, file_id: bytes, kind: int, identifier: int, compressed: bytes) -> bytes:

        # 加密压缩。
        nonce = struct.pack("<IQ", kind, identifier)
        aad = MS_X_BYTES_MAGIC + struct.pack("<H", MS_X_FORMAT_VERSION) + file_id + struct.pack("<IQ", kind, identifier)
        return AESGCM(key).encrypt(nonce, compressed, aad)

    @staticmethod
    def __soldierValue(value: Any) -> bytes:

        # 处理数值。
        if value is None:
            return b"N"
        if isinstance(value, bool):
            return b"B" + bytes([value])
        if isinstance(value, int):
            return b"I" + struct.pack("<q", value)
        if isinstance(value, float):
            return b"F" + struct.pack("<d", value)
        if isinstance(value, str):
            text_bytes = value.encode("utf-8")
            return b"S" + struct.pack("<I", len(text_bytes)) + text_bytes
        if isinstance(value, list):
            encoded_items = (CFunctionMsXV5.__soldierValue(item) for item in value)
            return b"L" + struct.pack("<I", len(value)) + b"".join(encoded_items)
        if isinstance(value, dict):
            encoded_pairs = [
                CFunctionMsXV5.__soldierValue(str(key)) + CFunctionMsXV5.__soldierValue(item)
                for key, item in sorted(value.items())
            ]
            return b"D" + struct.pack("<I", len(encoded_pairs)) + b"".join(encoded_pairs)
        raise TypeError(type(value).__name__)


class CFunctionMsXV5Reader:
    header = struct.Struct("<8sHH16sQ")
    trailer = struct.Struct("<QQ")
    footer_head = struct.Struct("<4sIII")
    block_header = struct.Struct("<IIBxH")
    block_entry = struct.Struct("<QQI")
    index_entry = struct.Struct("<IIIB3xdfffiiI")
    record = CFunctionMsXV5.RECORD

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def __getattr__(self, name):

        return getattr(self.dp.myMSX, name)

    @property
    def path(self) -> Path:

        return Path(self.dp.myRUN.path_input)

    def open(self, path, lib_dir="", capacity=8, cache_bytes=MS_X_V5_READER_CACHE_BYTES):

        data = self.dp.myMSX
        self.dp.myRUN.path_input = Path(path).expanduser().resolve()
        data.capacity = capacity
        data.cache_limit = max(1, cache_bytes)
        data.cache_bytes = 0
        data.blocks = OrderedDict()
        data.handle = self.path.open("rb")
        try:
            self.__captainOpen(lib_dir)
        except BaseException:
            self.close()
            raise

    def __enter__(self):

        # 处理进入。
        return self

    def __exit__(self, *_):

        # 处理退出。
        self.close()

    def close(self):

        # 关闭.ms.x v5 读取器。
        if getattr(self, "handle", None):
            self.handle.close()
        self.blocks.clear()
        self.dp.myMSX.cache_bytes = 0

    def metadata(self):

        # 处理元数据。
        return self.metadata_value

    @property
    def spectrum_count(self):
        return len(self.entries)

    def iterSpectra(self):
        return self.readSequential()

    def readSequential(self):

        # 按文件顺序逐张读取实验谱。
        for entry_id in range(len(self.entries)):
            yield self.readEntry(entry_id)

    def readEntry(self, entry_id):
        entry = self.entries[entry_id]
        record, mzs, intensities = self.__captainBlock(entry[1], entry[2])
        return CDataMsXSpectrum(
            scan=int(record["scan"]),
            ms_level=int(record["ms_level"]),
            rt_seconds=float(record["rt"]),
            precursor_mz=record["precursor_mz"],
            mzs=mzs.tolist(),
            intensities=intensities.tolist(),
            isolation_center=record["isolation_center"],
            isolation_width=record["isolation_width"],
            precursor_scan=record["precursor_scan"],
            charge=int(record["charge"]),
            cycle=int(entry[8]),
            q_experiment=int(entry[9]),
            nce=record["nce"],
            ion_injection_time=record["ion_injection_time"],
            vendor_context=record["vendor_context"],
        )

    def readRange(self, start, end, ms_level=2, precursor_mz=None, q_half_window_da=None):

        # 读取范围。
        selected_entries = list(enumerate(self.__soldierEntries(
            start, end, ms_level, precursor_mz, q_half_window_da,
        )))
        spectra_by_position = {}
        for position, entry_id in sorted(selected_entries, key=lambda pair: self.entries[pair[1]][1]):
            entry = self.entries[entry_id]
            spectrum_exp, mz_values_exp, intensity_values_exp = self.__captainBlock(entry[1], entry[2])
            spectrum_exp["mzs"] = mz_values_exp
            spectrum_exp["intensities"] = intensity_values_exp
            spectrum_exp["cycle"] = entry[8]
            spectrum_exp["q_experiment"] = entry[9]
            spectra_by_position[position] = spectrum_exp
        return [spectra_by_position[index] for index in sorted(spectra_by_position)]

    def readRanges(self, queries, ms_level=2, q_half_window_da=None):

        # 按多个保留时间和前体 m/z 范围查找实验谱。
        """Resolve several RT/Q1 queries while decoding every shared block once.

        Queries are ``(start_rt, end_rt, precursor_mz)`` tuples.  Returned
        spectra preserve the same RT order and values as independent
        ``readRange`` calls. Peak slices are converted out of the compact
        integer cache so a bounded candidate batch does not pin every source
        block in memory.
        """
        entry_ids_by_query = []
        unique_entry_ids = set()
        for start, end, precursor_mz in queries:
            entry_ids = self.__soldierEntries(
                start, end, ms_level, precursor_mz, q_half_window_da,
            )
            unique_entry_ids.update(entry_ids)
            entry_ids_by_query.append(entry_ids)

        spectra_by_entry_id = {}
        for entry_id in sorted(unique_entry_ids, key=lambda item: self.entries[item][1]):
            entry = self.entries[entry_id]
            spectrum_exp, mz_values_exp, intensity_values_exp = self.__captainBlock(entry[1], entry[2])
            spectrum_exp["mzs"] = mz_values_exp
            spectrum_exp["intensities"] = intensity_values_exp
            spectrum_exp["cycle"] = entry[8]
            spectrum_exp["q_experiment"] = entry[9]
            spectra_by_entry_id[entry_id] = spectrum_exp
        return [
            [spectra_by_entry_id[entry_id] for entry_id in entry_ids]
            for entry_ids in entry_ids_by_query
        ]

    def __captainOpen(self, lib_dir):

        # 协调打开.ms.x v5 读取器相关流程。
        header_bytes = self.handle.read(self.header.size)
        magic, version, _, self.dp.myMSX.file_id, footer_offset = self.header.unpack(header_bytes)
        if magic != MS_X_BYTES_MAGIC or version != MS_X_FORMAT_VERSION:
            raise ValueError("Expected an MSX v5 file; rebuild the cache")
        master_key = self.__soldierKey(lib_dir)
        self.dp.myMSX.key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=self.file_id,
            info=b"APUXMSX1/v5 file key",
        ).derive(master_key)
        self.handle.seek(-self.trailer.size, 2)
        footer_length, trailer_offset = self.trailer.unpack(self.handle.read(self.trailer.size))
        if footer_offset != trailer_offset:
            raise ValueError("MSX v5 footer offset mismatch")
        self.handle.seek(footer_offset)
        encrypted_footer = self.handle.read(footer_length)
        footer_bytes = self.__soldierDecrypt(encrypted_footer, MS_X_V5_PAYLOAD_FOOTER, footer_offset)
        self.__captainFooter(footer_bytes)

    def __captainFooter(self, footer_bytes):

        magic, block_count, entry_count, context_count = self.footer_head.unpack_from(footer_bytes)
        if magic != MS_X_V5_MAGIC_FOOTER:
            raise ValueError("Invalid MSX v5 footer")
        offset = self.footer_head.size
        self.dp.myMSX.metadata_value, offset = self.__soldierValue(footer_bytes, offset)
        self.dp.myMSX.contexts = [None]
        for _ in range(context_count):
            context, offset = self.__soldierValue(footer_bytes, offset)
            self.contexts.append(context)
        self.dp.myMSX.directory = []
        for _ in range(block_count):
            self.directory.append(self.block_entry.unpack_from(footer_bytes, offset))
            offset += self.block_entry.size
        self.dp.myMSX.entries = []
        for _ in range(entry_count):
            entry = list(self.index_entry.unpack_from(footer_bytes, offset))
            context = self.contexts[entry[10]] if entry[10] < len(self.contexts) else None
            coordinates = context.get("coordinates", {}) if isinstance(context, dict) else {}
            if (isinstance(context, dict) and context.get("vendor") == "Thermo"
                    and coordinates.get("schema") == "thermo_raw_precursors/1"):
                # 索引查询也使用同一原始精度，不能记录恢复后仍按 float32 中心筛选。
                selected = coordinates.get("selected_ion_mz")
                center = coordinates.get("isolation_center_mz")
                entry[5] = math.nan if selected is None else selected
                entry[6] = math.nan if center is None else center
            self.entries.append(tuple(entry))
            offset += self.index_entry.size
        self.dp.myMSX.rt_order = sorted((entry[4], index) for index, entry in enumerate(self.entries))
        self.dp.myMSX.rt_values = [item[0] for item in self.rt_order]
        self.dp.myMSX.rt_entry_ids = np.fromiter((item[1] for item in self.rt_order), dtype=np.int64)
        ordered = [self.entries[index] for index in self.rt_entry_ids]
        self.dp.myMSX.rt_ms_levels = np.fromiter((entry[3] for entry in ordered), dtype=np.uint8)
        self.dp.myMSX.rt_precursor_mzs = np.fromiter((entry[5] for entry in ordered), dtype=np.float64)
        self.dp.myMSX.rt_isolation_centers = np.fromiter((entry[6] for entry in ordered), dtype=np.float64)
        self.dp.myMSX.rt_isolation_widths = np.fromiter((entry[7] for entry in ordered), dtype=np.float64)

    def __soldierEntries(self, start, end, ms_level, precursor_mz, q_half_window_da):

        # 读取.ms.x v5 读取器。
        start_index = bisect_left(self.rt_values, start)
        end_index = bisect_right(self.rt_values, end)
        entry_ids = self.rt_entry_ids[start_index:end_index]
        selected = self.rt_ms_levels[start_index:end_index] == ms_level
        if precursor_mz is not None:
            centers_exp = self.rt_isolation_centers[start_index:end_index]
            widths_da = self.rt_isolation_widths[start_index:end_index]
        # 一个 ZT 离子通常跨约十一个 Q 实验；相邻中心间距为隔离宽度的五分之一。
        # 因此以前体为中心，在两侧各取一个完整隔离宽度即可覆盖该 Q 峰区。
            dynamic_half_window_da = np.where(np.isfinite(widths_da), widths_da, 0.0)
            allowed_half_window_da = (
                dynamic_half_window_da if q_half_window_da is None
                else np.maximum(float(q_half_window_da), dynamic_half_window_da)
            )
            selected &= np.isfinite(centers_exp) & (
                np.abs(centers_exp - precursor_mz) <= allowed_half_window_da + 1e-6
            )
        return entry_ids[selected].tolist()

    def __captainBlock(self, block_id, ordinal):

        if block_id not in self.blocks:
            offset_bytes, length_bytes, _ = self.directory[block_id]
            self.handle.seek(offset_bytes)
            encrypted_block = self.handle.read(length_bytes)
            block_bytes = self.__soldierDecrypt(encrypted_block, MS_X_V5_PAYLOAD_BLOCK, block_id)
            spectrum_count, peak_count, intensity_width, record_bytes = self.block_header.unpack_from(block_bytes)
            if record_bytes != self.record.size:
                raise ValueError("Invalid MSX v5 record size")
            record_start = self.block_header.size
            peak_start = record_start + spectrum_count * record_bytes
            mz_codes = np.frombuffer(block_bytes, dtype="<u4", count=peak_count, offset=peak_start)
            intensity_offset = peak_start + peak_count * 4
            intensity_dtype = "<u8" if intensity_width == 8 else "<u4"
            intensity_codes = np.frombuffer(
                block_bytes, dtype=intensity_dtype, count=peak_count, offset=intensity_offset
            )
        # 缓存紧凑的整数网格；只转换选中的谱图切片，避免转换所触及数据块中的全部峰。
            records = memoryview(block_bytes)[:peak_start]
            self.blocks[block_id] = (records, mz_codes, intensity_codes, len(block_bytes))
            self.dp.myMSX.cache_bytes += len(block_bytes)
        # 保留单个超大数据块，避免每读取一张谱图就重复解码该数据块。
            while len(self.blocks) > 1 and (len(self.blocks) > self.capacity or self.cache_bytes > self.cache_limit):
                _, (_, _, _, old_bytes) = self.blocks.popitem(last=False)
                self.dp.myMSX.cache_bytes -= old_bytes
        self.blocks.move_to_end(block_id)
        record_bytes, mz_codes, intensity_codes, _ = self.blocks[block_id]
        values = self.record.unpack_from(record_bytes, self.block_header.size + ordinal * self.record.size)
        (rt_seconds, scan_number, peak_start_index, peak_count, precursor_mz_code,
         isolation_center_code, isolation_width_code, precursor_scan_number,
         context_id, nce, injection_time, _, _, charge, ms_level) = values
        context = self.contexts[context_id] if context_id < len(self.contexts) else None
        peak_end_index = peak_start_index + peak_count
        mz_values_exp = mz_codes[peak_start_index:peak_end_index].astype(np.float64)
        mz_values_exp /= 100000
        intensity_values_exp = intensity_codes[peak_start_index:peak_end_index].astype(np.float64)
        intensity_values_exp /= 10
        precursor_mz = None if precursor_mz_code == MS_X_V5_UINT32_MISSING else precursor_mz_code / 100000
        isolation_center = None if isolation_center_code == MS_X_V5_UINT32_MISSING else isolation_center_code / 100000
        coordinates = context.get("coordinates", {}) if isinstance(context, dict) else {}
        if (isinstance(context, dict) and context.get("vendor") == "Thermo"
                and coordinates.get("schema") == "thermo_raw_precursors/1"):
            # RAW 原始目标数值在既有上下文中保存为 float64，不从量化记录反推。
            precursor_mz = coordinates.get("selected_ion_mz")
            isolation_center = coordinates.get("isolation_center_mz")
        return {
            "scan": scan_number,
            "ms_level": ms_level,
            "rt": rt_seconds,
            "precursor_mz": precursor_mz,
            "isolation_center": isolation_center,
            "isolation_width": (None if isolation_width_code == MS_X_V5_UINT32_MISSING else isolation_width_code / 100000),
            "precursor_scan": None if precursor_scan_number < 0 else precursor_scan_number,
            "charge": charge,
            "nce": None if math.isnan(nce) else nce,
            "ion_injection_time": None if math.isnan(injection_time) else injection_time,
            "vendor_context": context,
        }, mz_values_exp, intensity_values_exp

    def __soldierDecrypt(self, payload, kind, identifier):

        # 解密.ms.x v5 读取器。
        nonce = struct.pack("<IQ", kind, identifier)
        aad = MS_X_BYTES_MAGIC + struct.pack("<H", MS_X_FORMAT_VERSION) + self.file_id + struct.pack("<IQ", kind, identifier)
        return zstandard.ZstdDecompressor().decompress(AESGCM(self.key).decrypt(nonce, payload, aad))

    @staticmethod
    def __soldierKey(lib_dir):

        # 处理密钥。
        key_bytes = os.environ.get(ENV_STORAGE_KEY, "").encode()
        module_dir = Path(__file__).resolve().parent
        candidate_paths = []
        if os.environ.get(ENV_STORAGE_KEY_FILE):
            candidate_paths.append(Path(os.environ[ENV_STORAGE_KEY_FILE]))
        if lib_dir:
            candidate_paths.append(Path(lib_dir) / IO_FILENAME_STORAGE_KEY)
        candidate_paths.extend([
            module_dir / PATH_DIR_LIB / IO_FILENAME_STORAGE_KEY,
            module_dir.parent / PATH_DIR_LIB / IO_FILENAME_STORAGE_KEY,
        ])
        candidate_paths.extend(path / IO_FILENAME_STORAGE_KEY for path in toolGetSharedDirs(toolGetProgramDir(), PATH_DIR_LIB))
        for key_path in candidate_paths:
            if key_bytes:
                break
            if key_path.is_file():
                key_bytes = key_path.read_bytes()
        if not key_bytes:
            raise FileNotFoundError("Cannot find ApuX storage key")
        return hashlib.sha256(key_bytes).digest()

    @staticmethod
    def __soldierValue(value_bytes, offset):

        # 处理数值。
        tag = chr(value_bytes[offset])
        offset += 1
        if tag == "N":
            return None, offset
        if tag == "B":
            return bool(value_bytes[offset]), offset + 1
        if tag == "I":
            return struct.unpack_from("<q", value_bytes, offset)[0], offset + 8
        if tag == "F":
            return struct.unpack_from("<d", value_bytes, offset)[0], offset + 8
        if tag == "S":
            length_bytes = struct.unpack_from("<I", value_bytes, offset)[0]
            offset += 4
            return value_bytes[offset:offset + length_bytes].decode("utf-8"), offset + length_bytes
        if tag == "L":
            item_count = struct.unpack_from("<I", value_bytes, offset)[0]
            offset += 4
            items = []
            for _ in range(item_count):
                item, offset = CFunctionMsXV5Reader.__soldierValue(value_bytes, offset)
                items.append(item)
            return items, offset
        if tag == "D":
            item_count = struct.unpack_from("<I", value_bytes, offset)[0]
            offset += 4
            mapping = {}
            for _ in range(item_count):
                key, offset = CFunctionMsXV5Reader.__soldierValue(value_bytes, offset)
                value, offset = CFunctionMsXV5Reader.__soldierValue(value_bytes, offset)
                mapping[key] = value
            return mapping, offset
        raise ValueError("Invalid MSX typed value")





class CFunctionMsX:

    @classmethod
    def build(cls, path_output: str | Path, metadata: Dict[str, Any],
              spectra: Iterable[CDataMsXSpectrum]) -> Path:

        # 将实验谱及元数据写入 .ms.x v5 文件。
        path = Path(path_output).expanduser().resolve()
        if not path.name.lower().endswith(IO_SUFFIX_MS_X):
            raise ValueError("ApuX spectrum cache must use the .ms.x extension.")
        value = dict(metadata)
        value["format"] = dict(value.get("format") or {})
        value["format"].update(name="apux_ms_x", version=MS_X_FORMAT_VERSION)
        return CFunctionMsXV5.build(path, value, spectra, cls.__soldierLoadKey(path))

    @staticmethod
    def open(inputDP: CDataPack, input_path: str | Path) -> CFunctionMsXV5Reader:

        # 打开.ms.x 读写器。
        functionReader = CFunctionMsXV5Reader(inputDP)
        functionReader.open(input_path)
        return functionReader


    @classmethod
    def buildParallelParts(cls, path, metadata, jobs, workers, worker_function):

        # 子进程完成顺序不固定，合并时必须回到输入分片顺序。
        # 并行生成分片，再按输入顺序合并为 .ms.x 文件。
        path.parent.mkdir(parents=True, exist_ok=True)
        output = path.with_name(path.name + ".writing")
        output.unlink(missing_ok=True)
        file_id, key = CFunctionMsXV5.createFile(cls.__soldierLoadKey(path))
        completed = 0
        context_start = 0
        try:
            with tempfile.TemporaryDirectory(prefix="apux_msx_parts_", dir=path.parent) as part_dir:
                arguments = []
                for index, (job, size) in enumerate(jobs):
                    arguments.append((*job, str(Path(part_dir) / f"{index:06d}.part"), context_start))
                    context_start += int(size)
                results = [None] * len(arguments)
                worker_count = max(1, min(int(workers), len(arguments)))
                assignments = [[] for _ in range(worker_count)]
                for index, argument in enumerate(arguments):
                    assignments[index % worker_count].append((index, argument))
                logToUser(
                    f"Planned .ms.x build for {context_start} spectra in "
                    f"{len(arguments)} chunks across {worker_count} workers."
                )
                with ProcessPoolExecutor(max_workers=worker_count) as pool:
                    futures = [pool.submit(worker_function, assignment) for assignment in assignments]
                    for future in as_completed(futures):
                        batch_results = future.result()
                        for index, result in batch_results:
                            results[index] = result
                        completed += len(batch_results)
                        logProgress("Build MSX", completed, len(results), final=completed == len(results))
                blocks, entries, contexts = [], [], []
                with output.open("wb") as handle:
                    CFunctionMsXV5.writeHeader(handle, file_id)
                    for result in results:
                        block_base = len(blocks)
                        with Path(result["pathPart"]).open("rb") as part:
                            for offset, length, count in result["blocks"]:
                                part.seek(offset)
                                compressed = part.read(length)
                                if len(compressed) != length:
                                    raise IOError("Incomplete compressed MSX worker block")
                                target_offset = handle.tell()
                                encrypted_length = CFunctionMsXV5.writeCompressedBlock(
                                    handle, key, file_id, len(blocks), compressed)
                                blocks.append((target_offset, encrypted_length, count))
                        for entry in result["entries"]:
                            item = list(entry)
                            item[1] = block_base + int(item[1])
                            entries.append(tuple(item))
                        contexts.extend(result["contexts"])
                    value = dict(metadata)
                    value["format"] = dict(value.get("format") or {})
                    value["format"].update(name="apux_ms_x", version=MS_X_FORMAT_VERSION)
                    CFunctionMsXV5.finishFile(handle, key, file_id, value, blocks, entries, contexts)
                os.replace(output, path)
        except Exception:
            output.unlink(missing_ok=True)
            raise
        return path

    @staticmethod
    def defaultPath(path_input: str | Path) -> Path:

        # 根据输入文件名生成默认的 .ms.x 输出路径。
        source = Path(path_input).expanduser().resolve()
        stem = source.name[:-2] if source.is_dir() and source.name.lower().endswith(".d") else source.stem
        return source.parent / f"{stem}{IO_SUFFIX_MS_X}"




    @staticmethod
    def __soldierLoadKey(target: Path) -> bytes:

        # 从配置的密钥来源加载 .ms.x 加密密钥。
        raw = os.environ.get(ENV_STORAGE_KEY, "").encode("utf-8")
        if not raw:
            explicit = os.environ.get(ENV_STORAGE_KEY_FILE, "").strip()
            candidates: List[Path] = [Path(explicit).expanduser().resolve()] if explicit else []
            candidates.extend(folder / IO_FILENAME_STORAGE_KEY for folder in toolFindVendorLibDirs(toolGetProgramDir()))
            candidates.extend(
                folder / IO_FILENAME_STORAGE_KEY
                for folder in toolGetSharedDirs(target.parent, PATH_DIR_LIB)
            )
            for candidate in candidates:
                if candidate.is_file():
                    raw = candidate.read_bytes()
                    break
        if not raw:
            raise RuntimeError(
                f"ApuX storage key is missing. Expected {PATH_DIR_LIB}/{IO_FILENAME_STORAGE_KEY} "
                f"or {ENV_STORAGE_KEY_FILE}."
            )
        return hashlib.sha256(raw).digest()




