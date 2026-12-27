"""合并后的复验。基线、ours、theirs 先各测一遍，合并结果只看新增的问题。判据见 docs/verification.md。"""
from __future__ import annotations

import copy
import json
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from . import eda
from .merge import OURS, THEIRS, Result, label, owner_id
from .netcompare import compare, compare_props, desync, is_auto
from .observe import STAMPS, Observation, _fill_owner, observe
from .project import Project
from .semantics import joined_nets, judge_split, net_split
from .space import layer_name


DRC_UNIT = 0.254        # 违例明细里的距离以 10 mil 为单位：规则写 4.0157 mil，明细给 0.40157


COPY_NAMES = ("基线", " ours ", " theirs ", "合并结果", "裁决后的 ours ", "裁决后的 theirs ")


@dataclass
class Check:
    name: str
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    summary: str = ""
    joined: list[tuple] = field(default_factory=list)      # (原理图或 PCB, uuid, 网络, 引脚)：两边各自新建的同名网络
    violations: list[dict] = field(default_factory=list)   # 新增的 DRC 违例，带坐标和两个对象的来源
    footprints: list[dict] = field(default_factory=list)   # 原理图和 PCB 上封装不同的器件，起点里就这样的不列
    mismatches: list[dict] = field(default_factory=list)   # 原理图和 PCB 对不上的引脚，按说法和来源分组，起点里就这样的不列
    renamed: list[dict] = field(default_factory=list)      # 一边在原理图上、另一边在 PCB 上把网络改成了同一个名字
    unplaced: list[str] = field(default_factory=list)      # 没有坐标或对象、画不了图的问题（飞线、整块板的网表错误一类）

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class Verification:
    checks: list[Check]
    seconds: float
    retries: list[str] = field(default_factory=list)
    unseen: list[dict] = field(default_factory=list)       # 合并改过、编辑器却不列出的 PCB 和图页：没有复验到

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


def verify(base: Project, ours: Project, theirs: Project, result: Result, observer=observe, sides=None, say=lambda text: None) -> Verification:
    """observer 可以换成带缓存的版本；历史重放时同一份工程会反复出现。say 收到一行行的进度。

    sides 是按裁决调整过的三份输入，连接关系的预期由它们推出。「单边原来就有」始终以原始输入为准：
    调整后的副本谁都没有见过，它自己带的问题不能拿来给合并结果开脱。
    """
    start = time.time()
    retries: list[str] = []
    merged = result.project
    copies = (base, ours, theirs, merged, *(sides or (base, ours, theirs))[1:])
    files = [p.files() for p in copies]
    pages = {doc.uuid for rel, src in merged.sources.items() if files[3][rel] != files[0].get(rel)
             for doc in src.documents if doc.doc_type == "SCH_PAGE"}
    unique = [next(i for i in range(6) if files[i] == files[n]) for n in range(6)]     # 内容相同的副本只测一次
    say(f"复验开始：校验格式，用编辑器打开 {len(set(unique))} 份工程（{'、'.join(COPY_NAMES[i].strip() for i in sorted(set(unique)))}）")
    with ThreadPoolExecutor(4) as pool:
        formats = pool.submit(check_format, copies[:4], retries, say)
        jobs = {i: pool.submit(eda.retry_crashed, lambda i=i: observer(copies[i], pages), f"打开{COPY_NAMES[i]}", retries, say)
                for i in set(unique)}
        names = {job: COPY_NAMES[i].strip() for i, job in jobs.items()}
        try:
            for n, job in enumerate(as_completed(names), 1):
                if not job.exception():         # 出错的由下面的 result() 抛出
                    say(f"{names[job]}：编辑器已给出网表和 DRC（{n}/{len(names)}）")
        except BaseException:           # 被中断：还没开始的不再开始，已经打开的会话做完手上这份就关掉
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        every = [jobs[i].result() for i in unique]
        seen, expected = every[:4], [every[0], every[4], every[5], every[3]]
        for group in (seen, expected):
            _apply_renames(group, result, merged)
        checks = [formats.result(), check_untouched(seen)]
    checks += [check_connections(expected, result), check_sync(seen, merged), check_footprints(seen, merged), check_drc(seen, result)]
    for c in checks:
        say(f"{c.name}：" + ("通过" if c.ok else f"不通过，{len(c.problems)} 处"))
    return Verification(checks, round(time.time() - start, 1), retries, not_opened(seen[3], result))


def not_opened(merged: Observation, result: Result) -> list[dict]:
    """合并改过、编辑器却没有列出的 PCB 和图页。编辑器不打开它们，网表和 DRC 都读不到，复验没有覆盖。"""
    if merged.listed is None:
        return []
    profile = result.project.index.data.get("profile") or {}
    found = sorted({(rel, *key) for rel, key, _ in result.origin if key[0] in ("PCB", "SCH_PAGE") and key[1] not in merged.listed},
                   key=lambda x: (x[1], x[0], x[2]))
    return [{"type": kind, "uuid": uuid, "file": rel,
             "title": (profile.get("pcbs" if kind == "PCB" else "sheets") or {}).get(uuid, {}).get("title") or uuid} for rel, kind, uuid in found]


def unseen_names(items: list[dict]) -> str:
    return "、".join(f"{'PCB' if d['type'] == 'PCB' else '图页'}「{d['title']}」" for d in items)


def _boards(project: Project) -> dict[str, str]:
    """原理图或 PCB 的 uuid -> 所属板子（没有板子时就是它自己）。"""
    profile = project.index.data.get("profile") or {}
    return {uuid: item.get("board") or uuid for kind in ("schematics", "pcbs") for uuid, item in (profile.get(kind) or {}).items()}


def _apply_renames(seen: list[Observation], result: Result, merged: Project) -> None:
    """合并时给 theirs 的新器件换过唯一 ID 或位号；换算到 theirs 的观测里，四份才对得上。"""
    if not result.renames:
        return
    boards = _boards(merged)
    theirs = seen[2] = copy.deepcopy(seen[2])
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


def check_format(copies: list[Project], retries: list[str], say) -> Check:
    """官方格式校验（宽松模式）。只查内容与两边都不同的文件。"""
    check = Check("格式校验")
    base, ours, theirs, merged = copies
    with eda.scratch() as tmp:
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
            reports = list(pool.map(lambda job: eda.retry_crashed(lambda: eda.validate(job[2], lenient=True), "校验格式", retries, say), jobs))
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
    """编辑器打开工程时会不会改写文件。单边副本打开时同样会有的改写，不算合并引入的；只更新索引时间戳的也不算。"""
    check = Check("打开时的改写只看新增")
    files = seen[3].changed_on_open
    harmless = {rel for rel, kind in seen[3].rewrites if kind == STAMPS}
    fresh = defaultdict(dict)
    for (rel, kind), n in sorted(added(*(s.rewrites for s in seen)).items()):
        if kind != STAMPS:
            fresh[rel][kind] = n
    for rel, kinds in fresh.items():
        why = "，多半是位号或唯一 ID 重复" if kinds.keys() & {"Designator", "Unique ID"} else ""
        what = "、".join(f"{kind} {n} 处" for kind, n in kinds.items())
        check.problems.append(f"编辑器打开合并结果时改写了 {rel}（{what}），单边副本没有这个现象{why}")
    known = [rel for rel in files if rel not in fresh and rel not in harmless]
    if not files:
        check.summary = "打开后文件与写出的完全一致"
    elif fresh:
        check.summary = f"合并引入的改写 {sum(sum(kinds.values()) for kinds in fresh.values())} 处"
    else:
        check.summary = "没有合并引入的改写"
        check.summary += f"；{len(known)} 个文件打开时会被编辑器改写，单边副本打开时同样如此" if known else ""
    check.notes += [f"{rel} 打开时会被编辑器改写，合并前的副本就是这样" for rel in known]
    check.notes += [f"{rel} 打开时编辑器会更新里面的时间戳，内容不变" for rel in files if rel in harmless]
    return check


def _designators(seen: list[Observation], uuid: str) -> dict[str, str]:
    """唯一 ID -> 位号，只在这一张原理图或 PCB 内有效：不同板子会用同样的唯一 ID。"""
    return {comp: props.get("Designator") or comp for n in (0, 2, 1, 3) for comp, props in seen[n].props.get(uuid, {}).items()}


def check_connections(seen: list[Observation], result: Result) -> Check:
    check = Check("逐网络引脚比较")
    pins = 0
    for kind, title in (("schematics", "原理图"), ("pcbs", "PCB")):
        maps = [getattr(s, kind) for s in seen]
        for uuid in sorted(set().union(*maps)):
            names = _designators(seen, uuid)
            findings = compare(*(m.get(uuid, {}) for m in maps), names)
            findings += compare_props(*(s.props.get(uuid, {}) for s in seen), names)
            pins += sum(map(len, maps[3].get(uuid, {}).values()))
            for f in findings:
                show = lambda found: [f"{names.get(c, c)}.{p}" for c, p in found]
                if f.kind == "joined":
                    check.joined.append((title, uuid, f.net, show(f.pins)))
                elif f.kind == "net-join":
                    old = {side: {_plain_net(n, names): whole for n, whole in nets.items()} for side, nets in f.old.items()}
                    conflict = joined_nets(result, title, uuid, f.net, old, show(f.pins))
                    if conflict:
                        check.problems.append(f"{conflict.detail}（裁决标识 {conflict.id}）")
                    else:
                        check.notes.append(f"{title}：{f.text}。已按裁决放行")
                elif f.kind == "net-split":
                    conflict = net_split(result, uuid, title, _plain_net(f.net, names), _plain_net(f.new_net, names), f.side,
                                         show(f.pins), show(f.attached), pins=True)
                    allowed = judge_split(result, conflict)
                    (check.notes if allowed else check.problems).append(
                        f"{title}：{conflict.detail}" + (f"。已按裁决 {conflict.id} 放行" if allowed else f"（裁决标识 {conflict.id}）"))
                elif f.fatal:
                    check.problems.append(f"{title}：{f.text}")
                else:
                    check.notes.append(f"{title}：{f.text}")
    check.summary = f"核对 {pins} 个引脚，不符 {len(check.problems)} 处"
    return check


def _plain_net(token: str, names: dict[str, str]) -> str:
    """比较器用「$自动:器件.引脚」称呼编辑器自动命名的网络，换成人能看懂的说法。"""
    if not token.startswith("$自动:"):
        return token
    comp, _, pin = token.removeprefix("$自动:").rpartition(".")
    return f"自动命名的网络（含 {names.get(comp, comp)}.{pin}）"


def _pairs(seen: list[Observation], merged: Project) -> list[tuple[str, str, dict[str, str]]]:
    """同一块板子的 (原理图, PCB, {唯一 ID: 位号})。"""
    boards = _boards(merged)
    return [(sch, pcb, {**_designators(seen, pcb), **_designators(seen, sch)})
            for pcb in sorted(seen[3].pcbs) for sch in sorted(seen[3].schematics) if pcb in boards and boards[pcb] == boards.get(sch)]


def check_sync(seen: list[Observation], merged: Project) -> Check:
    """原理图与 PCB 是否对得上。两份单边副本里都没有的不一致才算不通过；某一边带来的写进提示，起点就有的只计数。
    一边在原理图上、另一边在 PCB 上把网络改成同一个名字的，记进 renamed，见 _renamed_apart。"""
    check = Check("原理图与 PCB 同步")
    known = brought = 0
    for sch, pcb, names in _pairs(seen, merged):
        views = [(s.schematics.get(sch, {}), s.pcbs.get(pcb, {})) for s in seen]
        gaps = [desync(*view) for view in views]
        groups: dict[tuple, list[str]] = {}
        for key, text in gaps[3].items():
            comp, pin = key
            shown = names.get(comp, comp) + (f".{pin}" if pin != "*" else "")
            sides = ((OURS, gaps[1]), (THEIRS, gaps[2]))
            who = [side for side, gap in sides if gap.get(key) == text] or [side for side, gap in sides if key in gap]
            if not who:
                check.problems.append(f"{shown}：{text}")
            elif gaps[0].get(key) == text:
                known += 1
            else:
                brought += 1
                groups.setdefault((text, "both" if len(who) == 2 else who[0]), []).append(shown)
        for (text, side), pins in groups.items():
            check.mismatches.append({"what": text, "pins": pins, "from": side})
            check.notes.append(f"{text}：{_some(pins)}。{'ours 和 theirs' if side == 'both' else side} 的副本里就不一致，起点不是这样")
        check.renamed += _renamed_apart(views, names, sch, pcb)
    if len(check.notes) > 5:
        check.notes[5:] = [f"其余 {len(check.notes) - 5} 组见 JSON 报告里这一项的 mismatches"]
    check.summary = f"新增不一致 {len(check.problems)} 处" + (f"，某一边带来的 {brought} 处" if brought else "") + (f"，起点就有的 {known} 处" if known else "")
    return check


def _renamed_apart(views: list[tuple], names: dict[str, str], sch: str, pcb: str) -> list[dict]:
    """一边在原理图上、另一边在 PCB 上，各自把一些引脚改接到同一个名字的网络，而另一处的这些引脚不在这个网络上。
    合并后两处同名、引脚不同，各自的副本里都没有这个情况；和两边各自新建同名网络一个口径，交给「需要确认」。
    同一边在两处都改的、两边改在同一处的（那是逐网络比较里的「两个已有网络连在一起」）不算。
    「另一处不在这个网络上」：两处都有的器件里，有引脚在另一处不是这个网络；或者改接的全是只在一处有的器件。"""
    flat = [[{(comp, pin): net or "" for comp, pins in v.items() for pin, net in pins.items()} for v in view] for view in views]
    found = defaultdict(lambda: defaultdict(list))      # (网络, 0 原理图 / 1 PCB) -> {哪一边: [(引脚, 原来的网络)]}
    mirrored = defaultdict(lambda: defaultdict(set))    # (网络, 0 / 1) -> {哪一边: 两处都有的器件的引脚，另一处是不是也在这个网络上}
    for view in (0, 1):
        for key, net in sorted(flat[3][view].items()):
            old = flat[0][view].get(key, "")
            who = [side for side, n in ((OURS, 1), (THEIRS, 2)) if flat[n][view].get(key) == net]
            if not net or is_auto(net) or net == old or not who:
                continue
            side = "both" if len(who) == 2 else who[0]
            found[net, view][side].append((names.get(key[0], key[0]) + f".{key[1]}", old))
            if side != "both" and key[0] in views[3][1 - view]:
                mirrored[net, view][side].add(flat[3][1 - view].get(key) == net)
    apart = {(net, view): {side for side in found[net, view] if side != "both" and mirrored[net, view][side] != {True}}
             for net, view in found}
    out = []
    for net in sorted({net for net, view in apart if view == 0}):
        if not any(a != b for a in apart[net, 0] for b in apart.get((net, 1), ())):
            continue
        places = [{"side": side, "view": where, "old": sorted({old for _, old in pins}), "pins": [p for p, _ in pins]}
                  for view, where in ((0, "原理图"), (1, "PCB")) for side, pins in sorted(found[net, view].items())]
        said = "，".join(f"{p['view']}{' ' if p['view'] == 'PCB' else ''}上的 {net} 是 {'ours 和 theirs 都' if p['side'] == 'both' else p['side']} 改的，"
                        f"{_was(p['old'])}（{_some(p['pins'])}）" for p in places)
        out.append({"net": net, "schematic": sch, "pcb": pcb, "places": places, "pins": sorted({pin for p in places for pin in p["pins"]}),
                    "text": f"一边在原理图上、一边在 PCB 上把网络改成了同一个名字 {net}：{said}。两处同名，接的引脚不同"})
    return out


def _some(pins: list[str], most: int = 6) -> str:
    return "、".join(pins[:most]) + (f" 等 {len(pins)} 个" if len(pins) > most else "")


def _was(old: list[str]) -> str:
    """原来接在哪些网络上。空的是没有接，$ 开头的是编辑器自动起的名字。"""
    named = sorted({"自动命名的网络" if is_auto(n) else n for n in old if n})
    text = f"原来是 {'、'.join(named)}" if named else ""
    if "" in old:
        text += "，有的原来没有接" if named else "原来没有接"
    return text


def _footprints(one: Observation, uuid: str) -> dict[str, str]:
    """{位号: 封装名}。几个部件共用位号时放在一起，其中没有写封装的不算。"""
    out: dict[str, set] = {}
    for part in one.props.get(uuid, {}).values():
        if part.get("Designator"):
            out.setdefault(part["Designator"], set()).add(part.get("FootprintName") or "")
    return {name: "、".join(sorted(filter(None, used))) for name, used in out.items()}


def check_footprints(seen: list[Observation], merged: Project) -> Check:
    """同一个位号在原理图和 PCB 上用的封装是不是同一种，按编辑器给出的名字比。合并凑出来的才算不通过；某一边带来的只提示。

    按位号而不按唯一 ID 对应：没有同步过的工程里，同一个唯一 ID 在两处可以是不相干的器件（gps_tracker 就是），那由同步检查管。
    """
    check = Check("原理图与 PCB 封装")
    total = known = 0
    for sch, pcb, _ in _pairs(seen, merged):
        both = [(_footprints(s, sch), _footprints(s, pcb)) for s in seen]
        base, ours, theirs, now = ({name: (a[name], b[name]) for name in a.keys() & b.keys()} for a, b in both)
        total += len(now)
        for name, pair in sorted(now.items()):
            if pair[0] == pair[1]:
                continue
            if base.get(name) == pair:
                known += 1
                continue
            who = [side for side, found in ((OURS, ours), (THEIRS, theirs)) if found.get(name) == pair]
            check.footprints.append({"designator": name, "schematic": pair[0], "pcb": pair[1], "from": "both" if len(who) == 2 else who[0] if who else None})
            text = f"{name}：" + "，".join(f"{where}{f'是 {used}' if used else '没有封装'}" for where, used in zip(("原理图上", "PCB 上"), pair))
            if who:
                check.notes.append(f"{text}。{' 和 '.join(who)} 的副本里就不一致，起点不是这样")
            else:
                check.problems.append(f"{text}，两份副本里都不是这样")
    brought = len(check.notes)
    if brought > 5:
        check.notes[5:] = [f"其余 {brought - 5} 个见 JSON 报告里这一项的 footprints"]
    check.summary = f"核对 {total} 个位号，合并新增的不一致 {len(check.problems)} 个" + (f"，某一边带来的 {brought} 个" if brought else "") + (f"，起点就有的 {known} 个" if known else "")
    return check


def check_drc(seen: list[Observation], result: Result) -> Check:
    check = Check("DRC 只看新增")
    none = Counter()
    total = 0
    fills = _fill_owner(result.project)
    for pcb in sorted(seen[3].pcbs):
        sides = [s.pcb_drc.get(pcb, none) for s in seen]
        total += sum(sides[3].values())
        for key, n in added(*sides).items():
            item = seen[3].pcb_drc_items[pcb][key]
            found = _locate(item, pcb, result, fills.get(pcb, {}))
            check.violations.append(found)
            at = f"{'、'.join(found['layer_names'])} ({found['x']:g}, {found['y']:g})：" if "x" in found else ""
            objects = " 与 ".join(o["what"] for o in found["objects"])
            gap = f"，间距 {found['gap_mm']:.3f} mm，要求 {found['required_mm']:.3f} mm" if "gap_mm" in found else ""
            said = f"（编辑器的说明：{found['explanation']}）" if "explanation" in found else ""
            check.problems.append(" ".join(filter(None, (found["rule"], f"{at}{objects}{gap}"))) + said + (f" ×{n}" if n > 1 else ""))
            if "x" not in found or not found["objects"]:
                check.unplaced.append(check.problems[-1])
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
            check.unplaced.append(check.problems[-1])
    for sch in sorted(seen[3].sch_drc):
        for key, n in added(*(_stable_names(s.sch_drc.get(sch, none)) for s in seen)).items():
            check.problems.append(f"原理图 {key}")
            check.unplaced.append(check.problems[-1])
    wires = sum(sum(seen[3].ratlines[pcb].values()) for pcb in seen[3].pcbs)
    check.summary = f"合并后共 {total} 条违例" + (f"、{wires} 条飞线" if wires else "") + f"，新增 {len(check.problems)} 条"
    return check


def _locate(item: dict, pcb: str, result: Result, fills: dict[str, str]) -> dict:
    """把一条 DRC 违例对应回工程里的记录：在哪一层、什么位置，两个对象各是什么、来自哪一边。"""
    rel, doc = next((rel, d) for rel, src in result.project.sources.items() for d in src.documents if (d.doc_type, d.uuid) == ("PCB", pcb))
    live = doc.live()
    where = item.get("position") or {}
    out = {"rule": item.get("errorType"), "file": rel, "layers": item.get("layerIds") or [],
           "layer_names": [layer_name(live, n) for n in item.get("layerIds") or []]}
    if "x" in where and (item.get("layerIds") or item.get("obj1") or item.get("obj2")):     # 整块板的网表错误给的是 (0, 0)，不是位置
        out |= {"x": round(where["x"], 4), "y": round(where["y"], 4)}
    if (note := item.get("explanation")) and note not in (item.get("ruleName"), item.get("errorType")):
        out["explanation"] = note       # 多数违例这里只是规则名；网表错误一类写的是一句说明
    if "clearance" in item:
        out |= {"gap_mm": round(item["minDistance"] * DRC_UNIT, 4), "required_mm": round(item["clearance"] * DRC_UNIT, 4)}
    out["objects"] = []
    for name in ("obj1", "obj2"):
        rid = fills.get(item.get(name), item.get(name) or "").removeprefix("铺铜:")
        if not rid:
            continue
        rec = live.get(rid)
        side, known = result.origin.get((rel, doc.key, rid)), rec is not None
        what = label(rec, live) if rec else f"{item.get(name + 'Type')} {rid}"
        if rec is None and (owner := live.get(rid[:16])) is not None and owner.type == "COMPONENT":     # 焊盘和孔：器件标识后面接封装里的焊盘标识
            family = {result.origin.get((rel, doc.key, i)) for i, r in live.items() if owner_id(r) == owner.id} - {None}
            side = family.pop() if len(family) == 1 else "both" if family else None
            number = next((json.loads(i)[2] for i in live if i.startswith(f'["PAD_NET","{owner.id}"') and json.loads(i)[3:4] == [rid[16:]]), None)
            part = "孔" if item.get(name + "Type") == "Hole" else "焊盘"
            what, known = f"{label(owner, live)} 的 " + (f"{number} 脚的{part}" if number else part), True
        who = {None: "原有的 ", "both": "两边都改过的 "}.get(side, f"{side} 改过的 ") if known else ""
        out["objects"].append({"type": item.get(name + "Type"), "record": rid, "from": side if known else None, "what": who + what})
    return out


def _stable_names(items: Counter) -> Counter:
    """去掉条目里编辑器自动编的名字（$4I2 一类）：它随页面内容变，同一条违例在各副本里会编成不同的号。"""
    out = Counter()
    for key, n in items.items():
        out[re.sub(r'"\$\w+"', '"$"', key)] += n
    return out


def _net_alias(side: dict, merged: dict) -> dict[str, str]:
    votes: dict[str, Counter] = {}
    for comp, pins in side.items():
        for pin, net in pins.items():
            now = merged.get(comp, {}).get(pin)
            if net and now:
                votes.setdefault(net, Counter())[now] += 1
    return {net: count.most_common(1)[0][0] for net, count in votes.items()}
