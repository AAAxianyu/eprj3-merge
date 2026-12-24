#!/usr/bin/env python3
"""案例工程 sensor-node 上的并行改动用例。改动是脚本直接写进文件的，不是在编辑器里手工做的。

    python3 examples/cases.py                列出用例
    python3 examples/cases.py <用例> <目录>   把这个用例的 base / ours / theirs 三份工程写到目录里
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eprj3_merge.merge import MAIN_DOCS, attributes         # noqa: E402
from eprj3_merge.output import fix_console                  # noqa: E402
from eprj3_merge.project import Project                     # noqa: E402
from eprj3_merge.records import Document, Record, SourceFile    # noqa: E402

BASE = Path(__file__).resolve().parent / "sensor-node" / "base"
P1, P2 = "sch/Schematic1/01_输入.esch2", "sch/Schematic1/02_指示与输出.esch2"
PCB = "pcb/PCB1.epcb2"
TOP, BOTTOM = 1, 2


class Edit:
    """在一份工程副本上做改动。"""

    def __init__(self, who: str):
        self.who = who
        self.project = Project.load(BASE)

    def doc(self, rel: str):
        return next(d for d in self.project.sources[rel].documents if d.doc_type in MAIN_DOCS)

    def part(self, rel: str, name: str) -> Record:
        live = self.doc(rel).live()
        return next(live[owner] for owner, attrs in attributes(live).items()
                    if "Designator" in attrs and attrs["Designator"].fields["value"] == name)

    def attr(self, rel: str, name: str, key: str) -> Record:
        return attributes(self.doc(rel).live())[self.part(rel, name).id][key]

    def find(self, rel: str, kind: str, **fields) -> list[Record]:
        return [r for r in self.doc(rel).live().values()
                if r.type == kind and all(r.fields.get(k) == v for k, v in fields.items())]

    def set(self, rel: str, rec: Record, **fields) -> None:
        doc = self.doc(rel)
        doc.records[doc.records.index(rec)] = rec.replace(body={**rec.body, **fields})

    def delete(self, rel: str, *recs: Record) -> None:
        doc = self.doc(rel)
        for rec in recs:
            doc.records[doc.records.index(rec)] = rec.replace(body=None)

    def add(self, rel: str, kind: str, body: dict, rid: str | None = None) -> str:
        doc = self.doc(rel)
        rid = rid or hashlib.sha256(f"{self.who}/{rel}/{len(doc.records)}".encode()).hexdigest()[:16]
        doc.records.append(Record.new(kind, rid, doc.max_ticket() + 1, body))
        return rid

    # PCB

    def track(self, net: str, x1, y1, x2, y2, layer=TOP) -> None:
        self.add(PCB, "LINE", {"partitionId": "", "groupId": 0, "netName": net, "layerId": layer, "startX": x1, "startY": y1,
                               "endX": x2, "endY": y2, "width": 10, "locked": False, "zIndex": -1})

    def via(self, net: str, x, y) -> None:
        self.add(PCB, "VIA", {**self.find(PCB, "VIA")[0].body, "netName": net, "centerX": x, "centerY": y})

    def move(self, name: str, x, y, angle=0, layer=TOP) -> None:
        """把 PCB 上正放在顶层的器件挪到 (x, y)、转过 angle、放到 layer，文字跟着走。写法照编辑器保存的（docs/format-notes.md）。"""
        comp = self.part(PCB, name)
        turn, flip = math.radians(angle), -1 if layer == BOTTOM else 1
        for rec in attributes(self.doc(PCB).live())[comp.id].values():
            at = {}
            if rec.fields["x"] is not None:
                dx, dy = rec.fields["x"] - comp.fields["x"], (rec.fields["y"] - comp.fields["y"]) * flip
                at = {"x": round(x + dx * math.cos(turn) - dy * math.sin(turn), 4), "y": round(y + dx * math.sin(turn) + dy * math.cos(turn), 4)}
            facing = {"layerId": 4, "angle": (180 - angle) % 360} if layer == BOTTOM else {"angle": angle}
            self.set(PCB, rec, **at, **(facing if rec.fields["key"] != "Footprint" else {}))
        self.set(PCB, comp, x=x, y=y, angle=angle, layerId=layer)

    def delete_part(self, name: str) -> None:
        comp = self.part(PCB, name)
        self.delete(PCB, comp, *[r for r in self.doc(PCB).live().values() if r.fields.get("parentId") == comp.id
                                 or r.type == "PAD_NET" and json.loads(r.id)[1] == comp.id])

    def rename_net(self, old: str, new: str) -> None:
        net = self.find(PCB, "NET")[0]
        for rec in list(self.doc(PCB).live().values()):
            if rec.fields.get("netName") == old:
                self.set(PCB, rec, netName=new)
            elif rec.fields.get("padNet") == old:
                self.set(PCB, rec, padNet=new)
            elif rec.type == "NET" and json.loads(rec.id)[1] == old:
                self.delete(PCB, rec)
        self.add(PCB, "NET", net.body, json.dumps(["NET", new], separators=(",", ":")))

    def place_resistor(self, x: int, y: int, name="R5", uid="gge10", channel="$1I5", nets=("MID", "GND"),
                       value="10k") -> None:
        """照着 PCB 上的 R3 再放一个，相当于从原理图同步过来的新器件。"""
        live = self.doc(PCB).live()
        old = self.part(PCB, "R3")
        comp = self.add(PCB, "COMPONENT", {**old.body, "x": x, "y": y, "attrs": {
            **old.body["attrs"], "Name": value, "Unique ID": uid, "Channel ID": channel}})
        for key, rec in attributes(live)[old.id].items():
            at = {"x": x - 30, "y": y + 40} if key == "Designator" else {}
            self.add(PCB, "ATTR", {**rec.body, **at, "parentId": comp, "value": name if key == "Designator" else rec.body["value"]})
        for number, net in zip("12", nets):
            pad, = [r for r in live.values() if r.type == "PAD_NET" and json.loads(r.id)[1:3] == [old.id, number]]
            self.add(PCB, "PAD_NET", {**pad.body, "padNet": net},
                     json.dumps(["PAD_NET", comp, number, json.loads(pad.id)[3]], separators=(",", ":")))

    # 原理图

    def value(self, rel: str, name: str, text: str) -> None:
        self.set(rel, self.attr(rel, name, "Name"), value=text)

    def wire_of(self, rel: str, name: str, pin: int) -> Record:
        """某个器件引脚上那根导线的网络名属性。案例里 1 脚在左、2 脚在右，各接一根导线。"""
        comp = self.part(rel, name).fields
        x = comp["x"] + (-20 if pin == 1 else 20)
        end = "endX" if pin == 1 else "startX"
        line, = self.find(rel, "LINE", startY=comp["y"], **{end: x})
        return attributes(self.doc(rel).live())[line.fields["lineGroup"]]["NET"]

    def add_resistor(self, rel: str, x: int, y: int, name="R5", uid="gge10", nets=("MID", "GND")) -> None:
        """照着页上现有的电阻再放一个，两端各引一根带网络名的导线。"""
        live = self.doc(rel).live()
        old = self.part(rel, "R1" if rel == P1 else "R3")
        dx, dy = x - old.fields["x"], y - old.fields["y"]
        move = lambda body: {k: v + (dx if k.lower().endswith("x") else dy) if k in
                             ("x", "y", "startX", "startY", "endX", "endY") and v is not None else v for k, v in body.items()}
        comp = self.add(rel, "COMPONENT", move(old.body))
        for key, rec in attributes(live)[old.id].items():
            text = {"Designator": name, "Unique ID": uid}.get(key, rec.fields["value"])
            self.add(rel, "ATTR", {**move(rec.body), "parentId": comp, "value": text})
        for pin, net in enumerate(nets, 1):
            tag = self.wire_of(rel, "R1" if rel == P1 else "R3", pin)
            line, = [r for r in live.values() if r.fields.get("lineGroup") == tag.fields["parentId"]]
            wire = self.add(rel, "WIRE", live[tag.fields["parentId"]].body)
            self.add(rel, "LINE", {**move(line.body), "lineGroup": wire})
            self.add(rel, "ATTR", {**move(tag.body), "parentId": wire, "value": net})


    def add_page(self, title: str, name: str, uid: str) -> None:
        """新建一张图页，上面只有一个电阻和它的两根导线。照着第 1 页的 R1 做。"""
        new = lambda text: hashlib.sha256(f"{self.who}/{title}/{text}".encode()).hexdigest()[:16]
        rel = f"sch/Schematic1/{title}.esch2"
        page, source = self.doc(P1), self.project.sources[P1]
        uuid, sheets = new("page"), self.project.index.data["profile"]["sheets"]
        last = max(s["zIndex"] for s in sheets.values()) + 1
        keep = {self.part(P1, "R1").id, *(self.wire_of(P1, "R1", pin).fields["parentId"] for pin in (1, 2))}
        symbol = self.attr(P1, "R1", "Symbol").fields["value"]
        text = {"Designator": name, "Unique ID": uid}
        records = []
        for rec in page.live().values():
            owner = rec.fields.get("parentId") or rec.fields.get("lineGroup") or rec.id
            if owner in keep:
                body = {k: new(v) if k in ("parentId", "lineGroup") and v else v for k, v in rec.body.items()}
                body.update({"value": text[body["key"]]} if body.get("key") in text else {})
                records.append(Record.new(rec.type, new(rec.id), rec.ticket, body))
            elif rec.type not in ("COMPONENT", "ATTR", "WIRE", "LINE"):
                records.append(Record.new("META", rec.id, last, {**rec.body, "title": title, "zIndex": last})
                               if rec.type == "META" else rec)
        used = {w for r in records for w in re.findall(r"[0-9a-f]{16}", r.payload)} | {symbol}
        libraries = [d for d in source.documents if d is not page and d.uuid in used]
        head = page.head.replace(body={**page.head.body, "uuid": uuid})
        self.project.sources[rel] = SourceFile([*libraries, Document(head, records)])
        entry = {**sheets[page.uuid], "uuid": uuid, "title": title, "zIndex": last}
        data = copy.deepcopy(self.project.index.data)
        data["profile"]["sheets"][uuid] = entry
        self.project.index = self.project.index.with_data(data)


@dataclass
class Case:
    title: str
    ours: Callable[[Edit], None]
    theirs: Callable[[Edit], None]
    expect: str             # merged / conflict / rejected（合并得出来，但复验不通过）

    def build(self) -> tuple[Project, Project, Project]:
        out = [Project.load(BASE)]
        for who, change in (("ours", self.ours), ("theirs", self.theirs)):
            edit = Edit(who)
            change(edit)
            out.append(edit.project)
        return tuple(out)


def _two_values(e: Edit):
    e.value(P1, "R1", "12k")
    e.value(P1, "R2", "15k")


def _three_tracks(e: Edit):
    """VIN 到 R4 的走线整体右移 30 mil，三段一起改。"""
    a, = e.find(PCB, "LINE", startX=150, startY=550, endX=250, endY=550)
    b, = e.find(PCB, "LINE", startX=250, startY=550, endX=250, endY=300)
    c, = e.find(PCB, "LINE", startX=250, startY=300, endX=820, endY=300)
    e.set(PCB, a, endX=280)
    e.set(PCB, b, startX=280, endX=280)
    e.set(PCB, c, startX=280)


def _slanted(e: Edit):
    down, = e.find(PCB, "LINE", startX=250, startY=550, endX=250, endY=300)
    right, = e.find(PCB, "LINE", startX=250, startY=300, endX=820, endY=300)
    e.set(PCB, down, endY=480)
    e.set(PCB, right, startY=480)


def _ground_pair(x: int):
    def change(e: Edit):
        e.via("GND", x, 850)
        e.track("GND", x, 850, x + 100, 850)
        e.via("GND", x + 100, 850)
    return change


def _rename_in_schematic(old: str, new: str):
    def change(e: Edit):
        for rel in (P1, P2):
            for tag in e.find(rel, "ATTR", key="NET", value=old):
                e.set(rel, tag, value=new)
    return change


def _rename_everywhere(old: str, new: str):
    def change(e: Edit):
        _rename_in_schematic(old, new)(e)
        e.rename_net(old, new)
    return change


def _move_two_pins(e: Edit):
    for name in ("C1", "R1"):
        e.set(P1, e.wire_of(P1, name, 1), value="VIN_SW")


def _rewire(net: str, dy: int):
    """把 R4 的 1 脚上的导线删掉，另画一根接到 net。"""
    def change(e: Edit):
        tag = e.wire_of(P2, "R4", 1)
        live = e.doc(P2).live()
        old = live[tag.fields["parentId"]]
        line, = [r for r in live.values() if r.fields.get("lineGroup") == old.id]
        e.delete(P2, old, line, tag)
        wire = e.add(P2, "WIRE", old.body)
        e.add(P2, "LINE", {**line.body, "lineGroup": wire, "startX": 780, "startY": 600 + dy, "endX": 780, "endY": 600})
        e.add(P2, "ATTR", {**tag.body, "parentId": wire, "value": net, "x": 780, "y": 600 + dy})
    return change


def _onto_led_wire(e: Edit):
    """第 2 页上把 R4 挪到 R3 右边，1 脚正好接上 LED_A 那根导线的末端；2 脚先空着。"""
    part = e.part(P2, "R4")
    dx = 280 - part.fields["x"]
    for rec in attributes(e.doc(P2).live())[part.id].values():
        if rec.fields.get("x") is not None:
            e.set(P2, rec, x=rec.fields["x"] + dx)
    e.set(P2, part, x=280)


def _same_id(y: int):
    def change(e: Edit):
        e.add(PCB, "LINE", {**e.find(PCB, "LINE", netName="OUT")[0].body, "netName": "GND", "startX": 100, "startY": y,
                            "endX": 200, "endY": y}, rid="0123456789abcdef")
    return change


def _track_rule(**limits):
    """改正在生效的那条导线规则。"""
    def change(e: Edit):
        rule, = [r for r in e.find(PCB, "RULE", ruleState="DEFAULT") if json.loads(r.id)[1] == "TRACK"]
        context = copy.deepcopy(rule.body["ruleContext"])
        context["track"]["content"][0].update(limits)
        e.set(PCB, rule, ruleContext=context)
    return change


def _default_rule(name: str):
    """把另一条导线规则设成默认；没有这条规则就照着现在的默认规则新建。"""
    def change(e: Edit):
        old, = [r for r in e.find(PCB, "RULE", ruleState="DEFAULT") if json.loads(r.id)[1] == "TRACK"]
        rid = json.dumps(["RULE", "TRACK", name], ensure_ascii=False, separators=(",", ":"))
        new = e.doc(PCB).live().get(rid)
        e.set(PCB, old, ruleState="NORMAL")
        if new:
            e.set(PCB, new, ruleState="DEFAULT")
        else:
            e.add(PCB, "RULE", {**old.body, "ruleState": "DEFAULT"}, rid)
    return change


def _drop_rule(e: Edit):
    e.delete(PCB, next(r for r in e.find(PCB, "RULE") if json.loads(r.id)[1:] == ["TRACK", "copperThickness2oz"]))


def _choose_rule(e: Edit):
    e.add(PCB, "RULE_SELECTOR", {"ruleOrder": 1, "ruleKeyValue": {"TRACK": "copperThickness2oz"}, "copperValue": {}, "innerPlaneValue": {}},
          '["RULE_SELECTOR",["NET","VIN"]]')


def _hide_value(e: Edit):
    e.set(P1, e.attr(P1, "J1", "Name"), valueVisible=False)


def _beside(name: str, x: int):
    """把 R3 或 D1 挪到 y=600，两侧的走线改过去。"""
    def change(e: Edit):
        e.move(name, x, 600)
        led, = e.find(PCB, "LINE", netName="LED_A")
        if name == "R3":
            e.track("MID", 820, 700, x - 30, 600)
            e.set(PCB, led, startX=x + 30, startY=600)
        else:
            e.set(PCB, led, endX=x - 30, endY=600)
            e.set(PCB, e.find(PCB, "LINE", startX=1080, startY=700)[0], startX=x + 30, startY=600)
    return change


def _turn_r4(e: Edit):
    e.move("R4", 850, 300, angle=90)
    e.track("VIN", 820, 300, 850, 270)
    e.track("OUT", 880, 300, 850, 330)


def _flip_r4(e: Edit):
    e.move("R4", 850, 300, layer=BOTTOM)
    for net, x, pad in (("VIN", 780, 820), ("OUT", 920, 880)):
        e.via(net, x, 300)
        e.track(net, x, 300, pad, 300, BOTTOM)


def _lower_r4(e: Edit):
    e.move("R4", 850, 200)
    e.track("VIN", 820, 300, 820, 200)
    e.track("OUT", 880, 300, 880, 200)


def _swap_footprint(e: Edit):
    """R3 换成直插的封装（案例里只有排针那一种），原理图和 PCB 都改，走线接到新的焊盘上。"""
    footprint = e.attr(PCB, "J1", "Footprint").fields["value"]
    for rel in (P2, PCB):
        e.set(rel, e.attr(rel, "R3", "Footprint"), value=footprint)
    part = e.part(P2, "R3")         # 图页上的器件留着空的 FootprintName 时，编辑器不认写明的封装
    e.set(P2, part, attrs={k: v for k, v in part.fields["attrs"].items() if k != "FootprintName"})
    e.track("MID", 820, 700, 850, 750)
    e.track("LED_A", 880, 700, 850, 650)


def _lower_r3(e: Edit):
    e.move("R3", 850, 600)
    e.track("MID", 820, 700, 820, 600)
    e.track("LED_A", 880, 700, 880, 600)


def _flip_r2(e: Edit):
    """R2 翻到底层。MID 从原来的走线上打过孔下去；GND 那一脚由底层铺铜接上。"""
    e.move("R2", 600, 450, layer=BOTTOM)
    e.via("MID", 570, 510)
    e.track("MID", 570, 510, 570, 450, BOTTOM)


def _lower_pour_edge(e: Edit):
    """底层铺铜的上边从 975 收到 800。"""
    pour, = e.find(PCB, "POUR")
    text = json.dumps(pour.fields["path"])
    e.set(PCB, pour, path=json.loads(text.replace("975", "800")))


CASES = {
    "separate": Case("甲改原理图里两个电阻的阻值，乙调整 PCB 上三段走线", _two_values, _three_tracks, "merged"),
    "both-add": Case("甲在板左侧加一组走线和过孔，乙在右侧加一组", _ground_pair(100), _ground_pair(1400), "merged"),
    "same-field": Case("同一个电阻，甲改成 10k，乙改成 4.7k",
                       lambda e: e.value(P2, "R3", "10k"), lambda e: e.value(P2, "R3", "4.7k"), "conflict"),
    "same-part": Case("同一个器件，甲改值的文字、乙改值是否显示",
                      lambda e: e.value(P1, "J1", "USB 5V"), _hide_value, "merged"),
    "deleted-pad": Case("甲删掉 R2，乙往 R2 的 1 脚加了一段走线",
                        lambda e: e.delete_part("R2"), lambda e: e.track("MID", 570, 450, 570, 350), "conflict"),
    "renamed-net": Case("甲在 PCB 上把 MID 改名为 SENSE，乙在 MID 上加了一段走线",
                        lambda e: e.rename_net("MID", "SENSE"), lambda e: e.track("MID", 730, 700, 730, 800), "conflict"),
    "crossing": Case("甲把一段 GND 走线加长，乙把一段 VIN 走线改成斜的，两段在同一层交叉",
                     lambda e: e.set(PCB, e.find(PCB, "LINE", startX=630, startY=450)[0], endY=330), _slanted, "conflict"),
    "too-close": Case("甲从过孔引出一段 GND 走线，乙引出一段 OUT 走线，两段平行，间距只有 3 mil",
                      lambda e: e.track("GND", 1080, 640, 1250, 640),
                      lambda e: (e.track("OUT", 1350, 550, 1350, 627), e.track("OUT", 1350, 627, 1200, 627)), "rejected"),
    "same-designator": Case("甲在第 1 页、乙在第 2 页各放一个电阻，都得到 R5",
                            lambda e: e.add_resistor(P1, 600, 450), lambda e: e.add_resistor(P2, 600, 450), "conflict"),
    "same-designator-pcb": Case("同上，但两边都已经把新电阻同步到了 PCB",
                                lambda e: (e.add_resistor(P1, 600, 450), e.place_resistor(350, 850)),
                                lambda e: (e.add_resistor(P2, 600, 450), e.place_resistor(1250, 850, channel="$2I6", value="1k")), "conflict"),
    "same-page-pcb": Case("两边在同一张图页各放一个电阻，都叫 R5，都已同步到 PCB",
                          lambda e: (e.add_resistor(P1, 600, 450), e.place_resistor(350, 850)),
                          lambda e: (e.add_resistor(P1, 600, 300), e.place_resistor(1250, 850)), "conflict"),
    "new-pages": Case("两边各新建一张图页、放一个电阻，都已同步到 PCB",
                      lambda e: (e.add_page("03_甲", "R5", "gge10"), e.place_resistor(350, 850, channel="$3I1", nets=("VIN", "MID"))),
                      lambda e: (e.add_page("04_乙", "R6", "gge11"),
                                 e.place_resistor(1250, 850, "R6", "gge11", "$3I1", ("VIN", "MID"))), "merged"),
    "renamed-label": Case("甲在原理图上把 MID 改名为 SENSE，乙把 R4 的 1 脚从 VIN 改接到 MID",
                          _rename_in_schematic("MID", "SENSE"), lambda e: e.set(P2, e.wire_of(P2, "R4", 1), value="MID"), "conflict"),
    "pin-two-nets": Case("R4 的 1 脚，甲把那根导线的网络改成 MID，乙改成 LED_A",
                         lambda e: e.set(P2, e.wire_of(P2, "R4", 1), value="MID"),
                         lambda e: e.set(P2, e.wire_of(P2, "R4", 1), value="LED_A"), "conflict"),
    "pin-two-wires": Case("R4 的 1 脚，甲重画一根导线接到 MID，乙重画一根接到 LED_A",
                          _rewire("MID", 40), _rewire("LED_A", -40), "rejected"),
    "pin-moved": Case("R4 的 1 脚，甲把那根导线的网络改成 MID，乙把 R4 挪到 LED_A 的导线末端上",
                      lambda e: e.set(P2, e.wire_of(P2, "R4", 1), value="MID"), _onto_led_wire, "rejected"),
    "same-id": Case("两边各加一段走线，记录标识相同、位置不同", _same_id(850), _same_id(900), "conflict"),
    "same-new-net": Case("甲把 C1 的 1 脚接到新网络 SCL，乙把 R4 的 1 脚也接到新网络 SCL",
                         lambda e: e.set(P1, e.wire_of(P1, "C1", 1), value="SCL"),
                         lambda e: e.set(P2, e.wire_of(P2, "R4", 1), value="SCL"), "merged"),
    "joined-nets": Case("甲在原理图上把 MID 改名为 SENSE，乙把 OUT 也改名为 SENSE",
                        _rename_in_schematic("MID", "SENSE"), _rename_in_schematic("OUT", "SENSE"), "conflict"),
    "joined-nets-pcb": Case("同上，但两边都已经同步到了 PCB",
                            _rename_everywhere("MID", "SENSE"), _rename_everywhere("OUT", "SENSE"), "conflict"),
    "split-net": Case("甲把 VIN 上的 C1、R1 挪到新网络 VIN_SW，J1、R4 留下；乙把 R2 的 1 脚改接到 VIN",
                      _move_two_pins, lambda e: e.set(P1, e.wire_of(P1, "R2", 1), value="VIN"), "rejected"),
    "stacked-parts": Case("甲把 R3、乙把 D1 各挪到空处并改好走线，两个器件的焊盘落在同一个位置，网络也相同",
                          _beside("R3", 950), _beside("D1", 1010), "conflict"),
    "moved-rotated": Case("同一个电阻，甲转 90 度，乙挪走，各自接好走线", _turn_r4, _lower_r4, "conflict"),
    "moved-flipped": Case("同一个电阻，甲翻到底层，乙在顶层挪走，各自接好走线", _flip_r4, _lower_r4, "conflict"),
    "flipped-away": Case("甲把 R2 翻到底层，乙在顶层 R2 原来的位置放一个新电阻，原理图也加上", _flip_r2,
                         lambda e: (e.add_resistor(P1, 600, 450), e.place_resistor(600, 450)), "merged"),
    "swapped-footprint": Case("同一个电阻，甲换成直插封装，乙挪走，各自接好走线", _swap_footprint, _lower_r3, "rejected"),
    "removed-label": Case("甲在原理图上去掉 MID 的全部网络名，乙新放一个电阻接到 MID",
                          _rename_in_schematic("MID", ""), lambda e: e.add_resistor(P1, 600, 450), "conflict"),
    "pour-edge": Case("甲把底层铺铜的上边收到 y=800，乙在被让出来的地方加了一组 GND 过孔", _lower_pour_edge, _ground_pair(100), "rejected"),
    "pour-and-via": Case("甲把底层铺铜的上边收到 y=800，乙在铺铜中间加了一个 MID 过孔", _lower_pour_edge,
                         lambda e: (e.track("MID", 630, 600, 690, 600), e.via("MID", 690, 600)), "merged"),
    "deleted-widened": Case("甲删掉 R2，乙把原来接在 R2 上的走线加宽",
                            lambda e: e.delete_part("R2"),
                            lambda e: e.set(PCB, e.find(PCB, "LINE", endX=570, endY=450)[0], width=15), "merged"),
    "rule-limits": Case("同一条导线规则，甲把最小线宽改成 6，乙把最大线宽改成 60", _track_rule(stroMin=6), _track_rule(stroMax=60), "merged"),
    "rule-crossed": Case("同一条导线规则，甲把最小和默认线宽改成 20，乙把最大线宽改成 15",
                         _track_rule(stroMin=20, stroDef=20), _track_rule(stroMax=15), "conflict"),
    "two-defaults": Case("导线规则，甲把 2oz 那条设成默认，乙新建一条并设成默认", _default_rule("copperThickness2oz"), _default_rule("wide"), "conflict"),
    "dropped-rule": Case("甲删掉导线规则 copperThickness2oz，乙让网络 VIN 选用它", _drop_rule, _choose_rule, "conflict"),
    "same-track": Case("两边各加了一段完全相同的走线", lambda e: e.track("GND", 100, 850, 200, 850), lambda e: e.track("GND", 200, 850, 100, 850), "merged"),
    "delete-modify": Case("甲删掉一段走线，乙改了它的线宽",
                          lambda e: e.delete(PCB, e.find(PCB, "LINE", netName="LED_A")[0]),
                          lambda e: e.set(PCB, e.find(PCB, "LINE", netName="LED_A")[0], width=15), "conflict"),
}


def main() -> int:
    fix_console()
    if len(sys.argv) != 3 or sys.argv[1] not in CASES:
        print("用法：python3 examples/cases.py <用例> <目录>\n")
        for name, case in CASES.items():
            print(f"  {name:16} {case.title}")
        return 0 if len(sys.argv) == 1 else 2
    root = Path(sys.argv[2])
    used = [root / name for name in ("base", "ours", "theirs") if (root / name).exists()]
    if used or root.is_file():
        print(f"{'、'.join(map(str, used)) or root} 已经存在，没有写出任何文件。换一个目录，或者先把它删掉再运行。", file=sys.stderr)
        return 2
    for name, project in zip(("base", "ours", "theirs"), CASES[sys.argv[1]].build()):
        project.save(root / name)
        print(root / name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
