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
from .shapes import arc_geometry, arc_points

COPPER = {"TOP", "BOTTOM", "SIGNAL", "PLANE"}
LAYER_NAMES = {1: "顶层", 2: "底层"}
TOUCH = 1e-6        # 刚好挨着也算碰到，DRC 对这种情况报的间距是 0


@dataclass
class Copper:
    rec: Record
    points: list[tuple]         # 中心线的顶点；过孔只有一个点；圆弧是折成的折线，画图用
    radius: dict[int, float]    # 层 -> 半宽或半径
    box: tuple                  # (xmin, ymin, xmax, ymax)
    arc: tuple | None = None    # 圆弧的 (圆心 x, 圆心 y, 半径, 起点方向的角, 圆心角)；碰没碰到按它精确算


def copper(rec: Record | None, layers: set[int]) -> Copper | None:
    """记录对应的铜皮；不是走线或过孔、不在铜层上、或者读不出形状时返回 None。"""
    f = rec.fields if rec else {}
    try:
        if rec and rec.type in ("LINE", "ARC") and f.get("layerId") in layers:
            ends = [float(f[k]) for k in ("startX", "startY", "endX", "endY")]
            arc = arc_geometry(*ends, float(f["angle"])) if rec.type == "ARC" else None
            points = arc_points(*ends, float(f["angle"])) if arc else [tuple(ends[:2]), tuple(ends[2:])]
            radius = {f["layerId"]: float(f["width"]) / 2}
        elif rec and rec.type == "VIA" and f.get("viaType") != "BLIND":     # 盲埋孔的起止层由规则决定，留给 DRC
            points, arc = [(float(f["centerX"]), float(f["centerY"]))], None
            hidden = f.get("unusedInnerLayers") or ()
            radius = {n: float(f["holeDiameter" if n in hidden else "viaDiameter"]) / 2 for n in layers}
        else:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    extremes = [_on_circle(arc, k * math.pi / 2) for k in range(4) if _within(arc, k * math.pi / 2)] if arc else []
    xs, ys, wide = [p[0] for p in points + extremes], [p[1] for p in points + extremes], max(radius.values(), default=0)
    return Copper(rec, points, radius, (min(xs) - wide, min(ys) - wide, max(xs) + wide, max(ys) + wide), arc)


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


def _within(arc: tuple, angle: float) -> bool:
    """这个方向在不在圆弧上。"""
    _, _, _, start, sweep = arc
    turn = ((angle - start) if sweep > 0 else (start - angle)) % math.tau
    return turn <= abs(sweep) + 1e-12 or turn >= math.tau - 1e-12


def _on_circle(arc: tuple, angle: float) -> tuple:
    return arc[0] + arc[2] * math.cos(angle), arc[1] + arc[2] * math.sin(angle)


def _along(arc: tuple, p: tuple) -> float:
    """圆弧上的点离起点转过的角，用来按圆弧的走向挑交点。"""
    turn = math.atan2(p[1] - arc[1], p[0] - arc[0]) - arc[3]
    return (turn if arc[4] > 0 else -turn) % math.tau


def _point_arc(p: tuple, arc: tuple, ends: tuple) -> tuple[float, tuple]:
    """点到圆弧的 (距离, 圆弧上最近的点)。"""
    best = min(((math.dist(p, e), e) for e in ends), key=lambda x: x[0])
    d = math.dist(p, arc[:2])
    if d and _within(arc, math.atan2(p[1] - arc[1], p[0] - arc[0])):
        q = (arc[0] + arc[2] * (p[0] - arc[0]) / d, arc[1] + arc[2] * (p[1] - arc[1]) / d)
        best = min(best, (abs(d - arc[2]), q), key=lambda x: x[0])
    return best


def _segment_arc(a: tuple, b: tuple, arc: tuple, ends: tuple) -> tuple[float, tuple, tuple]:
    """线段 ab 到圆弧的 (距离, 线段上的点, 圆弧上的点)。最近处只可能是交点、四个端点，
    或者圆心到线段的垂足（线段在圆外时）；逐个算，取最近的。"""
    (cx, cy, r, *_), (ux, uy) = arc, (b[0] - a[0], b[1] - a[1])
    size, fx, fy = ux * ux + uy * uy, a[0] - cx, a[1] - cy
    if size:
        half, rest = fx * ux + fy * uy, fx * fx + fy * fy - r * r
        disc = half * half - size * rest
        if disc >= 0:
            meet = [(a[0] + t * ux, a[1] + t * uy) for t in ((-half - math.sqrt(disc)) / size, (-half + math.sqrt(disc)) / size) if 0 <= t <= 1]
            meet = [m for m in meet if _within(arc, math.atan2(m[1] - cy, m[0] - cx))]
            if meet:
                first = min(meet, key=lambda m: _along(arc, m))
                return 0.0, first, first
    found = [(g, p, q) for p in (a, b) for g, q in [_point_arc(p, arc, ends)]]
    found += [(math.dist(e, f), f, e) for e in ends for f in [_foot(e, a, b)]]
    foot = _foot(arc[:2], a, b)
    d = math.dist(foot, arc[:2])
    if d > r and _within(arc, math.atan2(foot[1] - cy, foot[0] - cx)):
        found.append((d - r, foot, (cx + r * (foot[0] - cx) / d, cy + r * (foot[1] - cy) / d)))
    return min(found, key=lambda x: x[0])


def _arc_arc(one: tuple, ends1: tuple, two: tuple, ends2: tuple) -> tuple[float, tuple, tuple]:
    """两段圆弧的 (距离, 第一段上的点, 第二段上的点)。最近处只可能是交点、四个端点，
    或者两个圆心连线上的点；逐个算，取最近的。"""
    (x1, y1, r1, *_), (x2, y2, r2, *_) = one, two
    d = math.dist((x1, y1), (x2, y2))
    if d and abs(r1 - r2) <= d <= r1 + r2:
        along = (d * d + r1 * r1 - r2 * r2) / (2 * d)
        h = math.sqrt(max(0.0, r1 * r1 - along * along))
        mx, my = x1 + along * (x2 - x1) / d, y1 + along * (y2 - y1) / d
        meet = [(mx + k * h * (y2 - y1) / d, my - k * h * (x2 - x1) / d) for k in (1, -1)]
        meet = [m for m in meet if _within(one, math.atan2(m[1] - y1, m[0] - x1)) and _within(two, math.atan2(m[1] - y2, m[0] - x2))]
        if meet:
            first = min(meet, key=lambda m: _along(one, m))
            return 0.0, first, first
    found = [(g, e, q) for e in ends1 for g, q in [_point_arc(e, two, ends2)]]
    found += [(g, p, e) for e in ends2 for g, p in [_point_arc(e, one, ends1)]]
    if d:
        ux, uy = (x2 - x1) / d, (y2 - y1) / d
        found += [(math.dist(p, q), p, q) for s in (1, -1) for p in [(x1 + s * r1 * ux, y1 + s * r1 * uy)]
                  if _within(one, math.atan2(s * uy, s * ux)) for t in (1, -1) for q in [(x2 + t * r2 * ux, y2 + t * r2 * uy)]
                  if _within(two, math.atan2(t * uy, t * ux))]
    return min(found, key=lambda x: x[0])


def _gap(a: Copper, b: Copper) -> tuple[float, tuple, tuple]:
    """两条中心线（过孔是一个点）的 (距离, a 上的点, b 上的点)。圆弧按真实的圆算，不用折线。"""
    if b.arc and not a.arc:
        gap, q, p = _gap(b, a)
        return gap, p, q
    if a.arc:
        ends = (a.points[0], a.points[-1])
        if b.arc:
            return _arc_arc(a.arc, ends, b.arc, (b.points[0], b.points[-1]))
        if len(b.points) == 1:
            gap, p = _point_arc(b.points[0], a.arc, ends)
            return gap, p, b.points[0]
        gap, q, p = _segment_arc(b.points[0], b.points[-1], a.arc, ends)
        return gap, p, q
    segments = lambda c: list(zip(c.points, c.points[1:])) or [(c.points[0], c.points[0])]
    return min((_closest(*s, *t) for s in segments(a) for t in segments(b)), key=lambda x: x[0])


def touching(a: Copper, b: Copper) -> tuple[list[int], tuple, bool] | None:
    """两块铜碰在一起时返回 (在哪些层, 位置, 中心线是否相交)。位置的取法与原生 DRC 一致：
    中心线相交时取交点，过孔压着走线时取走线上最近的点，否则取两条中心线最近处的中点。"""
    if a.box[0] > b.box[2] or b.box[0] > a.box[2] or a.box[1] > b.box[3] or b.box[1] > a.box[3]:
        return None
    gap, p, q = _gap(a, b)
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
