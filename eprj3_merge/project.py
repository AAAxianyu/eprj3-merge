"""读写整个 .eprj3 工程目录：索引、记录流源文件，以及其他原样保留的文件。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .records import FormatError, SourceFile

# 按记录流解析的后缀；其余文件按字节保留
SOURCE_SUFFIXES = {".esch2", ".epcb2", ".epan2", ".ecfg"}
IGNORED_DIRS = {".git"}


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
        return cls(raw, data)

    def dump(self) -> bytes:
        return self.raw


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
        if path.is_dir():
            found = sorted(p for p in path.glob("*.eprj3") if p.is_file())
            if len(found) != 1:
                raise FormatError(f"{path} 下应有且只有一个 .eprj3 索引，实际 {len(found)} 个")
            path = found[0]
        root = path.parent
        project = cls(path.name, Index.parse(path.read_bytes()))
        for file in sorted(root.rglob("*")):
            rel = file.relative_to(root)
            if IGNORED_DIRS & set(rel.parts) or file == path:
                continue
            if file.is_symlink():
                raise FormatError(f"工程目录里有符号链接，不处理：{rel}")
            if not file.is_file():
                continue
            data = file.read_bytes()
            if file.suffix in SOURCE_SUFFIXES:
                try:
                    project.sources[rel.as_posix()] = SourceFile.parse(data)
                except FormatError as exc:
                    raise FormatError(f"{rel}：{exc}") from None
            else:
                project.others[rel.as_posix()] = data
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
