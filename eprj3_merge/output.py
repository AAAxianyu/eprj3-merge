"""把合并结果写进输出目录，以及生成报告。"""
from __future__ import annotations

import os
import shlex
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from .merge import Result
from .project import Project
from .verify import Verification


def check_target(out: Path, inputs: list[Project]) -> dict[str, bytes]:
    """输出目录必须不存在、为空，或者内容与某一份输入完全一致。返回目录里现有的文件。"""
    if not out.exists() or not any(p for p in out.iterdir() if p.name != ".git"):
        return {}
    current = Project.load(out).files()
    if not any(current == p.files() for p in inputs):
        raise FileExistsError(f"输出目录 {out} 里有别的内容；请换一个空目录，或者用与 base/ours/theirs 之一完全相同的工程目录")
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
    clean = lambda v: v if isinstance(v, (str, int, float, bool, type(None), dict, list)) else str(v)
    return {
        "status": status,
        "exit_code": exit_code,
        "inputs": inputs,
        "changes": result.stats,
        "normalized": result.normalized,
        "conflicts": [{k: clean(v) for k, v in asdict(c).items() if v is not None} for c in result.conflicts],
        "renames": result.renames,
        "renumber_command": (shlex.join(["eprj3-merge", *argv, "--renumber"])
                             if any(c.kind == "designator" for c in result.conflicts) else None),
        "repoured": result.stale_pours,
        "notes": result.notes,
        "verification": None if verification is None else {
            "ok": verification.ok, "seconds": verification.seconds,
            "checks": [{"name": c.name, "ok": c.ok, "summary": c.summary, "problems": c.problems, "notes": c.notes}
                       for c in verification.checks]},
    }


def _value(value) -> str:
    text = str(value)
    return text if len(text) <= 80 else text[:77] + "…"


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
    lines += [f"提示：{n}" for n in report["notes"]]
    lines.append(f"\n{report['status']}")
    return "\n".join(lines).lstrip("\n")
