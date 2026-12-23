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

from .merge import SIDES, BadDecision, Result, change, label, merge_projects, owner_id
from .project import Project
from .records import Document, Record, SourceFile, dumps
from .semantics import check

NUMBER = {"base": 0, "ours": 1, "theirs": 2}


def load(path: str | Path) -> dict[str, str]:
    """裁决文件是一个 JSON 对象：{冲突标识: 怎么裁决}。"""
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise BadDecision(f"{path} 里有重复的标识")
        return out

    try:
        data = json.loads(Path(path).read_bytes().decode("utf-8-sig"), object_pairs_hook=unique)
    except BadDecision:
        raise
    except ValueError as exc:
        raise BadDecision(f"{path} 不是合法 JSON（{exc}）") from None
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise BadDecision(f'{path} 应该是 {{"冲突标识": "ours"}} 这样的 JSON 对象')
    return data


def settle(base: Project, ours: Project, theirs: Project, decisions: dict[str, str] | None = None,
           policy: Callable[[Project], dict] = lambda merged: {}) -> tuple[Result, list[Project]]:
    """合并、检查，再按裁决调整输入重来，直到没有新的裁决可用。返回 (结果, 调整后的三份输入)。"""
    sides, done, matched = [base, ours, theirs], {}, set()
    while True:
        result = merge_projects(*sides)
        result.decisions, result.matched, result.originals = decisions or {}, matched, (base, ours, theirs)
        check(result, *sides, **policy(result.project))
        todo = [(c, take) for c in result.conflicts if c.id not in done and (take := result.take(c)) in SIDES]
        if not todo:
            break
        _refuse_contradictions(todo, sides)
        for conflict, take in todo:
            scratch = Result(result.project)
            scratch.settle(conflict, take, _adopt(sides, conflict.target, NUMBER[take]))
            done[conflict.id] = scratch.resolved[0]
    still = {c.id for c in result.conflicts}
    result.resolved = [r for i, r in done.items() if i not in still] + result.resolved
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
    for conflict, take in todo:
        for rel, key, rid in conflict.target[1] if conflict.target[0] == "records" else ():
            if (rel, key) not in lives:
                lives[rel, key] = [_live(p, rel, key) for p in sides]
            rec = lives[rel, key][NUMBER[take]].get(rid)
            found[rel, key, rid][conflict.id] = rec and rec.payload, take
            if conflict.kind == "delete-modify":
                owner = owner_id(next(live[rid] for live in lives[rel, key] if rid in live))
                found[rel, key, "对象", owner][conflict.id] = take, take
    for takes in found.values():
        if len({value for value, _ in takes.values()}) > 1:
            raise BadDecision("几条裁决互相矛盾：" + "、".join(f"{i} 写的是 {take}" for i, (_, take) in takes.items()))


def _adopt(sides: list[Project], target: tuple, winner: int) -> list[str]:
    """让落选的一边在 target 上与 winner 一致；取基线时 ours 和 theirs 都要改。返回放弃了哪些改动。"""
    dropped = []
    chosen = sides[winner]
    for n in (1, 2):
        if n == winner:
            continue
        old = sides[n]
        new = sides[n] = Project(old.index_name, old.index, dict(old.sources), dict(old.others))
        kind, *where = target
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
        node, source = node[name], source.get(name) if isinstance(source.get(name), dict) else {}
    for name in path[-1]:
        node.pop(name, None)
        if name in source:
            node[name] = source[name]
    _put_records(new, rel, key, {rid: rec.replace(body=body)})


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
