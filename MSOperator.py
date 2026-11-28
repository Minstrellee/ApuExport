from datetime import datetime, timezone
from pathlib import Path

from MSData import CDataPack
from MSSystem import (
    IO_FILENAME_RUN_JSON,
    IO_SUFFIX_BRUKER,
    IO_SUFFIX_MGF,
    IO_SUFFIX_MZML,
    IO_SUFFIX_MS1,
    IO_SUFFIX_MS2,
    IO_SUFFIX_MS_X,
    IO_SUFFIX_RAW,
    IO_SUFFIX_WIFF,
)
from MSTool import toolGetRuntimeDir, toolResolvePath


def op_init_run(dp: CDataPack, path_config: str = "") -> None:

    dp.myCFG.path_config = str(Path(path_config).resolve()) if path_config else ""
    dp.myRUN.time_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dp.myRUN.list_path_output.clear()
    dp.myRUN.list_path_input.clear()
    dp.myRUN.list_type_input.clear()
    dp.myRUN.error = ""


def op_add_output(dp: CDataPack, path: Path) -> None:

    # 同一产物可能被多个导出步骤引用，回执里只保留一条绝对路径。
    resolved = Path(path).resolve()
    if resolved not in dp.myRUN.list_path_output:
        dp.myRUN.list_path_output.append(resolved)


def op_finish_run(dp: CDataPack, error=None) -> None:

    dp.myRUN.time_end = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dp.myRUN.error = "" if error is None else str(error)


def op_resolve_run_paths(dp: CDataPack) -> None:

    cfg = dp.myCFG
    # 文件模式和命令行模式统一到同一组运行路径，后续 Task 不再区分来源。
    input_values = list(cfg.list_path_input) or ([cfg.path_input] if cfg.path_input.strip() else [])
    path_input = Path(input_values[0]).expanduser().resolve()
    path_output = toolResolvePath(cfg.path_output) if cfg.path_output else path_input.parent
    path_runtime = toolGetRuntimeDir(cfg.path_runtime or None)
    path_run_json = toolResolvePath(cfg.path_run_json) if cfg.path_run_json else path_runtime / IO_FILENAME_RUN_JSON
    dp.myRUN.path_input = path_input
    dp.myRUN.list_path_input = [Path(value).expanduser().resolve() for value in input_values]
    dp.myRUN.path_output = path_output
    dp.myRUN.path_runtime = path_runtime
    dp.myRUN.path_run_json = path_run_json


def op_input_kind(path_input: Path) -> str:

    if path_input.is_file() and path_input.name.lower().endswith(IO_SUFFIX_MS_X):
        return "msx"
    if path_input.is_file() and path_input.suffix.lower() == ".pfc":
        return "pparse"
    if path_input.is_file() and path_input.suffix.lower() == IO_SUFFIX_RAW:
        return "raw"
    if path_input.is_file() and path_input.suffix.lower() == IO_SUFFIX_WIFF:
        return "wiff"
    if path_input.is_file() and path_input.suffix.lower() == IO_SUFFIX_MZML.lower():
        return "mzml"
    if path_input.is_file() and path_input.suffix.lower() == IO_SUFFIX_MGF:
        return "mgf"
    if path_input.is_file() and path_input.suffix.lower() in (IO_SUFFIX_MS1, IO_SUFFIX_MS2):
        return "ms_pair"
    if path_input.is_dir() and path_input.suffix.lower() == IO_SUFFIX_BRUKER:
        return "d"
    raise ValueError(
        "Input must be a pParse .pfc bundle, Thermo .raw file, Bruker .d directory, SCIEX .wiff file, "
        f"mzML/MGF file, existing .ms1/.ms2 file, or .ms.x file: {path_input}"
    )

