"""命令行入口。"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

from . import __version__
from .project import Project
from .records import FormatError


def cmd_inspect(args) -> int:
    """列出工程里的文档和各类记录的数量。"""
    project = Project.load(args.project)
    print(f"{project.index_name}：{len(project.sources)} 个源文件，另有 {len(project.others)} 个文件原样保留")
    for rel, src in project.sources.items():
        kinds = Counter(doc.doc_type for doc in src.documents)
        print(f"\n{rel}  " + "，".join(f"{k} {n}" for k, n in kinds.most_common()))
        for doc in src.documents:
            if doc.doc_type in ("PCB", "SCH_PAGE", "PANEL"):
                types = Counter(rec.type for rec in doc.live().values())
                print(f"  {doc.doc_type} {doc.uuid}：" + "，".join(f"{k} {n}" for k, n in types.most_common(8)))
    return 0


def cmd_roundtrip(args) -> int:
    """读入再序列化，逐字节与原文件比较；不写任何文件。"""
    path = Path(args.project)
    project = Project.load(path)
    root = path if path.is_dir() else path.parent
    files = project.files()
    bad = [rel for rel, data in files.items() if (root / rel).read_bytes() != data]
    for rel in bad:
        print(f"不一致：{rel}")
    count = sum(1 for src in project.sources.values() for _ in src.lines())
    print(f"{len(files)} 个文件、{count} 条记录，不一致 {len(bad)} 个")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eprj3-merge", description="嘉立创EDA .eprj3 工程的并行改动合并工具（开发中）")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(required=True, metavar="命令")
    for name, func in (("inspect", cmd_inspect), ("roundtrip", cmd_roundtrip)):
        cmd = sub.add_parser(name, help=func.__doc__.strip())
        cmd.add_argument("project", help="工程目录或其中的 .eprj3 文件")
        cmd.set_defaults(func=func)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FormatError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
