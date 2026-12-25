"""把 PCB 上有坐标的冲突画成 SVG：走线相碰、器件叠放，以及复验里新增的 DRC 违例，一处一张。

只是给人看的示意，按文件里的坐标画，不参与任何判定。有一个参与冲突的对象画不出来，这一张就不画。
画的是两边合起来的样子（有冲突时这份结果不写出，只在内存里）。只画冲突所在的铜层上的走线、焊盘、元件外形，
以及过孔、通孔焊盘和板框；别的铜层、铺铜、填充、丝印不画，图上写明。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from . import __version__
from .merge import OURS, THEIRS, Result, attributes, label
from .placement import BOTTOM, FLIPPED, MULTI, TOP, onto_board
from .records import FormatError, Record
from .shapes import BODY_LAYER, arc_points, box, hull, outline, pad_outlines
from .space import copper, copper_layers, layer_name

BOARD_LAYER = 11
WIDTH, HEIGHT = 880, 500                # 图面多大，单位像素
LEFT, HEAD = 56, 62                     # 图面左边的坐标刻度、上边的标题各留多少
MARK = 'data-generator="eprj3-merge"'
COLORS = {OURS: "#1d6fd8", THEIRS: "#e06a00", "both": "#8b3fc7", None: "#4b5563"}
FONT = "font-family=\"'PingFang SC','Microsoft YaHei','Noto Sans CJK SC',sans-serif\""
MOST = 20                               # 最多画几张 DRC 违例


@dataclass
class Shot:
    """要画的一处。"""
    name: str                           # 文件名，不带后缀
    title: str
    rel: str
    key: tuple
    layers: list[int]
    at: list[tuple[float, float]]
    whose: dict[str, str | None]        # 参与的对象：记录标识，或者「器件标识 + 封装里的焊盘标识」 -> 来自哪一边
    legend: list[tuple[str | None, str]]
    reach: tuple[float, float]          # 图面横向一半最少、最多画多少 mil
    id: str | None = None               # 冲突标识；DRC 违例没有
    holes: frozenset = frozenset()      # 参与的是焊盘或过孔的孔、不是铜的那几个：只给孔上色


def shots(result: Result, verification) -> list[Shot]:
    out = []
    documents = {(rel, doc.key): doc for rel, src in result.project.sources.items() for doc in src.documents if doc.doc_type == "PCB"} if result.project else {}
    for c in result.conflicts:
        d = c.data
        if c.kind not in ("overlap", "placement"):
            continue
        rel = c.where
        key = c.target[1][0][1] if c.kind == "overlap" else c.target[2]
        live = documents[rel, key].live()
        whose = dict(zip(d["records"], d["from"]))
        legend = [(who, label(live[rid], live)) for rid, who in whose.items()]
        if c.kind == "overlap":
            out.append(Shot(c.id, f"{c.what} {'两段走线相交' if '相交，交点' in c.detail else '走线或过孔重叠'}", rel, key, d["layers"], [(d["x"], d["y"])], whose, legend, (150, 450), c.id))
        else:
            layers = sorted({n for p in d["places"] for n in ((TOP, BOTTOM) if p["layer"] == MULTI else (p["layer"],))})
            first = d["places"][0]
            where = "各铜层" if first["layer"] == MULTI else layer_name(live, first["layer"])
            out.append(Shot(c.id, f"{where} ({first['x']:g}, {first['y']:g}) {'焊盘' if d['touching'] == 'pads' else '外形'}叠在一起", rel, key, layers,
                            [(p["x"], p["y"]) for p in d["places"]], whose, legend, (220, 600), c.id))
    found = [v for check in (verification.checks if verification else ()) for v in check.violations if "x" in v and v["objects"]]
    for n, v in enumerate(found[:MOST], 1):
        key = next(key for rel, key in documents if rel == v["file"] and all(_known(documents[rel, key].live(), o["record"]) for o in v["objects"]))
        gap = f"间距 {v['gap_mm']:.3f} mm，要求 {v['required_mm']:.3f} mm" if "gap_mm" in v else str(v["rule"])
        if "gap_mm" not in v and v.get("explanation"):
            gap += f"：{v['explanation']}" if len(v["explanation"]) <= 60 else f"：{v['explanation'][:59]}…"
        out.append(Shot(f"drc-{n}", f"{'、'.join(v['layer_names'])} ({v['x']:g}, {v['y']:g}) {gap}", v["file"], key, v["layers"], [(v["x"], v["y"])],
                        {o["record"]: o["from"] for o in v["objects"]}, [(o["from"], o["what"].split(" ", 1)[-1]) for o in v["objects"]], (60, 120),
                        holes=frozenset(o["record"] for o in v["objects"] if o.get("type") == "Hole")))
    return out


def _known(live: dict[str, Record], rid: str) -> bool:
    return rid in live or rid[:16] in live


def picture(result: Result, shot: Shot, say=lambda text: text) -> str:
    """一张图的 SVG。say 把说明文字里的 ours、theirs 换成人名。"""
    src = result.project.sources[shot.rel]
    live = src.by_key()[shot.key].live()
    footprints = {d.uuid: d.live() for d in src.documents if d.doc_type == "FOOTPRINT"}
    every, shown = copper_layers(live), set(shot.layers)
    plain, marked, names, bounds, drawn = [], [], [], [], set()     # 别的对象、参与的对象、位号、参与的对象占多大地方、画出来了哪些

    def add(item: tuple, *ids: str) -> None:
        """item 是 (画法, 点, 粗细)；ids 里有参与冲突的，就用那一边的颜色。参与的是孔时，铜照旧是灰的，孔换一种画法。"""
        kind = item[0]
        if kind in ("pad", "disc"):
            ids = tuple(i for i in ids if i not in shot.holes)
        mine = next((i for i in ids if i in shot.whose), None)
        if kind == "hole" and mine in shot.holes:
            item = ("bore", *item[1:])
        (plain if mine is None else marked).append((item, shot.whose.get(mine), mine))
        if mine is not None:
            drawn.add(mine)
            bounds.append(box([item[1]]))

    for rid, rec in live.items():
        shape = copper(rec, every)
        if shape and rec.type == "VIA":
            r = max(shape.radius.values())
            add(("disc", _circle(shape.points[0], r), 0), rid)
            add(("hole", _circle(shape.points[0], float(rec.fields["holeDiameter"]) / 2), 0), rid)
        elif shape and shown & shape.radius.keys():
            add(("track", shape.points, 2 * max(shape.radius.values())), rid)
    for rid, attrs in attributes(live).items():
        rec = live.get(rid)
        uuid = attrs["Footprint"].fields.get("value") if "Footprint" in attrs else None
        if rec is None or rec.type != "COMPONENT" or uuid not in footprints:
            continue
        try:
            shapes = list(_part(rec, footprints[uuid]))
        except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError):
            continue                    # 读不出形状的跳过；它要是参与了冲突，下面会发现
        seen = False
        for kind, layer, points, pad in shapes:
            if layer in shown or layer == MULTI:
                add((kind, points, 0), rid, *([rid + pad] if pad else []))
                seen = True
        if seen and "Designator" in attrs:
            names.append((attrs["Designator"].fields.get("value") or "", rec.fields["x"], rec.fields["y"], rid in shot.whose, shot.whose.get(rid)))
    if missing := shot.whose.keys() - drawn:
        raise FormatError("画不出 " + "、".join(sorted(missing)))
    edges = [p for rec in live.values() if rec.fields.get("layerId") == BOARD_LAYER for p in _edges(rec)]
    return _svg(shot, plain, marked, names, bounds, edges, say, _stacked(shot, marked))


def _stacked(shot: Shot, marked: list) -> set[str]:
    """两边的对象几乎完全叠在一起时，后列出的那个只画虚线轮廓，不然先画的颜色整个被盖住。"""
    spans = {}
    for (kind, points, _), _, mine in marked:
        if kind != "track":
            a = spans.get(mine)
            b = box([points])
            spans[mine] = b if a is None else (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
    area = lambda b: max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    order = [i for i in shot.whose if i in spans]
    out = set()
    for n, late in enumerate(order):
        for early in order[:n]:
            a, b = spans[early], spans[late]
            both = area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))
            if shot.whose[early] != shot.whose[late] and both >= 0.9 * max(area(a), area(b)) > 0:
                out.add(late)
    return out


def _circle(at: tuple, r: float) -> list[tuple]:
    return [(at[0] + r * math.cos(k * math.pi / 24), at[1] + r * math.sin(k * math.pi / 24)) for k in range(48)]


def _part(rec: Record, footprint: dict[str, Record]):
    """一个器件要画的图形：(画法, 层, 顶点, 焊盘标识)。没有画外形的，用焊盘围成的范围代替，和叠放检查一样。"""
    put, side = onto_board(rec), rec.fields.get("layerId")
    corners, body = [], []
    for item in footprint.values():
        if item.type == "PAD":
            found = pad_outlines(item)
            hole = item.fields.get("hole") or {}
            holed = bool(float(hole.get("width") or 0) and float(hole.get("height") or 0))
            for n, (layer, pieces) in enumerate(found):
                layer = FLIPPED.get(layer, layer) if side == BOTTOM else layer
                for points in put(pieces):
                    corners += points
                    yield "hole" if holed and n == len(found) - 1 else "pad", layer, points, item.id
        elif item.fields.get("layerId") == BODY_LAYER and item.type in ("POLY", "FILL") and item.fields.get("path"):
            body += put(outline(item.fields["path"]))
    for points in body:
        yield "body", side, points, None
    if corners and not body:
        yield "guess", side, hull(corners), None


def _edges(rec: Record) -> list[list[tuple]]:
    """板框层上的线条。"""
    f = rec.fields
    try:
        if rec.type in ("LINE", "ARC"):
            ends = [float(f[k]) for k in ("startX", "startY", "endX", "endY")]
            return [arc_points(*ends, float(f["angle"])) if rec.type == "ARC" else [tuple(ends[:2]), tuple(ends[2:])]]
        if rec.type not in ("POLY", "FILL") or not f.get("path"):
            return []
        whole = rec.type == "FILL" or isinstance(f["path"][0], str)         # 矩形、整圆和填充一定是闭合的；折线照原样，不替它补一条边
        return [[*ring, ring[0]] if whole else ring for ring in outline(f["path"])]
    except (KeyError, TypeError, ValueError, IndexError):
        return []


def _svg(shot: Shot, plain, marked, names, bounds, edges, say, dashed=frozenset()) -> str:
    cx, cy = (sum(c) / len(shot.at) for c in zip(*shot.at))
    x0, y0, x1, y1 = (f(v) for f, v in zip((min, min, max, max), zip(*bounds, *((*p, *p) for p in shot.at))))
    need = max(cx - x0, x1 - cx, (cy - y0) * WIDTH / HEIGHT, (y1 - cy) * WIDTH / HEIGHT) * 1.15
    scale = WIDTH / 2 / min(shot.reach[1], max(shot.reach[0], need))        # 一 mil 画几个像素
    px = lambda x: LEFT + WIDTH / 2 + (x - cx) * scale
    py = lambda y: HEAD + HEIGHT / 2 - (y - cy) * scale                     # 文件里 y 朝上，SVG 里 y 朝下
    half = WIDTH / 2 / scale, HEIGHT / 2 / scale
    view = cx - half[0], cy - half[1], cx + half[0], cy + half[1]

    def inside(points: list[tuple], wide: float = 0) -> bool:               # 画面以外的不写进文件，大板子上差几百倍
        a, b, c, d = box([points])
        return a - wide <= view[2] and c + wide >= view[0] and b - wide <= view[3] and d + wide >= view[1]

    path = lambda points: " ".join(f"{px(x):.2f},{py(y):.2f}" for x, y in points)
    foot = HEAD + HEIGHT + 24
    total = foot + 24 * len(shot.legend) + 50
    text = lambda x, y, words, size=13, color="#374151", more="": f'<text x="{x:.2f}" y="{y:.2f}" font-size="{size}" fill="{color}" {more}>{escape(words)}</text>'
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" {MARK} viewBox="0 0 {LEFT + WIDTH + 20} {total}" width="{LEFT + WIDTH + 20}" height="{total}" role="img" '
           f'aria-label={quoteattr(shot.title)} {FONT}>',
           f'<rect width="100%" height="100%" fill="#ffffff"/>', text(LEFT, 28, shot.title, 18, "#111827", 'font-weight="600"'), text(LEFT, 49, shot.rel, 12, "#6b7280"),
           f'<clipPath id="plot"><rect x="{LEFT}" y="{HEAD}" width="{WIDTH}" height="{HEIGHT}"/></clipPath>',
           f'<rect x="{LEFT}" y="{HEAD}" width="{WIDTH}" height="{HEIGHT}" fill="#fafafa"/>', '<g clip-path="url(#plot)">']
    step = next(s for s in (5, 10, 20, 50, 100, 200, 500) if s * scale >= 70)
    ticks = []
    for low, high, axis in ((view[0], view[2], "x"), (view[1], view[3], "y")):
        for n in range(math.ceil(low / step), math.floor(high / step) + 1):
            v = n * step
            if axis == "x":
                out.append(f'<line x1="{px(v):.2f}" x2="{px(v):.2f}" y1="{HEAD}" y2="{HEAD + HEIGHT}" stroke="#e5e7eb"/>')
                ticks.append(text(px(v), HEAD + HEIGHT + 15, f"{v:g}", 11, "#6b7280", 'text-anchor="middle" class="tick-x"'))
            else:
                out.append(f'<line x1="{LEFT}" x2="{LEFT + WIDTH}" y1="{py(v):.2f}" y2="{py(v):.2f}" stroke="#e5e7eb"/>')
                ticks.append(text(LEFT - 6, py(v), f"{v:g}", 11, "#6b7280", 'text-anchor="end" dominant-baseline="central" class="tick-y"'))
    out += [f'<polyline points="{path(p)}" fill="none" stroke="#111827" stroke-width="2"/>' for p in edges]
    order = {"track": 0, "body": 1, "guess": 1, "pad": 2, "disc": 3, "hole": 4, "bore": 5}
    for items, faint in ((plain, True), (marked, False)):
        for (kind, points, wide), who, mine in sorted((i for i in items if inside(*i[0][1:])), key=lambda i: order[i[0][0]]):
            color = "#c3c9d2" if faint else COLORS[who]
            if mine in dashed and kind != "track":     # 和另一边叠在一起，只画轮廓
                out.append(f'<polygon points="{path(points)}" fill="none" stroke="{color}" stroke-width="2" stroke-dasharray="6 4"/>')
            elif kind == "track":
                out.append(f'<polyline points="{path(points)}" fill="none" stroke="{color}" stroke-width="{max(1.0, wide * scale):.2f}" stroke-linecap="round" stroke-linejoin="round"'
                           + ('' if faint else ' opacity="0.72"') + '/>')
            elif kind in ("body", "guess"):
                out.append(f'<polygon points="{path(points)}" fill="{color}" fill-opacity="{0.12 if faint else 0.16}" stroke="{"#9aa3af" if faint else color}" stroke-width="{1 if faint else 2}"'
                           + (' stroke-dasharray="6 4"' if kind == "guess" else "") + '/>')
            elif kind == "hole" and faint:
                out.append(f'<polygon points="{path(points)}" fill="#ffffff"/>')
            elif kind == "hole":                # 参与冲突的焊盘或过孔的孔：只画轮廓，不盖住伸进孔里的东西
                out.append(f'<polygon points="{path(points)}" fill="none" stroke="{color}" stroke-width="1.5" stroke-dasharray="3 2"/>')
            elif kind == "bore":                # 参与冲突的就是这个孔：半透明，画在最上面
                out.append(f'<polygon points="{path(points)}" fill="{color}" fill-opacity="0.3" stroke="{color}" stroke-width="2.5"/>')
            else:
                out.append(f'<polygon points="{path(points)}" fill="{"#aab2bd" if faint else color}"' + ('' if faint else ' opacity="0.72"') + '/>')
    taken = [r for a, b in ((px(x), py(y)) for x, y in shot.at[:8]) for r in ((a - 27, b - 27, a + 27, b + 27), (a + 20, b - 32, a + 170, b - 10))]    # 标记和它的坐标
    for name, x, y, mine, who in sorted((n for n in names if inside([n[1:3]])), key=lambda n: not n[3]):
        a, b, wide = px(x), py(y), 5 * len(name)
        if mine:                        # 参与冲突的几个位号不压在标记上，也不互相压着
            free = lambda move: not any(a - wide < r[2] and a + wide > r[0] and b + move - 9 < r[3] and b + move + 9 > r[1] for r in taken)
            b += next((move for move in (0, *(s * n for n in range(18, 200, 18) for s in (1, -1))) if free(move)), 0)
            taken.append((a - wide, b - 9, a + wide, b + 9))
        out.append(text(a, b, name, 15 if mine else 12, COLORS[who] if mine else "#4b5563",
                        'text-anchor="middle" dominant-baseline="central" stroke="#ffffff" stroke-width="4" paint-order="stroke"' + (' font-weight="700"' if mine else "")))
    for x, y in shot.at[:8]:
        a, b = px(x), py(y)
        out.append(f'<g class="marker" data-x="{x:g}" data-y="{y:g}" fill="none" stroke="#d11f2f" stroke-width="2.5"><circle cx="{a:.2f}" cy="{b:.2f}" r="13"/>'
                   + "".join(f'<line x1="{a + 13 * i:.2f}" y1="{b + 13 * j:.2f}" x2="{a + 25 * i:.2f}" y2="{b + 25 * j:.2f}"/>' for i, j in ((1, 0), (-1, 0), (0, 1), (0, -1))) + "</g>")
        out.append(text(a + 22, b - 18, f"({x:g}, {y:g})", 14, "#d11f2f", 'font-weight="700" stroke="#ffffff" stroke-width="4" paint-order="stroke"'))
    out.append(_locator(edges, view))
    out += ["</g>", f'<rect x="{LEFT}" y="{HEAD}" width="{WIDTH}" height="{HEIGHT}" fill="none" stroke="#9ca3af"/>', *ticks]
    says = {None: "没有动过的", "both": "两边都改过的", OURS: say(OURS), THEIRS: say(THEIRS)}
    ids = list(shot.whose) if len(shot.whose) == len(shot.legend) else [None] * len(shot.legend)
    for n, ((who, what), mine) in enumerate(zip(shot.legend, ids)):
        y = foot + 14 + 24 * n
        words = f"{says[who]}：{what}" + ("（虚线）" if mine in dashed else "")
        look = ('fill="none" stroke="{0}" stroke-width="2" stroke-dasharray="6 4"' if mine in dashed
                else 'fill="{0}" fill-opacity="0.3" stroke="{0}" stroke-width="2.5"' if mine in shot.holes else 'fill="{0}" opacity="0.8"').format(COLORS[who])
        out += [f'<rect x="{LEFT}" y="{y - 11}" width="22" height="13" rx="2" {look}/>', text(LEFT + 32, y, words if len(words) <= 90 else words[:89] + "…", 14, "#111827")]
    out += [text(LEFT, total - 28, "按文件里的坐标画的示意，不是编辑器截图。画的是两边合起来的样子，单位 mil，从顶面看。", 11, "#6b7280"),
            text(LEFT, total - 12, f"只画冲突所在的铜层，以及过孔和通孔焊盘；别的铜层、铺铜、填充、丝印没有画。eprj3-merge {__version__}", 11, "#6b7280")]
    return "\n".join([*out, "</svg>"]) + "\n"


def _locator(edges: list[list[tuple]], view: tuple) -> str:
    """右上角的小图：整块板的轮廓，和这张图画的是哪一块。没有板框时不画。"""
    if not edges:
        return ""
    x0, y0, x1, y1 = (f(a, b) for f, a, b in zip((min, min, max, max), box(edges), view))      # 冲突在板框外面时也看得到在哪里
    k = min(150 / (x1 - x0), 100 / (y1 - y0))
    w, h = (x1 - x0) * k, (y1 - y0) * k
    left, top = LEFT + WIDTH - w - 14, HEAD + 14
    at = lambda x, y: (left + (x - x0) * k, top + (y1 - y) * k)
    lines = "".join(f'<polyline points="{" ".join(f"{a:.2f},{b:.2f}" for a, b in (at(*p) for p in one))}" fill="none" stroke="#111827"/>' for one in edges)
    (a, b), (c, d) = at(view[0], view[3]), at(view[2], view[1])
    return (f'<g class="locator"><rect x="{left - 7:.2f}" y="{top - 7:.2f}" width="{w + 14:.2f}" height="{h + 14:.2f}" fill="#ffffff" stroke="#d1d5db"/>{lines}'
            f'<rect x="{a:.2f}" y="{b:.2f}" width="{max(3.0, c - a):.2f}" height="{max(3.0, d - b):.2f}" fill="#d11f2f" fill-opacity="0.18" stroke="#d11f2f"/></g>')


def check_folder(folder: str | Path, *projects: str | Path) -> None:
    """图不写进工程目录：多一个文件，工程就变了。"""
    path = Path(folder)
    if path.exists() and not path.is_dir():
        raise FormatError(f"--draw 要写一个目录，{folder} 是文件")
    for one in projects:
        root = Path(one)
        root = (root.parent if root.is_file() else root).resolve()
        if path.resolve() == root or root in path.resolve().parents:
            raise FormatError(f"--draw 的目录在工程目录 {one} 里面，没有画；请换一个地方")


def save(result: Result, verification, folder: Path, typed: str, say, warn) -> list[dict]:
    """逐处画图，写进目录。返回画了哪些；画不出来的经 warn 说一句，不影响合并的结论。"""
    done = []
    checks = verification.checks if verification else ()
    unplaced = [line for c in checks for line in getattr(c, "unplaced", ())]
    if unplaced:
        warn(f"复验里有 {len(unplaced)} 处问题没有坐标，没有画图：" + "；".join(unplaced[:3]) + (" 等" if len(unplaced) > 3 else ""))
    if (n := sum(1 for c in checks for v in c.violations if "x" in v and v["objects"])) > MOST:
        warn(f"有坐标的新增 DRC 违例有 {n} 条，只画前 {MOST} 条")
    try:
        todo = shots(result, verification)
    except Exception as exc:
        warn(f"没有画图：{type(exc).__name__} {exc}")
        return done
    for shot in todo:
        file = folder / f"{shot.name}.svg"
        try:
            if file.exists() and MARK.encode() not in file.read_bytes()[:300]:
                raise FormatError(f"{file} 已经有了，又不是本工具画的，没有覆盖")
            text = picture(result, shot, say)
            folder.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8", newline="\n")
        except Exception as exc:
            warn(f"{shot.title} 这一处没有画图：{exc if isinstance(exc, (FormatError, OSError)) else type(exc).__name__}")
            continue
        done.append({"id": shot.id, "file": str(Path(typed) / file.name), "where": shot.rel, "x": shot.at[0][0], "y": shot.at[0][1]})
    return done
