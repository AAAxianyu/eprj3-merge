"""把合并结果写进输出目录，以及生成报告。"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path

from . import __version__
from .merge import Conflict, Result
from .project import Project
from .records import FormatError
from .verify import Verification


def fix_console() -> None:
    """Windows 上输出被重定向时，编码可能写不出中文（英文系统是 cp1252），这时改用 UTF-8；写得出中文的编码不动。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                "冲突".encode(stream.encoding)
                stream.reconfigure(errors="backslashreplace")
            except UnicodeError:
                stream.reconfigure(encoding="utf-8")


def _command(argv: list[str]) -> str:
    """可以原样粘贴运行的命令：程序名照这次运行的方式写，引号按系统的习惯加。"""
    program = ["eprj3-merge"] if Path(sys.argv[0]).stem == "eprj3-merge" else [Path(sys.executable).stem, "-m", "eprj3_merge"]
    return (subprocess.list2cmdline if os.name == "nt" else shlex.join)([*program, *argv])


def check_target(out: Path, inputs: list[Project]) -> dict[str, bytes]:
    """输出目录必须不存在、为空，或者内容与某一份输入完全一致。返回目录里现有的文件。"""
    if not out.exists():
        return {}
    if not out.is_dir():
        raise FormatError(f"输出位置 {out} 是一个文件，应该是目录")
    if not any(p for p in out.iterdir() if p.name != ".git"):
        return {}
    try:
        current = Project.load(out).files()
    except FormatError:
        current = None          # 不是工程，或者读不出来：都不能覆盖
    if not any(current == p.files() for p in inputs):
        raise FormatError(f"输出目录 {out} 不为空，没有覆盖；请换一个空目录，或者用与 base/ours/theirs 之一完全相同的工程目录")
    return current


def write(project: Project, out: Path, current: dict[str, bytes]) -> None:
    """先把所有要改的文件写成临时文件，全部成功后再逐个替换。"""
    files = project.files()
    staged = []
    try:
        for rel, data in files.items():
            if current.get(rel) == data:
                continue
            target = out / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".eprj3-merge.tmp")
            staged.append((tmp, target))
            tmp.write_bytes(data)
    except OSError:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        raise
    for tmp, target in staged:
        os.replace(tmp, target)
    for rel in current.keys() - files.keys():
        (out / rel).unlink()


def as_dict(result: Result, verification: Verification | None, status: str, exit_code: int, inputs: dict,
            argv: list[str]) -> dict:
    return {
        "tool_version": __version__,
        "status": status,
        "exit_code": exit_code,
        "inputs": inputs,
        "changes": result.stats,
        "normalized": result.normalized,
        "conflicts": [_conflict(c) for c in result.conflicts],
        "swept": result.swept,
        "renames": result.renames,
        "part_changes": result.part_changes,
        "renumber_command": (_command([*argv, "--renumber"])
                             if any(c.kind == "designator" for c in result.conflicts) else None),
        "repoured": result.stale_pours,
        "confirm": [_conflict(c) for c in result.confirm],
        "resolved": [_plain(r) for r in result.resolved],
        "notes": result.notes,
        "verification": None if verification is None else {
            "ok": verification.ok, "seconds": verification.seconds, "retries": verification.retries,
            "checks": [{"name": c.name, "ok": c.ok, "summary": c.summary, "problems": c.problems, "notes": c.notes,
                        **{k: getattr(c, k) for k in ("violations", "footprints") if getattr(c, k)}} for c in verification.checks]},
    }


def _conflict(c: Conflict) -> dict:
    skip = ("data", "target", "evidence")
    return {"id": c.id, **{k: _plain(v) for k, v in vars(c).items() if v is not None and k not in skip}, **_plain(c.data)}


def _plain(value):
    """换成 JSON 能表示的值；「这一边没有这个字段」写成文字。"""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value if isinstance(value, (str, int, float, bool, type(None))) else str(value)


def _value(value) -> str:
    text = "、".join(map(str, value)) if isinstance(value, list) else str(value)
    return text if len(text) <= 80 else text[:77] + "…"


TAKES = {"ours": "取 ours", "theirs": "取 theirs", "base": "取基线，两边的改动都不要", "stay": "新接的引脚留在原网络",
         ("same-new-net", "accept"): "确认是同一个网络", ("net-join", "accept"): "确认要把它们连起来", ("placement", "accept"): "确认就这样放",
         ("scope", "accept"): "放行", ("scope", "base"): "不要，退回基线"}


def as_text(report: dict) -> str:
    lines = []
    for rel, n in report["changes"].items():
        detail = "，".join(f"{k} {v}" for k, v in n.items() if v)
        lines.append(f"  {rel}：{detail or '无记录级改动'}")
    if lines:
        lines.insert(0, "改动的记录数（both 为两边都改过）：")
    if report["normalized"]:
        lines.append("客户端规范化（客户端保存时的改写，不是用户改动，按普通改动合并）：")
        for rel, n in report["normalized"].items():
            lines.append(f"  {rel}：" + "，".join(f"{k} {v} 处" for k, v in n.items()))
    for rel, what in report["swept"].items():
        lines.append(f"合并后没人再用、已清理（{rel}）：" + "、".join(what[:10]) + (f" 等 {len(what)} 个" if len(what) > 10 else ""))
    for item in report["renames"]:
        lines.append(f"  {item['kind']}：theirs 的 {item['designator']} 由 {item['from']} 改为 {item['to']}（{'、'.join(item['places'])}）")
    if report["conflicts"]:
        kinds = Counter(c["kind"] for c in report["conflicts"])
        lines.append(f"\n冲突 {len(report['conflicts'])} 处（{'，'.join(f'{k} {v}' for k, v in kinds.items())}）：")
        for n, c in enumerate(report["conflicts"], 1):
            lines.append(f"  {n}. {c['what']}" + (f" 的 {c['field']}" if c.get("field") and c["kind"] in ("field", "both-added") else ""))
            lines.append(f"     {c['where']}")
            lines.append(f"     {c['detail']}")
            if c["kind"] in ("field", "both-added", "delete-modify"):
                for side in ("base", "ours", "theirs"):
                    if side in c:
                        lines.append(f"     {side:7}{_value(c[side])}")
            if c.get("hint"):
                lines.append(f"     建议：{c['hint']}")
            lines.append(f"     标识：{c['id']}，" + (f"可裁决为 {' / '.join(c['choices'])}" if c["choices"] else "不能靠裁决解决，要改其中一份输入"))
    if report["renumber_command"]:
        lines.append(f"\n要自动改号，运行：\n  {report['renumber_command']}")
    check = report["verification"]
    if check:
        lines.append(f"\n复验（{check['seconds']} 秒）：")
        for c in check["checks"]:
            lines.append(f"  [{'通过' if c['ok'] else '不通过'}] {c['name']}：{c['summary']}")
            lines += [f"      - {p}" for p in c["problems"][:20]]
            if len(c["problems"]) > 20:
                lines.append(f"      - 其余 {len(c['problems']) - 20} 条见 JSON 报告")
            lines += [f"      提示：{p}" for p in c["notes"]]
        lines += [f"  注意：{r}" for r in check["retries"]]
    if report["resolved"]:
        lines.append(f"\n按裁决文件处理 {len(report['resolved'])} 处：")
        for n, item in enumerate(report["resolved"], 1):
            lines.append(f"  {n}. {item['what']}：{TAKES.get((item['kind'], item['take'])) or TAKES[item['take']]}（{item['id']}）")
            lines.append(f"     {item['detail']}" + "".join(f"；{side} {_value(item[side])}" for side in ("base", "ours", "theirs") if side in item))
            if item["dropped"]:
                lines.append(f"     放弃了：{'、'.join(item['dropped'][:8])}" + (f" 等 {len(item['dropped'])} 处" if len(item["dropped"]) > 8 else ""))
    if report["confirm"]:
        lines.append(f"\n需要确认 {len(report['confirm'])} 处（没有拦下；加 --strict 时按冲突处理）：")
        for n, item in enumerate(report["confirm"], 1):
            lines.append(f"  {n}. {item['detail']}")
            if item["pins"]:
                lines.append(f"     相连的引脚：{'、'.join(item['pins'][:12])}" + (f" 等 {len(item['pins'])} 个" if len(item["pins"]) > 12 else ""))
            elif item["places"]:
                lines.append("     位置：" + "；".join(f"{p['side']} 的 {p['what']}（{p['file']}）" for p in item["places"][:6])
                             + (f" 等 {len(item['places'])} 处" if len(item["places"]) > 6 else "") + "。相连的引脚要复验后才知道")
            lines.append(f"     标识：{item['id']}，确认过就在裁决文件里写 accept")
    lines += [f"提示：{n}" for n in report["notes"]]
    lines.append(f"\n{report['status']}")
    return "\n".join(lines).lstrip("\n")
