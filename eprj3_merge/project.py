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
# Windows：文件打开了，读的时候碰上别的程序锁住的那一段，就是锁冲突（WinError 33）
LOCK_VIOLATION = 33 if os.name == "nt" else None
SECTIONS = ("boards", "schematics", "sheets", "pcbs", "panels")      # 工程索引里列出各类文档的部分


def _read(file: Path) -> bytes:
    """打开了却读不出时，Python 给的错误不带文件名，提示里就只剩「Permission denied」。补上文件名；
    Windows 上权限在打开时就查过了，这时只会是别的程序锁住了文件的一段，记成锁冲突，提示按占用说。"""
    try:
        return file.read_bytes()
    except PermissionError as exc:
        if exc.filename is not None:
            raise
        error = PermissionError(exc.errno, exc.strerror, str(file))
        if LOCK_VIOLATION:
            error.winerror = LOCK_VIOLATION
        raise error from exc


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
        """files 是相对路径 -> 内容。没有指明索引时，顶层应有且只有一个 .eprj3。"""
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
