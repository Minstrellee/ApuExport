import ctypes
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sys

from MSSystem import SOFTWARE_NAME


path_log = "ApuExport.log"
LOG_PREFIX = f"[{SOFTWARE_NAME}]"
progress_active = False
progress_label = ""
progress_bucket = -1
progress_line_length = 0
progress_console_handle = None
progress_console_row = None
current_scope = "<Run>"


class CConsoleCoord(ctypes.Structure):

    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class CConsoleSmallRect(ctypes.Structure):

    _fields_ = [
        ("Left", ctypes.c_short),
        ("Top", ctypes.c_short),
        ("Right", ctypes.c_short),
        ("Bottom", ctypes.c_short),
    ]


class CConsoleScreenBufferInfo(ctypes.Structure):

    _fields_ = [
        ("Size", CConsoleCoord),
        ("CursorPosition", CConsoleCoord),
        ("Attributes", ctypes.c_ushort),
        ("Window", CConsoleSmallRect),
        ("MaximumWindowSize", CConsoleCoord),
    ]


class CLoggingError(RuntimeError):

    pass


def logSetPath(path):

    global path_log, progress_active, progress_label, progress_bucket, progress_line_length
    global progress_console_handle, progress_console_row, current_scope
    path_log = str(Path(path).expanduser().resolve())
    progress_active = False
    progress_label = ""
    progress_bucket = -1
    progress_line_length = 0
    progress_console_handle = None
    progress_console_row = None
    current_scope = "<Run>"


def logToUser(message: str) -> None:

    __soldierWrite("INFO", message, sys.stdout)


def logGetWarning(message: str) -> None:

    __soldierWrite("WARNING", message, sys.stderr)


def logGetError(message: str) -> None:

    logError(message)
    raise CLoggingError(message)


def logError(message: str) -> None:

    __soldierWrite("ERROR", message, sys.stderr)


def logProgress(label: str, current: int, total: int, final: bool = False, width: int = 20) -> None:

    global progress_active, progress_label, progress_bucket, progress_line_length
    if total <= 0:
        return
    total = int(total)
    current = max(0, min(int(current), total))
    ratio = current / total
    percent = int(ratio * 100)
    progress_label = f"Progress {label}"
    prefix = f"{LOG_PREFIX} {progress_label} "
    suffix = f" {percent:3d}% ({current}/{total})"
    terminal_width = shutil.get_terminal_size((120, 24)).columns
    maximum_bar_width = max(4, terminal_width - len(prefix) - len(suffix) - 2)
    width = max(4, min(int(width), maximum_bar_width))
    filled = min(width, int(width * ratio))
    bar = "#" * filled + "-" * (width - filled)
    text = f"{prefix}[{bar}]{suffix}"
    bucket = min(10, int(ratio * 10))
    should_refresh = final or label != progress_label or bucket > progress_bucket

    if should_refresh and __soldierWriteProgressLine(text, final):
        progress_active = not final
    elif final:
        try:
            print(text, file=sys.stdout, flush=True)
        except OSError:
            pass

    progress_label = label
    progress_bucket = bucket

    if final:
        # 中间进度不写日志，文件只保存该阶段的最终状态。
        __soldierAppend("INFO", text)
        progress_active = False
        progress_label = ""
        progress_bucket = -1
        progress_line_length = 0


def __soldierGetConsoleHandle():

    if sys.platform != "win32" or not bool(getattr(sys.stdout, "isatty", lambda: False)()):
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetConsoleScreenBufferInfo.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(CConsoleScreenBufferInfo),
        ]
        kernel32.SetConsoleCursorPosition.argtypes = [ctypes.c_void_p, CConsoleCoord]
        kernel32.WriteConsoleW.argtypes = [
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if handle in (None, ctypes.c_void_p(-1).value) or not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return None
        return handle
    except (AttributeError, OSError, ValueError):
        return None


def __soldierWriteProgressLine(text: str, final: bool) -> bool:

    global progress_console_handle, progress_console_row, progress_line_length
    handle = progress_console_handle or __soldierGetConsoleHandle()
    if handle is None:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        info = CConsoleScreenBufferInfo()
        if not kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
            return False
        if progress_console_row is None:
            progress_console_row = int(info.CursorPosition.Y)
        if not kernel32.SetConsoleCursorPosition(handle, CConsoleCoord(0, progress_console_row)):
            return False
        output = text + (" " * max(0, progress_line_length - len(text)))
        written = ctypes.c_ulong()
        if not kernel32.WriteConsoleW(handle, output, len(output), ctypes.byref(written), None):
            return False
        progress_console_handle = handle
        progress_line_length = len(text)
        if final:
            kernel32.WriteConsoleW(handle, "\r\n", 2, ctypes.byref(written), None)
            progress_console_handle = None
            progress_console_row = None
            progress_line_length = 0
        return True
    except (AttributeError, OSError, ValueError):
        return False


def __soldierFinishProgressLine() -> None:

    global progress_console_handle, progress_console_row, progress_line_length
    if progress_console_handle is not None:
        try:
            written = ctypes.c_ulong()
            ctypes.windll.kernel32.WriteConsoleW(
                progress_console_handle, "\r\n", 2, ctypes.byref(written), None,
            )
        except (AttributeError, OSError, ValueError):
            pass
    progress_console_handle = None
    progress_console_row = None
    progress_line_length = 0


def __soldierWrite(level: str, message: str, stream) -> None:

    global current_scope, progress_active, progress_line_length
    body = " ".join(str(message).splitlines()).strip()
    if body.startswith(LOG_PREFIX):
        body = body[len(LOG_PREFIX):].strip()
    if body.startswith("<") and ">" in body:
        scope_end = body.index(">") + 1
        scope = body[:scope_end]
        current_scope = scope
        detail = body[scope_end:].strip()
    else:
        scope = current_scope
        detail = body
    if level in ("WARNING", "ERROR"):
        severity = f"{level}:"
        if detail.upper().startswith(severity):
            detail = detail[len(severity):].strip()
        body = f"{scope} {severity} {detail}".rstrip()
    else:
        body = f"{scope} {detail}".rstrip()
    text = f"{LOG_PREFIX} {body}"
    if progress_active:
        __soldierFinishProgressLine()
        progress_active = False
    print(text, file=stream, flush=True)
    __soldierAppend(level, text)


def __soldierAppend(level: str, text: str) -> None:

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        log_path = Path(path_log)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"{timestamp} [{level}] {text}\n")
    except OSError as error:
        print(f"{LOG_PREFIX} {current_scope} WARNING: Cannot write log file {path_log}: {error}", file=sys.stderr, flush=True)


