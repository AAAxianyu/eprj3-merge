"""PCB 上两边各自摆放的器件叠在一起的地方。

走线和过孔看 space.py。原生 DRC 不管这一类：焊盘网络相同时不查间距，器件间距规则的默认值又是 0。
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field

from .merge import OURS, POSE, SIDES, THEIRS, Conflict, Result, attributes
from .project import Project
from .records import Document, Record
from .shapes import Polygon, body_outline, box, hull, overlap, pad_outlines, turn

TOP, BOTTOM, MULTI = 1, 2, 12
FLIPPED = {TOP: BOTTOM, BOTTOM: TOP}
WHERE = {TOP: "顶层", BOTTOM: "底层", MULTI: "各铜层"}


@dataclass
class Placed:
    """摆在板上的一个器件。"""
    rid: str
    name: str
    look: tuple                     # 摆法和封装；两份里相同就是没动过
    pads: list[tuple[str, int, list[Polygon]]]      # (焊盘号, 层, 图形)
    area: dict[int, list[Polygon]]  # 在顶层、底层各占多大地方：外形加焊盘
    drawn: bool                     # 封装画了元件外形
    box: tuple = field(default=())


def onto_board(rec: Record):
    """返回一个函数：把封装坐标里的几个图形摆到器件所在的位置。底层的先沿 y 方向镜像再旋转。"""
    f = rec.fields
    flip = f.get("layerId") == BOTTOM
    return lambda pieces: [turn([(x, -y) for x, y in p] if flip else p, f.get("angle") or 0, f["x"], f["y"]) for p in pieces]


def _place(rec: Record, name: str, uuid: str, footprint: dict[str, Record]) -> Placed | None:
    f = rec.fields
    flip, put = f.get("layerId") == BOTTOM, onto_board(rec)
    pads = [(str(pad.fields.get("num")), FLIPPED.get(layer, layer) if flip else layer, put(pieces))
            for pad in footprint.values() if pad.type == "PAD" for layer, pieces in pad_outlines(pad)]
    body = put(body_outline(footprint))
    corners = [point for _, _, pieces in pads for piece in pieces for point in piece]
    shape = body or ([hull(corners)] if corners else [])        # 没画外形的，按焊盘围成的范围算
    area = {side: [*(shape if side == f.get("layerId") else []), *(p for _, layer, pieces in pads if layer in (side, MULTI) for p in pieces)]
            for side in (TOP, BOTTOM)}
    every = [p for pieces in area.values() for p in pieces]
    return Placed(rec.id, name, (*(f.get(k) for k in POSE), uuid), pads, area, bool(body), box(every)) if every else None


def placed(doc: Document, footprints: dict[str, dict[str, Record]]) -> dict[str, Placed]:
    """板上的全部器件；读不出封装或形状的跳过。"""
    live, out = doc.live(), {}
    for rid, attrs in attributes(live).items():
        rec = live.get(rid)
        uuid = attrs["Footprint"].fields.get("value") if "Footprint" in attrs else None
        if rec is None or rec.type != "COMPONENT" or uuid not in footprints:
            continue
        name = attrs["Designator"].fields.get("value") if "Designator" in attrs else None
        try:
            one = _place(rec, name or f"器件 {rid}", uuid, footprints[uuid])
        except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError):
            continue
        if one:
            out[rid] = one
    return out


def _apart(a: tuple, b: tuple) -> bool:
    return a[0] > b[2] or b[0] > a[2] or a[1] > b[3] or b[1] > a[3]


def meeting(a: Placed, b: Placed) -> dict | None:
    """两个器件叠上时，说明叠的是焊盘还是外形、在哪一层、什么位置。"""
    if _apart(a.box, b.box):
        return None
    pads = [(n, m, k if j == MULTI else j, at) for n, j, one in a.pads for m, k, two in b.pads
            if (j == k or MULTI in (j, k)) and (at := overlap(one, two))]
    if pads:
        _, _, layer, at = pads[0]
        return {"layer": layer, "x": round(at[0], 4), "y": round(at[1], 4),
                "pins": [[f"{a.name}.{n}", f"{b.name}.{m}"] for n, m in dict.fromkeys((n, m) for n, m, _, _ in pads)]}
    for side in (TOP, BOTTOM):
        if at := overlap(a.area[side], b.area[side]):
            return {"layer": side, "x": round(at[0], 4), "y": round(at[1], 4), "pins": []}
    return None


def check_placement(result: Result, ours: Project, theirs: Project) -> None:
    """一个器件这样摆来自 ours，另一个来自 theirs，合到一起才叠上的。某一份副本里本来就叠着的不算。"""
    for rel, src in result.project.sources.items():
        for doc in src.documents:
            old = [p.sources[rel] for p in (ours, theirs) if doc.doc_type == "PCB" and rel in p.sources and doc.key in p.sources[rel].by_key()]
            if len(old) < 2 or not any((rel, doc.key) == at[:2] for at in result.origin):
                continue
            libraries = [{d.uuid: d.live() for d in s.documents if d.doc_type == "FOOTPRINT"} for s in (src, *old)]
            now, *copies = [placed(d, known) for d, known in zip((doc, *(s.by_key()[doc.key] for s in old)), libraries)]
            drawn = lambda known, uuid: [(r.id, r.payload) for r in known.get(uuid, {}).values()]
            edited = [{uuid for uuid in libraries[0] if drawn(known, uuid) != drawn(libraries[0], uuid)} for known in libraries[1:]]
            # 和这份副本里摆得不一样的器件，也就是由另一边带来的
            news = [{i for i, p in now.items() if i not in side or side[i].look != p.look or p.look[-1] in changed}
                    for side, changed in zip(copies, edited)]
            _say_unchecked(result, rel, doc, [s.by_key()[doc.key] for s in old], {*now, *copies[0], *copies[1]})
            hits = [(a, b, found) for a, b in _candidates(now, news) if (found := meeting(a, b))
                    and not any(a.rid in side and b.rid in side and meeting(side[a.rid], side[b.rid]) for side in copies)]
            for group in _grouped(hits, lambda p: _whose(p.rid, news)):
                _report(result, rel, doc, *group)


def _say_unchecked(result: Result, rel: str, doc: Document, copies: list[Document], known: set[str]) -> None:
    """挪动过或新放的器件里，读不出形状的没有查，要说出来。known 是至少在一份里读得出的：
    一边删掉、另一边改过的器件，合出来可能只剩半截，那已经按冲突报了。"""
    live, attrs = doc.live(), attributes(doc.live())
    pose = lambda rec: rec and [rec.fields.get(k) for k in POSE]
    names = sorted((attrs.get(rid, {}).get("Designator") or rec).fields.get("value") or rid for rid, rec in live.items()
                   if rec.type == "COMPONENT" and rid not in known and any(pose(d.live().get(rid)) != pose(rec) for d in copies))
    if names:
        result.notes.append(f"{rel}：读不出器件 {'、'.join(names[:8])}" + (f" 等 {len(names)} 个" if len(names) > 8 else "")
                            + " 的封装形状，没有检查它们有没有和别的器件叠在一起")


def _candidates(now: dict[str, Placed], news: list[set[str]]) -> list[tuple[Placed, Placed]]:
    """两个器件在 ours 里不全是现在这样、在 theirs 里也不全是现在这样的，才可能是合并凑出来的。"""
    pairs = {}
    for i in news[0] | news[1]:
        for j in now:
            pair = tuple(sorted((i, j)))
            if i != j and pair not in pairs and all(new & {i, j} for new in news) and not _apart(now[i].box, now[j].box):
                pairs[pair] = now[pair[0]], now[pair[1]]
    return sorted(pairs.values(), key=lambda p: (p[0].name, p[1].name, p[0].rid))


def _whose(rid: str, news: list[set[str]]) -> str | None:
    """这个器件现在的样子是哪一边带来的：和 ours 一样、和 theirs 不一样，就是 ours 带来的。"""
    here, there = rid not in news[0], rid not in news[1]
    return (None if there else OURS) if here else THEIRS if there else "both"


def _grouped(hits: list[tuple], whose) -> list[tuple]:
    """焊盘相叠逐对报；外形相叠时，一个大器件压着一片小器件是一件事，归到它名下一起报。
    返回 [(主角, 它来自哪边, 其余器件, 其余来自哪边, 每一对的位置)]。"""
    count = Counter(p.rid for a, b, found in hits if not found["pins"] for p in (a, b))
    order = {OURS: 0, None: 1, "both": 2, THEIRS: 3}
    groups: dict[tuple, tuple] = {}
    for a, b, found in hits:
        swap = (order[whose(a)], a.name) > (order[whose(b)], b.name) if found["pins"] or count[a.rid] == count[b.rid] else count[a.rid] < count[b.rid]
        if swap:
            a, b, found = b, a, {**found, "pins": [pair[::-1] for pair in found["pins"]]}
        key = (a.rid, whose(b), b.rid if found["pins"] else None)
        groups.setdefault(key, (a, whose(a), [], whose(b), []))
        groups[key][2].append(b)
        groups[key][4].append({"designators": [a.name, b.name], **{k: found[k] for k in ("layer", "x", "y", "pins")}})
    return list(groups.values())


def _report(result: Result, rel: str, doc: Document, one: Placed, one_from: str | None, others: list[Placed], others_from: str | None,
            places: list[dict]) -> None:
    says = {None: "没有动过的 ", "both": "两边都改过的 "}
    names = [p.name for p in others]
    more = f" 等 {len(names)} 个器件" if len(names) > 8 else ""
    first = says.get(one_from, f"{one_from} 的 ") + one.name
    second = says.get(others_from, f"{others_from} 的 ") + "、".join(names[:8]) + more
    at = lambda place: f"{WHERE.get(place['layer'], place['layer'])} ({place['x']:g}, {place['y']:g})"
    pins = places[0]["pins"]
    if pins:
        nets = _nets(doc)
        pin = lambda text, p: text + f"（{nets.get((p.rid, text.rpartition('.')[2])) or '无网络'}）"
        listing = "，".join(f"{pin(x, one)} 压着 {pin(y, others[0])}" for x, y in pins[:4]) + (f" 等 {len(pins)} 对" if len(pins) > 4 else "")
        detail = f"{first} 和 {second} 的焊盘叠在一起，位置在{at(places[0])}：{listing}"
    else:
        guess = [p.name for p in (one, *others) if not p.drawn]
        where = f"位置在{at(places[0])}" if len(places) == 1 else "例如和 " + "、".join(f"{p['designators'][1]} 叠在{at(p)}" for p in places[:3])
        detail = (f"{first} 和 {second} 的外形叠在一起，{where}，焊盘没有碰到"
                  + (f"（{'、'.join(guess[:8])} 的封装没有画元件外形，按焊盘围成的范围算）" if guess else ""))
    conflict = Conflict(
        "placement", rel, f"器件 {one.name} 和 {'、'.join(names[:3])}" + (f" 等 {len(names)} 个" if len(names) > 3 else ""), detail,
        choices=(*SIDES, "accept"), target=("place", rel, doc.key, (one.rid, *(p.rid for p in others))),
        hint="让一边把器件挪开；或者写裁决取其中一边，放弃另一边的摆放；确实要这样放（"
             + ("两个器件共用焊盘、只焊一个" if pins else "例如模块架在小器件上方") + "）就写 accept",
        evidence=[p.look for p in (one, *others)],
        data={"touching": "pads" if pins else "outlines", "designators": [one.name, *names], "records": [one.rid, *(p.rid for p in others)],
              "from": [one_from, *[others_from] * len(others)], "places": places})
    if result.take(conflict) == "accept":
        result.settle(conflict, "accept")
    else:
        result.conflicts.append(conflict)


def _nets(doc: Document) -> dict[tuple[str, str], str]:
    out = {}
    for rid, rec in doc.live().items():
        if rec.type == "PAD_NET":
            _, owner, number = json.loads(rid)[:3]
            out[owner, str(number)] = rec.fields.get("padNet") or ""
    return out
