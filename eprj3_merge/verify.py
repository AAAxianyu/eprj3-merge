"""合并后的复验。基线、ours、theirs 先各测一遍，合并结果只看新增的问题。判据见 docs/verification.md。"""
from __future__ import annotations

import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import eda
from .merge import Result
from .netcompare import compare, compare_props, desync
from .observe import Observation, observe
from .project import Project


DRC_UNIT = 0.254        # 违例明细里的距离以 10 mil 为单位：规则写 4.0157 mil，明细给 0.40157


@dataclass
class Check:
    name: str
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    summary: str = ""

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class Verification:
    checks: list[Check]
    seconds: float

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)


def added(base: Counter, ours: Counter, theirs: Counter, merged: Counter) -> Counter:
    """合并结果里比「两边各自带来的」还多出的部分。"""
    out = Counter()
    for key, n in merged.items():
        b, o, t = base[key], ours[key], theirs[key]
        extra = n - max(o, t, o + t - b)
        if extra > 0:
            out[key] = extra
    return out


def verify(base: Project, ours: Project, theirs: Project, result: Result) -> Verification:
    start = time.time()
    merged = result.project
    copies = (base, ours, theirs, merged)
    files = [p.files() for p in copies]
    pages = {doc.uuid for rel, src in merged.sources.items() if files[3][rel] != files[0].get(rel)
             for doc in src.documents if doc.doc_type == "SCH_PAGE"}
    unique = [next(i for i in range(4) if files[i] == files[n]) for n in range(4)]     # 内容相同的副本只测一次
    with ThreadPoolExecutor(4) as pool:
        formats = pool.submit(check_format, *copies)
        jobs = {i: pool.submit(observe, copies[i], pages) for i in set(unique)}
        seen = [jobs[i].result() for i in unique]
        checks = [formats.result(), check_untouched(seen)]
    _apply_renames(seen, result, merged, unique)
    checks += [check_connections(seen), check_sync(seen, merged), check_drc(seen)]
    return Verification(checks, round(time.time() - start, 1))


def _boards(project: Project) -> dict[str, str]:
    """原理图或 PCB 的 uuid -> 所属板子（没有板子时就是它自己）。"""
    profile = project.index.data.get("profile") or {}
    return {uuid: item.get("board") or uuid for kind in ("schematics", "pcbs") for uuid, item in (profile.get(kind) or {}).items()}


def _apply_renames(seen: list[Observation], result: Result, merged: Project, unique: list[int]) -> None:
    """合并时给 theirs 的新器件换过唯一 ID 或位号；换算到 theirs 的观测里，四份才对得上。"""
    if not result.renames:
        return
    boards = _boards(merged)
    theirs = seen[2]
    for item in result.renames:
        for uuid, props in theirs.props.items():
            if boards.get(uuid, uuid) != item["scope"]:
                continue
            nets = theirs.schematics.get(uuid, theirs.pcbs.get(uuid))
            if item["kind"] == "唯一 ID" and item["from"] in nets:
                nets[item["to"]] = nets.pop(item["from"])
                props[item["to"]] = props.pop(item["from"])
            if item["kind"] == "位号":
                old = {c for side in seen[:2] for u, p in side.props.items() if u == uuid for c in p}
                for comp, values in props.items():
                    if values.get("Designator") == item["from"] and comp not in old:
                        values["Designator"] = item["to"]


def check_format(*copies: Project) -> Check:
    """官方格式校验（宽松模式）。只查内容与两边都不同的文件。"""
    check = Check("格式校验")
    base, ours, theirs, merged = copies
    with tempfile.TemporaryDirectory(prefix="eprj3-merge-") as tmp:
        jobs = []
        for rel, src in merged.sources.items():
            data = src.dump()
            if any(rel in p.sources and p.sources[rel].dump() == data for p in (ours, theirs)):
                continue
            for n, project in enumerate(copies):
                if rel in project.sources:
                    path = Path(tmp) / f"{n}" / f"{len(jobs)}{Path(rel).suffix}"
                    path.parent.mkdir(exist_ok=True)
                    path.write_bytes(project.sources[rel].dump())
                    jobs.append((rel, n, path))
        with ThreadPoolExecutor(4) as pool:
            reports = list(pool.map(lambda job: eda.validate(job[2], lenient=True), jobs))
    counts: dict[str, list[Counter]] = {}
    text = {}
    for (rel, n, _), report in zip(jobs, reports):
        keys = [((p.get("code"), p.get("type"), p.get("id"), p.get("field")), p.get("message"))
                for p in report["problems"] if p.get("severity") == "error"]
        text.update(keys)
        counts.setdefault(rel, [Counter() for _ in range(4)])[n] = Counter(k for k, _ in keys)
    for rel, sides in counts.items():
        for key, n in added(*sides).items():
            code, type_, id_, _ = key
            check.problems.append(f"{rel}：{code} {type_ or ''} {id_ or ''} {text[key]}" + (f" ×{n}" if n > 1 else ""))
    check.summary = (f"{len(counts)} 个合并过的文件，新增错误 {len(check.problems)} 条" if counts
                     else "每个文件都与某一边完全相同，不用再校验")
    return check


def check_untouched(seen: list[Observation]) -> Check:
    check = Check("打开后文件未被改写")
    before = set(seen[1].changed_on_open) | set(seen[2].changed_on_open)
    for rel in seen[3].changed_on_open:
        (check.notes if rel in before else check.problems).append(
            f"编辑器打开工程时改写了 {rel}" + ("（单边副本也会这样）" if rel in before else "，多半是位号或唯一 ID 重复"))
    check.summary = "无界面打开后，文件与写出的一致" if not seen[3].changed_on_open else f"{len(seen[3].changed_on_open)} 个文件被改写"
    return check


def check_connections(seen: list[Observation]) -> Check:
    check = Check("逐网络引脚比较")
    names = {**seen[0].names, **seen[2].names, **seen[1].names, **seen[3].names}
    pins = 0
    for kind, title in (("schematics", "原理图"), ("pcbs", "PCB")):
        maps = [getattr(s, kind) for s in seen]
        for uuid in sorted(set().union(*maps)):
            findings = compare(*(m.get(uuid, {}) for m in maps), names)
            findings += compare_props(*(s.props.get(uuid, {}) for s in seen), names)
            pins += sum(map(len, maps[3].get(uuid, {}).values()))
            for f in findings:
                (check.problems if f.fatal else check.notes).append(f"{title}：{f.text}")
    check.summary = f"核对 {pins} 个引脚，不符 {len(check.problems)} 处"
    return check


def check_sync(seen: list[Observation], merged: Project) -> Check:
    """原理图与 PCB 是否对得上。单边副本里已有的只提示，合并新引入的才算不通过。"""
    check = Check("原理图与 PCB 同步")
    boards = _boards(merged)
    known = 0
    for pcb in sorted(seen[3].pcbs):
        for sch in sorted(seen[3].schematics):
            if boards.get(pcb) != boards.get(sch) or pcb not in boards:
                continue
            gaps = [desync(s.schematics.get(sch, {}), s.pcbs.get(pcb, {})) for s in seen[1:]]
            for key, text in gaps[2].items():
                if key in gaps[0] or key in gaps[1]:
                    known += 1
                else:
                    comp, pin = key
                    check.problems.append(f"{seen[3].names.get(comp, comp)}" + (f".{pin}" if pin != "*" else "") + f"：{text}")
    if known:
        check.notes.append(f"有 {known} 处原理图与 PCB 不一致，合并前的副本里就有")
    check.summary = f"新增不一致 {len(check.problems)} 处，原有 {known} 处"
    return check


def check_drc(seen: list[Observation]) -> Check:
    check = Check("DRC 只看新增")
    none = Counter()
    total = 0
    for pcb in sorted(seen[3].pcbs):
        sides = [s.pcb_drc.get(pcb, none) for s in seen]
        total += sum(sides[3].values())
        for key, n in added(*sides).items():
            item = seen[3].pcb_drc_items[pcb][key]
            where = item.get("position") or {}
            objects = " 与 ".join(f"{item.get(o + 'Type')} {item.get(o)}" for o in ("obj1", "obj2") if item.get(o))
            at = f"({where['x']:.1f}, {where['y']:.1f}) " if "x" in where else ""
            gap = (f"，间距 {item['minDistance'] * DRC_UNIT:.3f} mm，要求 {item['clearance'] * DRC_UNIT:.3f} mm"
                   if "clearance" in item else "")
            check.problems.append(f"{item.get('errorType')} {at}{objects}{gap}" + (f" ×{n}" if n > 1 else ""))
        # 同一网络在各副本里可能叫不同的名字，按引脚换算成合并后的名字再比飞线
        lines = []
        for s in seen[:3]:
            count = Counter()
            alias = _net_alias(s.pcbs.get(pcb, {}), seen[3].pcbs[pcb])
            for net, n in s.ratlines.get(pcb, none).items():
                count[alias.get(net, net)] += n
            lines.append(count)
        for net, n in added(*lines, seen[3].ratlines[pcb]).items():
            check.problems.append(f"网络 {net} 多了 {n} 条飞线（未布通）")
    for sch in sorted(seen[3].sch_drc):
        for key, n in added(*(s.sch_drc.get(sch, none) for s in seen)).items():
            check.problems.append(f"原理图 {key}")
    check.summary = f"合并后共 {total} 条，新增 {len(check.problems)} 条"
    return check


def _net_alias(side: dict, merged: dict) -> dict[str, str]:
    votes: dict[str, Counter] = {}
    for comp, pins in side.items():
        for pin, net in pins.items():
            now = merged.get(comp, {}).get(pin)
            if net and now:
                votes.setdefault(net, Counter())[now] += 1
    return {net: count.most_common(1)[0][0] for net, count in votes.items()}
