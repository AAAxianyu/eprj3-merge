"""封装里的图形在板上的样子：焊盘、孔和元件外形。只做平面几何，不读工程。

一个图形表示成若干凸多边形，这样「有没有叠上」只要两两做分离轴判断，不受走向和起点影响。
"""
from __future__ import annotations

import math

from .records import Record

ROUND = 32          # 圆折成多少边
DEEP = 0.01         # 叠进去的深度超过它才算叠上，单位 mil；刚好挨着不算
BODY_LAYER = 48     # 元件外形层

Polygon = list[tuple[float, float]]


def arc_geometry(x1, y1, x2, y2, degrees) -> tuple[float, float, float, float, float] | None:
    """圆弧的 (圆心 x, 圆心 y, 半径, 起点方向的角, 圆心角)，角用弧度。degrees 是圆心角，逆时针为正
    （黑盒实测，见 docs/format-notes.md）。两端重合或圆心角为 0 时没有圆，返回 None。"""
    chord, half = math.hypot(x2 - x1, y2 - y1), math.radians(degrees) / 2
    if not chord or not math.sin(half):
        return None
    r = chord / 2 / abs(math.sin(half))
    away = chord / 2 / math.tan(half)       # 圆心到弦的距离，正的在前进方向左侧
    cx = (x1 + x2) / 2 - (y2 - y1) / chord * away
    cy = (y1 + y2) / 2 + (x2 - x1) / chord * away
    return cx, cy, r, math.atan2(y1 - cy, x1 - cx), 2 * half


def arc_points(x1, y1, x2, y2, degrees, chord_error=0.05) -> Polygon:
    """圆弧折成的顶点，折线离圆弧最远 chord_error。"""
    arc = arc_geometry(x1, y1, x2, y2, degrees)
    if arc is None:
        return [(x1, y1), (x2, y2)]
    cx, cy, r, start, sweep = arc
    n = max(2, math.ceil(abs(sweep / 2) / math.acos(max(0.0, 1 - chord_error / r))))
    inner = [(cx + r * math.cos(start + sweep * k / n), cy + r * math.sin(start + sweep * k / n)) for k in range(1, n)]
    return [(x1, y1), *inner, (x2, y2)]


def _ellipse(width: float, height: float) -> Polygon:
    return [(width / 2 * math.cos(2 * math.pi * k / ROUND), height / 2 * math.sin(2 * math.pi * k / ROUND)) for k in range(ROUND)]


def _box(width: float, height: float) -> Polygon:
    x, y = width / 2, height / 2
    return [(-x, -y), (x, -y), (x, y), (-x, y)]


def _capsule(width: float, height: float) -> Polygon:
    """两头是半圆的长圆形。"""
    r, long = min(width, height) / 2, (max(width, height) - min(width, height)) / 2
    half = [(long + r * math.cos(a), r * math.sin(a)) for a in (math.pi * (k / (ROUND // 2) - 0.5) for k in range(ROUND // 2 + 1))]
    points = half + [(-x, -y) for x, y in half]
    return points if width >= height else [(-y, x) for x, y in points]


def turn(points: Polygon, degrees: float, x: float = 0, y: float = 0) -> Polygon:
    """逆时针转过 degrees，再平移到 (x, y)。"""
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return [(x + px * c - py * s, y + px * s + py * c) for px, py in points]


def outline(path: list) -> list[Polygon]:
    """格式里的 path：矩形、整圆，或者起点加 L / ARC / CARC 指令；也可以是几条这样的 path 并列。读不懂时抛 ValueError。"""
    if path and isinstance(path[0], list):
        return [polygon for one in path for polygon in outline(one)]
    if path and path[0] == "R":
        _, x, y, width, height, angle, *_ = path        # x, y 是左上角
        return [turn([(0, 0), (width, 0), (width, -height), (0, -height)], angle, x, y)]
    if path and path[0] == "CIRCLE":
        _, x, y, r = path[:4]
        return [turn(_ellipse(2 * r, 2 * r), 0, x, y)]
    points, at, command = [(float(path[0]), float(path[1]))], 2, None
    while at < len(path):
        if isinstance(path[at], str):
            command, at = path[at], at + 1
        if command == "L":
            points.append((float(path[at]), float(path[at + 1])))
            at += 2
        elif command in ("ARC", "CARC"):
            points += arc_points(*points[-1], float(path[at + 1]), float(path[at + 2]), float(path[at]))[1:]
            at += 3
        else:
            raise ValueError(f"path 里有不认识的指令 {command}")
    return [points]


def _cross(o, a, b) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def convex(points: Polygon) -> list[Polygon]:
    """拆成凸多边形；本来就是凸的原样返回，否则切成三角形。围不出面积的返回空。"""
    ring = [p for n, p in enumerate(points) if math.dist(p, points[n - 1]) > 1e-6]
    area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, ring[1:] + ring[:1]))
    if len(ring) < 3 or abs(area) < 1e-6:
        return []
    ring = ring if area > 0 else ring[::-1]
    corners = lambda r: ((r[n - 1], r[n], r[(n + 1) % len(r)]) for n in range(len(r)))
    if all(_cross(*c) >= -1e-9 for c in corners(ring)):
        return [ring]
    out = []
    while len(ring) > 3:
        for n, (a, b, c) in enumerate(corners(ring)):
            if _cross(a, b, c) > 1e-9 and not any(
                    p not in (a, b, c) and min(_cross(a, b, p), _cross(b, c, p), _cross(c, a, p)) >= 0 for p in ring):
                out.append([a, b, c])
                break
        else:                       # 自相交一类切不动的，剩下的按凸包算，宁可多报
            return [*out, hull(ring)]
        del ring[n]
        ring = [p for k, p in enumerate(ring) if math.dist(p, ring[k - 1]) > 1e-9]
    return [*out, ring]


def hull(points: Polygon) -> Polygon:
    points = sorted(set(points))
    def half(items):
        out = []
        for p in items:
            while len(out) > 1 and _cross(out[-2], out[-1], p) <= 0:
                out.pop()
            out.append(p)
        return out[:-1]
    return half(points) + half(points[::-1])


def pad_outlines(pad: Record) -> list[tuple[int, list[Polygon]]]:
    """一个焊盘在封装坐标里的 [(层, 凸多边形)]：焊盘铜皮一项，有孔时孔另算一项。层 12 是多层，每个铜层都有。"""
    f = pad.fields
    x, y, angle = float(f.get("centerX") or 0), float(f.get("centerY") or 0), float(f.get("padAngle") or 0)
    shape = f.get("defaultPad") or {}
    kind = shape.get("padType")
    if kind == "POLYGON":
        rings = outline(shape["path"])
    else:
        make = {"RECT": _box, "ELLIPSE": _ellipse, "OVAL": _capsule}.get(kind)
        size = float(shape.get("width") or 0), float(shape.get("height") or 0)
        rings = [make(*size)] if make and all(size) else []
    out = [(f.get("layerId"), [piece for ring in rings for piece in convex(turn(ring, angle, x, y))])]
    hole = f.get("hole") or {}
    size = float(hole.get("width") or 0), float(hole.get("height") or 0)
    if all(size):
        make = {"RECT": _box, "ROUND_RECT": _box}.get(hole.get("holeType"), _capsule)
        offset = turn([(float(f.get("padOffsetX") or 0), float(f.get("padOffsetY") or 0))], angle, x, y)[0]
        out.append((12, convex(turn(make(*size), angle + float(f.get("relativeAngle") or 0), *offset))))
    return [(layer, pieces) for layer, pieces in out if pieces]


def body_outline(footprint: dict[str, Record]) -> list[Polygon]:
    """封装在元件外形层上画的轮廓；没有画的返回空。"""
    out = []
    for rec in footprint.values():
        if rec.fields.get("layerId") == BODY_LAYER and rec.type in ("POLY", "FILL") and rec.fields.get("path"):
            out += [piece for ring in outline(rec.fields["path"]) for piece in convex(ring)]
    return out


def box(pieces: list[Polygon]) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for piece in pieces for p in piece], [p[1] for piece in pieces for p in piece]
    return min(xs), min(ys), max(xs), max(ys)


def _depth(a: Polygon, b: Polygon) -> float:
    """两个凸多边形叠进去多深；不大于 0 是没有叠上。"""
    deepest = math.inf
    for ring in (a, b):
        for p, q in zip(ring, ring[1:] + ring[:1]):
            size = math.dist(p, q)
            nx, ny = (q[1] - p[1]) / size, (p[0] - q[0]) / size
            one, two = ([x * nx + y * ny for x, y in points] for points in (a, b))
            deepest = min(deepest, max(one) - min(two), max(two) - min(one))
            if deepest <= 0:
                return deepest
    return deepest


def overlap(a: list[Polygon], b: list[Polygon]) -> tuple[float, float] | None:
    """叠上时返回叠得最深的那一处的位置（两个图形外接矩形的公共部分的中心），否则返回 None。"""
    found = max(((_depth(p, q), n, m) for n, p in enumerate(a) for m, q in enumerate(b)), default=(0, 0, 0))
    if found[0] <= DEEP:
        return None
    one, two = box([a[found[1]]]), box([b[found[2]]])
    return (max(one[0], two[0]) + min(one[2], two[2])) / 2, (max(one[1], two[1]) + min(one[3], two[3])) / 2
