"""在一次性副本上用官方 CLI 打开工程，取回网表、DRC、飞线，并记录打开前后文件有没有变。"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import eda
from .netcompare import Netlist
from .merge import STAMP_FIELDS, attributes, same
from .project import SOURCE_SUFFIXES, Project
from .records import Record, SourceFile

STAMPS = "时间戳"
# 脚本返回 {again: 代码} 是说还没到能读的时候，它没有去读，eda.Session.retry 会一直问到时限。
# 工程没有就绪时就去读文档列表，这个会话里后面再读就可能不再返回，直到超时（4.1.128，macOS 和 Windows 上都量到），所以就绪了才读
LIST = """
if (await eda.dmt_Project.waitForReady() !== true) return {again: 'NOT_READY'};
const pcbs = await eda.dmt_Pcb.getAllPcbsInfo(), schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!(pcbs && pcbs.length) && !(schs && schs.length)) return null;
return {pcbs: (pcbs || []).map(p => p.uuid),
        schs: (schs || []).map(s => ({uuid: s.uuid, pages: (s.page || []).map(g => g.uuid)}))};
"""
OPEN = """
const tab = await eda.dmt_EditorControl.openDocument(__CLI__.args.uuid);
return tab && await eda.dmt_EditorControl.waitForDocumentReady(tab, 60000) ? tab : null;
"""
SCHEMATIC = """
const settled = await eda.sch_Document.waitForAllDocsConsistent({timeoutMs: 30000});
if (!settled || settled.ok !== true) return {again: 'UNSETTLED'};     // 官方文档：ok 为 true 才可以安全读取
const file = await eda.sch_ManufactureData.getNetlistFile('netlist', 'JLCEDA');
const text = file ? await file.text() : '';
if (!text) return null;
const drc = await eda.sch_Drc.check(true, false, true);
return {netlist: text, drc: Array.isArray(drc) ? drc : []};
"""
CLOSE = "return await eda.dmt_EditorControl.closeDocument(__CLI__.args.tab);"
# 同时开着几块 PCB 时 getNetlist 返回数组，所以读完一块就关掉它
PCB = """
const text = await eda.pcb_Net.getNetlist();
if (typeof text !== 'string' || !text) return null;
const drc = await eda.pcb_Drc.checkDetailed();
const lines = [];
let cursor;
do {
  const page = await eda.pcb_Document.getRatlines(cursor ? {cursor, limit: 200} : {limit: 200});
  lines.push(...page.items.map(r => [r.net, r.startId, r.endId]));
  cursor = page.hasMore ? page.nextCursor : null;
} while (cursor);
return {netlist: text, violations: drc.violations || [], total: drc.totalCount, ratlines: lines};
"""
REPOUR = """
await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
return (await eda.pcb_Document.save()) ? 'ok' : null;
"""


@dataclass
class Observation:
    schematics: dict[str, Netlist] = field(default_factory=dict)    # 原理图 uuid -> 网表
    pcbs: dict[str, Netlist] = field(default_factory=dict)          # PCB uuid -> 网表
    props: dict[str, dict] = field(default_factory=dict)            # 原理图或 PCB uuid -> {唯一 ID: 器件属性}
    pcb_drc: dict[str, Counter] = field(default_factory=dict)       # PCB uuid -> {违例键: 次数}
    pcb_drc_items: dict[str, dict] = field(default_factory=dict)    # PCB uuid -> {违例键: 原始条目}
    sch_drc: dict[str, Counter] = field(default_factory=dict)
    ratlines: dict[str, Counter] = field(default_factory=dict)      # PCB uuid -> {网络: 飞线数}
    changed_on_open: list[str] = field(default_factory=list)        # 打开时被编辑器改写的文件
    rewrites: Counter = field(default_factory=Counter)              # {(文件, 记录种类): 被改写的条数}
    listed: set[str] | None = None      # 编辑器列出的 PCB 和图页的 uuid；真实工程里见过有源文件、编辑器却不列出的 PCB


def _netlist(text: str, props: dict) -> Netlist:
    out = {}
    for key, comp in (json.loads(text).get("components") or {}).items():
        props[key] = {k: v for k, v in (comp.get("props") or {}).items() if k != "Unique ID"}
        out[key] = {str(pin.get("number") or n): pin.get("net") or "" for n, pin in (comp.get("pinInfoMap") or {}).items()}
    return out


def _without_id(project: Project) -> dict[tuple[str, str], set[str]]:
    """没有存唯一 ID 的器件：{(文件, 图页 uuid): {器件记录 id}}。真实工程里见过，编辑器打开图页时才补上。"""
    out = {}
    for rel, src in project.sources.items():
        for doc in src.documents:
            if doc.doc_type == "SCH_PAGE":
                value = lambda attrs, key: key in attrs and attrs[key].fields.get("value")
                found = {comp for comp, attrs in attributes(doc.live()).items()
                         if comp and value(attrs, "Designator") and not value(attrs, "Unique ID")}
                if found:
                    out[rel, doc.uuid] = found
    return out


def _name_by_record(out: Observation, missing: dict, after: dict[str, bytes], owner: dict[str, str]) -> None:
    """编辑器临时补的唯一 ID 随内容变，同一个器件在各副本里对不上；网表里改用器件的记录 id 称呼它。"""
    for (rel, page), comps in missing.items():
        docs = SourceFile.parse(after[rel]).by_key() if rel in after else {}
        attrs = attributes(docs["SCH_PAGE", page].live()) if ("SCH_PAGE", page) in docs else {}
        for comp in comps:
            given = attrs.get(comp, {}).get("Unique ID")
            for table in (out.schematics.get(owner.get(page)), out.props.get(owner.get(page))):
                if given and table and given.fields.get("value") in table:
                    table[f"记录:{comp}"] = table.pop(given.fields["value"])


def _fill_owner(project: Project) -> dict[str, dict[str, str]]:
    """PCB uuid -> {铺铜填充块 id: 所属铺铜 id}。填充块每次重铺都换 id，违例要归到铺铜上才能比较。
    id 只在一块 PCB 里唯一，真实工程里见过几块 PCB 用同样的填充块 id，所以按 PCB 分开。"""
    out: dict[str, dict[str, str]] = {}
    for src in project.sources.values():
        for doc in src.documents:
            if doc.doc_type == "PCB":
                table = out.setdefault(doc.uuid, {})
                for rec in doc.live().values():
                    if rec.type == "POURED":
                        for part in rec.fields.get("pourFill") or []:
                            table[part.get("id")] = "铺铜:" + str(json.loads(rec.id)[1])
    return out


def violation_key(item: dict, fills: dict) -> tuple:
    objects = sorted((fills.get(item.get(o)) or item.get(o) or "", item.get(o + "Type") or "") for o in ("obj1", "obj2"))
    return (item.get("errorType"), item.get("ruleName"), tuple(item.get("layerIds") or ()), *objects)


def observe(project: Project, pages: set[str] = frozenset()) -> Observation:
    """pages 是要逐一打开的图页；编辑器只在打开图页时才会改写重复的位号。"""
    out = Observation()
    fills = _fill_owner(project)
    missing = _without_id(project)
    pages = {*pages, *(page for _, page in missing)}
    with eda.scratch() as tmp:
        root = Path(tmp) / "project"
        project.save(root)
        with eda.session(root / project.index_name) as session:
            listing = session.retry(LIST)
            out.listed = {*listing["pcbs"], *(page for sch in listing["schs"] for page in sch["pages"])}
            # 先读 PCB：有的工程先把图页全打开之后，PCB 的 getNetlist 会一直不返回（4.1.128 实测）
            for uuid in listing["pcbs"]:
                tab = session.retry(OPEN, {"uuid": uuid})
                got = session.retry(PCB)
                session.run(CLOSE, {"tab": tab})
                if len(got["violations"]) != got["total"]:
                    raise eda.EdaError(f"DRC 明细不完整：{len(got['violations'])}/{got['total']}")
                out.pcbs[uuid] = _netlist(got["netlist"], out.props.setdefault(uuid, {}))
                # 每条飞线的两端都会再报一次「未连接」，由谁代表一片铜并不固定；这类只按飞线数比较
                ends = {end for _, *pair in got["ratlines"] for end in pair}
                keys = [(violation_key(v, fills.get(uuid, {})), v) for v in got["violations"]
                        if not (v.get("errorType") == "No Connection" and v.get("obj1") in ends)]
                out.pcb_drc[uuid] = Counter(k for k, _ in keys)
                out.pcb_drc_items[uuid] = dict(keys)
                out.ratlines[uuid] = Counter(net for net, *_ in got["ratlines"])
            for sch in listing["schs"]:
                for page in [p for p in sch["pages"] if p in pages] or sch["pages"][:1]:
                    session.retry(OPEN, {"uuid": page})
                if sch["pages"]:
                    got = session.retry(SCHEMATIC)
                    out.schematics[sch["uuid"]] = _netlist(got["netlist"], out.props.setdefault(sch["uuid"], {}))
                    out.sch_drc[sch["uuid"]] = Counter(
                        json.dumps({k: v for k, v in e.items() if k != "globalIndex"}, ensure_ascii=False, sort_keys=True)
                        for e in got["drc"] if e.get("type") != "warn")
        after = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        _name_by_record(out, missing, after, {page: sch["uuid"] for sch in listing["schs"] for page in sch["pages"]})
        before = project.files()
        out.changed_on_open = sorted(k for k in {*before, *after} if before.get(k) != after.get(k))
        for rel in out.changed_on_open:
            out.rewrites.update(_rewrites(rel, before.get(rel), after.get(rel)))
    return out


def _without_stamps(value):
    if isinstance(value, dict):
        return {k: _without_stamps(v) for k, v in value.items() if k not in STAMP_FIELDS}
    return value


def _rewrites(rel: str, before: bytes | None, after: bytes | None) -> Counter:
    """编辑器改写了哪些记录；不是记录流的文件整份算一处。
    索引里的时间戳和文档头不一致时，编辑器会把索引改成一致的，这种单独标成 STAMPS。"""
    if before and after and rel.endswith(".eprj3") and _without_stamps(json.loads(before)) == _without_stamps(json.loads(after)):
        return Counter({(rel, STAMPS): 1})
    if before is None or after is None or Path(rel).suffix not in SOURCE_SUFFIXES:
        return Counter({(rel, "文件"): 1})
    out = Counter()
    old, new = (SourceFile.parse(data).by_key() for data in (before, after))
    for key in {*old, *new}:
        x, y = (docs[key].live() if key in docs else {} for docs in (old, new))
        for rid in {*x, *y}:
            if not same(x.get(rid), y.get(rid)):
                rec = y.get(rid) or x[rid]
                out[rel, str(rec.fields.get("key") or rec.type)] += 1
    return out or Counter({(rel, "行序或写法"): 1})


def repour(project: Project, rels: list[str]) -> None:
    """用编辑器重铺指定 PCB 的铜，只取回 POURED 记录，其余一律不动。"""
    targets = {(rel, doc.uuid): doc for rel in rels for doc in project.sources[rel].documents if doc.doc_type == "PCB"}
    with eda.scratch() as tmp:
        root = Path(tmp) / "project"
        project.save(root)
        with eda.session(root / project.index_name) as session:
            session.retry(LIST)
            for _, uuid in targets:
                tab = session.retry(OPEN, {"uuid": uuid})
                session.retry(REPOUR, tries=3)
                session.run(CLOSE, {"tab": tab})
        saved = Project.load(root)
    for (rel, uuid), doc in targets.items():
        fresh = {i: _stable_fill_ids(r) for i, r in saved.sources[rel].by_key()[doc.key].live().items() if r.type == "POURED"}
        records = []
        for rec in doc.records:
            if rec.type == "POURED":
                new = fresh.pop(rec.id, None)
                rec = rec.replace(body=new.body if new else None) if rec.id in doc.live() else rec
            records.append(rec)
        top = doc.max_ticket()
        records += [r.replace(ticket=top + n) for n, r in enumerate(fresh.values(), 1)]
        doc.records[:] = records


def _stable_fill_ids(rec: Record) -> Record:
    """编辑器给每块填充随机 id；换成由内容算出的 id，同样的输入才有逐字节相同的输出。"""
    fills = []
    for n, part in enumerate(rec.body.get("pourFill") or []):
        text = f"{rec.id}#{n}#" + json.dumps({k: v for k, v in part.items() if k != "id"}, sort_keys=True)
        fills.append({**part, "id": hashlib.sha256(text.encode()).hexdigest()[:16]})
    return rec.replace(body={**rec.body, "pourFill": fills})
