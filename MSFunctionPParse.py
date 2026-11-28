from __future__ import annotations

import csv
import math
import struct
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from MSData import CDataMsXSpectrum, CDataPack
from MSFunctionCommon import CFunctionSpectrumExport, CFunctionSpectrumExportConvert
from MSLogging import logProgress, logToUser
from MSSystem import IO_SUFFIX_MGF, IO_SUFFIX_MS1, IO_SUFFIX_MS2, IO_SUFFIX_MS_X, MS_X_FORMAT_VERSION


class CFunctionPParseReader:
    """Read one pParse2Plus artifact bundle as an ApuExport input source."""

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def __getattr__(self, name):
        return getattr(self.dp.myPPARSE, name)

    @property
    def path(self) -> Path:
        path_input = self.input_path
        if path_input is None:
            raise RuntimeError("Open a pParse .pfc input before accessing its source path.")
        raw_path = Path(path_input).with_suffix(".raw")
        return raw_path if raw_path.is_file() else Path(path_input)

    def open(
        self,
        input_path: str | Path,
        *,
        pfb_path: str | Path | None = None,
        read_candidates: bool = True,
    ) -> None:
        path_input = Path(input_path).expanduser().resolve()
        if not path_input.is_file() or path_input.suffix.lower() != ".pfc":
            raise ValueError("pParse input must be its scan metadata file (.pfc): {}".format(path_input))
        self.dp.myRUN.path_input = path_input
        data = self.dp.myPPARSE
        data.input_path = path_input
        data.artifacts = self.__captain_resolve_artifacts(path_input, pfb_path, read_candidates)
        data.rows = self.__soldier_read_pfc(data.artifacts["pfc"])
        data.precursors = (
            self.__soldier_read_precursors(data.artifacts["precursor_score"]) if read_candidates else []
        )
        self.__soldier_validate_artifacts()
        rows_by_scan = {int(row["scan"]): row for row in data.rows}
        data.precursors_by_scan = {}
        for item in data.precursors:
            # pParse leaves RT as 0.0 for some alternative charge candidates;
            # PFC RetTime is already in seconds and is the scan's authoritative RT.
            candidate_rt = item.get("rt")
            if candidate_rt is None or float(candidate_rt) <= 0:
                item["rt"] = float(rows_by_scan[int(item["spectrum_scan"])]["rt"])
            data.precursors_by_scan.setdefault(int(item["spectrum_scan"]), []).append(item)
        data.spectrum_count = len(data.rows)
        data.width = max(6, max((len(str(row["scan"])) for row in data.rows), default=6))
    def iterSpectra(self, *, progress: bool = True) -> Iterator[CDataMsXSpectrum]:
        if not self.artifacts or not self.rows:
            raise RuntimeError("Open a pParse .pfc input before reading spectra.")
        yield from self.__captain_iter_pfb(self.artifacts["pfb"], self.rows, progress)

    def exportMGF(self, output_directory: str | Path, mz_decimals: int, intensity_decimals: int) -> Tuple[Path, int]:
        if self.input_path is None:
            raise RuntimeError("Open a pParse .pfc input before exporting MGF.")
        output_directory = Path(output_directory)
        output_directory.mkdir(parents=True, exist_ok=True)
        path_mgf = output_directory / (self.input_path.stem + IO_SUFFIX_MGF)
        total = max(1, len(self.rows))
        count = 0
        with path_mgf.open("w", encoding="utf-8", newline="\n") as handle:
            for ordinal, spectrum in enumerate(self.iterSpectra(), start=1):
                if ordinal == 1 or ordinal % 1000 == 0 or ordinal == total:
                    logProgress("pParse MGF", ordinal, total, final=(ordinal == total))
                if spectrum.ms_level != 2:
                    continue
                for candidate in self.precursors_by_scan.get(int(spectrum.scan), ()):
                    params = {
                        "PRECURSORSCAN": candidate.get("scannum_precursor") or spectrum.precursor_scan,
                        "ISOLATIONWIDTH": spectrum.isolation_width,
                    }
                    CFunctionSpectrumExport.writeMGFSpectrum(
                        handle,
                        title=str(candidate.get("source_title") or "scan={}".format(spectrum.scan)),
                        rt_sec=float(candidate.get("rt") if candidate.get("rt") is not None else spectrum.rt_seconds),
                        mzs=spectrum.mzs,
                        intensities=spectrum.intensities,
                        mz_decimals=mz_decimals,
                        intensity_decimals=intensity_decimals,
                        pepmass=candidate.get("mz"),
                        charge=int(candidate.get("charge") or 0),
                        params=params,
                    )
                    count += 1
        return path_mgf, count

    def buildMSX(self, output_directory: str | Path) -> Path:
        if self.input_path is None:
            raise RuntimeError("Open a pParse .pfc input before building .ms.x.")
        from MSFunctionMsX import CFunctionMsX

        path_output = Path(output_directory).expanduser().resolve() / (self.input_path.stem + IO_SUFFIX_MS_X)
        cfg = self.dp.myCFG
        metadata = {
            "format": {"name": "apux_ms_x", "version": MS_X_FORMAT_VERSION},
            "source": {"vendor": "pParse2Plus", "path": str(self.path)},
            "processing": {"method": "pParse2Plus pfc/pfb"},
            "p_parse": {
                "spectrum_count": len(self.rows),
                "ms1_count": sum(1 for row in self.rows if row["ms_level"] == 1),
                "ms2_count": sum(1 for row in self.rows if row["ms_level"] == 2),
                "precursor_count": len(self.precursors),
                "artifacts": {name: str(path) for name, path in self.artifacts.items()},
                "precursors": self.precursors,
            },
        }
        path_output.parent.mkdir(parents=True, exist_ok=True)
        if self.__soldier_is_current_msx(path_output, metadata):
            logToUser("Reusing current pParse .ms.x: {}".format(path_output))
            return path_output
        workers = self.__soldier_resolve_workers()
        if workers > 1 and len(self.rows) > cfg.export_chunk_size:
            chunks = [self.rows[index : index + cfg.export_chunk_size] for index in range(0, len(self.rows), cfg.export_chunk_size)]
            jobs = [((str(self.artifacts["pfb"]), chunk), len(chunk)) for chunk in chunks]
            logToUser("pParse -> .ms.x: {} scans using {} workers.".format(len(self.rows), workers))
            return CFunctionMsX.buildParallelParts(path_output, metadata, jobs, workers, CFunctionPParseReader.buildPFBParts)
        logToUser(
            "pParse -> .ms.x: {0} scans ({1} MS1, {2} MS2), {3} precursors".format(
                len(self.rows), metadata["p_parse"]["ms1_count"], metadata["p_parse"]["ms2_count"], len(self.precursors)
            )
        )
        return CFunctionMsX.build(path_output, metadata, self.iterSpectra())

    def __soldier_is_current_msx(self, path_output: Path, metadata: Dict[str, object]) -> bool:
        if not path_output.is_file() or path_output.stat().st_mtime < max(
            path.stat().st_mtime for path in self.artifacts.values()
        ):
            return False
        try:
            from MSFunctionMsX import CFunctionMsX

            reader = CFunctionMsX.open(CDataPack(), path_output)
            try:
                cached = reader.metadata().get("p_parse")
            finally:
                reader.close()
        except (OSError, RuntimeError, ValueError):
            return False
        if not isinstance(cached, dict):
            return False
        cached_artifacts = cached.get("artifacts")
        expected_artifacts = metadata["p_parse"]["artifacts"]
        return (
            cached.get("precursor_count") == len(self.precursors)
            and cached.get("spectrum_count") == len(self.rows)
            and isinstance(cached_artifacts, dict)
            and cached_artifacts == expected_artifacts
        )

    def exportMSPair(
        self,
        output_directory: str | Path,
        mz_decimals: int,
        intensity_decimals: int,
        header_only: bool = False,
    ):
        if self.input_path is None:
            raise RuntimeError("Open a pParse .pfc input before exporting MS1/MS2.")
        stem = self.input_path.stem
        path_ms1, path_ms2, count_ms1, count_ms2 = CFunctionSpectrumExportConvert.exportMSPair(
            self,
            output_directory,
            stem,
            mz_decimals,
            intensity_decimals,
            header_only=header_only,
        )
        return path_ms1, path_ms2, count_ms1, count_ms2

    @staticmethod
    def __captain_resolve_artifacts(
        path_pfc: Path, pfb_path: str | Path | None, read_candidates: bool,
    ) -> Dict[str, Path]:
        parent = path_pfc.parent
        stem = path_pfc.stem

        def choose(*names: str) -> Optional[Path]:
            return next((parent / name for name in names if (parent / name).is_file()), None)

        pfb = Path(pfb_path).expanduser().resolve() if pfb_path is not None else parent / (stem + ".pfb")
        if pfb.suffix.lower() != ".pfb" or not pfb.is_file():
            raise FileNotFoundError("Expected an existing pParse .pfb file: {}".format(pfb))
        output = {"pfc": path_pfc, "pfb": pfb}
        if not read_candidates:
            return output
        score = choose(stem + "_HCDFT_precursor_score.csv", stem + "_precursor_score.csv")
        if score is None:
            matches = sorted(parent.glob(stem + "*_precursor_score.csv"))
            score = matches[0] if len(matches) == 1 else None
        pf1_index = choose(stem + ".pf1idxL")
        pf2_index = choose(stem + "_HCDFT.pf2idxL", stem + ".pf2idxL")
        pf1 = choose(stem + ".pf1")
        pf2 = choose(stem + "_HCDFT.pf2", stem + ".pf2")
        if score is None:
            raise FileNotFoundError("Incomplete pParse artifact set beside {}: missing *_precursor_score.csv".format(path_pfc))
        output["precursor_score"] = score
        for name, path in (("pf1", pf1), ("pf2", pf2), ("pf1idxL", pf1_index), ("pf2idxL", pf2_index)):
            if path is not None:
                output[name] = path
        return output

    def __soldier_read_pfc(self, path_pfc: Path) -> List[Dict[str, object]]:
        rows: List[Dict[str, object]] = []
        with path_pfc.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            header = [name.strip() for name in handle.readline().rstrip("\r\n").split("\t")]
            indexes = {name.lower(): index for index, name in enumerate(header)}
            required = ("scanno", "rettime", "spectrumtype", "numberofpeaks", "startpos", "endpos")
            missing = [name for name in required if name not in indexes]
            if missing:
                raise RuntimeError("Invalid pParse .pfc header; missing: " + ", ".join(missing))
            for line_number, line in enumerate(handle, start=2):
                if not line.strip():
                    continue
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) < len(header):
                    fields.extend([""] * (len(header) - len(fields)))

                def value(name: str, default: str = "") -> str:
                    position = indexes.get(name.lower())
                    return fields[position].strip() if position is not None else default

                try:
                    scan = int(float(value("scanno")))
                    rt = float(value("rettime"))
                    level_text = value("spectrumtype").upper()
                    level = 1 if level_text == "MS1" else 2 if level_text == "MS2" else 0
                    peak_count = int(float(value("numberofpeaks")))
                    start_pos = int(float(value("startpos")))
                    end_pos = int(float(value("endpos")))
                except (TypeError, ValueError) as error:
                    raise RuntimeError("Invalid pParse .pfc row {}: {}".format(line_number, error)) from error
                if scan <= 0 or level == 0 or peak_count < 0 or start_pos < 24 or end_pos <= start_pos:
                    raise RuntimeError("Invalid scan, level, peak count, or PFB offsets in .pfc row {}.".format(line_number))
                row = {
                    "scan": scan,
                    "ms_level": level,
                    "rt": rt if math.isfinite(rt) else 0.0,
                    "peak_count": peak_count,
                    "start_pos": start_pos,
                    "end_pos": end_pos,
                    "precursor_scan": self.__soldier_int(value("precursorscan")),
                    "activation_type": value("activationtype") or None,
                    "activation_center": self.__soldier_float(value("activationcenter")),
                    "nce": self.__soldier_float(value("nce")),
                    "isolation_width": self.__soldier_float(value("activationwindow")),
                    "ion_injection_time": self.__soldier_float(value("ioninjectiontime")),
                    "instrument_type": value("instrumenttype") or None,
                    "precursor_mz": self.__soldier_float(value("monoisotopicmz")),
                    "charge": self.__soldier_int(value("lowercharge")) or 0,
                    "upper_charge": self.__soldier_int(value("uppercharge")),
                }
                rows.append(row)
        if not rows:
            raise RuntimeError("pParse .pfc contains no scan records: {}".format(path_pfc))
        if any(rows[index]["start_pos"] != rows[index - 1]["end_pos"] for index in range(1, len(rows))):
            raise RuntimeError("pParse .pfc PFB offsets are not contiguous and ordered.")
        return rows

    def __soldier_read_precursors(self, path_score: Path) -> List[Dict[str, object]]:
        output: List[Dict[str, object]] = []
        with path_score.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise RuntimeError("pParse precursor score file has no header: {}".format(path_score))
            fields = {name.strip().lower(): name for name in reader.fieldnames}
            required = ("title", "pepmass", "charge", "rt", "scannum", "pparseid")
            missing = [name for name in required if name not in fields]
            if missing:
                raise RuntimeError("Invalid precursor_score.csv header; missing: " + ", ".join(missing))
            for line_number, source_row in enumerate(reader, start=2):
                try:
                    scan = int(float(source_row.get(fields["scannum"], "0") or 0))
                    index = int(float(source_row.get(fields["pparseid"], "0") or 0))
                    mz = float(source_row.get(fields["pepmass"], "nan") or "nan")
                    charge = int(float(source_row.get(fields["charge"], "0") or 0))
                    rt = float(source_row.get(fields["rt"], "nan") or "nan")
                except (TypeError, ValueError) as error:
                    raise RuntimeError("Invalid precursor_score.csv row {}: {}".format(line_number, error)) from error
                title = (source_row.get(fields["title"], "") or "").strip()
                if scan <= 0 or not title or not math.isfinite(mz) or mz <= 0 or charge <= 0:
                    raise RuntimeError("Invalid precursor candidate in precursor_score.csv row {}.".format(line_number))
                item: Dict[str, object] = {
                    "spectrum_scan": scan,
                    "precursor_index": index,
                    "mz": mz,
                    "charge": charge,
                    "rt": rt if math.isfinite(rt) else None,
                    "source_title": title,
                }
                for name in ("isotope_forward", "scannum_precursor", "pxtract_pparse", "precursor_score"):
                    column = fields.get(name)
                    if column is None:
                        continue
                    raw = (source_row.get(column, "") or "").strip()
                    item[name] = self.__soldier_float(raw) if name == "precursor_score" else self.__soldier_int(raw)
                output.append(item)
        return output

    def __soldier_validate_artifacts(self) -> None:
        rows_by_scan = {int(row["scan"]): row for row in self.rows}
        if len(rows_by_scan) != len(self.rows):
            raise RuntimeError("pParse .pfc contains duplicate scan numbers.")
        for name, level in (("pf1idxL", 1), ("pf2idxL", 2)):
            path = self.artifacts.get(name)
            if path is None:
                continue
            actual = path.stat().st_size
            expected = sum(1 for row in self.rows if row["ms_level"] == level) * 12
            if actual != expected:
                raise RuntimeError("pParse {} size {} != expected {} bytes.".format(path.name, actual, expected))
        for item in self.precursors:
            row = rows_by_scan.get(int(item["spectrum_scan"]))
            if row is None or row["ms_level"] != 2:
                raise RuntimeError("Precursor candidate references a missing/non-MS2 scan: {}".format(item["spectrum_scan"]))
        first_start = int(self.rows[0]["start_pos"])
        last_end = int(self.rows[-1]["end_pos"])
        if first_start != 24 or last_end > self.artifacts["pfb"].stat().st_size:
            raise RuntimeError("pParse .pfc offsets fall outside the expected .pfb data region.")

    def __captain_iter_pfb(
        self, path_pfb: Path, rows: List[Dict[str, object]], progress: bool,
    ) -> Iterator[CDataMsXSpectrum]:
        total = len(rows)
        with path_pfb.open("rb") as handle:
            for ordinal, row in enumerate(rows, start=1):
                spectrum = self.__soldier_read_pfb_record(handle, row)
                yield spectrum
                if progress and (ordinal == 1 or ordinal % 1000 == 0 or ordinal == total):
                    logProgress("pParse PFB", ordinal, total, final=(ordinal == total))

    @staticmethod
    def __soldier_read_pfb_record(handle, row: Dict[str, object]) -> CDataMsXSpectrum:
        start_pos = int(row["start_pos"])
        end_pos = int(row["end_pos"])
        handle.seek(start_pos)
        raw_length = handle.read(4)
        if len(raw_length) != 4:
            raise RuntimeError("Unexpected end of .pfb before scan {}.".format(row["scan"]))
        descriptor_length = struct.unpack("<I", raw_length)[0]
        if descriptor_length <= 0 or descriptor_length > 4096:
            raise RuntimeError("Invalid .pfb descriptor before scan {}.".format(row["scan"]))
        descriptor = handle.read(descriptor_length).decode("utf-8", errors="replace")
        raw_count = handle.read(4)
        if len(raw_count) != 4:
            raise RuntimeError("Unexpected .pfb peak header for scan {}.".format(row["scan"]))
        peak_count = struct.unpack("<I", raw_count)[0]
        if peak_count != int(row["peak_count"]):
            raise RuntimeError(".pfc/.pfb peak count differs at scan {}.".format(row["scan"]))
        values = handle.read(peak_count * 16)
        if len(values) != peak_count * 16 or handle.tell() != end_pos:
            raise RuntimeError(".pfc/.pfb offsets differ at scan {}.".format(row["scan"]))
        descriptor_scan = int(descriptor.split("\t", 1)[0])
        if descriptor_scan != int(row["scan"]):
            raise RuntimeError(".pfc/.pfb scan order differs at scan {}.".format(row["scan"]))
        # pParse PFB stores two contiguous float64 arrays (all m/z values,
        # followed by all intensities), not interleaved (m/z, intensity)
        # pairs. Keep the original peak order and values intact.
        pairs = struct.unpack("<" + "d" * (peak_count * 2), values) if peak_count else ()
        mzs = list(pairs[:peak_count])
        intensities = list(pairs[peak_count:])
        return CDataMsXSpectrum(
            scan=int(row["scan"]),
            ms_level=int(row["ms_level"]),
            rt_seconds=float(row["rt"]),
            precursor_mz=row["precursor_mz"],
            mzs=mzs,
            intensities=intensities,
            isolation_center=row["activation_center"],
            isolation_width=row["isolation_width"],
            precursor_scan=row["precursor_scan"],
            charge=int(row["charge"]),
            activation_type=row["activation_type"],
            activation_center=row["activation_center"],
            nce=row["nce"],
            ion_injection_time=row["ion_injection_time"],
            instrument_type=row["instrument_type"],
        )

    @staticmethod
    def buildPFBParts(jobs):
        from MSFunctionMsX import CFunctionMsXV5

        results = []
        for index, argument in jobs:
            path_pfb, rows, path_part, context_start = argument
            with Path(path_pfb).open("rb") as handle:
                spectra = (
                    CFunctionPParseReader.__soldier_read_pfb_record(handle, row)
                    for row in rows
                )
                result = CFunctionMsXV5.buildPart(Path(path_part), spectra, int(context_start))
            results.append((index, result))
        return results

    def __soldier_resolve_workers(self) -> int:
        from MSFunctionCommon import CFunctionSpectrumExport

        return CFunctionSpectrumExport.resolveWorkerCount(self.dp.myCFG.workers, auto_cap=2)

    @staticmethod
    def __soldier_float(value: str) -> Optional[float]:
        try:
            number = float(value)
            return number if math.isfinite(number) else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def __soldier_int(value: str) -> Optional[int]:
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None
