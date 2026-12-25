#!/usr/bin/env python3
"""真实提交历史重放：把一次真实提交拆成两半，当作两份并行改动合并，再和这次提交比较。

    python3 scripts/fetch_projects.py --history        先取三个有许可证的工程的提交历史
    python3 scripts/replay.py                          离线重放，打印结果表
    python3 scripts/replay.py --verify                 合并结果再用编辑器复验，需要客户端，很慢
    python3 scripts/replay.py --json 文件               另存机器可读的结果

**两边是从一次真实提交拆出来的，不是真实的分叉。** 记提交前的工程为 X，提交后为 Y。
从 X 出发，一半改动给 ours，另一半给 theirs，合并的结果应当等于 Y。拆法有三种：

- file：按文件。同时改了原理图和 PCB 时，原理图一边、PCB 一边；否则把改动的文件按路径排序后对半分。
- region：按位置。每个图页和 PCB 里，把改动的对象按 x 坐标排序，左半给 ours，右半给 theirs。
- mix：按标识的哈希奇偶。相邻的对象随机分到两边，是压力测试，不像人的分工。

后两种以对象为单位：器件和它的属性、焊盘网络，导线和它的线段、网络名，铺铜和它的填充，总在同一边。
网络记录和内嵌库文档跟着引用走，可以两边都有。没有坐标的设置类记录，region 里归 ours。
图页上碰在一起的改动（导线接着引脚、导线接着导线）在 region 里归同一边：人改一块区域，不会挪走器件却留下导线。
mix 不管这一条，所以会造出「合起来才连上」的连接，复验理应报警。
三种拆法都不拆开同一个器件：一个位号或唯一 ID 在这次提交里换了主人（删掉重放、挪到别的图页、
位号对调），相关的改动全归一边。否则拆出来的一半里会有两个 R5，编辑器里不可能出现这种状态。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pickle
import re
import subprocess
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eprj3_merge import eda                                                     # noqa: E402
from eprj3_merge.claims import View, judge, load as load_claims, touched as changed_objects     # noqa: E402
from eprj3_merge.merge import MISSING, OURS, RECORD_DOCS, THEIRS, attributes, change, owner_id, same   # noqa: E402
from eprj3_merge.netcompare import compare as compare_nets, compare_props        # noqa: E402
from eprj3_merge.observe import STAMPS, observe, repour                         # noqa: E402
from eprj3_merge.output import fix_console                                      # noqa: E402
from eprj3_merge.project import Index, Project                                  # noqa: E402
from eprj3_merge.records import Document, FormatError, SourceFile               # noqa: E402
from eprj3_merge.resolve import settle                                          # noqa: E402
from eprj3_merge.semantics import channels, parts, pins                               # noqa: E402
from eprj3_merge.verify import verify                                           # noqa: E402

HISTORY = ROOT / "third_party" / "history"
CACHE = ROOT / "out" / "replay-cache"
MODES = ("file", "region", "mix")
SIDES = (OURS, THEIRS)


# ---------- 读提交历史 ----------

def items() -> list[dict]:
    listed = json.loads((ROOT / "tests" / "projects.json").read_text(encoding="utf-8"))
    return [i for i in listed if i.get("history")]


def git(name: str, *args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(HISTORY / f"{name}.git"), *args], input=stdin, capture_output=True, check=True).stdout


def available(item: dict) -> bool:
    try:
        git(item["name"], "cat-file", "-e", item["commit"] + "^{commit}")
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def read_tree(name: str, commit: str, path: str) -> dict[str, bytes]:
    """某次提交里 path 目录下的全部文件，直接读 blob，不经过检出时的换行转换。"""
    entries = []
    for line in git(name, "ls-tree", "-r", "-z", commit, "--", path + "/").decode().split("\0"):
        if line:
            meta, file = line.split("\t", 1)
            mode, kind, sha = meta.split()
            if kind == "blob" and mode != "120000":
                entries.append((file[len(path) + 1:], sha))
    data = git(name, "cat-file", "--batch", stdin="".join(sha + "\n" for _, sha in entries).encode())
    out, at = {}, 0
    for file, _ in entries:
        end = data.index(b"\n", at)
        size = int(data[at:end].split()[2])
        out[file] = data[end + 1:end + 1 + size]
        at = end + 1 + size + 1
    return out


def steps(item: dict):
    """逐次给出 (提交前哈希, 提交后哈希, X, Y)。读不出来的快照跳过，不和下一个相连。"""
    name, path = item["name"], item["path"]
    last = None
    for commit in git(name, "log", "--reverse", "--format=%H", item["commit"], "--", path).decode().split():
        try:
            project = Project.from_files(read_tree(name, commit, path))
        except FormatError as exc:
            print(f"跳过 {name} {commit[:7]}：{exc}", file=sys.stderr)
            last = None
            continue
        if last and last[1].files() != project.files():
            yield last[0], commit, last[1], project
        last = commit, project


# ---------- 拆分 ----------

def _half(text: str) -> str:
    return SIDES[int(hashlib.sha256(text.encode()).hexdigest()[:8], 16) % 2]


def _mains(src: SourceFile | None) -> set[str]:
    return {d.uuid for d in src.documents if d.doc_type in RECORD_DOCS} if src else set()


def _holders(project: Project) -> dict[tuple, set]:
    """每个位号、唯一 ID 在哪些器件上：{(所在原理图或 PCB, 属性, 值): {(文档, 器件记录)}}。"""
    out: dict[tuple, set] = {}
    for rel, src in project.sources.items():
        for doc in src.documents:
            scope = str(Path(rel).parent) if doc.doc_type == "SCH_PAGE" else doc.key
            for rec in doc.live().values() if doc.doc_type in RECORD_DOCS else ():
                f = rec.fields
                if rec.type == "ATTR" and f.get("key") in ("Designator", "Unique ID") and f.get("value") and f.get("parentId"):
                    out.setdefault((scope, f["key"], f["value"]), set()).add((doc.key, f["parentId"]))
                elif rec.type == "COMPONENT" and (f.get("attrs") or {}).get("Unique ID"):      # PCB 上存在器件记录里
                    out.setdefault((scope, "Unique ID", f["attrs"]["Unique ID"]), set()).add((doc.key, rec.id))
    return out


def _moved_parts(x: Project, y: Project) -> list[set]:
    """位号或唯一 ID 换了主人的器件，每组不能拆到两边。"""
    a, b = _holders(x), _holders(y)
    return [group for token in sorted({*a, *b}, key=str) for group in [a.get(token, set()) ^ b.get(token, set())] if len(group) > 1]


def _touching(old: SourceFile, new: SourceFile, key: tuple, objects: set) -> list[set]:
    """图页上碰在一起的改动对象，每组不能拆到两边。改动前和改动后的位置都算，所以重画的导线也和旧的在一组。"""
    points: dict[tuple, set] = {}
    wires = []
    for src in (old, new):
        symbols = {d.uuid: d.live() for d in src.documents if d.doc_type == "SYMBOL"}
        live = src.by_key()[key].live()
        attrs = attributes(live)
        for rid, rec in live.items():
            f, unit = rec.fields, owner_id(rec)
            if unit not in objects:
                continue
            if rec.type == "LINE":
                a, b = (f["startX"], f["startY"]), (f["endX"], f["endY"])
                wires.append((unit, a, b))
                for at in (a, b):
                    points.setdefault(at, set()).add(unit)
            elif rec.type == "COMPONENT":
                for at in pins(live, symbols, attrs.get(rid, {}), rid):
                    points.setdefault(at, set()).add(unit)
    for (x, y), units in points.items():
        units |= {w for w, (a, b), (c, d) in wires if min(a, c) - .1 <= x <= max(a, c) + .1 and min(b, d) - .1 <= y <= max(b, d) + .1}
    return [{(key, u) for u in units} for units in points.values() if len(units) > 1]


def _together(sides: dict, links) -> dict:
    """把 links 里连在一起的单元归到同一边，听排在最前面的那个。"""
    parent = {unit: unit for unit in sides}

    def root(unit):
        while parent[unit] != unit:
            unit = parent[unit]
        return unit

    for group in links:
        roots = sorted({root(u) for u in group if u in parent}, key=str)
        for other in roots[1:]:
            parent[other] = roots[0]
    return {unit: sides[root(unit)] for unit in sides}


def _file_groups(x: Project, y: Project, whole_parts: bool = False) -> list[list[str]]:
    """改动过的文件，按路径排序。同一张图页换了文件名时，旧文件和新文件绑在一起；
    whole_parts 时，器件从一张图页挪到另一张，这两张也绑在一起。"""
    old, new = x.files(), y.files()
    names = sorted(f for f in {*old, *new} if old.get(f) != new.get(f) and f not in (x.index_name, y.index_name))
    groups: list[tuple[set, list]] = []
    moved = _moved_parts(x, y) if whole_parts else []
    for name in names:
        uuids = _mains(x.sources.get(name)) | _mains(y.sources.get(name))
        for group in moved:
            touched = {doc[1] for doc, _ in group}
            uuids |= touched if touched & uuids else set()
        linked = [g for g in groups if g[0] & uuids]
        for g in linked:
            groups.remove(g)
        groups.append((uuids.union(*(g[0] for g in linked)), sorted(sum((g[1] for g in linked), [name]))))
    return sorted(files for _, files in groups)


def _split_index(x: Project, y: Project, owner: dict[str, set]) -> dict[str, Index]:
    """工程索引逐项分：某个文档的条目跟着那个文档，其余归 ours。"""
    def walk(path, a, b):
        if a == b:
            return a, a
        if isinstance(a, dict) and isinstance(b, dict):
            out = {}, {}
            for key in [*b, *(k for k in a if k not in b)]:
                for side, value in zip(out, walk(path + (key,), a.get(key, MISSING), b.get(key, MISSING))):
                    if value is not MISSING:
                        side[key] = value
            return out
        who = next((owner[p] for p in path if p in owner), {OURS})
        return tuple(b if side in who else a for side in SIDES)

    result = {}
    for side, data in zip(SIDES, walk((), x.index.data, y.index.data)):
        result[side] = (x.index if data == x.index.data else y.index if data == y.index.data
                        else Index(json.dumps(data, ensure_ascii=False, indent=2).encode(), data))
    return result


def _assemble(x: Project, y: Project, sources: dict[str, dict], others: dict[str, dict], owner) -> tuple[Project, Project]:
    index = _split_index(x, y, owner)
    return tuple(Project(x.index_name, index[s], sources[s], others[s]) for s in SIDES)


def split_by_file(x: Project, y: Project) -> tuple[Project, Project] | None:
    groups = _file_groups(x, y, whole_parts=True)
    board = [g for g in groups if g[0].startswith(("pcb/", "panel/"))]
    rest = [g for g in groups if g not in board]
    if board and any(f.startswith("sch/") for g in rest for f in g):
        parts = {OURS: rest, THEIRS: board}
    elif len(groups) > 1:
        cut = (len(groups) + 1) // 2
        parts = {OURS: groups[:cut], THEIRS: groups[cut:]}
    else:
        return None
    sources, others, owner = {}, {}, {}
    for side, mine in parts.items():
        names = {f for g in mine for f in g}
        for store, pick in ((sources, "sources"), (others, "others")):
            old, new = getattr(x, pick), getattr(y, pick)
            store[side] = {f: v for f in {**old, **new} for v in [(new if f in names else old).get(f)] if v is not None}
        for f in names:
            for uuid in _mains(x.sources.get(f)) | _mains(y.sources.get(f)):
                owner.setdefault(uuid, set()).add(side)
    return _assemble(x, y, sources, others, owner)


def _position(rec) -> float | None:
    f = rec.fields
    for key in ("x", "centerX", "startX", "dotX1"):
        if isinstance(f.get(key), (int, float)):
            return float(f[key])
    found = re.search(r"-?\d+(?:\.\d+)?", json.dumps(f["path"])) if f.get("path") else None
    return float(found[0]) if found else None


def _placed(old: dict, new: dict, touched: list[str]) -> tuple[list[str], list[tuple]]:
    """改动过的对象，以及其中有坐标的：按 x 排好的 (x, 对象)。"""
    objects = sorted({owner_id(new.get(r) or old[r]) for r in touched})
    places = {}
    for live in (old, new):
        for rec in live.values():
            at = _position(rec) if rec.type != "ATTR" else None
            if at is not None:
                places[owner_id(rec)] = at
    return objects, sorted((places[o], o) for o in objects if o in places)


def _assign_objects(old: dict, new: dict, touched: list[str], how: str) -> dict[str, str]:
    """改动过的对象 -> 归哪一边。"""
    objects, placed = _placed(old, new, touched)
    if how == "mix":
        return {o: _half(o) for o in objects}
    cut = (len(placed) + 1) // 2
    return {**{o: OURS for o in objects}, **{o: THEIRS for _, o in placed[cut:]}}


def _net_of(rec) -> str | None:
    return (rec.fields.get("padNet") if rec.type == "PAD_NET" else rec.fields.get("netName")) or None


def _touched(old: Document, new: Document) -> tuple[dict, dict, dict, list]:
    a, b = old.live(), new.live()
    kinds = {rid: change(a.get(rid), b.get(rid)) for rid in {**a, **b}}
    return a, b, kinds, [rid for rid, kind in kinds.items() if kind == "user" and (b.get(rid) or a[rid]).type != "NET"]


def _split_document(old: Document, new: Document, how: str, where: dict) -> dict[str, Document]:
    a, b, kinds, touched = _touched(old, new)
    nets = [rid for rid, kind in kinds.items() if kind == "user" and (b.get(rid) or a[rid]).type == "NET"]
    out = {}
    unused = set(nets)
    for side in SIDES:
        take = {rid for rid in touched if where[new.key, owner_id(b.get(rid) or a[rid])] == side}
        take |= {rid for rid, kind in kinds.items() if kind == "client"}        # 保存时的规范化，两边都会有
        live = {rid: r for rid in {**a, **b} for r in [(b if rid in take else a).get(rid)] if r is not None}
        used = {n for r in live.values() for n in [_net_of(r)] if n}
        for rid in nets:
            name = json.loads(rid)[1]
            if (rid in b) == (name in used):
                take.add(rid)               # 新网络有人用才出现；旧网络没人用了才消失
                unused.discard(rid)
        out[side] = take
    out[OURS] |= {rid for rid in unused if rid in b}
    idle = not any(out.values())        # 只有文档头变了：归 ours
    gone = new.effective()
    docs = {}
    for side, take in out.items():
        records, done = [], set()
        for rec in old.records:
            if rec.id not in take:
                records.append(rec)
            elif rec.id not in done:
                done.add(rec.id)
                if rec.id in gone:
                    records.append(gone[rec.id])
        records += [r for rid, r in gone.items() if rid in take and rid not in done]
        docs[side] = Document(new.head if take or idle and side == OURS else old.head, records)
    return docs


def _uuids_in(docs) -> set[str]:
    return {w for d in docs for r in d.live().values() for w in re.findall(r"\w{16,}", r.payload)}


def _reach(words: set[str], libs: dict) -> set[str]:
    """器件引用符号和封装，所以从 words 出发要一层层找。"""
    words = set(words)
    while more := _uuids_in(d for k, d in libs.items() if k[1] in words) - words:
        words |= more
    return words


def _asked_by(old: dict, new: dict, libs: dict, where: dict) -> dict[str, set[str]]:
    """每一边改动过的对象引用了哪些库文档。"""
    out = {side: set() for side in SIDES}
    for key, doc in new.items():
        if key[0] in RECORD_DOCS and key in old:
            for rec in [*old[key].live().values(), *doc.live().values()]:
                side = where.get((key, owner_id(rec)))
                if side:
                    out[side] |= set(re.findall(r"\w{16,}", rec.payload))
    return {side: _reach(words, libs) for side, words in out.items()}


def _split_source(old: SourceFile, new: SourceFile, how: str, where: dict) -> dict[str, SourceFile]:
    a, b = old.by_key(), new.by_key()
    mains = {key: _split_document(a[key], b[key], how, where) for key in b if key[0] in RECORD_DOCS and key in a}
    libs = {k: d for k, d in {**a, **b}.items() if k not in mains}
    out, spare = {}, {k for k in libs if k not in a}
    asked = _asked_by(a, b, libs, where)

    def owner(uuid: str) -> str:
        """改动过的库文档跟着引用它的那处改动走；两边都引用或都不引用时按哈希。"""
        users = [side for side in SIDES if uuid in asked[side]]
        return users[0] if len(users) == 1 else _half(uuid)

    for side in SIDES:
        docs = {}
        reached = _reach(_uuids_in(m[side] for m in mains.values()), libs)
        for key in [*a, *(k for k in b if k not in a)]:
            if key in mains:
                docs[key] = mains[key][side]
            elif key in a and key in b:
                kinds = {change(a[key].live().get(i), b[key].live().get(i)) for i in {**a[key].live(), **b[key].live()}}
                docs[key] = b[key] if "user" not in kinds or owner(key[1]) == side else a[key]
            elif key in a and key[1] in reached:
                docs[key] = a[key]
            elif key in b and key[1] in reached:
                docs[key] = b[key]
                spare.discard(key)
        out[side] = docs
    for key in spare:
        out[OURS][key] = b[key]
    order = lambda docs: sorted(docs, key=lambda k: (k[0] in RECORD_DOCS, [*a, *b].index(k)))
    return {side: SourceFile([docs[k] for k in order(docs)], new.tail, new.bom, new.end) for side, docs in out.items()}


def split_by_record(x: Project, y: Project, how: str) -> tuple[Project, Project] | None:
    sources = {s: dict(x.sources) for s in SIDES}
    others = {s: dict(x.others) for s in SIDES}
    owner: dict[str, set] = {}
    groups = _file_groups(x, y)
    inside = {g[0] for g in groups if len(g) == 1 and _mains(x.sources.get(g[0])) & _mains(y.sources.get(g[0]))}
    links = []
    where, whole = {}, {}       # 对象或整份文件 -> 哪一边；整份归一边的文件里的图页 -> 那份文件
    for group in groups:
        name = group[0]
        if name in inside:
            a, b = x.sources[name].by_key(), y.sources[name].by_key()
            for key in [k for k in b if k in a and k[0] in RECORD_DOCS]:
                *lives, _, touched = _touched(a[key], b[key])
                found = _assign_objects(*lives, touched, how)
                where |= {(key, o): side for o, side in found.items()}
                if how == "region" and key[0] == "SCH_PAGE":
                    links += _touching(x.sources[name], y.sources[name], key, set(found))
        else:
            where[name] = _half(name)       # 新增、删除或改名的文件，以及不是记录流的文件
            whole |= {u: name for f in group for u in _mains(x.sources.get(f)) | _mains(y.sources.get(f))}
    links += [{whole.get(doc[1], (doc, part)) for doc, part in g} for g in _moved_parts(x, y)]
    where = _together(where, links)
    for group in groups:
        name = group[0]
        if name in inside:
            for side, src in _split_source(x.sources[name], y.sources[name], how, where).items():
                sources[side][name] = src
                for doc in src.documents:
                    if doc.doc_type in RECORD_DOCS and doc.head is y.sources[name].by_key().get(doc.key, doc).head:
                        owner.setdefault(doc.uuid, set()).add(side)
            continue
        side = where[name]
        for f in group:
            for store, old, new in ((sources, x.sources, y.sources), (others, x.others, y.others)):
                store[side].pop(f, None)
                if f in new:
                    store[side][f] = new[f]
            for uuid in _mains(x.sources.get(f)) | _mains(y.sources.get(f)):
                owner.setdefault(uuid, set()).add(side)
    return _assemble(x, y, sources, others, owner)


def split(x: Project, y: Project, mode: str) -> tuple[Project, Project] | str:
    """返回 (ours, theirs)；这次提交没法这样拆时返回原因。"""
    if x.sources.keys() == y.sources.keys() and all(x.sources[f].dump() == y.sources[f].dump() for f in x.sources):
        return "没有改动图页或 PCB"
    halves = split_by_file(x, y) if mode == "file" else split_by_record(x, y, mode)
    if halves is None:
        return "只改动了一个文件"
    for half in halves:
        for whole in (x, y):
            diff = compare(x, whole, half)
            if diff.equal == diff.changed and half.others == whole.others:
                return "改动集中在一个对象上，拆不成两份"
    return halves


# ---------- 拿拆分的边界当认领范围 ----------

def _reach_x(rec) -> list[float]:
    """一条记录用到的全部 x 坐标。"""
    f = rec.fields
    out = [float(v) for v in (f.get("coords") or [])[:8:2]]
    out += [float(f[k]) for k in ("x", "centerX", "startX", "endX", "dotX1", "dotX2") if isinstance(f.get(k), (int, float))]
    for path in [f["path"]] if f.get("path") and not isinstance(f["path"][0], list) else f.get("path") or []:
        numbers = [v for v in path if isinstance(v, (int, float))]
        if path[0] == "R":
            out += [numbers[0], numbers[0] + numbers[2]]
        elif path[0] == "CIRCLE":
            out += [numbers[0] - numbers[2], numbers[0] + numbers[2]]
        elif "ARC" not in path and "CARC" not in path:
            out += numbers[::2]
        else:                   # 圆弧的角度混在坐标里，逐个指令取
            at, n = 0, 0
            while at < len(path):
                if isinstance(path[at], str):
                    at += 2 if path[at] in ("ARC", "CARC") else 1
                    continue
                out.append(path[at])
                at += 2
    return out


def check_claims(x: Project, y: Project) -> Counter | None:
    """按位置拆成两半之后，把拆分用的那条竖线当作两个人的分界，看每一半有几处越界，以及为什么。

    ours 认领线的左边和全部设置，theirs 认领右边；整份归一边的图页归那一边。越界的原因由拆分的过程推出来，
    不用判断越界的那段代码：对象跨着线，或者拆分时因为和邻近的改动相连、同属一个器件而挪到了另一边。其余的算误报。
    另外再查一遍，把分界线放宽到每一半的改动实际到达的地方，这时应当没有越界。"""
    halves = split(x, y, "region")
    if isinstance(halves, str):
        return None
    people = {OURS: {"pages": [], "areas": [], "settings": True}, THEIRS: {"pages": [], "areas": []}}
    wide = 1e7
    lines, first, loose = {}, {}, set()
    for name in sorted(x.sources.keys() | y.sources.keys()):
        a, b = (p.sources[name].by_key() if name in p.sources else {} for p in (x, y))
        for key in [k for k in {**a, **b} if k[0] in ("SCH_PAGE", "PCB", "PANEL")]:
            if key not in a or key not in b or key[0] == "PANEL":
                mine = halves[0].sources.get(name)
                people[OURS if (mine and mine.dump()) == (y.sources[name].dump() if name in y.sources else None) else THEIRS]["pages"].append(key[1])
                continue
            *lives, _, touched = _touched(a[key], b[key])
            objects, placed = _placed(*lives, touched)
            loose |= {(key, o) for o in objects} - {(key, o) for _, o in placed}
            if placed:
                cut = (len(placed) + 1) // 2
                lines[key] = line = (placed[cut - 1][0] + placed[min(cut, len(placed) - 1)][0]) / 2
                first |= {(key, o): side for o, side in _assign_objects(*lives, touched, "region").items()}
                people[OURS]["areas"].append({"in": key[1], "box": [-wide, -wide, line, wide]})
                people[THEIRS]["areas"].append({"in": key[1], "box": [line, -wide, wide, wide]})
    base = View(x)
    out = Counter()
    for number, (side, half) in enumerate(zip(SIDES, halves), 1):
        view = View(half)
        changes = changed_objects(base, view)
        out["改动的对象"] += len(changes)
        roomy = {who: {**body, "areas": [dict(a) for a in body["areas"]]} for who, body in people.items()}
        for area in roomy[side]["areas"]:
            xs = [n for c in changes if c.key and c.key[1] == area["in"] for v in (base, view) for r in v.object(c.key, c.owner) if r.type != "ATTR" for n in _reach_x(r)]
            x1, y1, x2, y2 = area["box"]
            area["box"] = [min([x1, *xs]), y1, max([x2, *xs]), y2]
        for c in judge(load_claims(json.dumps(roomy).encode()), side, base, view, number, side)[0]:
            if c.target[2][0][0] == "document":
                out["放宽后仍越界（库文档）"] += 1
                continue
            out["放宽后仍越界（其他）"] += 1
            print("放宽后仍越界", side, c.where, c.what, c.detail, file=sys.stderr)
        for c in judge(load_claims(json.dumps(people).encode()), side, base, view, number, side)[0]:
            kind, *where = c.target[2][0]
            out["越界"] += 1
            if kind == "document":
                out["库文档拆分时按哈希分"] += 1
                continue
            if kind != "records" or where[0][0][1] not in lines:
                out["待查"] += 1
                print("待查", kind, c.where, c.what, c.detail, file=sys.stderr)
                continue
            key = where[0][0][1]
            rids = [at[2] for at in where[0]]
            owner = next(owner_id(v.live[key][rids[0]]) for v in (view, base) if rids[0] in v.live[key])
            xs = [n for v in (base, view) for r in v.object(key, owner) if r.type != "ATTR" for n in _reach_x(r)]
            if first.get((key, owner)) != side:
                out["拆分时和相连的改动归到了一起"] += 1
            elif xs and (max(xs) > lines[key] if side == OURS else min(xs) < lines[key]):
                out["对象跨着分界线"] += 1
            elif (key, owner) in loose:
                out["引脚上的标记，拆分时当作没有坐标"] += 1
            else:
                out["待查"] += 1
                print("待查", c.where, c.what, c.detail, sorted(xs)[:1], sorted(xs)[-1:], lines[key], file=sys.stderr)
    return out


# ---------- 比较 ----------

@dataclass
class Comparison:
    changed: int            # 真实提交改动过的记录，加上合并结果与真实提交不同的记录
    equal: int              # 其中合并结果与真实提交相同的
    index_equal: bool
    bytes_equal: bool
    others_equal: bool
    differences: Counter    # {(文件种类, 记录种类, 怎么不同): 条数}
    where: list             # 不同的记录在哪里


def _records(project: Project) -> dict[tuple, object]:
    return {(rel, doc.key, rid): rec for rel, src in project.sources.items() for doc in src.documents
            for rid, rec in {None: doc.head, **doc.live()}.items()}


def compare(x: Project, y: Project, merged: Project) -> Comparison:
    a, b, m = map(_records, (x, y, merged))
    changed = equal = 0
    differences: Counter = Counter()
    where = []
    for at in {**a, **b, **m}:
        hit = same(m.get(at), b.get(at))
        if hit and same(a.get(at), b.get(at)):
            continue
        changed += 1
        equal += hit
        if not hit:
            rec = b.get(at) or m[at]
            how = "多出" if at not in b else "缺少" if at not in m else "内容不同"
            differences[at[1][0], rec.type, how] += 1
            where.append(at)
    return Comparison(changed, equal, merged.index.data == y.index.data, merged.files() == y.files(),
                      merged.others == y.others, differences, where)


# ---------- 运行 ----------

class CachedObserver:
    """同一份工程在重放里反复出现（上一步的结果就是下一步的起点），测过的不再测。
    观测代码改过就全部重测；换了客户端版本要自己删掉 out/replay-cache。"""

    def __init__(self):
        self.code = (ROOT / "eprj3_merge" / "observe.py").read_bytes()
        self.locks: dict[str, threading.Lock] = {}
        self.guard = threading.Lock()
        CACHE.mkdir(parents=True, exist_ok=True)

    def __call__(self, project: Project, pages) -> object:
        pages = {d.uuid for s in project.sources.values() for d in s.documents if d.doc_type == "SCH_PAGE"}
        digest = hashlib.sha256(self.code + b"".join(name.encode() + b"\0" + hashlib.sha256(data).digest()
                                         for name, data in sorted(project.files().items()))).hexdigest()[:32]
        with self.guard:
            lock = self.locks.setdefault(digest, threading.Lock())
        with lock:
            file = CACHE / f"{digest}.pickle"
            if file.exists():
                return pickle.loads(file.read_bytes())
            seen = observe(project, pages)
            file.write_bytes(pickle.dumps(seen))
            return seen


VIEWS = {"schematics": "原理图网表", "pcbs": "PCB 网表", "props": "器件属性", "sch_drc": "原理图 DRC", "pcb_drc": "PCB DRC", "ratlines": "飞线"}


def editor_differences(merged, real) -> list[str]:
    """编辑器打开合并结果和打开真实提交，看到的有哪些不同。自动编的名字（$ 开头）每份副本都不一样，不比。"""
    def plain(value):
        if isinstance(value, dict):
            return sorted(((plain(k), plain(v)) for k, v in value.items()), key=repr)
        return re.sub(r"^\$\w+$|\"\$\w+\"", "$", value) if isinstance(value, str) else value

    return [title for name, title in VIEWS.items() if plain(getattr(merged, name)) != plain(getattr(real, name))]


OWN = "真实提交自己打开时就会被编辑器这样改写，网表随之改变"
HALF = "提交前的工程或拆出来的一半里有重复或缺失的唯一 ID，编辑器打开时临时编了新的，几份对不上"
FOLLOW = "一边把网络上的几个引脚一起挪走，或者把原来的引脚全挪走，另一边同时往原网络上接新引脚，分不清该跟谁，按规则拒绝"
JOINED = "两边把提交前属于不同网络的引脚接到了同一个新网络，按规则拒绝"
ACCEPTED = {"net-join": "accept", "placement": "accept"}        # 默认拦下、真实提交确实就是这样的，照实在裁决文件里确认
TOGETHER = "同一处改动的两部分分到了两边，合起来才是完整的连接"
WHY = {"打开时的改写只看新增": OWN,
       "原理图与 PCB 同步": "真实提交自己就不同步，两半各自看不出来",
       "DRC 只看新增": "真实提交自带的违例或未布通，两半各自看不出来"}
LIBRARY = "同一份库文档在几个文件里各存一份，两半各更新了一部分，单独打开时显示的还是旧内容"
STALE = "真实提交里存的自动编号已经过期，合并时更新了"


def why_different(diff: Comparison, merged: Project, real: Project) -> str | None:
    """记录与真实提交不同的原因；只认得一种，其余要人来查。"""
    if not diff.where:
        return None
    a, b = _records(merged), _records(real)
    numbers = {(p.rel, p.key, p.rid): channels(merged).get((p.scope, p.uid)) for p in parts(merged).values()}
    for at in diff.where:
        if at not in a or at not in b or a[at].type != "COMPONENT":
            return "待查"
        ours, theirs = (r.fields.get("attrs") or {} for r in (a[at], b[at]))
        rest = {**a[at].body, "attrs": {**ours, "Channel ID": theirs.get("Channel ID")}}
        if rest != b[at].body or ours.get("Channel ID") != numbers.get(at):
            return "待查"
    return STALE


def why_rejected(checks: list, projects: list[Project], seen: list, settled: list[dict] = ()) -> list[str]:
    """复验不通过的原因，按每一条问题归类。projects 和 seen 依次是提交前、ours、theirs、合并结果，以及真实提交。
    settled 是已经按裁决放行的，不算原因。

    前提是编辑器打开合并结果和打开真实提交，看到的完全相同；不同就要人来查。"""
    *four, real = seen
    inside = lambda one: Counter({k: n for k, n in one.rewrites.items() if k[1] != STAMPS})
    if editor_differences(four[3], real) or inside(four[3]) != inside(real):
        return ["合并结果与真实提交不同，待查"]
    out = [WHY[c.name] for c in checks if not c.ok and c.name in WHY]
    if all(c.ok for c in checks if c.name == "逐网络引脚比较"):
        return out
    old = set()         # 提交前就有的引脚
    allowed = {r["what"] for r in settled if r["kind"] == "net-join"}
    rekeyed = [_rekeyed(project, one) for project, one in zip(projects, four)]

    def findings(ignore: set[str]) -> list:
        """去掉这些器件再比一遍，剩下哪些问题。"""
        found = []
        for kind in ("schematics", "pcbs"):
            for uuid in getattr(four[3], kind):
                pick = lambda view: {c: v for c, v in view.get(uuid, {}).items() if c not in ignore}
                nets = [pick(getattr(one, kind)) for one in four]
                found += compare_nets(*nets) + compare_props(*(pick(one.props) for one in four))
                old.update((comp, pin) for comp, pins in nets[0].items() for pin in pins)
        return [f for f in found if f.fatal and not (f.kind == "net-join" and f"网络 {f.net}" in allowed)]

    every, own = findings(set()), findings(rekeyed[3])
    rest = findings(set().union(*rekeyed))
    if len(own) < len(every):
        out.append(OWN)
    if len(rest) < len(own):
        out.append(HALF)
    for f in rest:
        if f.kind == "property" and re.search(r" 的 (Device|Footprint|Symbol)Name 应为 ", f.text):
            out.append(LIBRARY)
        elif f.kind == "broken" and not old & set(f.pins):
            out.append(TOGETHER)        # 都是这次提交新放的引脚：一半里连着，加上另一半的改动又分开了
        else:
            out.append({"net-split": FOLLOW, "net-join": JOINED, "shorted": TOGETHER, "reconnected": TOGETHER, "net-name": TOGETHER}.get(f.kind, "待查：" + f.text))
    return list(dict.fromkeys(out))


def _rekeyed(project: Project, seen) -> set[str]:
    """编辑器打开时临时换过唯一 ID 的器件：换上去的新 ID，以及它在文件里原来的 ID。"""
    out = set()
    for kind, views in (("SCH_PAGE", seen.schematics), ("PCB", seen.pcbs)):
        own = [p for p in parts(project).values() if p.uid and p.key[0] == kind]
        fresh = {comp: seen.props[uuid][comp].get("Designator") for uuid in views for comp in views[uuid]
                 if comp not in {p.uid for p in own} and not comp.startswith(("记录:", "UNIQUE"))}
        out |= {*fresh, *(p.uid for p in own if p.designator in fresh.values())}
    return out


def replay(name: str, before: str, after: str, x: Project, y: Project, mode: str, observer=None) -> dict:
    row = {"project": name, "before": before[:7], "after": after[:7], "mode": mode}
    halves = split(x, y, mode)
    if isinstance(halves, str):
        return {**row, "status": "不适用", "reason": halves}
    ours, theirs = halves
    result, _ = settle(x, ours, theirs)
    asked = [{"kind": c.kind, "where": c.where, "what": c.what, "detail": c.detail} for c in result.conflicts]
    takes = {c.id: ACCEPTED[c.kind] for c in result.conflicts if c.kind in ACCEPTED}
    if takes:
        result, _ = settle(x, ours, theirs, takes)
    diff = compare(x, y, result.project)
    row |= {
        "ours_records": compare(x, ours, x).changed, "theirs_records": compare(x, theirs, x).changed,
        "status": "冲突" if result.conflicts else "确认后合并" if asked else "自动合并", "conflicts": asked,
        "renames": result.renames, "confirm": [c.detail for c in result.confirm],
        "changed_records": diff.changed, "equal_records": diff.equal, "index_equal": diff.index_equal,
        "others_equal": diff.others_equal, "bytes_equal": diff.bytes_equal,
        "differences": [[*k, n] for k, n in sorted(diff.differences.items(), key=str)],
        "different_because": why_different(diff, result.project, y),
    }
    if observer and not result.conflicts:
        try:
            retries = []
            if result.stale_pours:          # 和合并命令一样，客户端没有响应时重做一次
                eda.retry_crashed(lambda: repour(result.project, result.stale_pours), "重铺铜", retries)
            seen = verify(x, ours, theirs, result, observer)
            row["editor_differences"] = editor_differences(observer(result.project, ()), observer(y, ()))
            row["verified"] = seen.ok
            row["reasons"] = [] if seen.ok else why_rejected(
                seen.checks, [x, ours, theirs, result.project], [observer(p, ()) for p in (x, ours, theirs, result.project, y)], result.resolved)
            row["problems"] = {c.name: c.problems for c in seen.checks if not c.ok}
            row["retries"] = retries + seen.retries
            row["footprints"] = [f for c in seen.checks for f in c.footprints]      # 原理图和 PCB 上封装不同的器件，起点就有的不在里面
            if {FOLLOW, JOINED} & set(row["reasons"]):
                # 合并结果和真实提交一样，新接的引脚确实留在原网络、两个网络确实连了起来：照实写进裁决文件，再复验一次
                stay = takes | {c.id: {"net-split": "stay", **ACCEPTED}[c.kind] for c in result.conflicts if c.kind in ("net-split", *ACCEPTED)}
                again, _ = settle(x, ours, theirs, stay)
                again.project = result.project
                row["verified_after_stay"] = verify(x, ours, theirs, again, observer).ok
            row["notes"] = result.notes
        except (eda.EdaError, OSError) as exc:
            row["verified"] = None
            row["problems"] = {"复验中断": [str(exc)[:300]]}
    return row


def footprints_said(rows: list[dict]) -> str:
    """「原理图与 PCB 封装」这一项在几步里不通过，几步里只提示、各来自哪一边。"""
    checked = [r for r in rows if "footprints" in r]
    new = sum(any(f["from"] is None for f in r["footprints"]) for r in checked)
    told = [{f["from"] for f in r["footprints"] if f["from"]} for r in checked]
    sides = Counter(side for found in told for side in found)
    return (f"原理图与 PCB 封装：核对 {len(checked)} 步，不通过 {new} 步，有提示 {sum(map(bool, told))} 步"
            + (f"（来自 {'、'.join(f'{side} {n} 步' for side, n in sorted(sides.items()))}）" if sides else ""))


def table(rows: list[dict]) -> str:
    lines = ["| 工程 | 拆法 | 步数 | 可拆 | 自动合并 | 确认后合并 | 冲突 | 改动记录 | 与真实提交一致 | 整份逐字节一致 | 编辑器所见与真实提交相同 | 复验通过 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for name in [*dict.fromkeys(r["project"] for r in rows), None]:
        for mode in dict.fromkeys(r["mode"] for r in rows):
            mine = [r for r in rows if name in (None, r["project"]) and r["mode"] == mode]
            done = [r for r in mine if r["status"] != "不适用"]
            merged = [r for r in done if r["status"] != "冲突"]
            alone = sum(r["status"] == "自动合并" for r in merged)
            changed, equal = (sum(r[k] for r in merged) for k in ("changed_records", "equal_records"))
            tried = [r for r in merged if "verified" in r]
            share = lambda hit: f"{sum(map(bool, map(hit, tried)))}/{len(tried)}" if tried else "未测"
            lines.append("| " + " | ".join(map(str, (
                name or "合计", mode, len(mine), len(done), alone, len(merged) - alone, len(done) - len(merged), changed,
                f"{equal / changed:.2%}" if changed else "–", sum(r["bytes_equal"] for r in merged),
                share(lambda r: r.get("editor_differences") == []), share(lambda r: r["verified"])))) + " |")
    return "\n".join(lines)


def main() -> int:
    fix_console()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", action="append", help="只跑这个工程，可以重复")
    parser.add_argument("--mode", action="append", choices=MODES, help="只用这种拆法，可以重复")
    parser.add_argument("--step", action="append", help="只跑提交后哈希以此开头的步骤，可以重复")
    parser.add_argument("--claims", action="store_true", help="改为检查越界：拿按位置拆的分界线当两个人的认领范围，不合并")
    parser.add_argument("--verify", action="store_true", help="用编辑器复验合并结果")
    parser.add_argument("--jobs", type=int, default=1, help="同时复验几步（默认 1；每步要开三四个会话，开多了客户端会崩溃）")
    parser.add_argument("--json", help="把逐步结果写到这个文件")
    args = parser.parse_args()
    todo = [i for i in items() if not args.project or i["name"] in args.project]
    missing = [i["name"] for i in todo if not available(i)]
    if missing:
        print(f"没有 {'、'.join(missing)} 的提交历史，先运行 scripts/fetch_projects.py --history", file=sys.stderr)
        return 2
    if args.claims:
        total, count = Counter(), 0
        for item in todo:
            for before, after, x, y in steps(item):
                if not args.step or any(after.startswith(s) for s in args.step):
                    found = check_claims(x, y)
                    count += found is not None
                    total += found or Counter()
        print(f"{count} 步可以按位置拆开；" + "，".join(f"{k} {n}" for k, n in total.items()) + f"，待查 {total['待查']}")
        return 0
    observer = CachedObserver() if args.verify else None
    jobs = [(i["name"], *step, mode) for i in todo for step in steps(i)
            if not args.step or any(step[1].startswith(s) for s in args.step) for mode in args.mode or MODES]
    with ThreadPoolExecutor(args.jobs if args.verify else 1) as pool:
        rows = []
        for row in pool.map(lambda job: replay(*job, observer=observer), jobs):
            rows.append(row)
            if args.verify:
                print(row["project"], row["after"], row["mode"], row["status"], row.get("verified", ""), file=sys.stderr, flush=True)
    if args.json:
        Path(args.json).write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print("两边是从一次真实提交拆出来的，不是真实的分叉。\n")
    print(table(rows))
    reasons = Counter((r["mode"], r["reason"]) for r in rows if r["status"] == "不适用")
    if reasons:
        print("\n不适用的步骤：" + "；".join(f"{mode} {why} {n} 步" for (mode, why), n in sorted(reasons.items())))
    apart = Counter((r["mode"], r["different_because"]) for r in rows if r.get("different_because"))
    if apart:
        print("\n记录与真实提交不同的原因：" + "；".join(f"{mode} {why} {n} 步" for (mode, why), n in sorted(apart.items())))
    causes = Counter((r["mode"], why) for r in rows for why in r.get("reasons") or ())
    refused = [r for r in rows if r["status"] == "确认后合并" or "verified_after_stay" in r]
    if refused:
        print("\n按规则拒绝、实际正确的合并；在裁决文件里照实写明之后：")
        for mode in dict.fromkeys(r["mode"] for r in refused):
            mine = [r for r in refused if r["mode"] == mode]
            early = Counter(kind for r in mine for kind in {c["kind"] for c in r["conflicts"]})
            print(f"  {mode}：{len(mine)} 步（合并阶段 " + ("、".join(f"{k} {n}" for k, n in sorted(early.items())) or "0")
                  + f"；复验阶段 {sum('verified_after_stay' in r for r in mine)}，一步可能两个阶段都有）"
                  + (f"，其中 {sum(bool(r.get('verified_after_stay', r['verified'])) for r in mine)} 步复验通过，其余还有别的原因" if args.verify else ""))
    if causes:
        print("\n复验不通过的原因（一步可能有几种）：")
        for (mode, why), n in sorted(causes.items(), key=lambda c: (MODES.index(c[0][0]), -c[1])):
            print(f"  {mode}：{why}，{n} 步")
    checked = [r for r in rows if "footprints" in r]
    if checked:
        print("\n" + footprints_said(rows))
        for row in checked:
            if row["footprints"]:
                sides = Counter(f["from"] or "合并新增" for f in row["footprints"])
                print(f"  {row['project']} {row['before']}→{row['after']} {row['mode']}：" + "，".join(f"{side} {n} 个" for side, n in sorted(sides.items())))
    for row in rows:
        if row["status"] in ("冲突", "确认后合并") or row.get("differences") or row.get("index_equal") is False or not row.get("verified", True) or row.get("editor_differences"):
            print(f"\n{row['project']} {row['before']}→{row['after']} {row['mode']}：{row['status']}，"
                  f"{row['equal_records']}/{row['changed_records']}，索引{'一致' if row['index_equal'] else '不同'}")
            for c in row["conflicts"][:5]:
                print(f"  冲突 {c['kind']}：{c['what']}，{c['detail'][:160]}")
            if len(row["conflicts"]) > 5:
                print(f"  其余 {len(row['conflicts']) - 5} 处冲突见 JSON")
            for *what, n in row["differences"][:8]:
                print("  不同", *what, n)
            if row["different_because"]:
                print("  原因：" + row["different_because"])
            for text in row.get("reasons") or ():
                print("  原因：" + text)
            if row.get("editor_differences"):
                print("  编辑器所见与真实提交不同：" + "、".join(row["editor_differences"]))
            for name, problems in (row.get("problems") or {}).items():
                print(f"  复验 {name}：" + "；".join(problems[:3])[:400] + (f" 等 {len(problems)} 条" if len(problems) > 3 else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
