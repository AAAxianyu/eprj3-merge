"""合并后的离线检查：位号与唯一 ID 相撞、悬空引用、过期的铺铜填充。

只报合并新引入的问题；某一份副本里原本就有的，不算在合并头上。
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass

from .merge import COUPLED, MAIN_DOCS, OURS, THEIRS, VIEW_TYPES, Conflict, Result, attributes, label
from .project import Project
from .records import Document, Record, SourceFile

# 改了不影响铜皮形状的记录
NOT_COPPER = VIEW_TYPES | {"META", "ATTR", "NET", "STRING", "CANVAS", "LAYER", "LAYER_PHYS", "SILK_OPTS", "D3_ATTRIBUTE",
                           "PANELIZE", "POURED"}
LIBRARY_KEYS = {"Device": "器件", "Symbol": "符号", "Footprint": "封装"}


@dataclass
class Part:
    """原理图或 PCB 上的一个器件。"""
    rel: str
    key: tuple          # 所在文档
    rid: str            # COMPONENT 记录 id
    scope: str          # 同一块板的原理图和 PCB 属于同一范围
    designator: str
    uid: str
    records: dict       # {"designator": 记录, "uid": 记录}

    @property
    def place(self):
        return self.rel, self.key, self.rid


def parts(project: Project) -> dict[tuple, Part]:
    profile = project.index.data.get("profile") or {}
    sheets, schematics, pcbs = (profile.get(k) or {} for k in ("sheets", "schematics", "pcbs"))
    out = {}
    for rel, src in project.sources.items():
        for doc in src.documents:
            if doc.doc_type == "SCH_PAGE":
                sch = (sheets.get(doc.uuid) or {}).get("schematic_uuid") or rel.rsplit("/", 1)[0]
                scope = (schematics.get(sch) or {}).get("board") or sch
            elif doc.doc_type == "PCB":
                scope = (pcbs.get(doc.uuid) or {}).get("board") or doc.uuid
            else:
                continue
            live = doc.live()
            attrs = attributes(live)
            for rec in live.values():
                if rec.type != "COMPONENT":
                    continue
                mine = attrs.get(rec.id, {})
                des, uid = mine.get("Designator"), mine.get("Unique ID")
                inner = (rec.fields.get("attrs") or {}).get("Unique ID")
                part = Part(rel, doc.key, rec.id, scope, (des.fields.get("value") or "") if des else "",
                            inner or (uid.fields.get("value") if uid else "") or "", {})
                if des:
                    part.records["designator"] = des
                part.records["uid"] = [r for r, has in ((rec, inner), (uid, uid and uid.fields.get("value"))) if has]
                out[part.place] = part
    return out


def replace_records(project: Project, edits: dict[tuple, dict[str, Record]]) -> None:
    """按 {(文件, 文档键): {id: 新记录}} 替换；输入的副本对象不受影响。"""
    for rel in {rel for rel, _ in edits}:
        src = project.sources[rel]
        docs = []
        for doc in src.documents:
            new = edits.get((rel, doc.key))
            if new:
                now = doc.effective()
                doc = Document(doc.head, [new[r.id] if r.id in new and now[r.id] is r else r for r in doc.records])
            docs.append(doc)
        project.sources[rel] = SourceFile(docs, src.tail, src.bom, src.end)


def _collisions(merged: dict, ours: dict, theirs: dict, attr: str) -> dict[tuple, tuple[list, list]]:
    """{(范围, 值): (ours 一侧的器件, theirs 一侧的器件)}，只含合并后才凑到一起的重复。"""
    groups = defaultdict(list)
    for part in merged.values():
        value = getattr(part, attr)
        if value:
            groups[part.scope, part.key[0], value].append(part)
    has = lambda side, part, value: part.place in side and getattr(side[part.place], attr) == value
    out: dict[tuple, tuple[list, list]] = {}
    for (scope, _, value), members in groups.items():
        mine = [p for p in members if has(ours, p, value) and not has(theirs, p, value)]
        other = [p for p in members if has(theirs, p, value) and not has(ours, p, value)]
        if mine and other:
            a, b = out.setdefault((scope, value), ([], []))
            a += mine
            b += other
    # 原理图上相撞时，theirs 的 PCB 上同一个器件也要一起改，反过来也一样
    for (scope, value), (_, other) in out.items():
        for part in merged.values():
            if (part.scope == scope and getattr(part, attr) == value and part not in other
                    and has(theirs, part, value) and not has(ours, part, value)):
                other.append(part)
    return out


def _set(part: Part, attr: str, value: str, edits: dict) -> None:
    bucket = edits[part.rel, part.key]
    if attr == "designator":
        rec = part.records["designator"]
        bucket[rec.id] = bucket.get(rec.id, rec).replace(body={**bucket.get(rec.id, rec).body, "value": value})
        return
    for rec in part.records["uid"]:
        body = bucket.get(rec.id, rec).body
        body = ({**body, "attrs": {**body["attrs"], "Unique ID": value}} if rec.type == "COMPONENT"
                else {**body, "value": value})
        bucket[rec.id] = bucket.get(rec.id, rec).replace(body=body)


def resolve_identity(result: Result, base: Project, ours: Project, theirs: Project, renumber: bool) -> None:
    """唯一 ID 相撞自动重排；位号相撞默认报冲突，renumber 时改 theirs 一侧。"""
    merged, po, pt = parts(result.project), parts(ours), parts(theirs)
    everyone = [*parts(base).values(), *po.values(), *pt.values()]
    edits: dict[tuple, dict] = defaultdict(dict)

    used = {p.uid for p in everyone}
    number = max([int(m[1]) for u in used if (m := re.fullmatch(r"gge(\d{1,9})", u))], default=0)
    for (scope, uid), (_, other) in sorted(_collisions(merged, po, pt, "uid").items()):
        number += 1
        new = f"gge{number}"
        for part in other:
            _set(part, "uid", new, edits)
        result.renames.append({"kind": "唯一 ID", "scope": scope, "side": THEIRS, "from": uid, "to": new,
                               "designator": other[0].designator, "places": sorted({p.rel for p in other})})

    taken = defaultdict(set)
    for part in everyone:
        taken[part.scope].add(part.designator)
    for (scope, name), (mine, other) in sorted(_collisions(merged, po, pt, "designator").items()):
        prefix, digits = re.fullmatch(r"(.*?)(\d*)", name).groups()
        n = int(digits or 0) + 1
        while f"{prefix}{n}" in taken[scope]:
            n += 1
        new = f"{prefix}{n}"
        if renumber:
            taken[scope].add(new)
            for part in other:
                _set(part, "designator", new, edits)
            result.renames.append({"kind": "位号", "scope": scope, "side": THEIRS, "from": name, "to": new,
                                   "designator": name, "places": sorted({p.rel for p in other})})
            continue
        places = lambda ps: "、".join(sorted({p.rel for p in ps}))
        result.conflicts.append(Conflict(
            "designator", other[0].rel, f"位号 {name}",
            f"两边各有一个 {name}：ours 在 {places(mine)}，theirs 在 {places(other)}",
            ours=name, theirs=name, record=other[0].rid,
            hint=f"加 --renumber 后保留 ours 的 {name}，把 theirs 的改成 {new}，原理图和 PCB 同步"))
    if edits:
        replace_records(result.project, edits)


def _dangling(src: SourceFile, doc: Document) -> dict[tuple, str]:
    """{(记录 id, 引用种类): 指向的目标}，只列目标不存在的。"""
    live = doc.live()
    libraries = {d.uuid for d in src.documents}
    nets = {json.loads(i)[1] for i, r in live.items() if r.type == "NET"}
    out = {}
    for rid, rec in live.items():
        body = rec.fields
        if doc.doc_type == "PCB":
            net = body.get("padNet") if rec.type == "PAD_NET" else body.get("netName")
            if net and net not in nets:
                out[rid, "net"] = net
        for kind in ("parentId", "groupId", "lineGroup"):
            if body.get(kind) and str(body[kind]) not in live:
                out[rid, kind] = str(body[kind])
        if rec.type in ("PAD_NET", "POURED"):
            owner = json.loads(rid)[1]
            if owner not in live:
                out[rid, "owner"] = owner
        if rec.type == "ATTR" and body.get("key") in LIBRARY_KEYS and body.get("value") and body["value"] not in libraries:
            out[rid, body["key"]] = body["value"]
    return out


def check_references(result: Result, base: Project, ours: Project, theirs: Project) -> None:
    for rel, src in result.project.sources.items():
        olds = [p.sources[rel].by_key() if rel in p.sources else {} for p in (base, ours, theirs)]
        for doc in src.documents:
            if doc.doc_type not in MAIN_DOCS:
                continue
            found = _dangling(src, doc)
            for side, docs in zip((ours, theirs), olds[1:]):
                if doc.key in docs and found:
                    known = _dangling(side.sources[rel], docs[doc.key])
                    found = {k: v for k, v in found.items() if known.get(k) != v}
            groups = defaultdict(list)
            for (rid, kind), target in found.items():
                groups[kind, target].append(rid)
            live, lives = doc.live(), [d[doc.key].live() for d in olds if doc.key in d]
            for (kind, target), rids in groups.items():
                user = result.origin.get((rel, doc.key, rids[0]), "")
                other = {OURS: THEIRS, THEIRS: OURS}.get(user, "另一边")
                names = "、".join(label(live[r], live, *lives) for r in rids[:3]) + (f" 等 {len(rids)} 处" if len(rids) > 3 else "")
                hint = None
                if kind == "net":
                    new = _renamed_to(target, lives, 1 if other == OURS else 2)
                    what, why = f"网络 {target}", f"{user} 用到了网络 {target}（{names}），{other} 已经把它" + (f"改名为 {new}" if new else "删除")
                    hint = f"让 {user} 改用 {new or '现有网络'} 后重新合并"
                elif kind in LIBRARY_KEYS:
                    what, why = f"{LIBRARY_KEYS[kind]} {target}", f"{names} 引用的{LIBRARY_KEYS[kind]}不在文件里"
                else:
                    old = next((x[target] for x in lives if target in x), None)
                    what = label(old, *lives) if old else target
                    why = f"{user} 改动的 {names} 依附于 {what}，{other} 已经把它删除"
                result.conflicts.append(Conflict("reference", rel, what, why, record=rids[0], field=kind, hint=hint))


def _renamed_to(net: str, lives: list, side: int) -> str | None:
    """基线里接在 net 上的焊盘，在 side 那边大多改接到了哪个网络。"""
    if len(lives) < 3:
        return None
    count = defaultdict(int)
    for rid, rec in lives[0].items():
        if rec.type == "PAD_NET" and rec.fields.get("padNet") == net and rid in lives[side]:
            count[lives[side][rid].fields.get("padNet")] += 1
    best = max(count, key=count.get, default=None)
    return best if best != net else None


def pads(doc: Document, footprints: dict[str, dict[str, Record]], component: str) -> list[tuple]:
    """器件各焊盘的 (焊盘号, 网络, x, y, 半径)，坐标是板上坐标。底层器件的封装沿 y 方向镜像。"""
    live = doc.live()
    comp = live[component].fields
    attrs = attributes(live).get(component, {})
    footprint = footprints.get(attrs["Footprint"].fields.get("value")) if "Footprint" in attrs else None
    if not footprint:
        return []
    angle = math.radians(comp.get("angle") or 0)
    flip = -1 if comp.get("layerId") == 2 else 1
    out = []
    for rid, rec in live.items():
        if rec.type != "PAD_NET":
            continue
        _, owner, number, pad_id = json.loads(rid)[:4]
        pad = footprint.get(pad_id)
        if owner != component or pad is None:
            continue
        x, y = pad.fields.get("centerX") or 0, (pad.fields.get("centerY") or 0) * flip
        shape = pad.fields.get("defaultPad") or {}
        radius = math.hypot(shape.get("width") or 0, shape.get("height") or 0) / 2
        out.append((number, rec.fields.get("padNet") or "",
                    comp["x"] + x * math.cos(angle) - y * math.sin(angle),
                    comp["y"] + x * math.sin(angle) + y * math.cos(angle), radius))
    return out


def check_deleted_pads(result: Result, base: Project) -> None:
    """一边删了器件，另一边把新的走线或过孔接到了它的焊盘上。"""
    for rel, src in result.project.sources.items():
        if rel not in base.sources:
            continue
        old = base.sources[rel].by_key()
        footprints = {d.uuid: d.live() for d in base.sources[rel].documents if d.doc_type == "FOOTPRINT"}
        for doc in src.documents:
            if doc.doc_type != "PCB" or doc.key not in old:
                continue
            before, live = old[doc.key].live(), doc.live()
            changes = {rid: side for (r, key, rid), side in result.origin.items() if (r, key) == (rel, doc.key)}
            for cid, side in changes.items():
                if cid in live or cid not in before or before[cid].type != "COMPONENT":
                    continue
                places = pads(old[doc.key], footprints, cid)
                for rid, who in changes.items():
                    rec = live.get(rid)
                    if who == side or rec is None or rec.type not in ("LINE", "ARC", "VIA"):
                        continue
                    f = rec.fields
                    ends = [(f.get(a), f.get(b)) for a, b in COUPLED[1:] if a in f]
                    hit = next((n for n, net, x, y, radius in places for ex, ey in ends
                                if net and net == f.get("netName") and math.hypot(ex - x, ey - y) <= radius), None)
                    if hit:
                        name = label(before[cid], before)
                        result.conflicts.append(Conflict(
                            "reference", rel, name, f"{side} 删除了{name}，{who} 又把 {label(rec, live)} 接到了它的 {hit} 脚",
                            record=rid, field="pad", hint=f"确认要不要保留{name}；要删的话，在 {who} 里去掉这段连接"))


def find_stale_pours(result: Result) -> None:
    """两边都动过铜、板上又有铺铜时，哪一边的填充都不对，需要重铺。"""
    for rel, src in result.project.sources.items():
        for doc in src.documents:
            if doc.doc_type != "PCB":
                continue
            live = doc.live()
            if not any(r.type == "POUR" for r in live.values()):
                continue
            who = set()
            for (r, key, rid), side in result.origin.items():
                if (r, key) == (rel, doc.key) and (rid not in live or live[rid].type not in NOT_COPPER):
                    who |= {OURS, THEIRS} if side == "both" else {side}
            if who == {OURS, THEIRS}:
                result.stale_pours.append(rel)


def check(result: Result, base: Project, ours: Project, theirs: Project, renumber: bool = False) -> Result:
    resolve_identity(result, base, ours, theirs, renumber)
    check_references(result, base, ours, theirs)
    check_deleted_pads(result, base)
    find_stale_pours(result)
    return result
