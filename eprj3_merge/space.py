"""PCB 上两边各自改动的走线和过孔之间，同层、不同网络、铜皮碰在一起的地方。

只看走线（直线和圆弧）与过孔。间距不足但没有碰到的，以及和焊盘、铺铜、填充之间的，交给复验里的原生 DRC。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

from .merge import OURS, SIDES, THEIRS, Conflict, Result, label
from .project import Project
from .records import Record

COPPER = {"TOP", "BOTTOM", "SIGNAL", "PLANE"}
LAYER_NAMES = {1: "顶层", 2: "底层"}
CHORD = 0.05        # 圆弧折成线段时允许的误差，单位 mil
TOUCH = 1e-6        # 刚好挨着也算碰到，DRC 对这种情况报的间距是 0


@dataclass
class Copper:
    rec: Record
    points: list[tuple]         # 中心线的顶点；过孔只有一个点
    radius: dict[int, float]    # 层 -> 半宽或半径
    box: tuple                  # (xmin, ymin, xmax, ymax)


def _arc(x1, y1, x2, y2, degrees) -> list[tuple]:
    """圆弧折成的顶点。degrees 是圆心角，逆时针为正（黑盒实测，见 docs/format-notes.md）。"""
    chord, half = math.hypot(x2 - x1, y2 - y1), math.radians(degrees) / 2
    if not chord or not math.sin(half):
        return [(x1, y1), (x2, y2)]
    r = chord / 2 / abs(math.sin(half))
    away = chord / 2 / math.tan(half)       # 圆心到弦的距离，正的在前进方向左侧
    cx = (x1 + x2) / 2 - (y2 - y1) / chord * away
    cy = (y1 + y2) / 2 + (x2 - x1) / chord * away
    n = max(2, math.ceil(abs(half) / math.acos(max(0.0, 1 - CHORD / r))))
    start = math.atan2(y1 - cy, x1 - cx)
    inner = [(cx + r * math.cos(start + 2 * half * k / n), cy + r * math.sin(start + 2 * half * k / n)) for k in range(1, n)]
    return [(x1, y1), *inner, (x2, y2)]


def copper(rec: Record | None, layers: set[int]) -> Copper | None:
    """记录对应的铜皮；不是走线或过孔、不在铜层上、或者读不出形状时返回 None。"""
    f = rec.fields if rec else {}
    try:
        if rec and rec.type in ("LINE", "ARC") and f.get("layerId") in layers:
            ends = [float(f[k]) for k in ("startX", "startY", "endX", "endY")]
            points = _arc(*ends, float(f["angle"])) if rec.type == "ARC" else [tuple(ends[:2]), tuple(ends[2:])]
            radius = {f["layerId"]: float(f["width"]) / 2}
        elif rec and rec.type == "VIA" and f.get("viaType") != "BLIND":     # 盲埋孔的起止层由规则决定，留给 DRC
            points = [(float(f["centerX"]), float(f["centerY"]))]
            hidden = f.get("unusedInnerLayers") or ()
            radius = {n: float(f["holeDiameter" if n in hidden else "viaDiameter"]) / 2 for n in layers}
        else:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    xs, ys, wide = [p[0] for p in points], [p[1] for p in points], max(radius.values(), default=0)
    return Copper(rec, points, radius, (min(xs) - wide, min(ys) - wide, max(xs) + wide, max(ys) + wide))


def _foot(p: tuple, a: tuple, b: tuple) -> tuple:
    """线段 ab 上离 p 最近的点。"""
    dx, dy = b[0] - a[0], b[1] - a[1]
    size = dx * dx + dy * dy
    t = min(1.0, max(0.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / size)) if size else 0.0
    return a[0] + t * dx, a[1] + t * dy


def _closest(a: tuple, b: tuple, c: tuple, d: tuple) -> tuple[float, tuple, tuple]:
    """线段 ab 和 cd 的 (距离, ab 上的点, cd 上的点)；相交时两个点都是交点。"""
    ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], d[0] - c[0], d[1] - c[1]
    cross = ux * vy - uy * vx
    if cross:
        t = ((c[0] - a[0]) * vy - (c[1] - a[1]) * vx) / cross
        s = ((c[0] - a[0]) * uy - (c[1] - a[1]) * ux) / cross
        if 0 <= t <= 1 and 0 <= s <= 1:
            at = a[0] + t * ux, a[1] + t * uy
            return 0.0, at, at
    pairs = [(a, _foot(a, c, d)), (b, _foot(b, c, d)), (_foot(c, a, b), c), (_foot(d, a, b), d)]
    return min(((math.dist(p, q), p, q) for p, q in pairs), key=lambda x: x[0])


def touching(a: Copper, b: Copper) -> tuple[list[int], tuple, bool] | None:
    """两块铜碰在一起时返回 (在哪些层, 位置, 中心线是否相交)。位置的取法与原生 DRC 一致：
    中心线相交时取交点，过孔压着走线时取走线上最近的点，否则取两条中心线最近处的中点。"""
    if a.box[0] > b.box[2] or b.box[0] > a.box[2] or a.box[1] > b.box[3] or b.box[1] > a.box[3]:
        return None
    segments = lambda c: list(zip(c.points, c.points[1:])) or [(c.points[0], c.points[0])]
    gap, p, q = min((_closest(*s, *t) for s in segments(a) for t in segments(b)), key=lambda x: x[0])
    layers = sorted(n for n in a.radius.keys() & b.radius.keys() if gap <= a.radius[n] + b.radius[n] + TOUCH)
    if not layers:
        return None
    single = [len(c.points) == 1 for c in (a, b)]
    at = q if single == [True, False] else p if single == [False, True] else ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
    return layers, at, gap == 0 and not any(single)


def copper_layers(live: dict[str, Record]) -> set[int]:
    return {json.loads(i)[1] for i, r in live.items()
            if r.type == "LAYER" and r.fields.get("layerType") in COPPER and r.fields.get("use", True)}


def layer_name(live: dict[str, Record], number: int) -> str:
    rec = live.get(f'["LAYER",{number}]')
    return LAYER_NAMES.get(number) or (rec and rec.fields.get("layerName")) or f"层 {number}"


def check_overlaps(result: Result, ours: Project, theirs: Project) -> None:
    """一段来自 ours、另一段来自 theirs，合到一起才碰上的走线和过孔。某一份副本里本来就碰着的不算；
    已经因为网络改名等原因报过冲突的记录也不再报，那是同一件事。"""
    reported = {at for c in result.conflicts if c.kind == "reference" for at in c.target[1]}
    for rel, src in result.project.sources.items():
        for doc in src.documents:
            if doc.doc_type != "PCB":
                continue
            live = doc.live()
            layers = copper_layers(live)
            changed = [(who, shape) for rid, rec in live.items() if (who := result.origin.get((rel, doc.key, rid)))
                       and (rel, doc.key, rid) not in reported and (shape := copper(rec, layers))]
            changed.sort(key=lambda item: item[1].box[0])
            copies = [p.sources[rel].by_key()[doc.key].live() for p in (ours, theirs)
                      if rel in p.sources and doc.key in p.sources[rel].by_key()]
            near: list = []
            for who, b in changed:
                near = [item for item in near if item[1].box[2] >= b.box[0]]
                for whose, a in near:
                    if who == whose != "both" or _net(a) == _net(b):
                        continue
                    hit = touching(a, b)
                    if hit and not any(_already(side, a, b, layers) for side in copies):
                        first, second = ((whose, a), (who, b)) if whose == OURS or who == THEIRS else ((who, b), (whose, a))
                        result.conflicts.append(_conflict(rel, doc.key, live, first, second, *hit))
                near.append((who, b))


def _net(c: Copper) -> str:
    return c.rec.fields.get("netName") or ""        # 没有网络的铜碰到别的网络，DRC 同样报错


def _already(side: dict[str, Record], a: Copper, b: Copper, layers: set[int]) -> bool:
    x, y = (copper(side.get(c.rec.id), layers) for c in (a, b))
    return bool(x and y and _net(x) != _net(y) and touching(x, y))


def _conflict(rel: str, key: tuple, live: dict, first: tuple, second: tuple, layers: list[int], at: tuple, crossing: bool) -> Conflict:
    x, y = round(at[0], 4), round(at[1], 4)
    names = [("两边都改过的 " if who == "both" else f"{who} 的 ") + label(c.rec, live) for who, c in (first, second)]
    where = "各铜层" if len(layers) > 1 else layer_name(live, layers[0])
    return Conflict(
        "overlap", rel, f"{where} ({x:g}, {y:g})",
        f"{names[0]} 和 {names[1]} 在{where}{'相交，交点' if crossing else '重叠，位置'} ({x:g}, {y:g})，网络不同",
        ours=first[1].rec.body, theirs=second[1].rec.body, choices=SIDES,
        hint="让一边的走线或过孔避开；或者写裁决取其中一边，放弃另一边的这段改动",
        target=("records", tuple((rel, key, c.rec.id) for _, c in (first, second))),
        data={"layers": layers, "x": x, "y": y, "nets": [_net(first[1]), _net(second[1])],
              "records": [first[1].rec.id, second[1].rec.id], "from": [first[0], second[0]]})
