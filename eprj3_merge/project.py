"""读写整个 .eprj3 工程目录：索引、记录流源文件，以及其他原样保留的文件。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .records import FormatError, SourceFile

# 按记录流解析的后缀；其余文件按字节保留
SOURCE_SUFFIXES = {".esch2", ".epcb2", ".epan2", ".ecfg"}
IGNORED_DIRS = {".git"}
STAGED, ASIDE = ".eprj3-merge.tmp", ".eprj3-merge.old"      # 写出时用的：还没放好的新文件，挪到一边的旧文件
WINDOWS = os.name == "nt"
# Windows：别的程序独占打开着这个文件；打开了，读的时候碰上别的程序锁住的那一段
SHARING_VIOLATION, LOCK_VIOLATION = 32, 33
SECTIONS = ("boards", "schematics", "sheets", "pcbs", "panels")      # 工程索引里列出各类文档的部分


def _read(file: Path) -> bytes:
    """读一个文件。被拒绝时，Python 给的错误分不清是没有权限还是被别的程序占着：Windows 上打开文件走 C 运行库，
    只剩「拒绝访问」；打开了却读不出时连文件名都没有。这里补上文件名；Windows 上再查清是不是被占用，
    是的话记下系统的错误码，提示就按占用说。"""
    try:
        return file.read_bytes()
    except PermissionError as exc:
        if getattr(exc, "winerror", None):
            raise
        error = PermissionError(exc.errno, exc.strerror, str(file))
        if WINDOWS:
            code = LOCK_VIOLATION if exc.filename is None else _open_error(file)     # 打开了才读不出，只能是锁住了一段
            if code in (SHARING_VIOLATION, LOCK_VIOLATION):
                error.winerror = code
        raise error from exc


def _open_error(file: Path) -> int:
    """Windows：用系统调用以只读、不拦别人读写删的方式打开一次，返回系统的错误码，打得开就是 0。"""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateFileW(str(file), 0x80000000, 7, None, 3, 0, None)       # 只读；共享读、写、删；只开已有的
    if handle is None or handle == wintypes.HANDLE(-1).value:
        return ctypes.get_last_error()
    kernel32.CloseHandle(handle)
    return 0


class HalfWritten(FormatError):
    """工程目录里有写到一半留下的文件。"""


def check_finished(files, where: str) -> None:
    """写出到一半被强行结束的目录，一半是新的一半是旧的，不能当成一份输入：缺的图页会被当成这一边删掉了。
    新文件都放好了、只剩旧文件没删完的不算，旧文件不读就是；其中有删掉的图页时，看着和没放完的一样，还是拒绝。

    怎么恢复看有没有临时文件：写出时先把临时文件写齐，再挪旧文件，再逐个放进去，所以一个都不剩就是放完了。
    只删文件、不换文件的写出从头到尾没有临时文件，分不出删完没有，要用户自己看。"""
    left = sorted(rel for rel in files if rel.endswith(STAGED) or rel.endswith(ASIDE) and rel.removesuffix(ASIDE) not in files)
    if not left:
        return
    if any(rel.endswith(STAGED) for rel in left):
        how = (f"把 {ASIDE} 结尾的改回原来的名字（盖掉新的），删掉 {STAGED} 结尾的；上次新加、已经放好的文件旁边没有 {ASIDE}，"
               f"也要删掉，它们的修改时间和 {STAGED} 结尾的差不多")
    else:
        how = (f"没有 {STAGED} 结尾的，说明新文件已经放齐，删掉 {ASIDE} 结尾的，就是上次的合并结果。例外是上次只删文件、没有换过文件："
               f"先看该删的是不是都不在了，还有没删的，就把 {ASIDE} 结尾的改回原来的名字，再合并一次")
    raise HalfWritten(f"{where}：工程目录里有写到一半留下的文件：{'、'.join(left[:5])}{f' 等 {len(left)} 个' if len(left) > 5 else ''}。"
                      f"上次往这里写出时，进程被强行结束了。先用 Git 或备份把这个目录恢复原样，多出来的文件也删掉；没有的话，{how}")


@dataclass
class Index:
    """工程索引 <名称>.eprj3：单个 JSON 对象。"""

    raw: bytes
    data: dict

    @classmethod
    def parse(cls, raw: bytes) -> "Index":
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except ValueError as exc:
            raise FormatError(f"工程索引不是合法 JSON（{exc}）") from None
        if not isinstance(data, dict):
            raise FormatError("工程索引不是 JSON 对象")
        profile = data.get("profile") or {}
        if not isinstance(profile, dict):
            raise FormatError("工程索引的 profile 不是 JSON 对象")
        for name in SECTIONS:
            section = profile.get(name) or {}
            if not isinstance(section, dict) or not all(isinstance(v, dict) for v in section.values()):
                raise FormatError(f"工程索引的 profile.{name} 应该是「标识: 条目」的对象")
        return cls(raw, data)

    def dump(self) -> bytes:
        return self.raw

    def with_data(self, data: dict) -> "Index":
        """换一份内容，缩进、换行和结尾照原文件的写法。"""
        text = self.raw.decode("utf-8-sig")
        indent = None if "\n" not in text.strip() else len(text.split("\n")[1]) - len(text.split("\n")[1].lstrip(" "))
        raw = json.dumps(data, ensure_ascii=False, indent=indent)
        raw = (raw.replace("\n", "\r\n") if "\r\n" in text else raw) + text[len(text.rstrip()):]
        return Index(raw.encode("utf-8"), data)


@dataclass
class Project:
    index_name: str
    index: Index
    sources: dict[str, SourceFile] = field(default_factory=dict)   # 相对路径 -> 源文件
    others: dict[str, bytes] = field(default_factory=dict)         # 相对路径 -> 原始字节

    @classmethod
    def load(cls, path: str | Path) -> "Project":
        """path 可以是工程目录，也可以是其中的 .eprj3 索引文件。"""
        path = Path(path)
        if not path.exists():
            raise FormatError(f"找不到 {path}")
        if not path.is_dir() and path.suffix != ".eprj3":
            raise FormatError(f"{path} 不是工程目录，也不是 .eprj3 索引文件")
        root = path if path.is_dir() else path.parent
        files = {}
        for file in sorted(root.rglob("*")):
            rel = file.relative_to(root)
            if IGNORED_DIRS & set(rel.parts):
                continue
            if file.is_symlink():
                raise FormatError(f"工程目录里有符号链接，不处理：{rel}")
            if file.is_file():
                files[rel.as_posix()] = _read(file)
        return cls.from_files(files, None if path.is_dir() else path.name, str(path))

    @classmethod
    def from_files(cls, files: dict[str, bytes], index_name: str | None = None, where: str = "工程") -> "Project":
        """files 是相对路径 -> 内容，来自目录或者 Git 提交。没有指明索引时，顶层应有且只有一个 .eprj3。"""
        check_finished(files, where)
        files = {rel: data for rel, data in files.items() if not rel.endswith(ASIDE)}
        if index_name is None:
            found = [rel for rel in files if rel.endswith(".eprj3") and "/" not in rel]
            if not found:
                raise FormatError(f"{where} 不是 .eprj3 工程：顶层没有 .eprj3 索引文件")
            if len(found) > 1:
                raise FormatError(f"{where} 里有 {len(found)} 个 .eprj3 索引，分不清用哪一个：{'、'.join(sorted(found))}")
            index_name = found[0]
        try:
            project = cls(index_name, Index.parse(files[index_name]))
        except FormatError as exc:
            raise FormatError(f"{where} 的 {index_name}：{exc}") from None
        for rel, data in files.items():
            if rel == index_name:
                continue
            if Path(rel).suffix in SOURCE_SUFFIXES:
                try:
                    project.sources[rel] = SourceFile.parse(data)
                except FormatError as exc:
                    raise FormatError(f"{where} 的 {rel}：{exc}") from None
                if not project.sources[rel].documents:
                    raise FormatError(f"{where} 的 {rel}：文件里没有任何文档，可能没有写完整")
            else:
                project.others[rel] = data
        return project

    def files(self) -> dict[str, bytes]:
        """要写出的全部文件内容。"""
        out = {self.index_name: self.index.dump()}
        out.update({rel: src.dump() for rel, src in self.sources.items()})
        out.update(self.others)
        return out

    def save(self, root: str | Path) -> None:
        """写到一个不存在或为空的目录。"""
        root = Path(root)
        if root.exists() and any(root.iterdir()):
            raise FileExistsError(f"输出目录不为空：{root}")
        for rel, data in self.files().items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
