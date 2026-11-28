
from __future__ import annotations

import json
import shutil
from contextlib import suppress
from pathlib import Path

from MSData import CDataPack
from MSFunction import (
    CFunctionCheck,
    CFunctionReceipt,
)
from MSFunctionCommon import (CFunctionMgfReader, CFunctionMsPairReader,
                               CFunctionMzmlReader, CFunctionSpectrumExportConvert,
                               CFunctionSpectrumExportMzml)
from MSFunctionBruker import (CFunctionBrukerReader, CFunctionBrukerSummary,
                               CFunctionDExport)
from MSFunctionSciex import (CFunctionSciexReader, CFunctionSciexSummary,
                              CFunctionWiffExport)
from MSFunctionThermo import (CFunctionRawExport, CFunctionThermoReader,
                               CFunctionThermoSummary)
from MSFunctionPParse import CFunctionPParseReader
from MSFunctionMsX import CFunctionMsX
from MSLogging import logGetWarning, logToUser
from MSOperator import op_add_output
from MSSystem import (IO_SUFFIX_MS1, IO_SUFFIX_MS2, IO_SUFFIX_MS_X,
                       IO_SUFFIX_SUMMARY_JSON, IO_SUFFIX_SUMMARY_TEXT)
from MSTool import toolWriteBlock


class CTaskCheck:
    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        functionCheck = CFunctionCheck(self.dp)
        functionCheck.checkInput()
        functionCheck.checkPlan()


class CTaskExportRaw:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        for path_input in self.dp.myRUN.list_path_input:
            self.dp.myRUN.path_input = path_input
            logToUser(f"<FlowThermoRAW> Input: {path_input}")
            if not self.dp.myCFG.path_output:
                self.dp.myRUN.path_output = path_input.parent
            self.__captainExport()

    def __captainExport(self) -> None:
        cfg = self.dp.myCFG
        functionThermoReader = CFunctionThermoReader(self.dp)
        functionThermoReader.open(str(self.dp.myRUN.path_input), centroid=bool(cfg.centroid))
        try:
            if cfg.summary:
                self.__soldierExportSummary(functionThermoReader)
            if cfg.export_ms:
                self.__soldierExportMS(functionThermoReader)
            if cfg.export_mzml:
                self.__soldierExportMzML(functionThermoReader)
            if cfg.export_mgf:
                self.__soldierExportMGF(functionThermoReader)
            if cfg.build_ms_x:
                self.__soldierBuildMSX(functionThermoReader)
        finally:
            with suppress(Exception):
                functionThermoReader.source.Dispose()

    def __soldierExportSummary(self, raw: CFunctionThermoReader) -> None:
        functionSummary = CFunctionThermoSummary(self.dp)
        path_txt, path_json = functionSummary.writeSummary(str(self.dp.myRUN.path_output))
        op_add_output(self.dp, path_txt)
        op_add_output(self.dp, path_json)
        logToUser(f"Wrote summary TXT: {path_txt}")
        logToUser(f"Wrote summary JSON: {path_json}")

    def __soldierExportMS(self, raw: CFunctionThermoReader) -> None:
        cfg = self.dp.myCFG
        path_ms1, path_ms2, n_ms1, n_ms2 = CFunctionRawExport.exportMS(
            raw,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            mz_decimals=cfg.mz_decimals,
            intensity_decimals=cfg.intensity_decimals,
            header_only=bool(cfg.header_only),
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_ms1)
        op_add_output(self.dp, path_ms2)
        logToUser(f"Exported MS1: {path_ms1} ({n_ms1} scans)")
        logToUser(f"Exported MS2: {path_ms2} ({n_ms2} scans)")

    def __soldierExportMzML(self, raw: CFunctionThermoReader) -> None:
        cfg = self.dp.myCFG
        path_mzml, n_spectra = CFunctionRawExport.exportThermoMzML(
            raw,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_mzml)
        logToUser(f"Exported mzML: {path_mzml} ({n_spectra} spectra)")

    def __soldierExportMGF(self, raw: CFunctionThermoReader) -> None:
        cfg = self.dp.myCFG
        path_mgf, n_spectra = CFunctionRawExport.exportThermoMGF(
            raw,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            mz_decimals=cfg.mz_decimals,
            intensity_decimals=cfg.intensity_decimals,
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_mgf)
        logToUser(f"Exported MGF: {path_mgf} ({n_spectra} MS2 spectra)")

    def __soldierBuildMSX(self, raw: CFunctionThermoReader) -> None:
        cfg = self.dp.myCFG
        path_output = CFunctionRawExport.buildMSX(
            raw,
            workers=cfg.workers,
            export_chunk_size=cfg.export_chunk_size,
            out_dir=self.dp.myRUN.path_output,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Built .ms.x: {path_output}")


class CTaskExportD:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        for path_input in self.dp.myRUN.list_path_input:
            self.dp.myRUN.path_input = path_input
            logToUser(f"<FlowBrukerD> Input: {path_input}")
            if not self.dp.myCFG.path_output:
                self.dp.myRUN.path_output = path_input.parent
            self.__captainExport()

    def __captainExport(self) -> None:
        cfg = self.dp.myCFG
        functionBrukerReader = CFunctionBrukerReader(self.dp)
        functionBrukerReader.open(
            str(self.dp.myRUN.path_input),
            load_reader=bool(cfg.export_ms or cfg.export_mzml or cfg.export_mgf or cfg.build_ms_x),
        )
        try:
            if cfg.summary:
                self.__soldierExportSummary(functionBrukerReader)
            if cfg.export_ms:
                self.__soldierExportMS(functionBrukerReader)
            if cfg.export_mzml:
                self.__soldierExportMzML(functionBrukerReader)
            if cfg.export_mgf:
                self.__soldierExportMGF(functionBrukerReader)
            if cfg.build_ms_x:
                self.__soldierBuildMSX(functionBrukerReader)
        finally:
            functionBrukerReader.close()

    def __soldierExportSummary(self, data: CFunctionBrukerReader) -> None:
        functionSummary = CFunctionBrukerSummary(self.dp)
        path_txt, path_json = functionSummary.writeSummary(str(self.dp.myRUN.path_output))
        op_add_output(self.dp, path_txt)
        op_add_output(self.dp, path_json)
        logToUser(f"Wrote summary TXT: {path_txt}")
        logToUser(f"Wrote summary JSON: {path_json}")

    def __soldierExportMS(self, data: CFunctionBrukerReader) -> None:
        cfg = self.dp.myCFG
        path_ms1, path_ms2, n_ms1, n_ms2 = CFunctionDExport.exportDMS(
            data,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            mz_decimals=cfg.mz_decimals,
            intensity_decimals=cfg.intensity_decimals,
            header_only=bool(cfg.header_only),
            pasef_level=bool(cfg.pasef_level),
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_ms1)
        op_add_output(self.dp, path_ms2)
        unit = "PASEF spectra" if cfg.pasef_level else "frames"
        logToUser(f"Exported MS1: {path_ms1} ({n_ms1} frames)")
        logToUser(f"Exported MS2: {path_ms2} ({n_ms2} {unit})")

    def __soldierExportMzML(self, data: CFunctionBrukerReader) -> None:
        cfg = self.dp.myCFG
        path_mzml, n_spectra = CFunctionDExport.exportDMzML(
            data,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_mzml)
        logToUser(f"Exported mzML: {path_mzml} ({n_spectra} spectra)")

    def __soldierExportMGF(self, data: CFunctionBrukerReader) -> None:
        cfg = self.dp.myCFG
        path_mgf, n_spectra = CFunctionDExport.exportDMGF(
            data,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            mz_decimals=cfg.mz_decimals,
            intensity_decimals=cfg.intensity_decimals,
            pasef_level=bool(cfg.pasef_level),
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_mgf)
        unit = "PASEF spectra" if cfg.pasef_level else "MS2 spectra"
        logToUser(f"Exported MGF: {path_mgf} ({n_spectra} {unit})")

    def __soldierBuildMSX(self, data: CFunctionBrukerReader) -> None:
        path_output = CFunctionDExport.buildMSX(
            data,
            workers=self.dp.myCFG.workers,
            export_chunk_size=self.dp.myCFG.export_chunk_size,
            out_dir=self.dp.myRUN.path_output,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Built .ms.x: {path_output}")


class CTaskExportWiff:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        for path_input in self.dp.myRUN.list_path_input:
            self.dp.myRUN.path_input = path_input
            logToUser(f"<FlowSciexWiff> Input: {path_input}")
            if not self.dp.myCFG.path_output:
                self.dp.myRUN.path_output = path_input.parent
            self.__captainExport()

    def __captainExport(self) -> None:
        cfg = self.dp.myCFG
        functionSciexReader = CFunctionSciexReader(self.dp)
        functionSciexReader.open(str(self.dp.myRUN.path_input), centroid=bool(cfg.centroid))
        try:
            if cfg.summary:
                self.__soldierExportSummary(functionSciexReader)
            if cfg.export_ms:
                self.__soldierExportMS(functionSciexReader)
            if cfg.export_mzml:
                self.__soldierExportMzML(functionSciexReader)
            if cfg.export_mgf:
                self.__soldierExportMGF(functionSciexReader)
            if cfg.build_ms_x:
                self.__soldierBuildMSX(functionSciexReader)
        finally:
            functionSciexReader.close()

    def __soldierExportSummary(self, data: CFunctionSciexReader) -> None:
        functionSummary = CFunctionSciexSummary(self.dp)
        path_txt, path_json = functionSummary.writeSummary(str(self.dp.myRUN.path_output))
        op_add_output(self.dp, path_txt)
        op_add_output(self.dp, path_json)
        logToUser(f"Wrote summary TXT: {path_txt}")
        logToUser(f"Wrote summary JSON: {path_json}")

    def __soldierExportMS(self, data: CFunctionSciexReader) -> None:
        cfg = self.dp.myCFG
        path_ms1, path_ms2, n_ms1, n_ms2 = CFunctionWiffExport.exportSciexMS(
            data,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            mz_decimals=cfg.mz_decimals,
            intensity_decimals=cfg.intensity_decimals,
            header_only=bool(cfg.header_only),
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_ms1)
        op_add_output(self.dp, path_ms2)
        logToUser(f"Exported MS1: {path_ms1} ({n_ms1} scans)")
        logToUser(f"Exported MS2: {path_ms2} ({n_ms2} scans)")

    def __soldierExportMzML(self, data: CFunctionSciexReader) -> None:
        cfg = self.dp.myCFG
        path_mzml, n_spectra = CFunctionWiffExport.exportSciexMzML(
            data,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_mzml)
        logToUser(f"Exported mzML: {path_mzml} ({n_spectra} spectra)")

    def __soldierExportMGF(self, data: CFunctionSciexReader) -> None:
        cfg = self.dp.myCFG
        path_mgf, n_spectra = CFunctionWiffExport.exportSciexMGF(
            data,
            str(self.dp.myRUN.path_output),
            workers=cfg.workers,
            mz_decimals=cfg.mz_decimals,
            intensity_decimals=cfg.intensity_decimals,
            export_chunk_size=cfg.export_chunk_size,
        )
        op_add_output(self.dp, path_mgf)
        logToUser(f"Exported MGF: {path_mgf} ({n_spectra} MS2 spectra)")

    def __soldierBuildMSX(self, data: CFunctionSciexReader) -> None:
        path_output = CFunctionWiffExport.buildMSX(
            data,
            workers=self.dp.myCFG.workers,
            export_chunk_size=self.dp.myCFG.export_chunk_size,
            out_dir=self.dp.myRUN.path_output,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Built .ms.x: {path_output}")


class CTaskReceipt:
    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self, error: BaseException | None = None) -> None:
        functionReceipt = CFunctionReceipt(self.dp)
        functionReceipt.writeReceipt(error)


class CTaskExportMSX:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        cfg, run = self.dp.myCFG, self.dp.myRUN
        for path_input in run.list_path_input:
            logToUser(f"<FlowMSX> Input: {path_input}")
            if not cfg.path_output:
                run.path_output = path_input.parent
            destination = run.path_output
            stem = path_input.name[:-len(IO_SUFFIX_MS_X)]
            with CFunctionMsX.open(self.dp, path_input) as reader:
                if cfg.export_ms:
                    ms1, ms2, n_ms1, n_ms2 = CFunctionSpectrumExportConvert.exportMSPair(
                        reader, destination, stem, cfg.mz_decimals, cfg.intensity_decimals, bool(cfg.header_only))
                    op_add_output(self.dp, ms1)
                    op_add_output(self.dp, ms2)
                    logToUser(f"Exported MS1: {ms1} ({n_ms1} scans)")
                    logToUser(f"Exported MS2: {ms2} ({n_ms2} scans)")
                if cfg.export_mzml:
                    path, count = CFunctionSpectrumExportConvert.exportMzML(reader, destination, stem)
                    op_add_output(self.dp, path)
                    logToUser(f"Exported mzML: {path} ({count} spectra)")
                if cfg.export_mgf:
                    path, count = CFunctionSpectrumExportConvert.exportMGF(
                        reader, destination, stem, cfg.mz_decimals, cfg.intensity_decimals)
                    op_add_output(self.dp, path)
                    logToUser(f"Exported MGF: {path} ({count} MS2 spectra)")
            if cfg.build_ms_x:
                path = CFunctionSpectrumExportConvert.copyFile(path_input, destination)
                op_add_output(self.dp, path)
                logToUser(f"MSX ready: {path}")


class CTaskExportMzml:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        for path_input in self.dp.myRUN.list_path_input:
            self.dp.myRUN.path_input = path_input
            logToUser(f"<FlowMzml> Input: {path_input}")
            if not self.dp.myCFG.path_output:
                self.dp.myRUN.path_output = path_input.parent
            self.__captainExport()

    def __captainExport(self) -> None:
        cfg = self.dp.myCFG
        functionMzmlReader = CFunctionMzmlReader(self.dp)
        functionMzmlReader.open(str(self.dp.myRUN.path_input))
        if cfg.export_ms:
            path_ms1, path_ms2, n_ms1, n_ms2 = CFunctionSpectrumExportMzml.exportMzMLMS(
                functionMzmlReader,
                str(self.dp.myRUN.path_output),
                workers=cfg.workers,
                mz_decimals=cfg.mz_decimals,
                intensity_decimals=cfg.intensity_decimals,
                header_only=bool(cfg.header_only),
                export_chunk_size=cfg.export_chunk_size,
            )
            op_add_output(self.dp, path_ms1)
            op_add_output(self.dp, path_ms2)
            logToUser(f"Exported MS1: {path_ms1} ({n_ms1} scans)")
            logToUser(f"Exported MS2: {path_ms2} ({n_ms2} scans)")
        if cfg.export_mzml:
            self.__soldierCopyMzML()
        if cfg.export_mgf:
            self.__soldierExportMGF(functionMzmlReader)
        if cfg.build_ms_x:
            self.__soldierBuildMSX(functionMzmlReader)

    def __soldierCopyMzML(self) -> None:
        path_output = CFunctionSpectrumExportConvert.copyFile(
            self.dp.myRUN.path_input,
            self.dp.myRUN.path_output,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Copied mzML: {path_output}")

    def __soldierExportMGF(self, data: CFunctionMzmlReader) -> None:
        cfg = self.dp.myCFG
        path_output, count = CFunctionSpectrumExportConvert.exportMGF(
            data,
            self.dp.myRUN.path_output,
            data.path.stem,
            cfg.mz_decimals,
            cfg.intensity_decimals,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Exported MGF: {path_output} ({count} MS2 spectra)")

    def __soldierBuildMSX(self, data: CFunctionMzmlReader) -> None:
        path_output = CFunctionSpectrumExportConvert.buildMSX(
            data,
            self.dp.myRUN.path_output,
            data.path.stem,
            "mzML",
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Built .ms.x: {path_output}")


class CTaskExportMgf:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        for path_input in self.dp.myRUN.list_path_input:
            self.dp.myRUN.path_input = path_input
            logToUser(f"<FlowMgf> Input: {path_input}")
            if not self.dp.myCFG.path_output:
                self.dp.myRUN.path_output = path_input.parent
            self.__captainExport()

    def __captainExport(self) -> None:
        cfg = self.dp.myCFG
        functionMgfReader = CFunctionMgfReader(self.dp)
        functionMgfReader.open(str(self.dp.myRUN.path_input))
        if cfg.export_ms:
            self.__soldierExportMS(functionMgfReader)
        if cfg.export_mzml:
            self.__soldierExportMzML(functionMgfReader)
        if cfg.export_mgf:
            self.__soldierCopyMGF(functionMgfReader)
        if cfg.build_ms_x:
            self.__soldierBuildMSX(functionMgfReader)

    def __soldierExportMS(self, data: CFunctionMgfReader) -> None:
        cfg = self.dp.myCFG
        path_ms1, path_ms2, count_ms1, count_ms2 = CFunctionSpectrumExportConvert.exportMSPair(
            data,
            self.dp.myRUN.path_output,
            data.path.stem,
            cfg.mz_decimals,
            cfg.intensity_decimals,
            header_only=bool(cfg.header_only),
        )
        op_add_output(self.dp, path_ms1)
        op_add_output(self.dp, path_ms2)
        logToUser(f"Exported MS1: {path_ms1} ({count_ms1} scans; MGF has no MS1 spectra)")
        logToUser(f"Exported MS2: {path_ms2} ({count_ms2} scans)")

    def __soldierExportMzML(self, data: CFunctionMgfReader) -> None:
        path_output, count = CFunctionSpectrumExportConvert.exportMzML(
            data,
            self.dp.myRUN.path_output,
            data.path.stem,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Exported mzML: {path_output} ({count} MS2 spectra)")

    def __soldierCopyMGF(self, data: CFunctionMgfReader) -> None:
        path_output = CFunctionSpectrumExportConvert.copyFile(data.path, self.dp.myRUN.path_output)
        op_add_output(self.dp, path_output)
        logToUser(f"Copied MGF: {path_output}")

    def __soldierBuildMSX(self, data: CFunctionMgfReader) -> None:
        path_output = CFunctionSpectrumExportConvert.buildMSX(
            data,
            self.dp.myRUN.path_output,
            data.path.stem,
            "MGF",
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Built .ms.x: {path_output}")


class CTaskExportMsPair:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        for path_input in self.dp.myRUN.list_path_input:
            self.dp.myRUN.path_input = path_input
            logToUser(f"<FlowMsPair> Input: {path_input}")
            if not self.dp.myCFG.path_output:
                self.dp.myRUN.path_output = path_input.parent
            self.__captainExport()

    def __captainExport(self) -> None:
        path_ms1, path_ms2 = self.__soldierResolvePair()
        if self.dp.myCFG.header_only:
            logGetWarning("<TaskExportMsPair> MS1/MS2 input is already exported; ignoring headerOnly.")
        if self.dp.myCFG.summary:
            self.__captainWriteSummary(path_ms1, path_ms2)
        if self.dp.myCFG.export_ms:
            self.__captainCopyPair(path_ms1, path_ms2)
        if self.dp.myCFG.export_mzml or self.dp.myCFG.export_mgf or self.dp.myCFG.build_ms_x:
            functionMsPairReader = CFunctionMsPairReader(self.dp)
            functionMsPairReader.open(str(path_ms1))
            if self.dp.myCFG.export_mzml:
                self.__soldierExportMzML(functionMsPairReader)
            if self.dp.myCFG.export_mgf:
                self.__soldierExportMGF(functionMsPairReader)
            if self.dp.myCFG.build_ms_x:
                self.__soldierBuildMSX(functionMsPairReader)

    def __soldierResolvePair(self) -> tuple[Path, Path]:
        path_input = self.dp.myRUN.path_input
        assert path_input is not None
        if path_input.suffix.lower() == IO_SUFFIX_MS1:
            path_ms1, path_ms2 = path_input, path_input.with_suffix(IO_SUFFIX_MS2)
        elif path_input.suffix.lower() == IO_SUFFIX_MS2:
            path_ms1, path_ms2 = path_input.with_suffix(IO_SUFFIX_MS1), path_input
        else:
            raise ValueError(f"Input must be an .ms1 or .ms2 file: {path_input}")
        missing = [str(path) for path in (path_ms1, path_ms2) if not path.is_file()]
        if missing:
            raise FileNotFoundError("MS1/MS2 input requires paired files in the same directory. Missing: " + "; ".join(missing))
        return path_ms1, path_ms2

    def __captainWriteSummary(self, path_ms1: Path, path_ms2: Path) -> None:
        path_output = self.__soldierOutputPath()
        n_ms1 = self.__soldierCountScans(path_ms1)
        n_ms2 = self.__soldierCountScans(path_ms2)
        path_txt = path_output / f"{path_ms1.stem}{IO_SUFFIX_SUMMARY_TEXT}"
        path_json = path_output / f"{path_ms1.stem}{IO_SUFFIX_SUMMARY_JSON}"
        payload = {
            "schema_version": 1,
            "source": {"type": "ms_pair", "ms1_path": str(path_ms1), "ms2_path": str(path_ms2)},
            "ms": {"ms1_scans": n_ms1, "ms2_scans": n_ms2},
        }
        path_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        with path_txt.open("w", encoding="utf-8") as handle:
            toolWriteBlock(handle, "MS1/MS2 PAIR SUMMARY")
            handle.write(f"MS1Path\t{path_ms1}\nMS2Path\t{path_ms2}\nMS1Scans\t{n_ms1}\nMS2Scans\t{n_ms2}\n")
        op_add_output(self.dp, path_txt)
        op_add_output(self.dp, path_json)
        logToUser(f"Wrote summary TXT: {path_txt}")
        logToUser(f"Wrote summary JSON: {path_json}")

    def __captainCopyPair(self, path_ms1: Path, path_ms2: Path) -> None:
        path_output = self.__soldierOutputPath()
        target_ms1, target_ms2 = path_output / path_ms1.name, path_output / path_ms2.name
        if path_ms1.resolve() != target_ms1.resolve():
            shutil.copy2(path_ms1, target_ms1)
        if path_ms2.resolve() != target_ms2.resolve():
            shutil.copy2(path_ms2, target_ms2)
        n_ms1, n_ms2 = self.__soldierCountScans(target_ms1), self.__soldierCountScans(target_ms2)
        op_add_output(self.dp, target_ms1)
        op_add_output(self.dp, target_ms2)
        logToUser(f"Copied MS1: {target_ms1} ({n_ms1} scans)")
        logToUser(f"Copied MS2: {target_ms2} ({n_ms2} scans)")

    def __soldierExportMzML(self, data: CFunctionMsPairReader) -> None:
        path_output, count = CFunctionSpectrumExportConvert.exportMzML(
            data,
            self.__soldierOutputPath(),
            data.path_ms1.stem,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Exported mzML: {path_output} ({count} spectra)")

    def __soldierExportMGF(self, data: CFunctionMsPairReader) -> None:
        cfg = self.dp.myCFG
        path_output, count = CFunctionSpectrumExportConvert.exportMGF(
            data,
            self.__soldierOutputPath(),
            data.path_ms1.stem,
            cfg.mz_decimals,
            cfg.intensity_decimals,
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Exported MGF: {path_output} ({count} MS2 spectra)")

    def __soldierBuildMSX(self, data: CFunctionMsPairReader) -> None:
        path_output = CFunctionSpectrumExportConvert.buildMSX(
            data,
            self.__soldierOutputPath(),
            data.path_ms1.stem,
            "MS1/MS2",
        )
        op_add_output(self.dp, path_output)
        logToUser(f"Built .ms.x: {path_output}")

    def __soldierOutputPath(self) -> Path:
        path_output = self.dp.myRUN.path_output
        assert path_output is not None
        path_output.mkdir(parents=True, exist_ok=True)
        return path_output

    @staticmethod
    def __soldierCountScans(path: Path) -> int:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return sum(1 for line in handle if line.startswith("S\t"))


class CTaskExportPParse:

    def __init__(self, inputDP: CDataPack):
        self.dp = inputDP

    def work(self) -> None:
        cfg = self.dp.myCFG
        for path_input in self.dp.myRUN.list_path_input:
            self.dp.myRUN.path_input = path_input
            logToUser(f"<FlowPParse> Input: {path_input}")
            reader = CFunctionPParseReader(self.dp)
            reader.open(path_input)
            output_directory = self.dp.myRUN.path_output
            if cfg.export_ms:
                path_ms1, path_ms2, count_ms1, count_ms2 = reader.exportMSPair(
                    output_directory,
                    cfg.mz_decimals,
                    cfg.intensity_decimals,
                    header_only=bool(cfg.header_only),
                )
                op_add_output(self.dp, path_ms1)
                op_add_output(self.dp, path_ms2)
                logToUser(f"Exported MS1: {path_ms1} ({count_ms1} scans)")
                logToUser(f"Exported MS2: {path_ms2} ({count_ms2} scans)")
            if cfg.export_mgf:
                path_mgf, count_mgf = reader.exportMGF(
                    output_directory, cfg.mz_decimals, cfg.intensity_decimals
                )
                op_add_output(self.dp, path_mgf)
                logToUser(f"Exported MGF: {path_mgf} ({count_mgf} precursor candidates)")
            if cfg.build_ms_x:
                path_ms_x = reader.buildMSX(output_directory)
                op_add_output(self.dp, path_ms_x)
                logToUser(f"Built .ms.x: {path_ms_x}")



