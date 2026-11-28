import argparse
import json
from pathlib import Path
from typing import Sequence

from MSData import CConfig, CDataPack
from MSLogging import logGetError
from MSOperator import (op_finish_run, op_input_kind,
                         op_resolve_run_paths)
from MSSystem import CONFIG_PARAMETER_KEYS, IO_FILENAME_CONFIG, SOFTWARE_NAME, SOFTWARE_VERSION

class CFunctionConfig:

    def config2file(self, path, config):

        path_config = Path(path)
        if path_config.exists():
            raise FileExistsError(f"Configuration file already exists: {path_config.resolve()}")

        with open(path_config, 'w', encoding='utf-8') as f:
            f.write("# ApuExport configuration. Separate multiple input paths with semicolons.\n")
            f.write("runtimeDir=\n")
            f.write("runJson=\n")
            f.write("\n[input]\n")
            f.write("path=\n")
            f.write("\n[output]\n")
            f.write("dir=\n")
            f.write("\n[parameters]\n")
            f.write("summary=" + str(bool(config.summary)).lower() + '\n')
            f.write("exportMs=" + str(bool(config.export_ms)).lower() + '\n')
            f.write("exportMzml=" + str(bool(config.export_mzml)).lower() + '\n')
            f.write("exportMgf=" + str(bool(config.export_mgf)).lower() + '\n')
            f.write("headerOnly=" + str(bool(config.header_only)).lower() + '\n')
            f.write("pasefLevel=" + str(bool(config.pasef_level)).lower() + '\n')
            f.write("buildMsX=" + str(bool(config.build_ms_x)).lower() + '\n')
            f.write("centroid=" + str(bool(config.centroid)).lower() + '\n')
            f.write("workers=" + str(config.workers) + '\n')
            f.write("exportChunkSize=" + str(config.export_chunk_size) + '\n')
            f.write("mzDecimals=" + str(config.mz_decimals) + '\n')
            f.write("intensityDecimals=" + str(config.intensity_decimals) + '\n')

    def file2config(self, path, config):

        path_config = Path(path).expanduser().resolve()
        suffix = path_config.suffix.lower()
        if suffix not in {".txt", ".json"}:
            raise ValueError(f"Configuration must be a .txt or .json file: {path_config}")
        if suffix == ".json":
            try:
                text_config = path_config.read_text(encoding="utf-8-sig")
                payload = json.loads(text_config)
            except OSError as error:
                raise RuntimeError(f"Cannot read configuration file: {path_config}") from error
            except json.JSONDecodeError as error:
                raise ValueError(f"Invalid configuration JSON: {path_config}: {error.msg}") from error
            self.__soldierApplyPayload(payload, config)
        else:
            section = ""
            try:
                with open(path_config, 'r', encoding='utf-8-sig') as f:
                    for line_number, raw_line in enumerate(f.readlines(), 1):
                        line = raw_line.strip()
                        if not line or line.startswith("#") or line.startswith(";"):
                            continue
                        if line.startswith("[") and line.endswith("]"):
                            section = line[1:-1].strip().lower()
                            if section not in {"input", "output", "parameters"}:
                                raise ValueError(f"Unsupported TXT section at {path_config}:{line_number}: {section}")
                            continue

                        p_equal_sign = line.find('=')
                        if p_equal_sign == -1:
                            raise ValueError(f"TXT configuration requires key=value at {path_config}:{line_number}")
                        str_name = line[:p_equal_sign].strip()
                        str_value = line[p_equal_sign + 1:].strip()
                        if "." in str_name:
                            section_name, str_name = str_name.split(".", 1)
                            section_name = section_name.lower()
                        else:
                            section_name = section
                        self.__soldierParseLine(section_name, str_name, str_value, config, path_config, line_number)
            except OSError as error:
                raise RuntimeError(f"Cannot read configuration file: {path_config}") from error

            if not config.list_path_input:
                raise ValueError("Configuration requires input.path")

        config.path_config = str(path_config)

    def command2config(self, argv: Sequence[str], cfg: CConfig) -> None:

        parser = argparse.ArgumentParser(
            prog="ApuExport",
            description="Direct command-line mode. For file mode, pass one .txt or .json file.",
        )
        parser.add_argument("--input", action="append", required=True, help="Input path; repeat for multiple inputs")
        parser.add_argument("--output-dir", default="", help="Final result directory")
        parser.add_argument("--runtime-dir", default="", help="Temporary runtime directory")
        parser.add_argument("--run-json", default="", help="Execution receipt path")
        parser.add_argument("--summary", action="store_true")
        parser.add_argument("--export-ms", action="store_true")
        parser.add_argument("--export-mzml", action="store_true")
        parser.add_argument("--export-mgf", action="store_true")
        parser.add_argument("--header-only", action="store_true")
        parser.add_argument("--pasef-level", action="store_true")
        parser.add_argument("--build-ms-x", action="store_true")
        parser.add_argument("--centroid", action="store_true")
        parser.add_argument("--workers", type=int, default=cfg.workers)
        parser.add_argument("--export-chunk-size", type=int, default=cfg.export_chunk_size)
        parser.add_argument("--mz-decimals", type=int, default=cfg.mz_decimals)
        parser.add_argument("--intensity-decimals", type=int, default=cfg.intensity_decimals)
        command = parser.parse_args(list(argv))

        cfg.list_path_input = [path for path in command.input if path.strip()]
        if not cfg.list_path_input:
            parser.error("--input requires a non-empty path")
        cfg.path_input = cfg.list_path_input[0]
        cfg.path_output = command.output_dir
        cfg.path_runtime = command.runtime_dir
        cfg.path_run_json = command.run_json
        cfg.summary = int(command.summary)
        cfg.export_ms = int(command.export_ms)
        cfg.export_mzml = int(command.export_mzml)
        cfg.export_mgf = int(command.export_mgf)
        cfg.header_only = int(command.header_only)
        cfg.pasef_level = int(command.pasef_level)
        cfg.build_ms_x = int(command.build_ms_x)
        cfg.centroid = int(command.centroid)
        cfg.workers = self.__soldierInteger(command.workers, "workers", 0)
        cfg.export_chunk_size = self.__soldierInteger(command.export_chunk_size, "exportChunkSize", 1)
        cfg.mz_decimals = self.__soldierInteger(command.mz_decimals, "mzDecimals", 0)
        cfg.intensity_decimals = self.__soldierInteger(command.intensity_decimals, "intensityDecimals", 0)

    def __soldierParseLine(self, section, name, value, config, path_config, line_number):

        if section == "input" and name == "path":
            paths = [path.strip() for path in value.split(';') if path.strip()]
            config.list_path_input = paths
            config.path_input = paths[0] if paths else ""

        elif section == "output" and name == "dir":
            config.path_output = value

        elif not section and name == "runtimeDir":
            config.path_runtime = value

        elif not section and name == "runJson":
            config.path_run_json = value

        elif section == "parameters" and name == "summary":
            config.summary = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "exportMs":
            config.export_ms = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "exportMzml":
            config.export_mzml = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "exportMgf":
            config.export_mgf = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "headerOnly":
            config.header_only = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "pasefLevel":
            config.pasef_level = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "buildMsX":
            config.build_ms_x = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "centroid":
            config.centroid = int(self.__soldierBool(value, name))

        elif section == "parameters" and name == "workers":
            config.workers = self.__soldierInteger(value, name, 0)

        elif section == "parameters" and name == "exportChunkSize":
            config.export_chunk_size = self.__soldierInteger(value, name, 1)

        elif section == "parameters" and name == "mzDecimals":
            config.mz_decimals = self.__soldierInteger(value, name, 0)

        elif section == "parameters" and name == "intensityDecimals":
            config.intensity_decimals = self.__soldierInteger(value, name, 0)

        else:
            raise ValueError(f"Unsupported TXT key at {path_config}:{line_number}: {name}")

    def __soldierApplyPayload(self, payload: object, cfg: CConfig) -> None:

        if not isinstance(payload, dict):
            raise ValueError("Configuration root must be an object")
        input_value = payload.get("input")
        if not isinstance(input_value, dict):
            raise ValueError("Configuration requires input.path")
        raw_paths = input_value.get("paths")
        if isinstance(raw_paths, list):
            paths = [str(path).strip() for path in raw_paths if str(path).strip()]
        elif isinstance(input_value.get("path"), str):
            paths = [path.strip() for path in input_value["path"].split(';') if path.strip()]
        else:
            paths = []
        if not paths or not all(paths):
            raise ValueError("Configuration requires input.path")
        cfg.list_path_input = paths
        cfg.path_input = paths[0]

        output = payload.get("output") or {}
        if isinstance(output, str):
            output = {"dir": output}
        if not isinstance(output, dict):
            raise ValueError("Configuration output must be an object")
        cfg.path_output = str(payload.get("outputDir") or output.get("dir") or "")
        cfg.path_runtime = str(payload.get("runtimeDir") or "")
        cfg.path_run_json = str(payload.get("runJson") or "")

        parameters = payload.get("parameters") or {}
        if not isinstance(parameters, dict):
            raise ValueError("Configuration parameters must be an object")
        cfg.summary = int(self.__soldierBool(parameters.get("summary", cfg.summary), "summary"))
        cfg.export_ms = int(self.__soldierBool(parameters.get("exportMs", cfg.export_ms), "exportMs"))
        cfg.export_mzml = int(self.__soldierBool(parameters.get("exportMzml", cfg.export_mzml), "exportMzml"))
        cfg.export_mgf = int(self.__soldierBool(parameters.get("exportMgf", cfg.export_mgf), "exportMgf"))
        cfg.header_only = int(self.__soldierBool(parameters.get("headerOnly", cfg.header_only), "headerOnly"))
        cfg.pasef_level = int(self.__soldierBool(parameters.get("pasefLevel", cfg.pasef_level), "pasefLevel"))
        cfg.build_ms_x = int(self.__soldierBool(parameters.get("buildMsX", cfg.build_ms_x), "buildMsX"))
        cfg.centroid = int(self.__soldierBool(parameters.get("centroid", cfg.centroid), "centroid"))
        cfg.workers = self.__soldierInteger(parameters.get("workers", cfg.workers), "workers", 0)
        cfg.export_chunk_size = self.__soldierInteger(parameters.get("exportChunkSize", cfg.export_chunk_size), "exportChunkSize", 1)
        cfg.mz_decimals = self.__soldierInteger(parameters.get("mzDecimals", cfg.mz_decimals), "mzDecimals", 0)
        cfg.intensity_decimals = self.__soldierInteger(parameters.get("intensityDecimals", cfg.intensity_decimals), "intensityDecimals", 0)

    def __soldierBool(self, value: object, name: str) -> bool:

        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on"}:
                return True
            if normalized in {"0", "false", "no", "off"}:
                return False
        raise ValueError(f"parameters.{name} must be true or false")

    def __soldierInteger(self, value: object, name: str, minimum: int) -> int:

        try:
            result = int(value)
        except (TypeError, ValueError) as error:
            raise ValueError(f"parameters.{name} must be an integer") from error
        if result < minimum:
            raise ValueError(f"parameters.{name} must be >= {minimum}")
        return result


class CFunctionCheck:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def checkInput(self) -> None:

        op_resolve_run_paths(self.dp)
        paths = self.dp.myRUN.list_path_input
        for path_input in paths:
            if not path_input.exists():
                logGetError(f"<TaskCheck> Input path does not exist: {path_input}")
        self.dp.myRUN.list_type_input = [op_input_kind(path_input) for path_input in paths]
        self.dp.myRUN.type_input = self.dp.myRUN.list_type_input[0]
        self.dp.myRUN.path_output.mkdir(parents=True, exist_ok=True)

    def checkPlan(self) -> None:

        cfg = self.dp.myCFG
        if not (cfg.summary or cfg.export_ms or cfg.export_mzml or cfg.export_mgf or cfg.build_ms_x):
            logGetError("<TaskCheck> Select at least one export action.")
        if len(set(self.dp.myRUN.list_type_input)) != 1:
            logGetError("<TaskCheck> Use one input type per export run.")
        if cfg.summary and any(kind in {"mzml", "mgf"} for kind in self.dp.myRUN.list_type_input):
            logGetError("<TaskCheck> Summary is available only for vendor data or an existing MS1/MS2 pair.")
        if self.dp.myRUN.type_input == "msx" and (cfg.summary or cfg.centroid):
            logGetError("<TaskCheck> MSX input supports MS1/MS2, mzML, MGF and MSX copy; use vendor input for summary or centroiding.")
        if self.dp.myRUN.type_input == "ms_pair" and len(self.dp.myRUN.list_path_input) != 1:
            logGetError("<TaskCheck> Specify one .ms1 or .ms2 path; ApuExport resolves its paired file automatically.")
        if cfg.pasef_level and any(kind != "d" for kind in self.dp.myRUN.list_type_input):
            logGetError("<TaskCheck> pasefLevel is supported only for Bruker timsTOF .d input.")
        if self.dp.myRUN.type_input == "pparse" and (cfg.summary or cfg.export_mzml or cfg.pasef_level):
            logGetError("<TaskCheck> pParse input supports only MS1/MS2, MGF, and .ms.x output.")


class CFunctionReceipt:

    def __init__(self, inputDP: CDataPack):

        self.dp = inputDP

    def writeReceipt(self, error=None) -> None:

        op_finish_run(self.dp, error)
        path_receipt = self.dp.myRUN.path_run_json
        if path_receipt is None:
            return
        path_receipt.parent.mkdir(parents=True, exist_ok=True)
        success = error is None
        payload = {
            "schemaVersion": 1,
            "tool": SOFTWARE_NAME,
            "version": SOFTWARE_VERSION,
            "status": "completed" if success else "failed",
            "success": success,
            "startedAt": self.dp.myRUN.time_start,
            "finishedAt": self.dp.myRUN.time_end,
            "configPath": self.dp.myCFG.path_config,
            "input": {
                "path": str(self.dp.myRUN.path_input) if self.dp.myRUN.path_input else None,
                "kind": self.dp.myRUN.type_input or None,
                "paths": [str(item) for item in self.dp.myRUN.list_path_input],
                "kinds": list(self.dp.myRUN.list_type_input),
            },
            "output": {"location": str(self.dp.myRUN.path_output) if self.dp.myRUN.path_output else None},
            "outputs": [{"path": str(item)} for item in self.dp.myRUN.list_path_output],
            "error": {"message": str(error)} if error else None,
        }
        # Windows 运行目录可能经过重定向，无法在同一目录内重命名或替换文件。
        # 回执文件较小，因此直接写入目标文件。
        path_receipt.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


