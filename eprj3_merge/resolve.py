"""冲突裁决文件：读入，以及按裁决调整输入后重新合并。

取 ours、theirs 或 base 的裁决，做法是让落选的一边在这一处与选中的那份一致，再从头合并。
裁决只是「当作这一边没有这么改」，合并规则、离线检查和复验都不为它开口子。
accept、stay、follow 三种不改输入，由各项检查自己读，见 semantics.py 和 verify.py。
"""
from __future__ import annotations

import copy
import json
from collections import defaultdict
from pathlib import Path
from typing import Callable

from .merge import POSE, SIDES, TEXT_POSE, BadDecision, Conflict, Result, _reachable, change, label, merge_projects, owner_id
from .project import Project
from .records import Document, FormatError, Record, SourceFile, dumps, text_of
from .semantics import check

NUMBER = {"base": 0, "ours": 1, "theirs": 2}


def load(path: str | Path) -> dict[str, str]:
    """裁决文件是一个 JSON 对象：{冲突标识: 怎么裁决}。值是空的等于还没有决定，不算数。"""
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise BadDecision(f"{path} 里有重复的标识")
        return out

    try:
        data = json.loads(text_of(Path(path).read_bytes(), path), object_pairs_hook=unique)
    except (BadDecision, FormatError):
        raise
    except ValueError as exc:
        raise BadDecision(f"{path} 不是合法 JSON（{exc}）") from None
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise BadDecision(f'{path} 应该是 {{"冲突标识": "ours"}} 这样的 JSON 对象')
    return {k: v.strip() for k, v in data.items() if v.strip()}


def settle(base: Project, ours: Project, theirs: Project, decisions: dict[str, str] | None = None,
           policy: Callable[[Project], dict] = lambda merged: {}, scope: list[Conflict] = ()) -> tuple[Result, list[Project]]:
    """合并、检查，再按裁决调整输入重来，直到没有新的裁决可用。返回 (结果, 调整后的三份输入)。
    scope 是事先查出来的越界改动（见 claims.py），和合并本身的冲突一起裁决。"""
    sides, done, matched, placed = [base, ours, theirs], {}, set(), []
    while True:
        result = merge_projects(*sides)
        result.decisions, result.matched, result.originals = decisions or {}, matched, (base, ours, theirs)
        check(result, *sides, **policy(result.project))
        waiting = []
        for conflict in scope:
            if conflict.id not in done:
                if result.take(conflict) == "accept":
                    result.settle(conflict, "accept")
                else:
                    waiting.append(conflict)
        result.conflicts[:0] = waiting
        todo = [(c, take) for c in result.conflicts if c.id not in done and (take := result.take(c)) in SIDES]
        if not todo:
            break
        _refuse_contradictions(todo, sides)
        for conflict, take in todo:
            scratch = Result(result.project)
            scratch.settle(conflict, take, _adopt(sides, conflict.target, NUMBER[take]))
            done[conflict.id] = scratch.resolved[0]
            placed += [conflict.what] if conflict.target[0] in ("pose", "place") and conflict.where.endswith(".epcb2") else []
    still = {c.id for c in result.conflicts}
    result.resolved = [r for i, r in done.items() if i not in still] + result.resolved
    if placed:
        result.notes.append(f"{'、'.join(dict.fromkeys(placed))} 按裁决取了一边的摆法。另一边为它改过的走线没有跟着放弃，可能有一端悬空，DRC 不报这一种，请看一眼")
    return result, sides


def _document(project: Project, rel: str, key: tuple) -> Document | None:
    src = project.sources.get(rel)
    return src.by_key().get(key) if src else None


def _live(project: Project, rel: str, key: tuple) -> dict[str, Record]:
    doc = _document(project, rel, key)
    return doc.live() if doc else {}


def _refuse_contradictions(todo: list, sides: list[Project]) -> None:
    """几条裁决落在同一处而要求不同时，结果会取决于处理的先后，所以拒绝。两种情形：
    同一个对象的几条记录，一条裁决留下、另一条裁决删除；同一条记录牵涉几处冲突，几条裁决给它定的内容不一样。"""
    found = defaultdict(dict)       # 哪一处 -> {冲突标识: (定成什么, 裁决)}
    lives = {}
    for conflict, _ in todo:
        if conflict.target[0] == "scope":       # 不要这一边的改动，另一条裁决却正好选了它
            _, side, inner = conflict.target
            for other, take in todo:
                if other.target[0] != "scope" and NUMBER[take] == side and any(_overlap(a, b) for a in _places(other.target) for t in inner for b in _places(t)):
                    raise BadDecision(f"几条裁决互相矛盾：{conflict.id} 写的是 base，不要 {take} 的这处改动，{other.id} 写的却是 {take}")
    for conflict, take in todo:
        for rel, key, rid in conflict.target[1] if conflict.target[0] == "records" else ():
            if (rel, key) not in lives:
                lives[rel, key] = [_live(p, rel, key) for p in sides]
            rec = lives[rel, key][NUMBER[take]].get(rid)
            found[rel, key, rid][conflict.id] = rec and rec.payload, take
            if conflict.kind == "delete-modify":
                owner = owner_id(next(live[rid] for live in lives[rel, key] if rid in live))
                found[rel, key, "对象", owner][conflict.id] = take, take
        if conflict.target[0] in ("pose", "place"):         # 同一个器件牵涉几处，几条裁决给它定的摆法不一样
            _, rel, key, rids = conflict.target
            for rid in rids:
                rec = _live(sides[NUMBER[take]], rel, key).get(rid)
                found[rel, key, "摆放", rid][conflict.id] = rec and dumps({k: rec.fields.get(k) for k in POSE}), take
    for takes in found.values():
        if len({value for value, _ in takes.values()}) > 1:
            raise BadDecision("几条裁决互相矛盾：" + "、".join(f"{i} 写的是 {take}" for i, (_, take) in takes.items()))


def _places(target: tuple) -> list[tuple]:
    """target 落在哪些地方，写成路径：(文件, 文档, 记录)，越短范围越大。"""
    kind, *where = target
    if kind == "records":
        return list(where[0])
    if kind in ("pose", "place", "rule-default"):
        return [(*where[:2], rid) for rid in where[2]]
    return [("索引", *where[0])] if kind == "index" else [tuple(where[:3]) or (kind,)]


def _overlap(a: tuple, b: tuple) -> bool:
    return all(x == y for x, y in zip(a, b))


def _adopt(sides: list[Project], target: tuple, winner: int) -> list[str]:
    """让落选的一边在 target 上与 winner 一致；取基线时 ours 和 theirs 都要改。返回放弃了哪些改动。"""
    if target[0] == "scope":            # 越界的改动只退回越界的那一边
        _, side, inner = target
        dropped = [name for t in inner for name in _adopt_in(sides, side, t, winner)]
        _drop_unused(sides, side)
        return dropped
    return [name for n in (1, 2) if n != winner for name in _adopt_in(sides, n, target, winner)]


def _drop_unused(sides: list[Project], side: int) -> None:
    """退回改动之后，这一边新建的网络和库文档可能没人用了；编辑器不会留下它们，这里一并去掉。"""
    base, project = sides[0], sides[side]
    for rel, src in list(project.sources.items()):
        old = base.sources[rel].by_key() if rel in base.sources else {}
        docs = src.by_key()
        used = _reachable(docs)
        for key, doc in docs.items():
            if key[0] == "PCB" and key in old:
                live, before = doc.live(), old[key].live()
                text = "\n".join(r.payload for r in live.values() if r.type not in ("NET", "RULE_SELECTOR"))
                idle = [rid for rid, r in live.items() if r.type == "NET" and rid not in before and dumps(json.loads(rid)[1]) not in text]
                rules = [dumps(["RULE_SELECTOR", ["NET", json.loads(rid)[1]]]) for rid in idle]
                if idle:
                    _put_records(project, rel, key, {rid: None for rid in [*idle, *rules] if rid in live})
            elif key[0] in ("DEVICE", "SYMBOL", "FOOTPRINT") and old and key not in old and key not in used:
                _put_document(project, rel, key, None)


def _adopt_in(sides: list[Project], n: int, target: tuple, winner: int) -> list[str]:
    """第 n 份输入在 target 上改成与 winner 一致，返回放弃了哪些改动。"""
    chosen, old = sides[winner], sides[n]
    new = sides[n] = Project(old.index_name, old.index, dict(old.sources), dict(old.others))
    kind, *where = target
    dropped = []
    if kind == "name":
        new.index_name = chosen.index_name
    elif kind == "index":
        _adopt_index(new, chosen, where[0])
    elif kind == "file":
        _adopt_file(new, chosen, where[0])
    elif kind == "document":
        rel, key = where
        _put_document(new, rel, key, _document(chosen, rel, key))
    elif kind == "field":
        rel, key, rid, path = where
        _adopt_field(new, chosen, rel, key, rid, path)
    elif kind in ("pose", "place"):
        rel, key, rids = where
        for rid in rids:
            names = _adopt_place(new, chosen, _live(sides[0], rel, key), rel, key, rid, whole=kind == "place")
            dropped += [f"{('base', 'ours', 'theirs')[n]} 的 {name}" for name in names]
    elif kind == "rule-default":        # 只定谁是默认，规则的内容不动；选中的那一份里没有的规则，留着但不是默认
        rel, key, rids = where
        mine, other = _live(new, rel, key), _live(chosen, rel, key)
        state = lambda rid: other[rid].fields.get("ruleState") if rid in other else "NORMAL"
        _put_records(new, rel, key, {i: mine[i].replace(body={**mine[i].fields, "ruleState": state(i)}) for i in rids
                                     if i in mine and mine[i].fields.get("ruleState") != state(i)})
    else:
        for rel, key in dict.fromkeys(at[:2] for at in where[0]):
            names = _adopt_records(new, chosen, _live(sides[0], rel, key), rel, key,
                                   [at[2] for at in where[0] if at[:2] == (rel, key)])
            dropped += [f"{('base', 'ours', 'theirs')[n]} 的 {name}" for name in names]
    return dropped


def _adopt_index(new: Project, chosen: Project, path: tuple) -> None:
    data = copy.deepcopy(new.index.data)
    node, source = data, chosen.index.data
    for key in path[:-1]:
        node, source = node[key], source.get(key) if isinstance(source, dict) else None
    if isinstance(source, dict) and path[-1] in source:
        node[path[-1]] = copy.deepcopy(source[path[-1]])
    else:
        node.pop(path[-1], None)
    new.index = new.index.with_data(data)


def _adopt_file(new: Project, chosen: Project, rel: str) -> None:
    """整份文件；图页和 PCB 在工程索引里的条目跟着走。"""
    uuids = {d.uuid for p in (new, chosen) if rel in p.sources for d in p.sources[rel].documents}
    for mine, other in ((new.sources, chosen.sources), (new.others, chosen.others)):
        mine.pop(rel, None)
        if rel in other:
            mine[rel] = other[rel]
    data = copy.deepcopy(new.index.data)
    for section, entries in (chosen.index.data.get("profile") or {}).items():
        here = (data.get("profile") or {}).get(section)
        for uuid in uuids if isinstance(entries, dict) and isinstance(here, dict) else ():
            here.pop(uuid, None)
            if uuid in entries:
                here[uuid] = copy.deepcopy(entries[uuid])
    if data != new.index.data:
        new.index = new.index.with_data(data)


def _put_document(new: Project, rel: str, key: tuple, doc: Document | None) -> None:
    src = new.sources[rel]
    docs = [doc if d.key == key else d for d in src.documents]
    new.sources[rel] = SourceFile([d for d in docs if d is not None], src.tail, src.bom, src.end)


def _put_records(new: Project, rel: str, key: tuple, records: dict[str, Record | None]) -> None:
    """替换、删除（None）或追加记录；同一标识的旧行一并去掉。"""
    doc = _document(new, rel, key)
    now, out, done = doc.effective(), [], set()
    for rec in doc.records:
        if rec.id is None or rec.id not in records:
            out.append(rec)
        elif now[rec.id] is rec:
            done.add(rec.id)
            if records[rec.id] is not None:
                out.append(records[rec.id])
    out += [r for i, r in records.items() if i not in done and r is not None and not r.deleted]
    _put_document(new, rel, key, Document(doc.head, out))


def _adopt_field(new: Project, chosen: Project, rel: str, key: tuple, rid: str, path: tuple) -> None:
    rec = _live(new, rel, key)[rid]
    body = copy.deepcopy(rec.body)
    node, source = body, _live(chosen, rel, key)[rid].body
    for (name,) in path[:-1]:
        node = node[name]
        source = source[name] if isinstance(source, list) else source.get(name)
        source = source if isinstance(source, (dict, list)) else {}
    for name in path[-1]:
        if isinstance(node, list):          # 设计规则里逐层、逐格比较的列表，三份一样长
            node[name] = source[name]
            continue
        node.pop(name, None)
        if name in source:
            node[name] = source[name]
    _put_records(new, rel, key, {rid: rec.replace(body=body)})


def _adopt_place(new: Project, chosen: Project, base: dict, rel: str, key: tuple, rid: str, whole: bool) -> list[str]:
    """器件的摆法，连同它的文字的位置。只在一份里有的器件整个跟着走；whole 时，两份用的封装不同也整个跟着走。"""
    mine, other = _live(new, rel, key), _live(chosen, rel, key)
    family = lambda live: {i: r for i, r in live.items() if owner_id(r) == rid}
    a, b = family(mine), family(other)
    footprint = lambda records: next((r.fields.get("value") for r in records.values() if r.fields.get("key") == "Footprint"), None)
    if rid not in a or rid not in b:
        return _adopt_records(new, chosen, base, rel, key, [rid])
    if whole and footprint(a) != footprint(b):
        return _adopt_records(new, chosen, base, rel, key, list({**a, **b}))
    take = {}
    for i in a.keys() & b.keys():
        keys = POSE if i == rid else TEXT_POSE if a[i].type == "ATTR" else ()
        body = {**a[i].fields, **{k: b[i].fields[k] for k in keys if k in b[i].fields}}
        if body != a[i].fields:
            take[i] = a[i].replace(body=body)
    _put_records(new, rel, key, {i: take[i] for i in a if i in take})
    return [f"{label(a[rid], mine)} 的摆放"] if rid in take and rid in base and change(base[rid], a[rid]) == "user" else []


def _adopt_records(new: Project, chosen: Project, base: dict, rel: str, key: tuple, rids: list[str]) -> list[str]:
    """整条记录，返回放弃了这一边改过的哪些对象。记录所属的对象（器件连同属性和焊盘网络、导线连同线段和网络名）在两份里只有一份有时，整个对象跟着走。"""
    doc = _document(chosen, rel, key)
    mine, other, lines = _live(new, rel, key), doc.live() if doc else {}, doc.effective() if doc else {}
    whose = {rid: owner_id(rec) for live in (mine, other) for rid, rec in live.items()}
    owners = {whose[rid] for rid in rids if rid in whose}
    moved = {o for o in owners if (o in mine) != (o in other)}
    take = {rid: lines.get(rid) for rid in dict.fromkeys([*rids, *(r for r, o in whose.items() if o in moved)])}
    # 找回来的焊盘和走线用到的网络，如果这一边已经清掉了，也要找回来
    for rid in list(take):
        for net in (other[rid].fields.get("padNet"), other[rid].fields.get("netName")) if rid in other else ():
            at = dumps(["NET", net])
            if net and at in other and at not in mine:
                take[at] = other[at]
    lost = [rid for rid in take if rid in mine and change(base.get(rid), mine[rid]) == "user"
            and (rid not in other or mine[rid].payload != other[rid].payload)]
    names = {whose[rid]: label(mine.get(whose[rid]) or mine[rid], mine) for rid in lost}
    _put_records(new, rel, key, take)
    return list(names.values())
