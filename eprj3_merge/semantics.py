"""合并后的离线检查：位号与唯一 ID 相撞、悬空引用、网络改名和并网、默认规则、过期的铺铜填充。

只报合并新引入的问题；某一份副本里原本就有的，不算在合并头上。
"""
from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from . import placement, space
from .merge import COUPLED, MAIN_DOCS, OURS, SIDES, THEIRS, VIEW_TYPES, Conflict, Result, attributes, change, label
from .project import Project
from .records import Document, Record, SourceFile, dumps

# 改了不影响铜皮形状的记录
NOT_COPPER = VIEW_TYPES | {"META", "ATTR", "NET", "STRING", "CANVAS", "LAYER", "LAYER_PHYS", "SILK_OPTS", "D3_ATTRIBUTE",
                           "PANELIZE", "POURED"}
OLD_ID = re.compile(r"e\d+")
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
    records: dict       # {"designator": 记录, "uid": [记录], "channel": (记录, 自动编号)}

    @property
    def place(self):
        return self.rel, self.key, self.rid


def _sheets(project: Project) -> dict:
    return (project.index.data.get("profile") or {}).get("sheets") or {}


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
                kept = (rec.fields.get("attrs") or {}).get("Channel ID")
                tag = mine.get("Channel ID")
                if kept or tag:
                    part.records["channel"] = (rec, kept) if kept else (tag, tag.fields.get("value"))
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
        places = lambda ps: "、".join(sorted({p.rel for p in ps}))
        conflict = Conflict(
            "designator", other[0].rel, f"位号 {name}",
            f"两边各有一个 {name}：ours 在 {places(mine)}，theirs 在 {places(other)}",
            ours=name, theirs=name, record=other[0].rid,
            hint=f"加 --renumber 后保留 ours 的 {name}，把 theirs 的改成 {new}，原理图和 PCB 同步",
            choices=(OURS,), target=("designator", scope, name), evidence=sorted(p.place for p in (*mine, *other)))
        take = result.take(conflict)
        if take:
            result.settle(conflict, take)
        if renumber or take:
            taken[scope].add(new)
            for part in other:
                _set(part, "designator", new, edits)
            result.renames.append({"kind": "位号", "scope": scope, "side": THEIRS, "from": name, "to": new,
                                   "designator": name, "places": sorted({p.rel for p in other})})
            continue
        result.conflicts.append(conflict)
    if edits:
        replace_records(result.project, edits)


def order_new_pages(result: Result, base: Project, ours: Project, theirs: Project) -> None:
    """两边各新建了图页时，排序号 zIndex 会相同，编辑器一打开就要重写其中一页。把 theirs 的往后排。"""
    data = copy.deepcopy(result.project.index.data)
    pages = _sheets(result.project)
    fresh = lambda side: [u for u in _sheets(side) if u in pages and u not in _sheets(base)]
    number = lambda u: pages[u].get("zIndex")
    family = lambda u: [v for v in pages if pages[v].get("schematic_uuid") == pages[u].get("schematic_uuid")
                        and isinstance(number(v), (int, float))]
    moved = {}
    for uuid in sorted(set(fresh(theirs)) - set(fresh(ours)), key=lambda u: (number(u) or 0, u)):
        if any(number(uuid) == number(other) for other in set(fresh(ours)) & set(family(uuid))):
            moved[uuid] = int(max(moved.get(v, number(v)) for v in family(uuid))) + 1
            data["profile"]["sheets"][uuid]["zIndex"] = moved[uuid]
    if not moved:
        return
    result.project.index = result.project.index.with_data(data)
    edits: dict[tuple, dict] = defaultdict(dict)
    for rel, src in result.project.sources.items():
        for doc in src.documents:
            for rec in doc.live().values() if doc.uuid in moved else ():
                if rec.type == "META" and "zIndex" in rec.fields:
                    edits[rel, doc.key][rec.id] = rec.replace(body={**rec.body, "zIndex": moved[doc.uuid]})
    replace_records(result.project, edits)
    result.notes.append("两边都新建了图页，theirs 的排在后面：" + "、".join(str(pages[u].get("title") or u) for u in moved))


def channels(project: Project) -> dict[tuple, str]:
    """编辑器给原理图器件的自动编号：{(范围, 唯一 ID): "$2I5"}，意思是第 2 页的第 5 个。

    页按页内 META 记录的 ticket 排，相同时按 uuid；器件按 ticket 排，删除标记也占一个号。
    旧格式的记录标识是 e69 这种，编号里直接用它：$1e69。
    规则是黑盒测出来的，见 docs/format-notes.md。几个部件共用一个唯一 ID 时不给编号。
    """
    pages = defaultdict(list)
    for rel, src in project.sources.items():
        for doc in src.documents:
            if doc.doc_type == "SCH_PAGE":
                meta = next((r.ticket for r in doc.live().values() if r.type == "META"), 0)
                sheet = _sheets(project).get(doc.uuid) or {}
                pages[sheet.get("schematic_uuid") or rel.rsplit("/", 1)[0]].append((meta, doc.uuid, rel, doc))
    known = parts(project)
    out: dict[tuple, set] = defaultdict(set)
    for group in pages.values():
        for page, (_, _, rel, doc) in enumerate(sorted(group, key=lambda g: g[:2]), 1):
            placed = sorted((r for r in doc.effective().values() if r.type == "COMPONENT"), key=lambda r: r.ticket)
            for n, rec in enumerate(placed, 1):
                part = known.get((rel, doc.key, rec.id))
                if part and part.uid:
                    out[part.scope, part.uid].add(f"${page}{rec.id}" if OLD_ID.fullmatch(rec.id) else f"${page}I{n}")
    return {at: min(found) for at, found in out.items() if len(found) == 1}


def update_channels(result: Result, ours: Project, theirs: Project) -> None:
    """PCB 上的器件存着原理图里的自动编号。两边都加过器件或图页时，后面的编号会移动，PCB 里存的跟着改，
    否则 DRC 报「网表不一致」。只改合并才引起的：某一边自己就已经对不上的，不动。"""
    now, was = channels(result.project), [(channels(p), parts(p)) for p in (ours, theirs)]
    edits: dict[tuple, dict] = defaultdict(dict)
    stored = lambda part: (part.records.get("channel") or (None, None))[1]
    for part in parts(result.project).values():
        have, want = stored(part), now.get((part.scope, part.uid))
        if part.key[0] != "PCB" or not have or not want or have == want:
            continue
        sides = [(numbers, side[part.place]) for numbers, side in was if part.place in side]
        if sides and all(stored(p) and stored(p) == numbers.get((p.scope, p.uid)) for numbers, p in sides):
            rec = part.records["channel"][0]
            body = ({**rec.body, "attrs": {**rec.body["attrs"], "Channel ID": want}} if rec.type == "COMPONENT"
                    else {**rec.body, "value": want})
            edits[part.rel, part.key][rec.id] = rec.replace(body=body)
    if edits:
        replace_records(result.project, edits)
        result.notes.append(f"原理图器件的自动编号后移，已更新 PCB 上 {sum(map(len, edits.values()))} 个器件的 Channel ID")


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
        if rec.type == "RULE_SELECTOR":
            for kind, name in _chosen_rules(rec):
                if dumps(["RULE", kind, name]) not in live:
                    out[rid, f"rule:{kind}"] = name
    return out


def _chosen_rules(rec: Record) -> list[tuple[str, str]]:
    """规则选择器给它管的对象选了哪些规则：[(规则类型, 规则名)]。网络长度公差的值是 [规则名, 目标网络]。"""
    out = []
    for table in ("ruleKeyValue", "copperValue", "innerPlaneValue"):
        for kind, name in (rec.fields.get(table) or {}).items():
            name = name[0] if isinstance(name, list) and name else name
            if isinstance(name, str) and name:
                out.append((kind, name))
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
                elif kind.startswith("rule:"):
                    at = dumps(["RULE", kind[5:], target])
                    if len(lives) == 3 and at in lives[0] and (at in lives[1]) != (at in lives[2]):     # 选择器两边都改过时，看规则是谁删的
                        user, other = (OURS, THEIRS) if at in lives[1] else (THEIRS, OURS)
                    what, why = f"设计规则 {kind[5:]} {target}", f"{names}选的是 {target}（{user} 的改动），{other} 已经把这条规则删除或改名"
                    hint = f"让 {user} 改选现有的规则后重新合并"
                elif kind in LIBRARY_KEYS:
                    what, why = f"{LIBRARY_KEYS[kind]} {target}", f"{names} 引用的{LIBRARY_KEYS[kind]}不在文件里"
                else:
                    old = next((x[target] for x in lives if target in x), None)
                    what = label(old, *lives) if old else target
                    why = f"{user} 改动的 {names} 依附于 {what}，{other} 已经把它删除"
                result.conflicts.append(Conflict(
                    "reference", rel, what, why, record=rids[0], field=kind, hint=hint, choices=(other,) if other in (OURS, THEIRS) else (),
                    target=("records", tuple((rel, doc.key, r) for r in rids)), evidence=[live[r].payload for r in rids]))


def check_default_rules(result: Result, ours: Project, theirs: Project) -> None:
    """同一类设计规则只能有一条是默认的。两边各把不同的规则设成默认，合起来就有两条，编辑器按哪条查说不准。"""
    def defaults(doc: Document) -> dict[str, list[str]]:
        out = defaultdict(list)
        for rid, rec in doc.live().items():
            if rec.type == "RULE":
                out[json.loads(rid)[1]] += [rid] if rec.fields.get("ruleState") == "DEFAULT" else []
        return out

    for rel, src in result.project.sources.items():
        for doc in src.documents:
            olds = [p.sources[rel].by_key().get(doc.key) for p in (ours, theirs) if rel in p.sources]
            if doc.doc_type not in MAIN_DOCS or len(olds) < 2 or None in olds:
                continue
            now, mine, other = map(defaults, (doc, *olds))
            for kind, rids in now.items():
                if len(rids) == 1 or len(mine.get(kind, ())) != 1 or len(other.get(kind, ())) != 1:
                    continue
                name = lambda rid: json.loads(rid)[2]
                a, b = mine[kind][0], other[kind][0]
                every = {i for d in (doc, *olds) for i, r in d.live().items() if r.type == "RULE" and json.loads(i)[1] == kind}
                result.conflicts.append(Conflict(
                    "rule-default", rel, f"设计规则 {kind} 的默认规则",
                    f"ours 的默认规则是 {name(a)}，theirs 的是 {name(b)}，合并后" + (f"有 {len(rids)} 条默认规则：{'、'.join(map(name, rids))}" if rids else "没有默认规则"),
                    ours=name(a), theirs=name(b), choices=SIDES, hint="同一类规则只能有一条默认，选定一条；另一条规则保留，只是不再是默认",
                    target=("rule-default", rel, doc.key, tuple(sorted(every))), evidence=[a, b, *rids], data={"rule": kind, "defaults": [name(r) for r in rids]}))


def find_same_additions(result: Result, base: Project) -> None:
    """两边各画了一段一模一样的走线，或者各打了一个一样的过孔：连接没有错，但会叠成两份，提示一句。"""
    for rel, src in result.project.sources.items():
        for doc in src.documents:
            if doc.doc_type != "PCB":
                continue
            old, live, drawn = _live_in(base, rel, doc.key), doc.live(), defaultdict(lambda: defaultdict(list))
            for rid, rec in live.items():
                side, f = result.origin.get((rel, doc.key, rid)), rec.fields
                if side in (OURS, THEIRS) and rid not in old and rec.type in ("LINE", "ARC", "VIA"):
                    ends = [[f.get("startX"), f.get("startY")], [f.get("endX"), f.get("endY")]]
                    back = -1 if dumps(ends[0]) > dumps(ends[1]) else 1         # 从哪头画起不算不同
                    shape = ([f.get(k) for k in ("centerX", "centerY", "holeDiameter", "viaDiameter")] if rec.type == "VIA"
                             else [ends[::back], f.get("width"), f.get("layerId"), (f.get("angle") or 0) * back])
                    drawn[dumps([rec.type, f.get("netName"), shape])][side].append(rid)
            same = [sides[THEIRS][0] for sides in drawn.values() if len(sides) == 2]
            if same:
                names = "、".join(label(live[r], live) for r in same[:3]) + (f" 等 {len(same)} 处" if len(same) > 3 else "")
                result.notes.append(f"两边各加了一份完全相同的{names}（{rel}），合并后重叠在一起。连接不受影响，可以在编辑器里删掉一份")


def _bindings(project: Project) -> dict[tuple, dict]:
    """每个有位号的器件用的封装、器件和符号：{(范围, 图页还是 PCB, 位号): {(文件, 文档键, 记录 id): {属性名: uuid}}}。"""
    out, attrs = defaultdict(dict), {}
    for place, part in parts(project).items():
        if part.designator:
            if part.key not in attrs:
                attrs[part.key] = attributes(_live_in(project, part.rel, part.key))
            mine = attrs[part.key].get(part.rid, {})
            out[part.scope, part.key[0], part.designator][place] = {k: mine[k].fields.get("value") or "" if k in mine else "" for k in LIBRARY_KEYS}
    return out


def _rebound(old: dict, new: dict) -> dict[tuple, tuple[str, str]]:
    """同一个位号前后用的库不同：{(属性名, 删掉重放的吗): (原来的 uuid, 现在的 uuid)}。删掉重放的按位号对应，几个部件共用位号时放在一起比。"""
    out = {}
    for place in old.keys() & new.keys():
        out |= {(k, False): (old[place][k], new[place][k]) for k in LIBRARY_KEYS if old[place][k] != new[place][k]}
    gone, come = ([side[p] for p in side if p not in other] for side, other in ((old, new), (new, old)))
    for k in LIBRARY_KEYS if gone and come else ():
        a, b = (sorted({v[k] for v in side}) for side in (gone, come))
        if a != b:
            out[k, True] = "、".join(a), "、".join(b)
    return out


def find_part_changes(result: Result, base: Project, ours: Project, theirs: Project) -> None:
    """换了或清空了封装、器件、符号的器件，记进报告。换封装是正常操作，所以不拦也不提示；原理图和 PCB 是否还一致，由复验核对。

    编辑器里换器件常常是删掉重放，记录标识会变，所以按位号对应。改成不同值的已经报冲突，这里不重复。"""
    was, now, *sides = map(_bindings, (base, result.project, ours, theirs))
    titles = {}
    for project in (base, ours, theirs):
        for src in project.sources.values():
            for doc in src.documents:
                if doc.doc_type in ("DEVICE", "SYMBOL", "FOOTPRINT"):
                    titles[doc.uuid] = next((r.fields.get("title") for r in doc.live().values() if r.type == "META"), None) or doc.uuid
    fought = {c.record for c in result.conflicts if c.record}
    for key in sorted(was.keys() & now.keys()):
        if any(r.id in fought for rel, doc, rid in now[key] for r in _live_in(result.project, rel, doc).values()
               if r.type == "ATTR" and r.fields.get("parentId") == rid and r.fields.get("key") in LIBRARY_KEYS):
            continue
        for (what, replaced), (old, new) in _rebound(was[key], now[key]).items():
            who = [name for name, side in zip((OURS, THEIRS), sides) if (what, replaced) in _rebound(was[key], side.get(key, {}))]
            names = [" 和 ".join(titles.get(u, u) for u in v.split("、")) if v else "" for v in (old, new)]
            if names[0] == names[1]:        # 同名的另一份，名字分不出来
                names = [f"{n}（{u[:8]}）" for n, u in zip(names, (old, new))]
            result.part_changes.append({"designator": key[2], "side": "both" if len(who) != 1 else who[0], "in": {"SCH_PAGE": "原理图", "PCB": "PCB"}[key[1]],
                                        "where": sorted({rel for rel, *_ in now[key]}), "what": LIBRARY_KEYS[what], "from": names[0], "to": names[1],
                                        "replaced": replaced, "in_both": (key[0], {"SCH_PAGE": "PCB", "PCB": "SCH_PAGE"}[key[1]], key[2]) in now})


def footprints_in_one_place(result: Result) -> str | None:
    """不复验时的提示：原理图和 PCB 上都有的器件，只在其中一处换了封装，或者两处换成了不同的。合起来是否一致要编辑器才看得准。"""
    found = defaultdict(list)
    for row in result.part_changes:
        if row["what"] == "封装" and row["in_both"]:
            found[row["designator"]].append(row)
    told = [f"{name}（{'两边' if row['side'] == 'both' else row['side']}）{'PCB 上' if row['in'] == 'PCB' else '原理图上'} {row['from'] or '（没有写明）'} → {row['to'] or '（没有写明）'}"
            for name, rows in found.items() if len(rows) == 1 or len({r["to"] for r in rows}) > 1 for row in rows]
    if not told:
        return None
    return "没有复验，不知道这些器件在原理图和 PCB 上的封装是否还一致：" + "；".join(told[:5]) + ("；其余见 JSON 报告的 part_changes" if len(told) > 5 else "")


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


def _is_named(net) -> bool:
    return bool(net) and not str(net).startswith("$")


def net_labels(project: Project) -> dict[tuple, dict[tuple, str]]:
    """原理图 -> {(文件, 文档键, 记录 id): 网络名}。

    网络名来自导线的 NET 属性，以及电源、地、端口一类网络标识器件（没有位号）的名字。
    """
    sheets = _sheets(project)
    out: dict[str, dict] = defaultdict(dict)
    for rel, src in project.sources.items():
        for doc in src.documents:
            if doc.doc_type != "SCH_PAGE":
                continue
            sch = (sheets.get(doc.uuid) or {}).get("schematic_uuid") or rel.rsplit("/", 1)[0]
            live = doc.live()
            for owner, attrs in attributes(live).items():
                if owner not in live:
                    continue
                rec = attrs.get("NET") if live[owner].type == "WIRE" else None
                if live[owner].type == "COMPONENT" and "Designator" not in attrs and not any(str(k).startswith("@") for k in attrs):
                    rec = next((attrs[k] for k in ("Global Net Name", "Name") if k in attrs and attrs[k].fields.get("value")), None)
                if rec is not None and _is_named(rec.fields.get("value")):
                    out[sch][rel, doc.key, rec.id] = rec.fields["value"]
    return out


def net_split(result: Result, uuid: str, where: str, net: str, new: str, mover: str, moved: list[str], attached: list[str],
              pins: bool) -> Conflict:
    """一边把网络上的几处一起挪到新网络，或者把原来的引脚全挪走了，另一边同时往原网络上接了新的：分不清新接的该跟谁。

    离线检查和复验都会发现它，同一处要得到同一个标识，所以标识取决于这张原理图或 PCB 上两边的全部改动，
    不取决于各自看到的引脚或标签；改动变了，旧裁决就不再适用。
    """
    other = THEIRS if mover == OURS else OURS
    unit = "引脚" if pins else "标签"
    listing = lambda names: "、".join(names[:8]) + (f" 等 {len(names)} 个" if len(names) > 8 else "")
    edits = []
    for side in result.originals[1:]:
        for rel, src in side.sources.items():
            for doc in src.documents:
                sheet = _sheets(side).get(doc.uuid) or {}
                if doc.doc_type in MAIN_DOCS and uuid in (doc.uuid, sheet.get("schematic_uuid"), rel.rsplit("/", 1)[0]):
                    old, now = _live_in(result.originals[0], rel, doc.key), doc.live()
                    edits.append([(rel, i, now[i].payload if i in now else None) for i in {**old, **now}
                                  if change(old.get(i), now.get(i)) == "user" and (now.get(i) or old[i]).type != "POURED"])
    return Conflict(
        "net-split", where, f"网络 {net}",
        f"{mover} 把 {net} 上的 {len(moved)} 个{unit}（{listing(moved)}）挪到 {new}，{other} 同时把 {listing(attached)} 接到 {net}；"
        f"分不清 {other} 新接的该留在 {net} 还是跟去 {new}",
        hint=f"该留在 {net}：在裁决文件里写 stay；该跟去 {new}：在 {other} 里把它改接到 {new} 后重新合并",
        choices=("stay", "follow"), target=("net", uuid, net, new, mover), evidence=edits,
        data={"net": net, "new_net": new, "moved_by": mover, "moved": moved, "attached_by": other, "attached": attached,
              "listed": "pins" if pins else "labels"})


def _live_in(project: Project, rel: str, key: tuple) -> dict[str, Record]:
    src = project.sources.get(rel)
    doc = src.by_key().get(key) if src else None
    return doc.live() if doc else {}


def judge_split(result: Result, conflict: Conflict) -> bool:
    """按裁决文件处理一处 net-split，返回是否放行。stay 放行；follow 说的和文件里接的不一样，仍不放行。"""
    take = result.take(conflict)
    if take == "stay":
        result.resolved = [r for r in result.resolved if r["id"] != conflict.id]     # 离线时记过一次，复验时换成带引脚的
        result.settle(conflict, take)
        return True
    if take == "follow":
        d = conflict.data
        conflict.detail += f"。裁决写的是跟去 {d['new_net']}，但文件里接的还是 {d['net']}"
    result.conflicts.append(conflict)
    return False


def check_renamed_labels(result: Result, base: Project, ours: Project, theirs: Project) -> None:
    """原理图上一边把网络改名或删掉，另一边又新接到旧名字上：接上去的引脚会和原来的网络分家。

    整个网络都改了名或删掉了，一定报。只在某一页上改名、别的页还叫旧名字时，这一页上至少有两处一起改成
    同一个新名字才报（net-split）；只改一处更像是把一个引脚挪走，不是改名。
    """
    everyone = [net_labels(p) for p in (base, ours, theirs, result.project)]
    for sch, before in everyone[0].items():
        sides = [labels.get(sch, {}) for labels in everyone[1:]]
        final = set(sides[2].items())
        for mover, user, who, other in ((sides[0], sides[1], OURS, THEIRS), (sides[1], sides[0], THEIRS, OURS)):
            names = set(before.values())
            for net, page in [(n, p) for n in sorted(names) for p in (None, *sorted({at[0] for at in before}))]:
                if page and net not in mover.values():
                    continue        # 整个网络都改了，已经报过
                on_page = lambda labels: [at for at, name in labels.items() if name == net and page in (None, at[0])]
                fresh = [at for at in on_page(user) if before.get(at) != net and (at, net) in final]
                if not fresh or not on_page(before) or on_page(mover):
                    continue
                renamed = Counter(mover[at] for at in on_page(before) if at in mover)
                new, count = renamed.most_common(1)[0] if renamed else (None, 0)
                if page and (count < 2 or new in names):
                    continue
                if page:
                    name = lambda at: _label_name(result.project, at) or _label_name(base, at)
                    judge_split(result, net_split(result, sch, page, net, new, who, [name(at) for at in on_page(before) if mover.get(at) == new],
                                                  [name(at) for at in fresh], pins=False))
                    continue
                pages = "、".join(sorted({at[0] for at in fresh}))
                result.conflicts.append(Conflict(
                    "reference", fresh[0][0], f"网络 {net}",
                    f"{other} 在 {pages} 上新接到网络 {net}（{len(fresh)} 处），{who} 已经把它" + (f"改名为 {new}" if new else "删除"),
                    record=fresh[0][2], field="net", hint=f"让 {other} 改用 {new or '现有网络'} 后重新合并",
                    choices=(who,), target=("records", tuple(fresh)), evidence=[who, net, new]))


def _label_name(project: Project, at: tuple) -> str | None:
    live = _live_in(project, *at[:2])
    return label(live[at[2]], live).removesuffix(" 的网络名") if at[2] in live else None


def find_same_new_nets(result: Result, base: Project, ours: Project, theirs: Project, strict: bool) -> None:
    """两边各自接出一个同名的新网络。按名字相连是 EDA 的规则，新接上去的引脚多半有意为之，列出来让人看见就行；
    但如果两边接上去的在基线里是两个不同的网络，就是把两个已有的网络并成了一个，按冲突处理。"""
    def nets(project: Project) -> dict[tuple, dict]:
        out = {("原理图", sch): places for sch, places in net_labels(project).items()}
        for rel, src in project.sources.items():
            for doc in src.documents:
                if doc.doc_type == "PCB":
                    out["PCB", doc.uuid] = {
                        (rel, doc.key, rid): net for rid, rec in doc.live().items()
                        for net in [rec.fields.get("padNet") or rec.fields.get("netName")] if _is_named(net)}
        return out

    def came_from(scope: tuple, side: dict, net: str) -> dict[str, bool]:
        """这一边叫 net 的地方在基线里属于哪些网络，以及那个网络是不是整个改成了 net。
        PCB 只看焊盘：走线改接到别的网络，不等于两个网络相连。"""
        moves = defaultdict(set)
        for at, old in before.get(scope, {}).items():
            if at in side and (scope[0] != "PCB" or at[2].startswith('["PAD_NET"')):
                moves[old].add(side[at])
        return {old: to == {net} for old, to in moves.items() if net in to}

    before, mine, other = nets(base), nets(ours), nets(theirs)
    for scope in sorted({*mine} & {*other}):
        old = set(before.get(scope, {}).values())
        for net in sorted((set(mine[scope].values()) & set(other[scope].values())) - old):
            a, b = ({at for at, name in side[scope].items() if name == net} for side in (mine, other))
            if not (a - b and b - a):
                continue        # 两边做的是同一处改动
            moved = {who: came_from(scope, side[scope], net) for who, side in ((OURS, mine), (THEIRS, other))}
            joined = merged_nets(set(moved[OURS]), set(moved[THEIRS]))
            if joined:
                joined_nets(result, *scope, net, {who: {n: old[n] for n in joined if n in old} for who, old in moved.items()})
                continue
            text = f"两边各自新建了同名网络 {net}，合并后按名字相连（{scope[0]}：ours {len(a)} 处，theirs {len(b)} 处）"
            places = [{"side": who, "file": rel, "record": rid, "what": _label_name(project, (rel, key, rid))}
                      for who, project, only in ((OURS, ours, a - b), (THEIRS, theirs, b - a)) for rel, key, rid in sorted(only)]
            same_new_net(result, scope[0], scope[1], net, text, strict, places, None)


def merged_nets(ours: set, theirs: set) -> list:
    """两边各把一些已有的网络改成同一个名字，哪些网络因此第一次连到一起。一边自己就连上的不算。"""
    return sorted({n for a in ours for b in theirs if a != b and not {a, b} <= ours and not {a, b} <= theirs for n in (a, b)})


def joined_nets(result: Result, title: str, uuid: str, net: str, sides: dict[str, dict[str, bool]], pins: list[str] | None = None) -> Conflict | None:
    """基线里属于不同网络的引脚，两边各接到同一个新名字上。默认报冲突，裁决文件里写了 accept 才放行；放行时返回 None。
    sides 是 {哪一边: {它接过来的旧网络: 是不是整个改名}}；不是整个改名，就是只挪走了其中几个引脚。

    离线检查和复验都会发现它，同一处要得到同一个标识，所以标识只取决于哪张原理图或 PCB、新名字和原来的几个网络。
    """
    old = sorted({n for names in sides.values() for n in names})
    says = "；".join(f"{who} " + "，".join(f"把 {n} 整个改了名" if whole else f"把 {n} 上的一部分引脚接了过来" for n, whole in names.items())
                    for who, names in sides.items())
    conflict = Conflict(
        "net-join", title, f"网络 {net}",
        f"基线里 {' 和 '.join(old)} 是不同的网络，两边各把其中的引脚接到同一个新名字 {net} 上，合并后连在了一起（{title}）：{says}" + (f"。相连的引脚：{'、'.join(pins[:12])}" + (f" 等 {len(pins)} 个" if len(pins) > 12 else "") if pins else ""),
        field="net", choices=("accept",), target=("net", uuid, net), evidence=old, data={"net": net, "scope": uuid, "old_nets": old, "pins": pins},
        hint="不是同一个网络，就让一边换个名字；确实要把它们连起来，就在裁决文件里写 accept")
    result.confirm = [c for c in result.confirm if (c.where, c.data["net"], c.data["scope"]) != (title, net, uuid)]     # 不用再列一遍「需要确认」
    if result.take(conflict):
        result.resolved = [r for r in result.resolved if r["id"] != conflict.id]        # 离线时记过一次，复验时换成带引脚的
        result.settle(conflict, "accept")
        return None
    result.conflicts.append(conflict)
    return conflict


def same_new_net(result: Result, title: str, uuid: str, net: str, text: str, strict: bool, places: list[dict], pins: list[str] | None,
                 target: tuple | None = None) -> None:
    """默认列为「需要确认」，strict 时报冲突；裁决文件里写了 accept 就算确认过。pins 要等编辑器给出网表才有。
    target 默认是这张原理图或 PCB 上的这个网络；跨原理图和 PCB 的另给，标识才不会和只在一处的撞上。"""
    conflict = Conflict("same-new-net", title, f"网络 {net}", text, field="net", choices=("accept",), target=target or ("net", uuid, net),
                        hint="确实是同一个网络就在裁决文件里写 accept；不是就让一边换个名字", evidence=places or pins,
                        data={"net": net, "scope": uuid, "places": places, "pins": pins})
    take = result.take(conflict)
    if take:
        result.settle(conflict, take)
    else:
        (result.conflicts if strict else result.confirm).append(conflict)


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


def pins(live: dict[str, Record], symbols: dict[str, dict[str, Record]], attrs: dict[str, Record], component: str) -> list[tuple]:
    """图页上一个器件各引脚的接点坐标。attrs 是这个器件的属性，symbols 是同一文件里内嵌的符号。"""
    body = live[component].fields
    symbol = symbols.get(attrs["Symbol"].fields.get("value"), {}) if "Symbol" in attrs else {}
    found = [r.fields for r in symbol.values() if r.type == "PIN"]
    angle = math.radians(body.get("rotation") or 0)
    out = []
    for pin in [p for p in found if p.get("partId") == body.get("partId")] or found:     # partId 可能是占位值
        x, y = pin["x"] * (-1 if body.get("isMirror") else 1), pin["y"]
        out.append((round(body["x"] + x * math.cos(angle) - y * math.sin(angle), 1),
                    round(body["y"] + x * math.sin(angle) + y * math.cos(angle), 1)))
    return out


def _ends(rec: Record | None) -> list[tuple]:
    """走线两端或过孔中心，连同网络名。"""
    if rec is None:
        return []
    f = rec.fields
    return [(f.get(a), f.get(b), f.get("netName") or "") for a, b in COUPLED[1:] if a in f]


def check_deleted_pads(result: Result, base: Project) -> None:
    """一边删了器件，另一边把走线或过孔新接到了它的焊盘上。

    原来就接在焊盘上、另一边只改了线宽一类属性的，悬空是删器件的那一边带来的，只提示。
    """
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
                    touching = lambda r: {n for n, net, x, y, radius in places for ex, ey, own in _ends(r)
                                          if net and net == own and math.hypot(ex - x, ey - y) <= radius}
                    now, old_hits = touching(rec), touching(before.get(rid))
                    if now:
                        name = label(before[cid], before)
                        hit = "、".join(sorted(now - old_hits))
                        if not hit:
                            result.notes.append(f"{side} 删除了{name}，{who} 改过的 {label(rec, live)} 原来就接在它上面，"
                                                f"现在这一端悬空（{rel}）")
                            continue
                        result.conflicts.append(Conflict(
                            "reference", rel, name, f"{side} 删除了{name}，{who} 又把 {label(rec, live)} 接到了它的 {hit} 脚",
                            record=rid, field="pad", hint=f"确认要不要保留{name}；要删的话，在 {who} 里去掉这段连接",
                            choices=(side,) if side in (OURS, THEIRS) else (), target=("records", ((rel, doc.key, rid),)), evidence=[side, rec.payload]))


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


def check(result: Result, base: Project, ours: Project, theirs: Project, renumber: bool = False, strict: bool = False) -> Result:
    result.originals = result.originals or (base, ours, theirs)
    resolve_identity(result, base, ours, theirs, renumber)
    order_new_pages(result, base, ours, theirs)
    update_channels(result, ours, theirs)
    check_references(result, base, ours, theirs)
    check_default_rules(result, ours, theirs)
    check_renamed_labels(result, base, ours, theirs)
    check_deleted_pads(result, base)
    space.check_overlaps(result, ours, theirs)
    placement.check_placement(result, ours, theirs)
    find_same_new_nets(result, base, ours, theirs, strict)
    find_same_additions(result, base)
    find_part_changes(result, base, ours, theirs)
    find_stale_pours(result)
    return result
