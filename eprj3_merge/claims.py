"""认领范围：每个人可以改哪里，以及一份改动有没有改到范围外面。

认领写在工程目录的 eprj3-claims.json 里，随工程走：

    {"张三": {"pages": ["01_输入"], "areas": [{"in": "PCB1", "box": [0, 0, 800, 1000]}]},
     "李四": {"parts": ["C2", "R3-R4"], "settings": true}}

判断只看用户的改动；编辑器保存时的规范化、铺铜填充、自动编号、跟着引用增减的网络和库文档都不算。
规则和取舍见 docs/claims.md。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Callable

from .merge import FILLED_EMPTY, MAIN_DOCS, OURS, OWNER, STAMP_FIELDS, THEIRS, VIEW_FIELDS, VIEW_TYPES, Conflict, attributes, change, close, label, owner_id, plain
from .project import Project
from .records import Document, FormatError, Record, dumps, text_of
from .semantics import LIBRARY_KEYS, Part, pads, parts, pins
from .shapes import arc_points
from .space import _foot, copper, copper_layers, layer_name, touching

CLAIMS = "eprj3-claims.json"
OWN_FILES = (CLAIMS, "eprj3-merge.json")        # 本工具自己的设置文件，改它们算改设置；工程里别的附带文件不管
KEYS = {"pages", "areas", "parts", "settings"}
DERIVED = VIEW_TYPES | {"POURED", "LAYER_FILL", "ELE_PLACEHOLDER"}      # 显示状态，或者由编辑器算出来的内容
# 没有位置的设置，同一份文档里的同一类合成一处报
SETTINGS = {"RULE": "设计规则", "RULE_SELECTOR": "设计规则", "RULE_TEMPLATE": "设计规则", "LAYER": "层设置", "LAYER_PHYS": "层设置"}
SHAPES = {"REGION": "禁止区域", "FILL": "填充", "POLY": "折线", "RECT": "矩形", "TEXT": "文字", "STRING": "文字", "CIRCLE": "圆", "DIMENSION": "尺寸标注", "TEARDROP": "泪滴"}
NUMBERED = re.compile(r"(\D+)(\d+)-(?:(\D+))?(\d+)")
MANY = 200              # 全工程器件超过这么多时，概览里不逐个列出
SLACK = 1e-3            # 刚好在边线上算在范围内
OUTLINE = 11            # 板框层
Box = tuple[float, float, float, float]


# ---------- 读认领文件 ----------

@dataclass
class Claim:
    name: str
    pages: list[str] = field(default_factory=list)
    areas: list[tuple[str, Box]] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)
    settings: bool = False

    def names(self, designator: str) -> bool:
        """这个位号在不在认领的器件里，支持 R100-R199 这样的号段。"""
        for text in self.parts:
            span = NUMBERED.fullmatch(text)
            mine = re.fullmatch(r"(\D+)(\d+)", designator)
            if text == designator or span and mine and mine[1] == span[1] and int(span[2]) <= int(mine[2]) <= int(span[4]):
                return True
        return False


def load(raw: bytes, where: str = CLAIMS) -> dict[str, Claim]:
    def bad(text: str):
        return FormatError(f"{where} {text}")

    try:
        data = json.loads(text_of(raw, where))
    except FormatError:
        raise
    except ValueError as exc:
        raise bad(f"不是合法 JSON：{exc}") from None
    if not isinstance(data, dict) or not data:
        raise bad('应该是 {"名字": {"pages": […], "areas": […], "parts": […], "settings": true}} 这样的 JSON 对象')
    out = {}
    for name, body in data.items():
        if not isinstance(body, dict) or not body or body.keys() - KEYS:
            raise bad(f"里 {name} 的认领只接受 {'、'.join(sorted(KEYS))}")
        for key in ("pages", "parts"):
            if not isinstance(body.get(key, []), list) or not all(isinstance(v, str) and v for v in body.get(key, [])):
                raise bad(f"里 {name} 的 {key} 应该是文字的列表")
        if not isinstance(body.get("settings", False), bool):
            raise bad(f"里 {name} 的 settings 取值为 true 或 false")
        areas = []
        for area in body.get("areas", []) if isinstance(body.get("areas", []), list) else [None]:
            box = area.get("box") if isinstance(area, dict) and area.keys() == {"in", "box"} and isinstance(area["in"], str) else None
            if not isinstance(box, list) or len(box) != 4 or not all(type(v) in (int, float) and math.isfinite(v) for v in box):
                raise bad(f'里 {name} 的 areas 每一项应该是 {{"in": "PCB1", "box": [x1, y1, x2, y2]}}')
            areas.append((area["in"], (min(box[0], box[2]), min(box[1], box[3]), max(box[0], box[2]), max(box[1], box[3]))))
        for text in body.get("parts", []):
            span = NUMBERED.fullmatch(text)
            if span and (span[3] not in (None, span[1]) or int(span[2]) > int(span[4])):
                raise bad(f"里 {name} 的器件号段写反了，或者两头的字母不同：{text}")
        out[name] = Claim(name, body.get("pages", []), areas, body.get("parts", []), body.get("settings", False))
    return out


# ---------- 图形 ----------

def _outline(path: list) -> list[list[tuple]]:
    """多边形路径的顶点；圆弧取两端和中间几点。路径的写法见官方格式说明里的单多边形。"""
    if path and isinstance(path[0], list):
        return [line for one in path for line in _outline(one)]
    if path and path[0] == "R":
        x, y, w, h, turn = (float(v or 0) for v in path[1:6])
        turn = math.radians(turn)
        corner = lambda dx, dy: (x + dx * math.cos(turn) - dy * math.sin(turn), y + dx * math.sin(turn) + dy * math.cos(turn))
        return [[corner(0, 0), corner(w, 0), corner(w, -h), corner(0, -h), corner(0, 0)]]
    if path and path[0] == "CIRCLE":
        x, y, r = map(float, path[1:4])
        return [[(x - r, y - r), (x + r, y - r), (x + r, y + r), (x - r, y + r), (x - r, y - r)]]
    line: list[tuple] = []
    numbers: list[float] = []
    turn = None
    for token in path:
        if isinstance(token, str):
            turn = [] if token in ("ARC", "CARC") else None
            continue
        if turn == []:
            turn = [float(token)]
            continue
        numbers.append(float(token))
        if len(numbers) == 2:
            at = tuple(numbers)
            line += arc_points(*line[-1], *at, turn[0])[1:] if turn and line else [at]
            numbers = []
            turn = [] if turn else None
    return [line] if line else []


def shape(rec: Record) -> list[list[tuple]]:
    """记录画在哪里：若干条折线，单个点也算一条。没有坐标的记录返回空列表。"""
    f = rec.fields
    number = lambda *keys: all(type(f.get(k)) in (int, float) for k in keys)
    if isinstance(f.get("path"), list):
        return _outline(f["path"])
    if number("startX", "startY", "endX", "endY"):
        ends = f["startX"], f["startY"], f["endX"], f["endY"]
        if number("referX", "referY"):          # 图页上的圆弧用经过的一点表示
            return [[ends[:2], (f["referX"], f["referY"]), ends[2:]]]
        return [arc_points(*ends, f["angle"]) if rec.type == "ARC" and number("angle") else [ends[:2], ends[2:]]]
    if isinstance(f.get("points"), list):
        return [[(p["x"], p["y"]) for p in f["points"]]]
    for key in ("controls", "coords"):          # 贝塞尔曲线、尺寸标注：x、y 依次排开
        if isinstance(f.get(key), list) and len(f[key]) > 1:
            return [list(zip(f[key][::2], f[key][1::2]))]
    if number("dotX1", "dotY1", "dotX2", "dotY2"):
        return [[(f["dotX1"], f["dotY1"]), (f["dotX2"], f["dotY1"]), (f["dotX2"], f["dotY2"]), (f["dotX1"], f["dotY2"]), (f["dotX1"], f["dotY1"])]]
    return [[(f[x], f[y])] for x, y in (("x", "y"), ("centerX", "centerY"), ("startX", "startY"), ("pointX", "pointY")) if number(x, y)][:1]


def _span(a: tuple, b: tuple, box: Box, slack: float) -> tuple[float, float] | None:
    """线段 ab 在矩形里的那一段，用起点到终点的比例表示。"""
    low, high = 0.0, 1.0
    for k in (0, 1):
        d, start, first, last = b[k] - a[k], a[k], box[k] - slack, box[k + 2] + slack
        if not d:
            if not first <= start <= last:
                return None
            continue
        t1, t2 = sorted(((first - start) / d, (last - start) / d))
        low, high = max(low, t1), min(high, t2)
    return (low, high) if low <= high else None


def outside(lines: list[list[tuple]], boxes: list[Box]) -> tuple | None:
    """折线上第一个不在任何矩形里的位置；全在里面时返回 None。"""
    for line in lines:
        for a, b in zip(line, line[1:] or line):
            reached = None
            for low, high in sorted(filter(None, (_span(a, b, box, SLACK) for box in boxes))):
                if low > (reached or 0) + 1e-9:
                    break
                reached = max(reached or 0, high)
            if reached is None:
                return a
            if reached < 1 - 1e-9:      # 走出去了：终点也在外面就报终点，否则报走出去的地方
                ends_in = any(_span(b, b, box, SLACK) for box in boxes)
                return tuple(p + (q - p) * reached for p, q in zip(a, b)) if ends_in else b
    return None


def inside_of(lines: list[list[tuple]], box: Box) -> bool:
    """折线有没有进到矩形里面；只碰到边线不算。"""
    return any(_span(a, b, box, -SLACK) for line in lines for a, b in zip(line, line[1:] or line))


# ---------- 一份工程 ----------

class View:
    """工程里和认领有关的内容：图页和 PCB、器件、走线两头接着谁。"""

    def __init__(self, project: Project):
        self.project = project
        self.parts: dict[tuple, Part] = {(p.key, p.rid): p for p in parts(project).values()}
        profile = project.index.data.get("profile") or {}
        entries = {uuid: e for section in ("sheets", "pcbs", "panels") for uuid, e in (profile.get(section) or {}).items() if isinstance(e, dict)}
        self.docs: dict[tuple, tuple[str, Document]] = {}
        self.live: dict[tuple, dict[str, Record]] = {}
        self.titles: dict[tuple, str] = {}
        for rel, src in project.sources.items():
            for doc in src.documents:
                if doc.doc_type in MAIN_DOCS | {"PANEL", "SCH"}:
                    live = doc.live()
                    self.docs[doc.key], self.live[doc.key] = (rel, doc), live
                    self.titles[doc.key] = ((entries.get(doc.uuid) or {}).get("title")
                                            or next((r.fields.get("title") for r in live.values() if r.type == "META"), None) or PurePosixPath(rel).stem)
        self.objects: dict[tuple, dict[str, list[Record]]] = {}
        self.wiring: dict[tuple, tuple] = {}

    def owner(self, key: tuple, rec: Record) -> str:
        """记录属于哪个对象；引脚上的标记（父记录是「器件-引脚」）也算器件的。"""
        found = owner_id(rec)
        head = found.rpartition("-")[0]
        return head if (key, head) in self.parts else found

    def object(self, key: tuple, owner: str) -> list[Record]:
        if key not in self.objects:
            found = self.objects[key] = defaultdict(list)
            for rec in self.live.get(key, {}).values():
                found[self.owner(key, rec)].append(rec)
        return self.objects[key].get(owner, [])

    def anchor(self, key: tuple, owner: str) -> list[list[tuple]]:
        """整个对象在哪里：器件看自己的坐标，导线看全部线段。"""
        records = self.object(key, owner)
        whole = [r for r in records if r.type == "COMPONENT"] or [r for r in records if r.type != "ATTR"] or records
        return [line for r in whole for line in shape(r)]

    def find(self, name: str) -> set[tuple]:
        """标题、uuid 或文件路径对应的图页、PCB 或面板。"""
        found = {k for k, (rel, doc) in self.docs.items() if name in (self.titles[k], doc.uuid, rel)}
        found = {k for k in found if k[0] != "SCH"} or found        # 原理图常和 PCB 同名，这时指的是 PCB
        if len(found) > 1:
            raise FormatError(f"{name} 对应不止一份文档，改写成文件路径：" + "、".join(sorted(self.docs[k][0] for k in found)))
        return found

    # 走线、过孔、导线属于谁：从它出发沿着相连的线走，每条路走到第一个器件为止

    def _build(self, key: tuple) -> tuple[dict, Callable[[str], list[str]]]:
        """(每段线碰到哪些器件, 查一段线碰到哪些别的线的函数)。"""
        rel, doc = self.docs[key]
        live = self.live[key]
        attrs = attributes(live)
        library = lambda kind: {d.uuid: d.live() for d in self.project.sources[rel].documents if d.doc_type == kind}
        ends: dict[str, set[str]] = defaultdict(set)
        if key[0] == "PCB":
            layers = copper_layers(live)
            lines = {rid: c for rid, r in live.items() for c in [copper(r, layers)] if c}
            nets = defaultdict(list)
            for rid, c in lines.items():
                nets[c.rec.fields.get("netName") or ""].append(rid)
            footprints = library("FOOTPRINT")
            for (doc_key, cid), _ in self.parts.items():
                for _, net, x, y, radius in pads(doc, footprints, cid) if doc_key == key else ():
                    for rid in nets.get(net, ()):
                        points = lines[rid].points
                        if any(math.dist((x, y), _foot((x, y), a, b)) <= radius for a, b in zip(points, points[1:] or points)):
                            ends[rid].add(cid)
            return ends, lambda rid: [o for o in nets[lines[rid].rec.fields.get("netName") or ""]
                                      if o != rid and touching(lines[rid], lines[o])] if rid in lines else []
        symbols = library("SYMBOL")
        segments, spots = defaultdict(list), defaultdict(list)      # 导线 -> 线段；导线或没有位号的符号 -> 接点
        named = {}
        for rid, rec in live.items():
            if rec.type == "LINE" and rec.fields.get("lineGroup"):
                for line in shape(rec):
                    segments[owner_id(rec)].append(line)
                    spots[owner_id(rec)] += line
            elif rec.type == "COMPONENT":
                at = pins(live, symbols, attrs.get(rid, {}), rid)
                (named if self.parts[key, rid].designator else spots)[rid] = at
        on = lambda p, unit: (any(math.dist(p, _foot(p, a, b)) <= .1 for a, b in segments.get(unit, ()))
                              or any(math.dist(p, q) <= .1 for q in spots[unit]))
        for unit in spots:
            ends[unit] |= {cid for cid, at in named.items() if any(on(p, unit) for p in at)}
        return ends, lambda unit: [o for o in list(spots) if o != unit and (any(on(p, o) for p in spots[unit]) or any(on(p, unit) for p in spots[o]))
                                   ] if unit in spots else []

    def reaches(self, key: tuple, unit: str) -> set[str]:
        """这段线（或没有位号的符号）接着哪些器件。"""
        if key not in self.wiring:
            self.wiring[key] = self._build(key)
        ends, near = self.wiring[key]
        found, seen, todo = set(ends.get(unit, ())), {unit}, [unit]
        while todo:
            for other in near(todo.pop()):
                if other not in seen:
                    seen.add(other)
                    if ends.get(other):
                        found |= ends[other]
                    else:
                        todo.append(other)
        return found


def outline(project: Project, only: str | None = None) -> dict:
    """工程里有哪些图页和 PCB、上面有哪些器件，写认领范围之前先看它。only 是标题、文件路径或 uuid，只列这一份。"""
    view, out, notes = View(project), [], []
    chosen = view.find(only) if only else {k for k in view.docs if k[0] != "SCH"}
    if only and not chosen:
        raise FormatError(f"工程里没有 {only} 这份图页或 PCB；有的是：" + "、".join(view.titles[k] for k in view.docs if k[0] != "SCH"))
    if not chosen:
        notes.append("工程里没有图页和 PCB 的源文件（.esch2、.epcb2）" + (f"；索引以外只有 {'、'.join(sorted(project.others))}" if project.others else ""))
    for key, (rel, doc) in view.docs.items():
        if key not in chosen:
            continue
        live, attrs = view.live[key], attributes(view.live[key])
        found = []
        for (at, rid), part in view.parts.items():
            f = live[rid].fields if at == key else {}
            if at != key or not (part.designator or key[0] == "PCB"):      # 图页上没有位号的是图框、网络标识一类
                continue
            name = attrs.get(rid, {}).get("Name")
            value = name.fields.get("value") if name else None
            found.append({"designator": part.designator, **({"value": value} if value else {}), "x": f.get("x", 0), "y": f.get("y", 0),
                          **({"layer": layer_name(live, f.get("layerId"))} if key[0] == "PCB" else {})})
        out.append({"type": key[0], "title": view.titles[key], "uuid": doc.uuid, "file": rel,
                    "records": dict(Counter(r.type for r in live.values()).most_common()),
                    "part_count": len(found),
                    "parts": sorted(found, key=lambda p: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", p["designator"])])})
    if not only and sum(d["part_count"] for d in out) > MANY:
        for d in out:
            del d["parts"]
        notes.append("器件太多，这里只给了数量。要看哪一份的器件，就写明它的标题再查一次")
    return {"index": project.index_name, "documents": out, "other_files": sorted(project.others), "notes": notes}


# ---------- 一处改动 ----------

@dataclass
class Touched:
    """一个对象在一份副本里的改动。"""
    key: tuple | None                   # 所在文档；工程一级的设置为 None
    owner: str                          # 对象标识
    rids: list[str]
    where: str                          # 文件
    what: str
    how: str                            # 新增 / 删除 / 修改
    targets: tuple                      # 放弃这处改动时要还原的地方，写法同 Conflict.target；空的表示还原不了
    evidence: object
    setting: bool = False               # 没有坐标的设置，或者整份文档


def _matters(old: Record | None, new: Record | None) -> bool:
    """这条记录的改动算不算人改的。"""
    if change(old, new) != "user" or (old or new).type in DERIVED:
        return False
    if old is None or new is None:
        return True
    try:
        a, b = ({k: v for k, v in plain(r).items() if k not in VIEW_FIELDS} for r in (old, new))
    except (FormatError, AttributeError):
        return True
    for body in (a, b):
        if isinstance(body.get("attrs"), dict):
            body["attrs"] = {k: v for k, v in body["attrs"].items() if k != "Channel ID"}
    return not close(a, b) and not (new.type == "ATTR" and new.fields.get("key") == "Channel ID")


def _follows_net(rid: str, rec: Record, old: dict, new: dict) -> bool:
    """网络记录和它的规则随使用者增减，不单独算。"""
    if rec.type == "NET":
        return rid not in old or rid not in new
    if rec.type == "RULE_SELECTOR":
        name = json.loads(rid)[1]
        return isinstance(name, list) and name[:1] == ["NET"] and _net(name[1], old) != _net(name[1], new)
    return False


def _net(name: str, live: dict) -> bool:
    return dumps(["NET", name]) in live


def _verb(old, new) -> str:
    return "新增" if old is None else "删除" if new is None else "修改"


def touched(base: View, side: View) -> list[Touched]:
    """side 相对 base 改了哪些对象。"""
    out, titles = _project_settings(base, side)
    for key in [*base.docs, *(k for k in side.docs if k not in base.docs)]:
        old, new = base.docs.get(key), side.docs.get(key)
        rel = (new or old)[0]
        kind = {"SCH_PAGE": "图页", "PCB": "PCB", "PANEL": "面板", "SCH": "原理图设置"}[key[0]]
        name = f"{kind} {(side if new else base).titles[key]}"
        hashes = [v and hashlib.sha256("\n".join(r.payload for r in v[1].live().values()).encode()).hexdigest() for v in (old, new)]
        if old is None or new is None:
            out.append(Touched(key, "", [], rel, name, _verb(old, new), (("file", rel),), hashes, True))
            continue
        a, b = base.live[key], side.live[key]
        rids = [rid for rid in {**a, **b} if _matters(a.get(rid), b.get(rid)) and not _follows_net(rid, b.get(rid) or a[rid], a, b)]
        if old[0] != new[0]:
            out.append(Touched(key, "文件名", [], rel, name, f"把文件名由 {old[0]} 改为 {new[0]}，修改", (), [old[0], new[0]], True))
        if key[0] not in MAIN_DOCS:
            if rids:
                out.append(Touched(key, "", [], rel, name, "修改", (("file", rel),), hashes, True))
            continue
        objects = defaultdict(list)
        for rid in rids:
            rec = b.get(rid) or a[rid]
            objects[SETTINGS.get(rec.type) or (side if rid in b else base).owner(key, rec)].append(rid)
        for owner, mine in objects.items():
            first = b.get(owner) or a.get(owner)
            if first is None or first.type == "WIRE":       # 导线用它的线段来称呼
                first = next((r for v in (side, base) for r in v.object(key, owner) if r.type == "LINE"), None) or b.get(mine[0]) or a[mine[0]]
            whole = [view.object(key, owner) or None for view in (base, side)] if owner not in SETTINGS.values() else [1, 1]
            place = base.anchor(key, owner) or side.anchor(key, owner)
            targets = (("records", tuple((rel, key, rid) for rid in mine)),) if old[0] == new[0] else ()
            what = f"{name} 的{owner}" if owner in SETTINGS.values() else label(first, b, a)
            if first.type == "COMPONENT" and what.endswith(first.id):       # 没有位号的符号，用名称称呼
                named = {r.fields.get("key"): r.fields.get("value") for v in (side, base) for r in v.object(key, owner) if r.type == "ATTR"}
                source = re.search(r'"name":\s*"([^"]+)"', str((first.fields.get("attrs") or {}).get("DeviceName")))
                title = named.get("Global Net Name") or named.get("Name") or source and source[1]
                what = f"符号 {title}（{first.id}）" if title else what
            if first.type in SHAPES:
                what = f"{SHAPES[first.type]} {first.fields.get('text') or first.fields.get('value') or first.id}"
                what = f"板框（{what}）" if key[0] == "PCB" and first.fields.get("layerId") == OUTLINE else what
            if first.type == "META":        # 标题在图页里和工程索引里各有一份
                what, targets = f"{name} 的标题等属性", targets and targets + titles.pop(key, ())
            out.append(Touched(key, owner, mine, rel, what, _verb(*whole), targets,
                               [[rid, *(live[rid].payload if rid in live else None for live in (a, b))] for rid in mine], not place))
        if key in titles:
            out.append(Touched(key, "索引", [], side.project.index_name, f"工程索引里 {name} 的条目", "修改", titles[key], [side.titles[key]], True))
    return out + _libraries(base, side)


def _libraries(base: View, side: View) -> list[Touched]:
    """改过内容的内嵌库文档。增减跟着引用走，不算；同一份库文档在几个文件里各有一份，合起来算一处。"""
    copies = [{(rel, d.key): d.live() for rel, src in v.project.sources.items() for d in src.documents if d.doc_type in ("DEVICE", "SYMBOL", "FOOTPRINT")}
              for v in (base, side)]
    found = defaultdict(list)
    for at, new in copies[1].items():
        old = copies[0].get(at)
        if old and any(_matters(old.get(rid), new.get(rid)) for rid in {**old, **new}):
            found[at[1]].append(at[0])
    out = []
    for key, rels in found.items():
        live = copies[1][rels[0], key]
        title = next((r.fields.get("title") for r in live.values() if r.type == "META"), None) or key[1]
        kind = {k.upper(): v for k, v in LIBRARY_KEYS.items()}[key[0]]
        out.append(Touched(key, "库文档", [], rels[0], f"库文档 {kind} {title}", "修改", tuple(("document", rel, key) for rel in rels),
                           [[(rid, r.payload) for rid, r in c[rels[0], key].items()] for c in copies]))
    return out


def _project_settings(base: View, side: View) -> tuple[list[Touched], dict[tuple, tuple]]:
    """工程索引里不随文档增减的内容，以及本工具的设置文件；某份文档的条目另外列出：{文档: 改了索引的哪几处}。"""
    out, titles = [], defaultdict(tuple)

    def walk(path: tuple, a, b):
        if a == b or path and path[-1] in STAMP_FIELDS | VIEW_FIELDS:
            return
        if isinstance(a, dict) and isinstance(b, dict):
            for key in [*a, *(k for k in b if k not in a)]:
                walk(path + (key,), a.get(key), b.get(key))
            return
        if path[:1] == ("profile",) and (a is None or b is None) and len(path) == 3:
            return              # 图页、PCB 的条目跟着文件增减
        if path[:2] == OWNER and not a or path in FILLED_EMPTY and not a and not b:
            return              # 编辑器保存旧工程时补的
        doc = next((k for k in {**base.docs, **side.docs} if k[1] in path), None)
        if doc:
            titles[doc] += (("index", path),)
            return
        out.append(Touched(None, "索引 " + ".".join(path), [], side.project.index_name, "工程索引 " + ".".join(path), _verb(a, b),
                           (("index", path),), [a, b], True))

    walk((), base.project.index.data, side.project.index.data)
    clean = lambda raw: raw and raw.replace(b"\r\n", b"\n")
    for rel in OWN_FILES:
        a, b = (clean(v.project.others.get(rel)) for v in (base, side))
        if a != b:
            out.append(Touched(None, rel, [], rel, "认领文件" if rel == CLAIMS else "合并设置文件", _verb(a, b), (("file", rel),),
                               [v and hashlib.sha256(v).hexdigest() for v in (a, b)], True))
    return out, titles


# ---------- 判断 ----------

class Judge:
    """一份改动对着全部人的认领逐处判断。"""

    def __init__(self, claims: dict[str, Claim], base: View, side: View):
        self.claims, self.base, self.side = claims, base, side
        self.views = base, side
        self.pages = {n: set().union(*(v.find(p) for p in c.pages for v in self.views)) for n, c in claims.items()}
        self.boxes = {n: defaultdict(list) for n in claims}
        for name, claim in claims.items():
            for where, box in claim.areas:
                for key in set().union(*(v.find(where) for v in self.views)):
                    self.boxes[name][key].append(box)
        self.uids = {p.scope + "/" + p.uid for p in base.parts.values() if p.uid}
        self.mine = {n: self._own_parts(n) for n in claims}

    def _own_parts(self, name: str) -> set:
        """这个人名下的器件：认领了位号的，以及认领的图页上的；原理图和 PCB 上是同一个。
        基线里就有的按基线的位号和图页算，改了位号或者挪到自己的图页上，不会因此变成自己的。"""
        out = set()
        for view in self.views:
            for at, part in view.parts.items():
                known = at in self.base.parts or f"{part.scope}/{part.uid}" in self.uids
                if (view is self.base or not known) and (at[0] in self.pages[name] or self.claims[name].names(part.designator)):
                    out |= {at, (part.scope, part.uid)} if part.uid else {at}
        return out

    def _is_mine(self, name: str, view: View, key: tuple, rid: str) -> bool:
        part = view.parts.get((key, rid))
        return bool(part) and ((key, rid) in self.mine[name] or bool(part.uid) and (part.scope, part.uid) in self.mine[name])

    def _by_part(self, name: str, view: View, item: Touched) -> bool:
        """因为器件是自己的，这个对象也算自己的。"""
        part = view.parts.get((item.key, item.owner))
        if part and (part.designator or part.uid):
            return self._is_mine(name, view, item.key, item.owner)
        return bool(self.mine[name]) and any(self._is_mine(name, view, item.key, rid) for rid in view.reaches(item.key, item.owner))

    def _present(self, item: Touched) -> list[View]:
        """改动在哪几份工程里看得到。往已有的导线上加一段，旧的那份里就没有它，不该拿整根旧导线去比。"""
        return [v for v in self.views if (item.key, item.owner) in v.parts or any(rid in v.live.get(item.key, {}) for rid in item.rids)]

    def _shape(self, view: View, item: Touched) -> list[list[tuple]]:
        """这次改动在这份工程里落在哪里：改过的线段看线段本身，属性和焊盘网络看所属的对象。"""
        live = view.live.get(item.key, {})
        records = [live[rid] for rid in item.rids if rid in live]
        if any(r.type == "COMPONENT" for r in view.object(item.key, item.owner)):
            return view.anchor(item.key, item.owner)
        drawn = [line for r in records if r.type != "ATTR" for line in shape(r)]
        other = [v.live.get(item.key, {}) for v in self.views]
        renamed = any(r.type == "ATTR" and len({live[r.id].fields.get("value") if r.id in live else None for live in other}) > 1 for r in records)
        return view.anchor(item.key, item.owner) if renamed or not drawn else drawn

    def covers(self, name: str, item: Touched) -> bool:
        """这处改动是不是全在这个人的范围里。"""
        claim = self.claims[name]
        if item.owner == "库文档":
            return any(self._holds(name, view, key, rid) for view, key, rid in self.users(item))
        if item.key in self.pages[name] or item.setting and claim.settings:
            return True
        if item.setting:
            return False
        return all(self._covered(name, view, item) for view in self._present(item))

    def _covered(self, name: str, view: View, item: Touched) -> bool:
        lines = self._shape(view, item)
        return outside(lines, self.boxes[name][item.key]) is None or self._by_part(name, view, item)

    def users(self, item: Touched) -> list[tuple]:
        """哪些器件用到这份库文档。"""
        return [(view, key, rec.fields["parentId"]) for view in self.views for key, live in view.live.items() for rec in live.values()
                if rec.type == "ATTR" and rec.fields.get("value") == item.key[1] and rec.fields.get("key") in LIBRARY_KEYS and rec.fields.get("parentId")]

    def _holds(self, name: str, view: View, key: tuple, rid: str) -> bool:
        return (key in self.pages[name] or self._is_mine(name, view, key, rid)
                or outside(view.anchor(key, rid), self.boxes[name][key]) is None)

    def intrudes(self, name: str, item: Touched) -> str | None:
        """器件是自己的，但是放进了别人的区域，或者用了别人认领的位号；原来就在那里的不算。"""
        if item.setting or item.owner == "库文档" or item.key in self.pages[name]:
            return None
        old, new = (self._shape(v, item) if v in self._present(item) else [] for v in self.views)
        if new and outside(new, self.boxes[name][item.key]) is not None:
            for other, boxes in self.boxes.items():
                if other != name and any(inside_of(new, box) and not inside_of(old, box) for box in boxes[item.key]):
                    return f"进到了 {other} 认领的区域"
        names = [v.parts[item.key, item.owner].designator if (item.key, item.owner) in v.parts else "" for v in self.views]
        if names[0] != names[1] and names[1] and not self.claims[name].names(names[1]):
            for other, claim in self.claims.items():
                if other != name and claim.names(names[1]) and not (names[0] and claim.names(names[0])):
                    return f"用了 {other} 认领的位号"
        return None

    def spot(self, name: str, item: Touched) -> list | None:
        """报告里给的位置：改动落在范围外的第一个点，新的位置优先。"""
        if item.setting or item.owner == "库文档":
            return None
        for view in reversed(self._present(item)):
            at = outside(self._shape(view, item), self.boxes[name][item.key])
            if at:
                return [round(v, 4) for v in at]
        return None

    def moved_to(self, item: Touched, at: list | None) -> list | None:
        """报的是器件挪动之前的位置时，它现在在哪里。"""
        spots = [v.anchor(item.key, item.owner) for v in self.views if (item.key, item.owner) in v.parts]
        if at is None or len(spots) < 2 or any(len(s) != 1 or len(s[0]) != 1 for s in spots):
            return None
        before, now = ([round(v, 4) for v in s[0][0]] for s in spots)
        return now if at == before != now else None

    def owners(self, name: str, item: Touched) -> list[str]:
        """这处改动属于哪些别人的范围。跨着几个人的区域时都列出来。"""
        out = []
        for other in self.claims:
            if other == name:
                continue
            lines = [] if item.setting or item.owner == "库文档" else [line for v in self._present(item) for line in self._shape(v, item)]
            if self.covers(other, item) or any(inside_of(lines, box) for box in self.boxes[other][item.key]):
                out.append(other)
        return out


def judge(claims: dict[str, Claim], name: str, base: View, side: View, number: int, who: str) -> tuple[list[Conflict], list[str]]:
    """name 的这份副本有哪些越界的改动，以及值得知道、但不算越界的事。number 是这份副本在三份输入里的序号。"""
    if name not in claims:
        raise FormatError(f"认领范围里没有 {name}，只有：{'、'.join(claims)}")
    court = Judge(claims, base, side)
    by = f"{name}（{who}）" if who in (OURS, THEIRS) else f"{name} "
    found, notes = [], []
    for item in touched(base, side):
        why = court.intrudes(name, item) if (inside := court.covers(name, item)) else None
        if inside and not why:
            if item.owner == "库文档":
                others = sorted({f"{view.parts[key, rid].designator or rid}" for view, key, rid in court.users(item)
                                 if (key, rid) in view.parts and not court._holds(name, view, key, rid)})
                if others:
                    notes.append(f"{by}改了{item.what}，它的范围外也有器件在用：{'、'.join(others[:8])}" + (f" 等 {len(others)} 个" if len(others) > 8 else ""))
            continue
        at, owners = court.spot(name, item), court.owners(name, item)
        page, now = court.side.titles.get(item.key) or base.titles.get(item.key), court.moved_to(item, at)
        detail = f"{by}{item.how}了它" + (f"，位置 {page} ({at[0]:g},{at[1]:g})" if at else "") + (f"，已挪到 ({now[0]:g},{now[1]:g})" if now else "") + "；"
        detail += why or ("这里属于 " + "、".join(owners) + " 的范围" if owners else "这里没有人认领")
        found.append(Conflict(
            "scope", item.where, item.what, detail,
            hint="认可这处改动就裁决为 accept" + ("；不要它就裁决为 base，这一边的这个对象退回基线" if item.targets else ""),
            choices=("base", "accept") if item.targets else ("accept",),
            data={"side": who, "person": name, "owners": owners, "at": at, "page": page, **({"moved_to": now} if now else {})},
            target=("scope", number, item.targets or ((item.key, item.owner),)), evidence=item.evidence))
    return found, notes


def overlaps(claims: dict[str, Claim], base: View) -> list[str]:
    """几个人的认领互相重叠的地方。重叠不算错，两个人都可以改，但多半是写漏了，所以只提示。"""
    court = Judge(claims, base, base)
    out, names = [], list(claims)
    for n, a in enumerate(names):
        for b in names[n + 1:]:
            pages = [base.titles[k] for k in base.docs if k in court.pages[a] and k in court.pages[b]]
            areas = [base.titles[k] for k in base.docs for x in court.boxes[a][k] for y in court.boxes[b][k]
                     if min(x[2], y[2]) - max(x[0], y[0]) > SLACK and min(x[3], y[3]) - max(x[1], y[1]) > SLACK]
            both = sorted({p.designator for p in base.parts.values() if p.designator and claims[a].names(p.designator) and claims[b].names(p.designator)})
            for what, found in (("图页或 PCB", pages), ("区域，在", areas), ("器件", both)):
                if found:
                    out.append(f"{a} 和 {b} 的认领有重叠的{what} {'、'.join(dict.fromkeys(found))}")
            for one, other in ((a, b), (b, a)):         # 一人按位号、另一人按图页或区域认领了同一个器件
                shared = defaultdict(list)
                for (key, rid), part in base.parts.items():
                    if part.designator and claims[one].names(part.designator) and not claims[other].names(part.designator):
                        if key in court.pages[other]:
                            shared[base.titles[key]].append(part.designator)
                        elif court.boxes[other][key] and outside(base.anchor(key, rid), court.boxes[other][key]) is None:
                            shared[f"{base.titles[key]} 的区域"].append(part.designator)
                for where, found in shared.items():
                    found = sorted(set(found))
                    out.append(f"{one} 按位号认领的 {'、'.join(found[:8])}" + (f" 等 {len(found)} 个" if len(found) > 8 else "")
                               + f" 也在 {other} 认领的 {where}里，两个人都可以改")
    missing = {name: [w for w in [*c.pages, *(w for w, _ in c.areas)] if not base.find(w)] for name, c in claims.items()}
    out += [f"{name} 认领的 {'、'.join(dict.fromkeys(what))} 在基线里找不到，可能写错了，也可能还没有建" for name, what in missing.items() if what]
    return out


def check(base: Project, sides: dict[str, tuple[Project, str | None]], raw: bytes | None, where: str = CLAIMS) -> tuple[list[Conflict], list[str]]:
    """检查越界。sides 是 {ours / theirs: (副本, 名字)}，名字为 None 的一边不检查。认领以 raw 为准，不给就用基线里的那份。"""
    raw = raw if raw is not None else base.others.get(CLAIMS)
    named = {who: name for who, (_, name) in sides.items() if name}
    if raw is None:
        if named:
            raise FormatError(f"基线里没有 {CLAIMS}，不知道每个人认领了什么；把它提交到基线里，或者用 --claims 指定一份")
        return [], []
    claims = load(raw, where)
    if not named:
        return [], [f"工程里有认领范围（{where}），但没有写明两边各是谁，所以没有检查越界；用 --ours-as 和 --theirs-as 写明"]
    start = View(base)
    found, notes = [], overlaps(claims, start)
    for who, (project, name) in sides.items():
        if name is None:
            notes.append(f"没有写明 {who} 是谁，这一边没有检查越界")
            continue
        more, said = judge(claims, name, start, View(project), 2 if who == THEIRS else 1, who)
        found += more
        notes += said
    return found, notes
