
from __future__ import annotations

import sys
import tempfile
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from xml.sax.saxutils import escape as xml_escape

from MSSystem import (
    PATH_DIR_APUX,
    PATH_DIR_INTERNAL,
    PATH_DIR_LIB,
    PATH_DIR_RUNTIME,
    PATH_DIR_TOOL_RUNTIME,
)


class CToolCountingUtf8Writer:

    def __init__(self, input_handle):

        self.handle = input_handle
        self.offset = 0
        self.sha1 = hashlib.sha1()

    def write(self, text: str) -> None:

        # 写入当前对象。
        data = text.encode("utf-8")
        self.handle.write(data)
        self.sha1.update(data)
        self.offset += len(data)

    def tell(self) -> int:

        # 返回当前累计写入的 UTF-8 字节数。
        return self.offset

    def checksum(self) -> str:

        # 返回已写入内容的校验值。
        return self.sha1.hexdigest()


def toolGetParentDirs(start: Path) -> Iterable[Path]:

    # 返回当前目录及其父目录，供资源查找使用。
    resolved = start.resolve()
    yield resolved
    yield from resolved.parents


def toolGetSharedDirs(start: Path, name: str, explicit: Optional[str] = None) -> List[Path]:

    # 源码运行和打包运行的目录不同，逐级寻找并按首次出现的顺序去重。
    # 查找并去重源码运行或打包运行可用的共享目录。
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser().resolve())
    candidates.extend(parent / name for parent in toolGetParentDirs(start))
    result: List[Path] = []
    seen = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key not in seen and candidate.is_dir():
            result.append(candidate)
            seen.add(key)
    return result


def toolGetRuntimeDir(explicit: Optional[str] = None) -> Path:

    # 临时分片与默认执行回执使用运行目录，避免混入用户选择的结果目录。
    # 确定临时文件和默认回执使用的运行目录。
    path = toolResolvePath(explicit) if explicit else (
        Path.home() / "AppData" / "Local" / PATH_DIR_APUX / PATH_DIR_RUNTIME / PATH_DIR_TOOL_RUNTIME
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


def toolResolvePath(value: str | Path) -> Path:

    # Python 3.8 on Windows may leave a nonexistent relative path unresolved.
    return Path(os.path.abspath(str(Path(value).expanduser())))


def toolGetProgramDir() -> Path:

    # 返回当前程序或打包文件所在目录。
    return Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent


def toolGetInternalDir(program_dir: Path) -> Path:

    # 返回打包程序内部资源目录。
    path_meipass = getattr(sys, "_MEIPASS", None)
    return Path(path_meipass).resolve() if path_meipass else program_dir


def toolFindVendorLibDirs(program_dir: Path, explicit: Optional[str] = None) -> List[Path]:

    # 查找厂商 SDK 所在目录。
    path_internal = toolGetInternalDir(program_dir)
    candidates = [
        path_internal / PATH_DIR_LIB,
        program_dir / PATH_DIR_INTERNAL / PATH_DIR_LIB,
        *toolGetSharedDirs(program_dir, PATH_DIR_LIB, explicit),
    ]
    result: List[Path] = []
    seen = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key not in seen:
            result.append(candidate)
            seen.add(key)
    return result


def toolCreateTemporaryDir(prefix: str, runtime_path: Optional[str] = None) -> Path:

    # 处理tooltemporary目录。
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(toolGetRuntimeDir(runtime_path))) )


def toolConvertSafeText(value: object) -> str:

    # 将厂商对象或异常值安全转换为文本。
    if value is None:
        return ""
    try:
        return str(value).replace("\r", "\\r").replace("\n", "\\n").replace("\t", " ")
    except Exception:
        return "<unprintable>"


def toolConvertJsonSafeValue(value: Any, bytes_preview: int = 96) -> Any:

    # 将值转换为 JSON 可序列化的基本类型。
    if value is None:
        return None
    if isinstance(value, bytes):
        preview = value[:bytes_preview].hex()
        if len(value) > bytes_preview:
            preview += "...<truncated>"
        return {"type": "bytes", "length": len(value), "hex_preview": preview}
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return None if value != value else value
    if isinstance(value, dict):
        return {toolConvertSafeText(key): toolConvertJsonSafeValue(item, bytes_preview) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [toolConvertJsonSafeValue(item, bytes_preview) for item in value]
    try:
        item = value.item()
        if item is not value:
            return toolConvertJsonSafeValue(item, bytes_preview)
    except Exception:
        pass
    try:
        is_missing = value != value
        if isinstance(is_missing, bool) and is_missing:
            return None
    except Exception:
        pass
    return toolConvertSafeText(value)


def toolFormatTextValue(value: Any, max_len: int = 500) -> str:

    # 处理tool文本数值。
    if isinstance(value, bytes):
        preview = value[:48].hex()
        if len(value) > 48:
            preview += "...<truncated>"
        return f"<bytes length={len(value)} hex_preview={preview}>"
    safe = toolConvertJsonSafeValue(value)
    text = json.dumps(safe, ensure_ascii=False) if isinstance(safe, (dict, list)) else toolConvertSafeText(safe)
    return text[:max_len] + "...<truncated>" if len(text) > max_len else text

def toolGetDotNetProperties(obj: object, max_value_len: int = 4000) -> Dict[str, str]:

    # 处理tooldotnet属性。
    result: Dict[str, str] = {}
    if obj is None:
        return result
    try:
        properties = obj.GetType().GetProperties()
    except Exception:
        return result
    for prop in properties:
        name = toolConvertSafeText(getattr(prop, "Name", ""))
        try:
            if prop.GetIndexParameters().Length:
                continue
            text = toolConvertSafeText(prop.GetValue(obj, None))
            result[name] = text[:max_value_len] + "...<truncated>" if len(text) > max_value_len else text
        except Exception:
            continue
    return result


def toolGetDotNetMethodNames(obj: object) -> List[str]:

    # 读取tooldotnet方法。
    try:
        return sorted({toolConvertSafeText(method.Name) for method in obj.GetType().GetMethods()})
    except Exception:
        return []


def toolGetDotNetPropertyNames(obj: object) -> List[str]:

    # 读取 .NET 对象公开的属性名称。
    try:
        return sorted(toolConvertSafeText(prop.Name) for prop in obj.GetType().GetProperties())
    except Exception:
        return []


def toolGetDotNetTypeName(obj: object) -> str:

    # 返回 .NET 对象的类型名称。
    if obj is None:
        return "<None>"
    try:
        return toolConvertSafeText(obj.GetType().FullName)
    except Exception:
        return type(obj).__name__


def toolCallNoArg(obj: object, name: str) -> Optional[object]:

    # 处理tool调用noarg。
    try:
        return getattr(obj, name)()
    except Exception:
        return None


def toolGetDotNetCollectionItems(value: object, max_items: int = 10000) -> List[str]:

    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    try:
        return [toolConvertSafeText(value[index]) for index in range(min(int(value.Length), max_items))]
    except Exception:
        pass
    try:
        return [toolConvertSafeText(item) for _, item in zip(range(max_items), value)]
    except Exception:
        return [toolConvertSafeText(value)]


def toolCallMethod(obj: object, name: str, *args: Any):

    # 处理tool调用方法。
    try:
        return getattr(obj, name)(*args), None
    except Exception as error:
        return None, error


def toolGetIntProperty(obj: object, name: str, default: int = 0) -> int:

    # 安全读取 .NET 对象的整数属性。
    try:
        return int(getattr(obj, name))
    except Exception:
        return default


def toolConvertFloatValue(value: Any) -> Optional[float]:

    # 将数字或含数字的文本安全转换为浮点数。
    if value is None:
        return None
    cleaned = "".join(char for char in str(value) if char.isdigit() or char in ".-+eE")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def toolEscapeXmlAttribute(value: Any) -> str:

    # 转义 XML 属性中的特殊字符。
    return xml_escape(toolConvertSafeText(value), {'"': "&quot;"})


def toolAppendTextFile(destination, source_path: str | Path) -> None:

    # 将 UTF-8 文本文件追加到已打开的目标文件。
    with open(source_path, "r", encoding="utf-8", newline="") as source:
        shutil.copyfileobj(source, destination)


def toolWriteBlock(handle, title: str) -> None:

    # 将结构化数据块写入目标文件。
    handle.write("\n" + "=" * 88 + "\n")
    handle.write(title + "\n")
    handle.write("=" * 88 + "\n")


def toolWriteKeyValues(handle, title: str, values: Dict[str, str]) -> None:

    # 按键值行格式写入文本文件。
    handle.write(f"\n[{title}]\n")
    if not values:
        handle.write("<unavailable>\n")
        return
    for key in sorted(values):
        handle.write(f"{key}\t{values[key]}\n")

