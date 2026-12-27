"""三方合并：工程 -> 文件 -> 文档 -> 记录 -> 字段。

只做能从三份内容推出来的事，不猜。一处冲突不影响其余部分继续合并，
但只要有冲突，调用方就不应该写出结果。规则说明见 docs/merge-rules.md。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field

from .project import Index, Project
from .records import Document, FormatError, Record, SourceFile, dumps

MAIN_DOCS = {"SCH_PAGE", "PCB"}             # 图页和 PCB
RECORD_DOCS = MAIN_DOCS | {"SCH"}           # 按记录合并的文档；其余内嵌文档整份比较
MERGED_SUFFIXES = (".esch2", ".epcb2", ".ecfg")     # 其余文件整份比较
OURS, THEIRS = "ours", "theirs"
SIDES = (OURS, THEIRS, "base")          # 冲突裁决时可以取的三份

# 必须一起取舍的字段：一边改 x、另一边改 y，合出来的位置谁都没想要过
COUPLED = [("x", "y"), ("startX", "startY"), ("endX", "endY"), ("centerX", "centerY")]
GROUP_OF = {name: group for group in COUPLED for name in group}
# 器件怎么摆：位置、角度、在哪一层（原理图上是镜像）。一边转、一边挪，合出来的摆法也是谁都没想要过的
POSE = ("x", "y", "angle", "rotation", "layerId", "isMirror")
# 器件的文字存的是绝对坐标，跟着器件走的是这几项
TEXT_POSE = {"x", "y", "angle", "rotation", "layerId", "mirror"}
# 载荷里可以继续按键合并的子对象，键与键之间互不相关
NESTED = {"attrs", "attrsMap", "pinSwapInfo", "ruleKeyValue", "copperValue", "innerPlaneValue"}
# 设计规则里决定其余数值怎么读的键（全部层还是分层、长度还是时间），有人改了它，同一级就整个取舍
RULE_MODES = {"isForAll", "isOpen", "columnNames", "toleranceUnit"}
RULE_TIMED = {"netLenMin", "netLenMax", "netLengthTolerance"}       # 这几种规则的单位可以是时间，unit 也算
# 设计规则里有大小关系的数值：(一起取舍的键, [(不大于, 不小于)])
RULE_RANGES = [
    (("stroMin", "stroDef", "stroMax"), [("stroMin", "stroDef"), ("stroDef", "stroMax")]),
    (("spacMin", "spacDef"), [("spacMin", "spacDef")]),
    (("netLenMin", "netLenMax"), [("netLenMin", "netLenMax")]),
    (("minRadius", "defRadius", "maxRadius", "minInner", "defInner", "maxInner"),
     [("minRadius", "defRadius"), ("defRadius", "maxRadius"), ("minInner", "defInner"), ("defInner", "maxInner"),
      ("minInner", "minRadius"), ("defInner", "defRadius"), ("maxInner", "maxRadius")]),
]
# 只影响显示的内容，两边都改时取 ours，不算冲突
VIEW_FIELDS = {"zIndex"}
VIEW_TYPES = {"ACTIVE_LAYER", "PREFERENCE", "PRIMITIVE"}
STAMP_FIELDS = {"client", "version", "updateTime", "updated_at", "modifier_uuid", "ticket", "g_ticket"}
# 编辑器保存旧版客户端生成的工程时补进索引的项：没有 owner 就补上，owner.uuid 是空的有时会补成当前客户端的值，
# 不同工程里能看到不同的值；另外两项补的是空表。原来有值的不会改。它们不是用户的改动，证据见 docs/format-notes.md
OWNER = ("profile", "owner")
FILLED_EMPTY = {("profile", "simSchematics"), ("profile", "simulations")}
# 编辑器改到一条记录时会去掉或补上的空字段：写着这个值和没有这个字段是一个意思。
# 只列实测见过的，按记录类型分开，证据见 docs/format-notes.md
EMPTY_FIELDS = {
    "ATTR": {"groupId": "", "strikeout": False},
    "COMPONENT": {"groupId": "", "specialColor": None, "attrs": {"isSwitchClose": False}},
    "WIRE": {"groupId": ""},
    "TEXT": {"groupId": ""},
    "RECT": {"groupId": "", "text": {**dict.fromkeys(("align", "color", "fillColor", "groupId", "locked", "strikeout", "zIndex")), "rotation": 0, "x": 0, "y": 0}},
    "STRING": {"specialColor": None},
    "VIA": {"propagationDelay": 0},
    "PRIMITIVE": {"transparency": None, "viewMode": None},
}
# 编辑器保存时把坐标舍入到 4 位小数，差异不超过这个值视为没有改动
ROUNDING = 5.1e-5

MISSING = type("Missing", (), {"__repr__": lambda self: "（无）", "__bool__": lambda self: False})()


class BadDecision(ValueError):
    """裁决文件写得不对，或者和这次的冲突对不上。"""


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class Conflict:
    kind: str           # field / delete-modify / both-added / file / library / designator / reference / same-new-net / net-join / net-split / overlap / placement / rule-default
    where: str          # 文件相对路径
    what: str           # 人能看懂的对象名
    detail: str
    base: object = None
    ours: object = None
    theirs: object = None
    record: str | None = None
    field: str | None = None
    hint: str | None = None
    choices: tuple = ()             # 裁决文件里可以写什么，含义见 docs/merge-rules.md；空的只能改输入
    data: dict = dataclasses.field(default_factory=dict)    # 这一类特有的内容，原样写进 JSON 报告
    target: tuple = ()              # 裁决要改的地方，见 resolve.py
    evidence: object = None         # 三份的值之外，还有哪些内容变了就算另一处冲突

    @property
    def id(self) -> str:
        """同样的输入得到同样的标识；冲突的内容变了标识就变，旧裁决不会套到新冲突上。"""
        return f"{self.kind}-" + digest([self.target or (self.where, self.what), self.base, self.ours, self.theirs, self.evidence])[:10]


@dataclass
class Result:
    project: Project
    conflicts: list[Conflict] = field(default_factory=list)
    # 记录来源：(文件, 文档键, 记录 id) -> ours / theirs / both；只登记相对基线有变化的记录
    origin: dict[tuple, str] = field(default_factory=dict)
    stats: dict[str, dict] = field(default_factory=dict)
    # 客户端保存时顺手做的改写，不是用户的改动：文件 -> {ours / theirs: 处数}
    normalized: dict[str, dict] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    renames: list[dict] = field(default_factory=list)       # 位号、唯一 ID 的改动
    part_changes: list[dict] = field(default_factory=list)  # 哪些器件换了封装、器件或符号，只提示
    stale_pours: list[str] = field(default_factory=list)    # 铺铜填充过期、还没有重铺的 PCB 文件
    repoured: list[str] = field(default_factory=list)       # 已经用编辑器重铺过的
    left_open: list[str] = field(default_factory=list)      # 复验用完没能关掉、还开在客户端里的无界面会话 id
    swept: dict[str, list[str]] = field(default_factory=dict)   # 合并后没人再用、已清理的网络和库文档
    confirm: list[Conflict] = field(default_factory=list)   # 没有拦下、但需要人确认的事
    # 冲突裁决，由 resolve.settle 填写
    decisions: dict[str, str] = field(default_factory=dict)     # 标识 -> 怎么裁决
    matched: set[str] = field(default_factory=set)              # 已经对上的标识
    resolved: list[dict] = field(default_factory=list)          # 按裁决处理了什么
    originals: tuple = ()           # 裁决之前的三份输入

    def take(self, conflict: Conflict) -> str | None:
        """裁决文件对这一处写了什么；没写返回 None。"""
        take = self.decisions.get(conflict.id)
        if take is None:
            return None
        self.matched.add(conflict.id)
        if take not in conflict.choices:
            allowed = "可以写 " + "、".join(conflict.choices) if conflict.choices else "它不能靠裁决解决，要改其中一份输入"
            raise BadDecision(f"裁决 {conflict.id} 写的是 {take}，不适用于「{conflict.what}」这处冲突；{allowed}")
        return take

    def settle(self, conflict: Conflict, take: str, dropped: list[str] = ()) -> None:
        values = {side: getattr(conflict, side) for side in ("base", OURS, THEIRS)} if conflict.kind == "field" else {}
        self.resolved.append({"id": conflict.id, "take": take, "kind": conflict.kind, "where": conflict.where, "what": conflict.what,
                              "detail": conflict.detail, **values, **conflict.data, "dropped": list(dropped)})


# ---------- 值的比较 ----------

def close(a, b) -> bool:
    """数值相差不超过保存时的舍入误差，其余要求相等。"""
    if type(a) in (int, float) and type(b) in (int, float):
        return abs(a - b) <= ROUNDING
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(close, a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(close(a[k], b[k]) for k in a)
    return a == b


def _number(value) -> float:
    return value if isinstance(value, (int, float)) else 0


def same(a: Record | None, b: Record | None) -> bool:
    """两条生效记录的内容是否相同；写法（转义、645.0 与 645）不同不算改动。"""
    if a is None or b is None:
        return a is b
    if a.payload == b.payload:
        return a.type == b.type
    try:
        return a.type == b.type and a.body == b.body
    except FormatError:
        return False


def plain(rec: Record):
    """记录的内容，去掉等于没有写的空字段。"""
    return _strip(rec.body, EMPTY_FIELDS.get(rec.type) or {})


def _strip(body, empty: dict):
    if not empty or not isinstance(body, dict):
        return body
    out = {k: _strip(v, empty[k]) if k in NESTED and k in empty else v for k, v in body.items()}
    return {k: v for k, v in out.items() if k in NESTED or k not in empty or v != empty[k]}


def change(base: Record | None, side: Record | None) -> str | None:
    """这条记录相对基线变了没有：None 没变，"client" 只是客户端保存时的规范化，"user" 是真的改动。

    规范化只认实测见过的几种：写法不同、坐标舍入、增减空字段、旧工程首次保存时补上显示设置和空网络。
    """
    if same(base, side):
        return "client" if side is not None and base.payload != side.payload else None
    if side is None:
        return "user"
    if base is None:
        return "client" if side.type in VIEW_TYPES or side.id == '["NET",""]' else "user"
    try:
        return "client" if base.type == side.type and close(plain(base), plain(side)) else "user"
    except FormatError:
        return "user"


def pick(base, ours, theirs):
    """对一个不可再分的值做三方取舍，返回 (值, 是否冲突)。"""
    if ours == theirs or theirs == base:
        return ours, False
    if ours == base:
        return theirs, False
    if close(ours, theirs) or close(theirs, base):
        return ours, False
    if close(ours, base):
        return theirs, False
    return ours, True


def merge_body(base: dict, ours: dict, theirs: dict, view: bool = False, pose: bool = False, empty: dict = {}):
    """按字段合并三个对象，返回 (结果, [(字段路径, 基线值, ours 值, theirs 值)])。
    路径的每一级是一组必须一起取舍的键，例如 (("attrs",), ("Name",)) 或 (("x", "y"),)。pose 表示这是器件，摆法算一组。
    empty 是这种记录的空字段，见 EMPTY_FIELDS。"""
    groups = {**GROUP_OF, **dict.fromkeys(POSE, POSE)} if pose else GROUP_OF
    out, clashes, done = {}, [], set()
    for key in [*ours, *(k for k in theirs if k not in ours)]:
        if key in done:
            continue
        group = [k for k in groups.get(key, (key,)) if k in ours or k in theirs]
        done.update(group)
        b, o, t = ([d.get(k, MISSING) for k in group] for d in (base, ours, theirs))
        if key == "ruleContext":
            out[key], inner = merge_rule(b[0], o[0], t[0])
            clashes += [(((key,), *path), *values) for path, *values in inner]
            continue
        if key in NESTED and isinstance(o[0], dict) and isinstance(t[0], dict):
            value, inner = merge_body(b[0] if isinstance(b[0], dict) else {}, o[0], t[0], view, empty=empty.get(key) or {})
            out[key] = value
            clashes += [(((key,), *path), *values) for path, *values in inner]
            continue
        value, clash = pick(b, o, t)
        if clash and key in empty:          # 有一边只是编辑器增减了空字段，不算改动
            blank = [v[0] is MISSING or v[0] == empty[key] for v in (b, o, t)]
            if sum(blank) > 1:
                value, clash = (t if blank[1] else o), False
        if clash and not view and key not in VIEW_FIELDS:
            clashes.append(((tuple(group),), *(v if len(group) > 1 else v[0] for v in (b, o, t))))
        for k, v in zip(group, value):
            if v is not MISSING:
                out[k] = v
    return out, clashes


def merge_rule(base, ours, theirs, row: bool = False):
    """合并设计规则的内容，返回值同 merge_body。逐层往里走：对象按键，分层的设置按层，间距表按格子（row 是其中一行）。
    三份的层或格子对不上、或者有人改了数值的读法，就整个取舍。合出来的下限超过上限也算冲突：两边都没有这样设过。"""
    parts = base, ours, theirs
    if all(isinstance(p, dict) for p in parts) and _same_modes(*parts):
        keys = [*ours, *(k for k in theirs if k not in ours)]
        merged = {k: merge_rule(*(p.get(k, MISSING) for p in parts)) for k in keys}
        value = {k: v for k, (v, _) in merged.items() if v is not MISSING}
    elif all(isinstance(p, list) for p in parts) and (row and len(base) == len(ours) == len(theirs) or _aligned(*parts)):
        rows = all(isinstance(item, list) for item in ours)
        merged = {n: merge_rule(*items, row=rows) for n, items in enumerate(zip(*parts))}
        value = [v for v, _ in merged.values()]
    else:
        value, clash = pick(*parts)
        return value, [((), *parts)] if clash else []
    clashes = [(((key,), *path), *values) for key, (_, inner) in merged.items() for path, *values in inner]
    if isinstance(value, dict):
        clashed = {path[0][0] for path, *_ in clashes}
        for names, pairs in RULE_RANGES:
            if not clashed & set(names) and any(_over(value, *p) and not _over(ours, *p) and not _over(theirs, *p) for p in pairs):
                clashes.append(((names,), *([p.get(k, MISSING) for k in names] for p in parts)))
    return value, clashes


def _same_modes(base: dict, ours: dict, theirs: dict) -> bool:
    modes = RULE_MODES | ({"unit"} if RULE_TIMED & ours.keys() else set())
    return all(base.get(k) == ours.get(k) == theirs.get(k) for k in modes)


def _aligned(*parts: list) -> bool:
    """三份列表是不是一一对应：层号依次相同的分层设置，或者行数和每行长度都相同的间距表。其他列表（层、网络的清单）不拆。"""
    shapes = [[i.get("layerId") if isinstance(i, dict) else [len(i)] if isinstance(i, list) else None for i in p] for p in parts]
    return bool(shapes[0]) and None not in shapes[0] and shapes[0] == shapes[1] == shapes[2]


def _over(rule: dict, low: str, high: str) -> bool:
    if not all(type(rule.get(k)) in (int, float) for k in (low, high)) or high == "netLenMax" and rule[high] == 0:     # 0 是不限制
        return False
    return rule[low] > rule[high] + ROUNDING


def path_name(path: tuple) -> str:
    return "".join(f"[{group[0]}]" if isinstance(group[0], int) else "." + ",".join(group) for group in path).lstrip(".")


def owner_id(rec: Record) -> str:
    """记录属于哪个对象：属性和焊盘网络属于器件，线段和网络名属于导线，填充属于铺铜。"""
    if rec.type == "ATTR":
        return rec.fields.get("parentId") or rec.id
    if rec.type in ("PAD_NET", "POURED"):
        return str(json.loads(rec.id)[1])
    return rec.fields.get("lineGroup") or rec.id


# ---------- 给人看的名字 ----------

def attributes(live: dict[str, Record]) -> dict[str, dict[str, Record]]:
    """父记录 id -> {属性名: ATTR 记录}。"""
    out: dict[str, dict[str, Record]] = {}
    for rec in live.values():
        if rec.type == "ATTR":
            out.setdefault(rec.fields.get("parentId") or "", {})[rec.fields.get("key")] = rec
    return out


def label(rec: Record, *lives: dict[str, Record]) -> str:
    """记录的可读名称，例如「R101」「R101 的 Name」「走线 GND 层1 (0,0)-(10,0)」。"""
    body = rec.fields
    owner = body.get("parentId") if rec.type == "ATTR" else rec.id
    if rec.type == "PAD_NET":
        owner = json.loads(rec.id)[1]
    name = None
    for live in lives:
        for other in live.values():
            if other.type == "ATTR" and other.fields.get("parentId") == owner and other.fields.get("key") == "Designator":
                name = other.fields.get("value")
        if name:
            break
    if rec.type == "COMPONENT":
        return f"器件 {name or rec.id}"
    if rec.type == "ATTR" and body.get("key") == "NET":
        line = next((r for live in lives for r in live.values() if r.fields.get("lineGroup") == owner), None)
        return f"{label(line)} 的网络名" if line else f"导线 {owner} 的网络名"
    if rec.type == "ATTR":
        return f"{name or owner} 的 {body.get('key')}"
    if rec.type == "PAD_NET":
        return f"{name or owner} 的 {json.loads(rec.id)[2]} 脚网络"
    if rec.type in ("LINE", "ARC") and "startX" in body:
        ends = "({startX:g},{startY:g})-({endX:g},{endY:g})".format(**body)
        return (f"走线 {body.get('netName') or '无网络'} 层{body['layerId']} {ends}" if "layerId" in body
                else f"导线 {ends}")
    if rec.type == "VIA":
        return f"过孔 {body.get('netName') or '无网络'} ({body.get('centerX'):g},{body.get('centerY'):g})"
    if rec.type == "NET":
        return f"网络 {json.loads(rec.id)[1]}"
    if rec.type == "RULE":
        return "设计规则 " + " ".join(map(str, json.loads(rec.id)[1:]))
    if rec.type == "RULE_SELECTOR":
        what = json.loads(rec.id)[1]
        return ("网络 " if what[:1] == ["NET"] else "") + " ".join(map(str, what[1:] if what[:1] == ["NET"] else what)) + " 的规则" if isinstance(what, list) and what else f"规则选择 {what}"
    if rec.type == "POUR":
        return f"铺铜 {body.get('name') or rec.id}"
    return f"{rec.type} {rec.id}"


def _moved(keys: tuple, base: list, side: list) -> str:
    """器件的摆法改了什么，例如「挪到 (850,200)、转到 90 度」。"""
    show = lambda v: f"{v:g}" if isinstance(v, (int, float)) else str(v)
    old, new = dict(zip(keys, base)), dict(zip(keys, side))
    out = [f"挪到 ({show(new['x'])},{show(new['y'])})"] if (old["x"], old["y"]) != (new["x"], new["y"]) else []
    out += [f"转到 {show(new[k])} 度" for k in ("angle", "rotation") if k in new and old.get(k) != new[k]]
    if "layerId" in new and old.get("layerId") != new["layerId"]:
        out.append("换到" + {1: "顶层", 2: "底层"}.get(new["layerId"], f"层 {new['layerId']}"))
    if "isMirror" in new and old.get("isMirror") != new["isMirror"]:
        out.append("镜像" if new["isMirror"] else "取消镜像")
    return "、".join(out)


def _short(rec: Record | None):
    return "已删除" if rec is None else rec.body


def _reachable(docs: dict[tuple, Document]) -> set[tuple]:
    """从图页和 PCB 出发引用得到的库文档；器件文档还会引用符号和封装，所以逐层找。"""
    words = lambda doc: {w for r in doc.live().values() for w in re.findall(r"\w{16,}", r.payload)}     # 有的 uuid 是两段用下划线连起来的
    todo = [d for k, d in docs.items() if k[0] in RECORD_DOCS]
    seen: set[tuple] = set()
    while todo:
        named = set().union(*map(words, todo))
        fresh = [k for k in docs if k[1] in named and k not in seen and k[0] not in RECORD_DOCS]
        seen.update(fresh)
        todo = [docs[k] for k in fresh]
    return seen


# ---------- 合并 ----------

class Merger:
    def __init__(self, base: Project, ours: Project, theirs: Project):
        self.sides = base, ours, theirs
        self.result = Result(Project(ours.index_name, ours.index))

    def conflict(self, *args, **kwargs):
        self.result.conflicts.append(Conflict(*args, **kwargs))

    def run(self) -> Result:
        base, ours, theirs = self.sides
        mains = [{d.key for s in p.sources.values() for d in s.documents if d.doc_type in MAIN_DOCS} for p in self.sides]
        if not (mains[0] & mains[1] and mains[0] & mains[2]):
            raise FormatError("三份输入不是同一个工程的副本：没有共同的图页或 PCB")
        for who, side, held in zip((OURS, THEIRS), self.sides[1:], mains[1:]):
            listed = {u for section in ("sheets", "pcbs") for u in ((side.index.data.get("profile") or {}).get(section) or {})}
            for kind, uuid in sorted(mains[0] - held):
                if uuid in listed:      # 真的删掉一页，编辑器会把索引里的条目一起删掉
                    raise FormatError(f"{who} 的工程索引里还有 {kind} {uuid}，文件里却找不到它，这份副本可能不完整")
        self.merge_index()
        out = self.result.project
        for rel in sorted({*base.sources, *ours.sources, *theirs.sources}):
            merged = self.merge_file(rel, *(p.sources.get(rel) for p in self.sides))
            if merged is not None:
                out.sources[rel] = merged
        for rel in sorted({*base.others, *ours.others, *theirs.others}):
            value, clash = pick(*(p.others.get(rel, MISSING) for p in self.sides))
            if clash:
                self.conflict("file", rel, rel, "两边都改了这个文件，内容不同；它不是图页或 PCB，不做内部合并", **self._whole_file(rel))
            if value is not MISSING:
                out.others[rel] = value
        self.check_unique_documents()
        return self.result

    # 索引

    def merge_index(self):
        base, ours, theirs = self.sides
        name, clash = pick(base.index_name, ours.index_name, theirs.index_name)
        if clash:
            self.conflict("field", ours.index_name, "工程文件名", "两边改成了不同的名字",
                          base.index_name, ours.index_name, theirs.index_name, choices=SIDES, target=("name",))
        self.result.project.index_name = name
        data = self._merge_tree((), *(p.index.data for p in self.sides))
        for side in (ours, theirs):
            if data == side.index.data:
                self.result.project.index = side.index
                return
        self.result.project.index = ours.index.with_data(data)

    @staticmethod
    def _pick_stamp(key, base, ours, theirs, newer):
        """时间戳也先按三方规则；两边都改过才取较新的一边。"""
        if ours == theirs or theirs == base:
            return ours
        if ours == base:
            return theirs
        return max(ours, theirs, key=_number) if key in ("ticket", "g_ticket") else newer.get(key, ours)

    def _merge_tree(self, path: tuple, base, ours, theirs):
        base = base if isinstance(base, dict) else {}
        newer = max((ours, theirs), key=lambda d: (_number(d.get("updateTime")), str(d.get("updated_at") or "")))
        out = {}
        for key in [*ours, *(k for k in theirs if k not in ours)]:
            b, o, t = (d.get(key, MISSING) for d in (base, ours, theirs))
            if key in STAMP_FIELDS and o is not MISSING and t is not MISSING:
                out[key] = self._pick_stamp(key, b, o, t, newer)
                continue
            if isinstance(o, dict) and isinstance(t, dict):
                out[key] = self._merge_tree(path + (key,), b, o, t)
                continue
            # 起点没有 owner，两边的编辑器各补了一个：不是设计改动，取我方
            if path == OWNER and b in (MISSING, None, "") and o and t and isinstance(o, str) and isinstance(t, str):
                out[key] = o
                continue
            # 一边删掉条目、另一边只刷新了时间戳：按没有改动处理
            if isinstance(b, dict):
                strip = lambda v: {k: x for k, x in v.items() if k not in STAMP_FIELDS} if isinstance(v, dict) else v
                if o is MISSING and strip(t) == strip(b) or t is MISSING and strip(o) == strip(b):
                    continue
            value, clash = pick(b, o, t)
            if clash:
                self.conflict("field", self.result.project.index_name, "工程索引 " + ".".join(path + (key,)),
                              "两边改成了不同的值", b, o, t, field=key, choices=SIDES, target=("index", path + (key,)))
            if value is not MISSING:
                out[key] = value
        return out

    # 源文件

    def _whole_file(self, rel: str) -> dict:
        """整份取舍的文件：裁决时可以取任意一份，标识随内容变。"""
        return {"choices": SIDES, "target": ("file", rel),
                "evidence": [hashlib.sha256(p.files().get(rel, b"")).hexdigest() for p in self.sides]}

    def merge_file(self, rel: str, base, ours, theirs) -> SourceFile | None:
        raws = [None if s is None else s.dump() for s in (base, ours, theirs)]
        for who, side, raw in ((OURS, ours, raws[1]), (THEIRS, theirs, raws[2])):
            if base and side and raw != raws[0]:
                self._note_normalized(rel, base, side, who)
        if raws[1] == raws[2] or raws[0] == raws[2]:
            if raws[0] != raws[1]:
                self._note_origin(rel, base, ours, OURS if raws[0] == raws[2] else "both")
            return ours
        if raws[0] == raws[1]:
            self._note_origin(rel, base, theirs, THEIRS)
            return theirs
        if ours is None or theirs is None:
            gone, kept = ("ours", "theirs") if ours is None else ("theirs", "ours")
            if self._untouched_file(base, ours or theirs):
                return None
            self.conflict("delete-modify", rel, rel, f"{gone} 删除了这个文件，{kept} 修改了它", **self._whole_file(rel))
            return ours or theirs
        if not rel.endswith(MERGED_SUFFIXES):
            self.conflict("file", rel, rel, "两边都改了这个文件，内容不同；面板文件不做内部合并", **self._whole_file(rel))
            return ours
        maps = [s.by_key() if s else {} for s in (base, ours, theirs)]
        merged: dict[tuple, Document] = {}
        dropped = []
        for key in [*maps[1], *(k for k in maps[2] if k not in maps[1])]:
            b, o, t = (m.get(key) for m in maps)
            if key[0] in RECORD_DOCS and o and t:
                merged[key] = self.merge_document(rel, b or Document(o.head), o, t)
            else:
                doc, drop = self._pick_document(rel, key, b, o, t)
                if doc is not None:
                    merged[key] = doc
                    if drop:
                        dropped.append(key)
        # 一边清掉了没人用的库文档：合并后确实没有引用才删
        if dropped:
            used = "\n".join(r.payload for k, d in merged.items() if k not in dropped for r in d.live().values())
            for key in dropped:
                if key[1] not in used:
                    del merged[key]
        self._sweep_libraries(rel, merged, maps[1], maps[2])
        mains = [sum(k[0] in RECORD_DOCS for k in keys) for keys in (merged, maps[1], maps[2])]
        if mains[0] > max(mains[1:]):
            self.conflict("file", rel, rel, "两边各新建了一份同名的文件，里面是不同的图页或 PCB", hint="让其中一边换个名字再合并")
        return SourceFile(self._order(merged, maps[1]), ours.tail, ours.bom, ours.end)

    # 甲删掉一个网络或封装的一部分使用者，乙删掉其余的：谁都不是最后一个，所以谁都没有清掉它。
    # 编辑器不会留下没人用的网络和库文档，这里照样清理；某一份输入里本来就闲置的不动。

    def _sweep_libraries(self, rel: str, merged: dict, ours: dict, theirs: dict):
        now, mine, other = map(_reachable, (merged, ours, theirs))
        for key in [k for k in merged if k[0] not in RECORD_DOCS and k not in now and k in mine and k in other]:
            title = next((r.fields.get("title") for r in merged[key].live().values() if r.type == "META"), None)
            self.result.swept.setdefault(rel, []).append(f"{key[0]} {title or key[1]}")
            del merged[key]

    def _sweep_nets(self, rel: str, doc: Document, ours: dict, theirs: dict) -> Document:
        live = doc.live()
        nets = {rid: json.loads(rid)[1] for rid, r in live.items() if r.type == "NET" and rid in ours and rid in theirs}
        idle = [rid for rid, net in nets.items() if net]
        for side in (live, ours, theirs):
            text = "\n".join(r.payload for r in side.values() if r.type not in ("NET", "RULE_SELECTOR"))
            idle = [rid for rid in idle if (dumps(nets[rid]) in text) != (side is live)]
        if not idle:
            return doc
        gone = {*idle, *(dumps(["RULE_SELECTOR", ["NET", nets[rid]]]) for rid in idle)}
        self.result.swept.setdefault(rel, []).extend(f"网络 {nets[rid]}" for rid in idle)
        return Document(doc.head, [r.replace(body=None) if r.id in gone and not r.deleted else r for r in doc.records])

    @staticmethod
    def _order(merged: dict, ours: dict) -> list[Document]:
        """沿用 ours 的文档顺序，theirs 新增的库文档插在主文档之前。"""
        added = [d for k, d in merged.items() if k not in ours]
        out: list[Document] = []
        for key, doc in merged.items():
            if key in ours:
                if key[0] in MAIN_DOCS and added:
                    out += added
                    added = []
                out.append(doc)
        return out + added

    @staticmethod
    def _same_document(a: Document, b: Document) -> bool:
        x, y = a.live(), b.live()
        return x.keys() == y.keys() and all(same(x[i], y[i]) for i in x)

    @staticmethod
    def _untouched(base: Document | None, side: Document) -> bool:
        """相对基线没有用户改动。"""
        if base is None:
            return False
        x, y = base.live(), side.live()
        return all(change(x.get(i), y.get(i)) != "user" for i in {**x, **y})

    def _untouched_file(self, base: SourceFile | None, side: SourceFile) -> bool:
        x, y = base.by_key() if base else {}, side.by_key()
        return x.keys() == y.keys() and all(self._untouched(x[k], y[k]) for k in x)

    def _note_normalized(self, rel: str, base: SourceFile, side: SourceFile, who: str):
        old, new = base.by_key(), side.by_key()
        count = 0
        for key, doc in new.items():
            if key in old:
                x, y = old[key].live(), doc.live()
                count += sum(change(x.get(i), y.get(i)) == "client" for i in {**x, **y})
        gone = [k for k in old if k not in new and k[0] not in MAIN_DOCS]
        if gone:
            used = "\n".join(r.payload for d in new.values() for r in d.live().values())
            count += sum(k[1] not in used for k in gone)
        if count:
            self.result.normalized.setdefault(rel, {})[who] = count

    def _pick_document(self, rel, key, base, ours, theirs):
        """整份取舍的文档（内嵌的符号、封装、器件等），返回 (文档, 是否待定删除)。"""
        if ours is None or theirs is None:
            kept = ours or theirs
            return kept, self._untouched(base, kept)    # 一边新增就保留；一边删除、另一边没动则待定
        if self._same_document(ours, theirs) or self._untouched(base, theirs):
            return ours, False
        if self._untouched(base, ours):
            return theirs, False
        titles = {r.fields.get("title") for d in (ours, theirs) for r in d.live().values() if r.type == "META"}
        self.conflict("library", rel, f"{key[0]} {'/'.join(sorted(map(str, titles)))}",
                      "两边改了同一个内嵌库文档，内容不同；库文档不做内部合并", record=key[1], choices=SIDES,
                      target=("document", rel, key),
                      evidence=[d and [(r.id, r.payload) for r in d.live().values()] for d in (base, ours, theirs)])
        return ours, False

    def merge_document(self, rel: str, base: Document, ours: Document, theirs: Document) -> Document:
        lb, lo, lt = base.live(), ours.live(), theirs.live()
        changed: dict[str, Record | None] = {}      # 结果与 ours 不同的记录，None 表示删除
        stats = self.result.stats.setdefault(rel, {"ours": 0, "theirs": 0, "both": 0, "字段级合并": 0})
        for rid in {**lo, **lt, **lb}:
            b, o, t = lb.get(rid), lo.get(rid), lt.get(rid)
            touched = change(b, o) == "user", change(b, t) == "user"
            if any(touched):
                who = "both" if all(touched) else OURS if touched[0] else THEIRS
                stats[who] += 1
                self.result.origin[rel, ours.key, rid] = who
            if same(o, t) or same(t, b):
                continue
            if same(o, b):
                changed[rid] = t
                continue
            changed[rid] = self._merge_record(rel, ours.key, b, o, t, (lo, lt, lb))
            stats["字段级合并"] += all(touched)
        self._fold_texts(rel, ours.key, lo)
        doc = Document(self._pick_head(base.head, ours.head, theirs.head), self._write(ours, theirs, changed))
        return self._sweep_nets(rel, doc, lo, lt) if doc.doc_type == "PCB" else doc

    def _fold_texts(self, rel: str, key: tuple, live: dict[str, Record]) -> None:
        """同一个器件被两边摆成不同的样子时，它的文字也各挪各的；这是一件事，只报器件那一处，裁决时文字跟着走。"""
        placed = {c.record for c in self.result.conflicts if c.target == ("pose", rel, key, (c.record,))}
        texts = {("field", rel, key, rid) for rid, r in live.items() if r.type == "ATTR" and r.fields.get("parentId") in placed}
        self.result.conflicts = [c for c in self.result.conflicts if not (c.target[:4] in texts and len(c.target[4]) == 1
                                                                          and TEXT_POSE.issuperset(c.target[4][0]))]

    @staticmethod
    def _pick_head(base: Record, ours: Record, theirs: Record) -> Record:
        if same(theirs, base) or same(ours, theirs):
            return ours
        if same(ours, base):
            return theirs
        return max((ours, theirs), key=lambda h: _number(h.body.get("updateTime")))

    def _merge_record(self, rel, key, b, o, t, lives):
        if (o or t).type == "POURED":
            return o if t is not None else None     # 填充是算出来的，之后由编辑器重铺，见 stale_pours
        name = label(o or t, *lives)
        whole = {"record": (o or t).id, "choices": SIDES, "target": ("records", ((rel, key, (o or t).id),))}
        if o is None or t is None:
            gone, kept, rec = ("ours", "theirs", t) if o is None else ("theirs", "ours", o)
            if b is not None and change(b, rec) != "user":
                return None         # 另一边只有保存时的舍入，按删除处理
            self.conflict("delete-modify", rel, name, f"{gone} 删除了它，{kept} 修改了它",
                          _short(b), _short(o), _short(t), **whole)
            return rec
        try:
            bodies = [r.body if r is not None else {} for r in (b, o, t)]
        except FormatError as exc:
            self.conflict("field", rel, name, f"两边都改了一条读不出内容的记录：{exc}", evidence=[o.payload, t.payload], **whole)
            return o
        if o.type != t.type or not all(isinstance(x, dict) for x in bodies):
            value, clash = pick(bodies[0], bodies[1], bodies[2])
            if clash or o.type != t.type:
                self.conflict("field", rel, name, "两边改成了不同的内容", _short(b), o.body, t.body, **whole)
            return o if value == o.body else t
        body, clashes = merge_body(*bodies, view=o.type in VIEW_TYPES, pose=o.type == "COMPONENT", empty=EMPTY_FIELDS.get(o.type) or {})
        if clashes and b is None:
            self.conflict("both-added", rel, name, "两边新增了标识相同、内容不同的记录：" + "、".join(path_name(c[0]) for c in clashes),
                          None, *({path_name(c[0]): c[n] for c in clashes} for n in (2, 3)), **whole)
        for path, *values in clashes if b is not None else ():
            bounds = path[0] == ("ruleContext",) and len(path[-1]) > 1
            pose = o.type == "COMPONENT" and POSE[0] in path[0]
            self.conflict("field", rel, name, "两边各改了一头，合起来下限会超过上限" if bounds else
                          "两边把它摆成了不同的样子：" + "；".join(f"{who} {_moved(path[0], values[0], v)}" for who, v in zip((OURS, THEIRS), values[1:]))
                          if pose else "两边改成了不同的值", *values, record=o.id, field=path_name(path),
                          choices=SIDES, target=("pose", rel, key, (o.id,)) if pose else ("field", rel, key, o.id, path))
        if body == o.body:
            return o
        if body == t.body:
            return t
        return o.replace(ticket=max(o.ticket or 0, t.ticket or 0), body=body)

    @staticmethod
    def _write(ours: Document, theirs: Document, changed: dict) -> list[Record]:
        """未变的行原样保留在原位；改动原地替换，新增追加到末尾。
        删除照删的那一边写：留了删除标记就换成标记，整行去掉了就整行去掉。标记不能自己补，
        编辑器给器件编号时把标记也数进去，多一条，后面的器件就和 PCB 里存的编号对不上。"""
        out, done = [], set()
        their = theirs.effective()
        for rec in ours.records:
            if rec.id is None or rec.id not in changed:
                out.append(rec)
            elif rec.id not in done:
                done.add(rec.id)
                new = changed[rec.id]
                if new is not None or rec.id in their:
                    out.append(new or their[rec.id])
        out += [r for i, r in their.items() if i in changed and i not in done and changed[i] is not None
                for r in [changed[i]]]
        return out

    def _note_origin(self, rel, base, side, who):
        """只有一边改过的文件直接采用；这里补记哪些记录变了，供后面的检查使用。"""
        old = base.by_key() if base else {}
        stats = self.result.stats.setdefault(rel, {"ours": 0, "theirs": 0, "both": 0, "字段级合并": 0})
        for key, doc in (side.by_key() if side else {}).items():
            if key[0] not in MAIN_DOCS:
                continue
            x, y = old[key].live() if key in old else {}, doc.live()
            for rid in {**x, **y}:
                if change(x.get(rid), y.get(rid)) == "user":
                    self.result.origin[rel, key, rid] = who
                    stats[who] += 1

    def check_unique_documents(self):
        """同一个图页出现在两个文件里：两边把同一页改成了不同的文件名。"""
        seen: dict[tuple, str] = {}
        for rel, src in self.result.project.sources.items():
            for doc in src.documents:
                if doc.doc_type in MAIN_DOCS:
                    if doc.key in seen:
                        self.conflict("file", rel, f"{doc.doc_type} {doc.uuid}",
                                      f"同一个文档同时出现在 {seen[doc.key]} 和 {rel}，两边对它的改名不一致")
                    seen[doc.key] = rel
        names: dict[str, str] = {}
        for rel in self.result.project.files():
            other = names.setdefault(unicodedata.normalize("NFC", rel).casefold(), rel)
            if other != rel and not any({rel, other} <= p.files().keys() for p in self.sides):
                self.conflict("file", rel, rel, f"和 {other} 只有大小写或字符编码的差别，在 macOS 和 Windows 上是同一个文件",
                              hint="让其中一边换个名字再合并")


def merge_projects(base: Project, ours: Project, theirs: Project) -> Result:
    return Merger(base, ours, theirs).run()
