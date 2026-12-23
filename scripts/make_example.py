#!/usr/bin/env python3
"""生成 examples/sensor-node 下的案例工程。

电路是为演示合并而编的，不对应任何真实产品；符号和封装由本脚本画出，不取自元件库。
PCB 的图层、规则等默认记录来自 default_pcb.epcb2，是编辑器新建空白 PCB 时写出的文件。
铺铜填充由编辑器计算，所以运行本脚本需要客户端。标识都由名字推导，重复运行结果相同。
"""
import hashlib
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eprj3_merge.observe import repour                                          # noqa: E402
from eprj3_merge.project import Index, Project                                  # noqa: E402
from eprj3_merge.records import Document, Record, SourceFile                    # noqa: E402

NAME = "sensor-node"
TIME = 1797840000000        # 固定时间戳，2026-12-20
GND, VIN, MID, LED, OUT = "GND", "VIN", "MID", "LED_A", "OUT"
# 位号: (种类, 值, 图页, 原理图坐标, 1 脚网络, 2 脚网络, PCB 坐标, 角度, 层)
PARTS = {
    "J1": ("HDR", "5V 输入", 1, (200, 600), VIN, GND, (150, 500), 0, 1),
    "C1": ("CAP", "10uF", 1, (400, 600), VIN, GND, (400, 700), 0, 1),
    "R1": ("RES", "10k", 1, (600, 600), VIN, MID, (600, 700), 0, 1),
    "R2": ("RES", "10k", 1, (800, 600), MID, GND, (600, 450), 0, 1),
    "R3": ("RES", "1k", 2, (200, 600), MID, LED, (850, 700), 0, 1),
    "D1": ("LED", "红色", 2, (400, 600), LED, GND, (1050, 700), 0, 1),
    "C2": ("CAP", "100nF", 2, (600, 600), MID, GND, (1050, 450), 90, 2),
    "R4": ("RES", "100", 2, (800, 600), VIN, OUT, (850, 300), 0, 1),
    "J2": ("HDR", "输出", 2, (1000, 600), OUT, GND, (1450, 500), 0, 1),
}
KINDS = {"HDR": ("J?", "HDR_1x2"), "CAP": ("C?", "SMD_2P"), "RES": ("R?", "SMD_2P"), "LED": ("D?", "SMD_2P")}
TRACKS = [      # (网络, 层, 折线)
    (VIN, 1, [(150, 550), (150, 700), (370, 700), (370, 760), (570, 760), (570, 700)]),
    (VIN, 1, [(150, 550), (250, 550), (250, 300), (820, 300)]),
    (MID, 1, [(630, 700), (820, 700)]),
    (MID, 1, [(630, 700), (630, 550), (570, 550), (570, 450)]),
    (MID, 2, [(730, 700), (730, 420), (1050, 420)]),
    (LED, 1, [(880, 700), (1020, 700)]),
    (OUT, 1, [(880, 300), (1350, 300), (1350, 550), (1450, 550)]),
    (GND, 1, [(430, 700), (430, 640)]),
    (GND, 1, [(630, 450), (630, 390)]),
    (GND, 1, [(1080, 700), (1080, 640)]),
]
VIAS = [(MID, 730, 700), (GND, 430, 640), (GND, 630, 390), (GND, 1080, 640)]
BOARD = (1600, 1000)


def hid(*names) -> str:
    """由名字推导的 16 位十六进制标识。"""
    return hashlib.sha256("/".join(map(str, names)).encode()).hexdigest()[:16]


class Doc:
    def __init__(self, kind: str, uuid: str):
        self.ticket = 1
        head = {"docType": kind, "client": hid("client"), "uuid": uuid, "updateTime": TIME, "version": str(TIME),
                "editVersion": "4.1.128", "user": {}}
        self.doc = Document(Record({"type": "DOCHEAD", "ticket": 1}, json.dumps(head, separators=(",", ":"))))

    def add(self, kind: str, rid: str, body: dict) -> str:
        self.ticket += 1
        self.doc.records.append(Record.new(kind, rid, self.ticket, body))
        return rid


SCH_TEXT = {"color": None, "fillColor": None, "fontFamily": None, "fontSize": None, "strikeout": False, "underline": False,
            "italic": False, "fontWeight": False}
SHAPE = {"strokeColor": None, "strokeStyle": None, "fillColor": None, "strokeWidth": None, "fillStyle": None}


def symbol(kind: str) -> Document:
    d = Doc("SYMBOL", hid("symbol", kind))
    part = f"{kind}.1"
    common = {"partId": part, "groupId": "", "locked": False, "yAxisDirection": "up"}
    d.add("META", "META", {"title": kind, "description": "案例自绘符号", "tags": [], "docType": 2, "source": ""})
    d.add("CANVAS", "CANVAS", {"originX": 0, "originY": 0, "yAxisDirection": "up"})
    d.add("PART", part, {"BBOX": [-10, -5, 10, 5], "title": part})

    def attr(n, parent, key, value, x=None, y=None):
        d.add("ATTR", f"e{n}", {**common, **SCH_TEXT, "zIndex": n, "parentId": parent, "key": key, "value": value,
                                "keyVisible": False, "valueVisible": False, "x": x, "y": y, "rotation": 0,
                                "align": "LEFT_BOTTOM", "version": "2.0"})
    attr(1, "", "Symbol", kind)
    attr(2, "", "Designator", KINDS[kind][0])
    d.add("RECT", "e3", {**common, **SHAPE, "zIndex": 3, "dotX1": -10, "dotY1": -5, "dotX2": 10, "dotY2": 5,
                         "radiusX": 0, "radiusY": 0, "rotation": 0})
    for n, (number, x, angle) in ((4, ("1", -20, 0)), (8, ("2", 20, 180))):
        d.add("PIN", f"e{n}", {**common, "zIndex": n, "display": True, "x": x, "y": 0, "length": 10, "rotation": angle,
                               "color": None, "pinShape": "NONE"})
        for k, (key, value) in enumerate((("Pin Name", number), ("Pin Number", number), ("Pin Type", "Undefined")), 1):
            attr(n + k, f"e{n}", key, value, x, 0)
    return d.doc


def footprint(name: str, defaults: list[Record]) -> Document:
    d = Doc("FOOTPRINT", hid("footprint", name))
    d.add("META", "META", {"title": name, "description": "案例自绘封装", "tags": [], "source": ""})
    for rec in defaults:
        if rec.type in ("LAYER", "ACTIVE_LAYER", "CANVAS"):
            d.add(rec.type, rec.id, rec.body)
    through = name == "HDR_1x2"
    pads = [("1", 0, 50), ("2", 0, -50)] if through else [("1", -30, 0), ("2", 30, 0)]
    for n, (number, x, y) in enumerate(pads, 1):
        d.add("PAD", f"e{n}", {
            "groupId": 0, "netName": "", "layerId": 12 if through else 1, "num": number, "centerX": x, "centerY": y,
            "padAngle": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40} if through else None,
            "defaultPad": {"padType": "ELLIPSE", "width": 62, "height": 62} if through
            else {"padType": "RECT", "width": 30, "height": 35, "radius": 0},
            "specialPad": [], "padOffsetX": 0, "padOffsetY": 0, "relativeAngle": 0, "plated": True, "padType": "NORMAL",
            "topSolderExpansion": None, "bottomSolderExpansion": None, "topPasteExpansion": None,
            "bottomPasteExpansion": None, "locked": False, "zIndex": n, "connectMode": None, "spokeSpace": None,
            "spokeWidth": None, "spokeAngle": None, "padLen": 0})
    for n, (key, value) in enumerate((("Footprint", name), ("Designator", "U?")), 3):
        d.add("ATTR", f"e{n}", {"groupId": 0, "parentId": "", "layerId": 3, "x": None, "y": None, "key": key,
                                "value": value, "keyVisible": False, "valueVisible": False, **PCB_TEXT, "angle": 0,
                                "mirror": False, "locked": False, "zIndex": n})
    return d.doc


PCB_TEXT = {"fontFamily": "default", "fontSize": 45, "strokeWidth": 6, "bold": False, "italic": False,
            "origin": "LEFT_BOTTOM", "reverse": False, "expansion": 0}


def device(kind: str) -> Document:
    d = Doc("DEVICE", hid("device", kind))
    fp = KINDS[kind][1]
    d.add("META", "META", {"title": kind, "tags": [], "source": "", "images": [], "attributes": {
        "Add into BOM": "yes", "Convert to PCB": "yes", "Symbol": hid("symbol", kind), "Footprint": hid("footprint", fp),
        "Designator": KINDS[kind][0], "Name": "={Value}", "Value": ""}})
    return d.doc


def libraries(kinds: list[str], defaults) -> list[Document]:
    kinds = sorted(set(kinds))
    return ([symbol(k) for k in kinds] + [footprint(f, defaults) for f in sorted({KINDS[k][1] for k in kinds})]
            + [device(k) for k in kinds])


def page(number: int, title: str, defaults) -> SourceFile:
    d = Doc("SCH_PAGE", hid("page", number))
    d.add("META", "META", {"title": title, "schematic": hid("schematic"), "source": "", "zIndex": number})
    d.add("CANVAS", "CANVAS", {"originX": 0, "originY": 0, "yAxisDirection": "up"})
    d.add("TEXT", hid("note", number), {**SCH_TEXT, "x": 150, "y": 760, "rotation": 0, "fontSize": 14, "align": "LEFT_BOTTOM",
                                        "value": "合并演示用的构造电路，不是真实产品", "zIndex": 1, "groupId": "",
                                        "locked": False, "yAxisDirection": "up"})
    z = 2
    for index, (name, (kind, value, on, (x, y), net1, net2, *_)) in enumerate(PARTS.items(), 1):
        if on != number:
            continue
        cid = d.add("COMPONENT", hid("sch", name), {
            "partId": f"{kind}.1", "x": x, "y": y, "rotation": 0, "isMirror": False, "zIndex": z, "yAxisDirection": "up",
            "groupId": "", "locked": False,
            "attrs": {"Footprints": "[]", "Devices": "[]", "DeviceName": None, "FootprintName": None, "pinClass": {},
                      "differentialPairClass": {}, "Symbols": "[]"}})
        attrs = [("Symbol", hid("symbol", kind), None), ("Device", hid("device", kind), None),
                 ("Footprint", hid("footprint", KINDS[kind][1]), None), ("Unique ID", f"gge{index}", None),
                 ("Add into BOM", "yes", None), ("Convert to PCB", "yes", None), ("Designator", name, (x - 10, y + 10)),
                 ("Name", value, (x - 10, y - 20))]
        for n, (key, text, at) in enumerate(attrs):
            z += 1
            d.add("ATTR", hid("sch", name, key), {
                **SCH_TEXT, "x": at and at[0], "y": at and at[1], "rotation": 0, "align": "LEFT_BOTTOM", "value": text,
                "keyVisible": False, "valueVisible": at is not None, "key": key, "parentId": cid, "zIndex": z,
                "locked": False, "groupId": "", "yAxisDirection": "up"})
        for pin, net, x1, x2 in (("1", net1, x - 60, x - 20), ("2", net2, x + 20, x + 60)):
            z += 1
            wire = d.add("WIRE", hid("wire", name, pin), {"zIndex": z, "groupId": "", "locked": False})
            d.add("LINE", hid("wire", name, pin, "line"), {**SHAPE, "startX": x1, "startY": y, "endX": x2, "endY": y,
                                                           "lineGroup": wire, "yAxisDirection": "up"})
            d.add("ATTR", hid("wire", name, pin, "net"), {
                **SCH_TEXT, "x": x1, "y": y, "rotation": 0, "align": "LEFT_BOTTOM", "value": net, "keyVisible": False,
                "valueVisible": True, "key": "NET", "parentId": wire, "zIndex": z, "locked": False, "groupId": "",
                "yAxisDirection": "up"})
    return SourceFile(libraries([p[0] for p in PARTS.values() if p[2] == number], defaults) + [d.doc])


def pcb(defaults) -> SourceFile:
    d = Doc("PCB", hid("pcb"))
    d.add("META", "META", {"title": "PCB1", "parent": "", "source": "", "board": hid("board"), "zIndex": None})
    for rec in defaults:
        if rec.type != "META":
            d.add(rec.type, rec.id, rec.body)
    common = {"partitionId": "", "groupId": 0}
    for net in ("", GND, VIN, MID, LED, OUT):
        d.add("NET", json.dumps(["NET", net], separators=(",", ":")), {
            "netType": None, "specialColor": None, "retLine": True, "differentialName": None, "isPositiveNet": False,
            "equalLengthGroupName": None})
    order = {1: 0, 2: 0}
    for index, (name, (kind, value, on, _, net1, net2, (x, y), angle, layer)) in enumerate(PARTS.items(), 1):
        order[on] += 1
        cid = hid("pcb", name)
        for number, net in (("1", net1), ("2", net2)):
            d.add("PAD_NET", json.dumps(["PAD_NET", cid, number, f"e{number}"], separators=(",", ":")), {
                "partitionId": "", "padNet": net, "padLen": None, "propagationDelay": None, "attrsMap": {}})
        d.add("COMPONENT", cid, {
            **common, "layerId": layer, "x": x, "y": y, "angle": angle, "locked": False, "zIndex": -1, "specialColor": None,
            "attrs": {"Name": value, "Unique ID": f"gge{index}", "Channel ID": f"${on}I{order[on]}",
                      "Reuse Block": "", "Group ID": "", "Add into BOM": "yes", "Convert to PCB": "yes"},
            "pinSwap": False, "pinSwapInfo": {}, "footprintPrimitives": True})
        for n, (key, text, show) in enumerate((("Footprint", hid("footprint", KINDS[kind][1]), False),
                                               ("Designator", name, True), ("Device", hid("device", kind), False)), 3):
            d.add("ATTR", f"{cid}e{n}", {
                "partitionId": "", "groupID": 0, "parentId": cid, "layerId": 3 if layer == 1 else 4,
                "x": x - 30 if show else None, "y": y + 40 if show else None, "key": key, "value": text,
                "keyVisible": False, "valueVisible": show, **PCB_TEXT, "angle": 0, "mirror": layer == 2, "locked": False,
                "zIndex": n, "specialColor": None})
    w, h = BOARD
    d.add("POLY", hid("outline"), {**common, "netName": "", "layerId": 11, "width": 10, "path": [0, 0, "L", 0, h, w, h, w, 0, 0, 0],
                                   "locked": False, "zIndex": -1, "specialColor": None, "polyType": "NORMAL"})
    for n, (net, layer, points) in enumerate(TRACKS):
        for k, (a, b) in enumerate(zip(points, points[1:])):
            d.add("LINE", hid("track", n, k), {**common, "netName": net, "layerId": layer, "startX": a[0], "startY": a[1],
                                               "endX": b[0], "endY": b[1], "width": 10, "locked": False, "zIndex": -1})
    for net, x, y in VIAS:
        d.add("VIA", hid("via", net, x, y), {
            **common, "netName": net, "ruleName": "", "centerX": x, "centerY": y, "holeDiameter": 12, "viaDiameter": 24,
            "viaType": "NORMAL", "topSolderExpansion": None, "bottomSolderExpansion": None, "locked": False,
            "unusedInnerLayers": [], "propagationDelay": 0})
    d.add("POUR", hid("pour"), {**common, "netName": GND, "layerId": 2, "width": 10, "name": "GND_BOT", "order": 0,
                                "path": [[25, 25, "L", 25, h - 25, w - 25, h - 25, w - 25, 25, 25, 25]],
                                "pourType": {"pourType": "SOLID", "fineness": 8}, "keepIsland": False, "locked": False,
                                "zIndex": -1})
    d.add("POURED", json.dumps(["POURED", hid("pour")], separators=(",", ":")), {"pourFill": []})
    return SourceFile(libraries([p[0] for p in PARTS.values()], defaults) + [d.doc])


def config() -> SourceFile:
    d = Doc("SCH", hid("schematic"))
    d.add("META", "META", {"title": "Schematic1", "source": "", "board": hid("board"), "zIndex": None})
    return SourceFile([d.doc])


def index() -> Index:
    stamp = {"source": "", "version": str(TIME), "updateTime": TIME}
    sch, board = hid("schematic"), hid("board")
    data = {
        "name": NAME, "owner_uuid": "", "creator_uuid": "", "created_at": "2026-12-20 00:00:00",
        "updated_at": "2026-12-20 00:00:00", "modifier_uuid": "", "content": "eprj3-merge 的构造案例，不是真实产品",
        "archive": False, "cbb_project": 0, "thumb": "", "ticket": 1, "g_ticket": 1, "boards": [],
        "block_symbol_attrs_groups": {}, "default_sheet": hid("page", 1), "branch_uuid": "", "pcb_count": 0, "format": "folder",
        "profile": {
            "boards": {board: {"uuid": board, "title": "Board1", "zIndex": 1}},
            "schematics": {sch: {"uuid": sch, "name": "Schematic1", "board": board, **stamp}},
            "sheets": {hid("page", n): {"uuid": hid("page", n), "title": title, "schematic_uuid": sch, "zIndex": n, **stamp}
                       for n, title in PAGES.items()},
            "pcbs": {hid("pcb"): {"uuid": hid("pcb"), "title": "PCB1", "board": board, "parent_uuid": "", **stamp}},
            "panels": {}, "blockSymbols": {}, "owner": {"uuid": ""}, "simSchematics": {}, "simulations": {}},
        "config": {"defaultSheet": hid("page", 1), "settings": {}}}
    return Index(json.dumps(data, ensure_ascii=False, indent=2).encode(), data)


PAGES = {1: "01_输入", 2: "02_指示与输出"}


def build() -> Project:
    defaults = SourceFile.parse((ROOT / "scripts/default_pcb.epcb2").read_bytes()).documents[0].records
    sources = {f"sch/Schematic1/{title}.esch2": page(n, title, defaults) for n, title in PAGES.items()}
    sources |= {"pcb/PCB1.epcb2": pcb(defaults), "sch/Schematic1/Schematic1.ecfg": config()}
    return Project(f"{NAME}.eprj3", index(), sources)


def main() -> None:
    project = build()
    repour(project, ["pcb/PCB1.epcb2"])
    out = ROOT / "examples" / NAME / "base"
    if out.exists():
        shutil.rmtree(out)
    project.save(out)
    print(out)


if __name__ == "__main__":
    main()
