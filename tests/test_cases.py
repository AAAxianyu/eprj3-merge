"""案例工程上的并行改动用例：离线部分。需要编辑器的部分在 tests/editor/。"""
import contextlib
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, CommandCase, cases, follow_the_hint, killed_while_writing, only_on, snapshot, tags          # noqa: E402
from eprj3_merge import cli, eda                                # noqa: E402
from eprj3_merge.merge import attributes, merge_projects        # noqa: E402
from eprj3_merge.observe import STAMPS, Observation, _name_by_record, _rewrites, _without_id   # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.resolve import settle                          # noqa: E402
from eprj3_merge.semantics import channels, check, footprints_in_one_place, parts        # noqa: E402
from eprj3_merge.verify import _designators, _locate, check_drc, check_footprints, check_sync, check_untouched, not_opened, verify     # noqa: E402


def merge(name, **options):
    copies = cases.CASES[name].build()
    return check(merge_projects(*copies), *copies, **options)


class Offline(unittest.TestCase):
    def test_outcomes(self):
        for name, case in cases.CASES.items():
            with self.subTest(name):
                self.assertEqual(bool(merge(name).conflicts), case.expect == "conflict")

    def test_separate_changes_keep_both(self):
        project = merge("separate").project
        parts = tags(project, cases.P1)
        self.assertEqual([parts[n]["Name"].fields["value"] for n in ("R1", "R2")], ["12k", "15k"])
        self.assertEqual(project.sources[cases.PCB].dump(), cases.CASES["separate"].build()[2].sources[cases.PCB].dump())

    def test_both_add_keeps_every_new_primitive(self):
        base, ours, theirs = cases.CASES["both-add"].build()
        count = lambda p: len(p.sources[cases.PCB].documents[-1].live())
        self.assertEqual(count(merge("both-add").project) - count(base), count(ours) + count(theirs) - 2 * count(base))

    def test_same_field_names_the_part_the_field_and_both_values(self):
        c, = merge("same-field").conflicts
        self.assertEqual((c.what, c.field, c.base, c.ours, c.theirs), ("R3 的 Name", "value", "1k", "10k", "4.7k"))

    def test_deleted_pad(self):
        c, = merge("deleted-pad").conflicts
        self.assertEqual((c.kind, c.what, c.field), ("reference", "器件 R2", "pad"))

    def test_renamed_net_says_the_new_name(self):
        c, = merge("renamed-net").conflicts
        self.assertEqual((c.kind, c.what, c.field), ("reference", "网络 MID", "net"))
        self.assertIn("SENSE", c.hint)

    def test_same_designator_and_renumber(self):
        c, = merge("same-designator").conflicts
        self.assertEqual((c.kind, c.what), ("designator", "位号 R5"))
        result = merge("same-designator", renumber=True)
        self.assertEqual(result.conflicts, [])
        self.assertEqual({(r["kind"], r["from"], r["to"]) for r in result.renames}, {("唯一 ID", "gge10", "gge11"), ("位号", "R5", "R6")})
        ours, theirs = tags(result.project, cases.P1), tags(result.project, cases.P2)
        self.assertEqual(ours["R5"]["Unique ID"].fields["value"], "gge10")
        self.assertEqual(theirs["R6"]["Unique ID"].fields["value"], "gge11")

    def test_renumber_keeps_schematic_and_pcb_in_step(self):
        project = merge("same-designator-pcb", renumber=True).project
        uid = lambda name: project.sources[cases.PCB].documents[-1].live()[
            tags(project, cases.PCB)[name]["Designator"].fields["parentId"]].fields["attrs"]["Unique ID"]
        self.assertEqual((uid("R5"), uid("R6")), ("gge10", "gge11"))
        self.assertEqual(tags(project, cases.P1)["R5"]["Unique ID"].fields["value"], "gge10")
        self.assertEqual(tags(project, cases.P2)["R6"]["Unique ID"].fields["value"], "gge11")


class SemanticConflicts(unittest.TestCase):
    """docs/semantic-conflicts.md 里的各类：在合并阶段拦下的在这里查，留给复验的在 tests/editor/ 里查。"""

    MERGE_STAGE = {
        "same-field": ("field", "R3 的 Name", "value"),
        "delete-modify": ("delete-modify", "走线 LED_A 层1 (880,700)-(1020,700)", None),
        "deleted-pad": ("reference", "器件 R2", "pad"),
        "same-designator": ("designator", "位号 R5", None),
        "same-designator-pcb": ("designator", "位号 R5", None),
        "same-page-pcb": ("designator", "位号 R5", None),
        "pin-two-nets": ("field", "导线 (740,600)-(780,600) 的网络名", "value"),
        "renamed-net": ("reference", "网络 MID", "net"),
        "renamed-label": ("reference", "网络 MID", "net"),
        "joined-nets": ("net-join", "网络 SENSE", "net"),
        "joined-nets-pcb": ("net-join", "网络 SENSE", "net"),
        "stacked-parts": ("placement", "器件 R3 和 D1", None),
        "moved-rotated": ("field", "器件 R4", "x,y,angle,layerId"),
        "moved-flipped": ("field", "器件 R4", "x,y,angle,layerId"),
        "removed-label": ("reference", "网络 MID", "net"),
        "two-defaults": ("rule-default", "设计规则 TRACK 的默认规则", None),
        "dropped-rule": ("reference", "设计规则 TRACK copperThickness2oz", "rule:TRACK"),
        "same-id": ("both-added", "走线 GND 层1 (100,850)-(200,850)", None),
        "crossing": ("overlap", "顶层 (630, 360)", None),
    }

    def test_stopped_while_merging(self):
        for name, expected in self.MERGE_STAGE.items():
            with self.subTest(name):
                first = merge(name).conflicts[0]
                self.assertEqual((first.kind, first.what, first.field), expected)
        self.assertEqual({*self.MERGE_STAGE, "rule-crossed"}, {n for n, c in cases.CASES.items() if c.expect == "conflict"})

    def rename(self, count=None, start="VIN", new="VIN_SW"):
        """甲在第 1 页上把 start 的若干个标签改名，乙在同一页上把 R2 的 1 脚从 MID 改接到 start。"""
        base, ours, theirs = (cases.Edit(n) for n in ("base", "ours", "theirs"))
        tags = ours.find(cases.P1, "ATTR", key="NET", value=start)
        self.assertGreaterEqual(len(tags), 2)
        for tag in tags[:count]:
            ours.set(cases.P1, tag, value=new)
        theirs.set(cases.P1, theirs.wire_of(cases.P1, "R2", 1), value=start)
        projects = [e.project for e in (base, ours, theirs)]
        return check(merge_projects(*projects), *projects)

    def test_renamed_on_one_page_only(self):
        """阶段 0 的真实工程用例 s3：第 1 页全部改名，第 2 页还叫旧名字，另一边在第 1 页上接到旧名字。"""
        c, = self.rename().conflicts
        self.assertEqual((c.kind, c.what, c.data["new_net"], c.data["listed"]), ("net-split", "网络 VIN", "VIN_SW", "labels"))
        self.assertEqual((len(c.data["moved"]), len(c.data["attached"])), (3, 1))

    def test_moving_one_label_away_is_not_a_rename(self):
        self.assertEqual(self.rename(1).conflicts, [])

    def test_left_to_the_editor(self):
        self.assertEqual({n for n, c in cases.CASES.items() if c.expect == "rejected"}, {"pin-two-wires", "too-close", "split-net", "swapped-footprint", "pour-edge", "pin-moved"})

    def test_same_new_net_asks_for_confirmation(self):
        result = merge("same-new-net")
        self.assertEqual(result.conflicts, [])
        item, = result.confirm
        self.assertEqual((item.kind, item.data["net"], item.where), ("same-new-net", "SCL", "原理图"))

    def test_same_new_net_is_a_conflict_when_strict(self):
        result = merge("same-new-net", strict=True)
        c, = result.conflicts
        self.assertEqual((c.kind, c.what, result.confirm), ("same-new-net", "网络 SCL", []))

    def test_two_existing_nets_given_the_same_new_name(self):
        """基线里的 MID 和 OUT 互不相干，两边各把一个改名为 SENSE：按名字一连就并成了一个网络，不能只提示。"""
        c, = merge("joined-nets").conflicts
        self.assertEqual((c.where, c.data["old_nets"], c.choices), ("原理图", ["MID", "OUT"], ("accept",)))
        self.assertIn("ours 把 MID 整个改了名；theirs 把 OUT 整个改了名", c.detail)
        self.assertEqual([c.where for c in merge("joined-nets-pcb").conflicts], ["PCB", "原理图"])

    def join(self, ours, theirs):
        """ours、theirs 是要改名的 [(图页, 器件, 引脚)]，都改成 SENSE。返回 (冲突, 需要确认)。"""
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        for edit, pins in zip(edits[1:], (ours, theirs)):
            for rel, part, pin in pins:
                edit.set(rel, edit.wire_of(rel, part, pin), value="SENSE")
        projects = [e.project for e in edits]
        result = check(merge_projects(*projects), *projects)
        return [c.kind for c in result.conflicts], [c.kind for c in result.confirm]

    def test_which_pins_count_as_two_existing_nets(self):
        r1, r4 = (cases.P1, "R1", 2), (cases.P2, "R4", 2)       # 分别在 MID、OUT 上
        self.assertEqual(self.join([r1], [r4]), (["net-join"], []))
        self.assertEqual(self.join([r1, r4], [r1]), ([], []))                                   # ours 自己就把两个网络连上了
        self.assertEqual(self.join([r1, r4], [(cases.P1, "R1", 1)]), (["net-join"], []))        # 第三个网络 VIN 是合并才连上的
        self.assertEqual(self.join([(cases.P1, "R1", 1)], [(cases.P2, "R4", 1)]), ([], ["same-new-net"]))   # 原来就都在 VIN 上

    def test_attribute_change_on_a_track_of_a_deleted_part_is_allowed(self):
        result = merge("deleted-widened")
        self.assertEqual(result.conflicts, [])
        note, = result.notes
        self.assertIn("R2", note)
        self.assertIn("悬空", note)


class DesignRules(unittest.TestCase):
    """两边各改一处规则，合起来规则之间对不上。DRC 查不出来，因为它就是按这些规则查的。"""

    def merge(self, *changes):
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        for e, change in zip(edits[1:], changes):
            change(e)
        projects = [e.project for e in edits]
        return projects, settle(*projects)[0]

    def defaults(self, project):
        return [json.loads(r.id)[2] for r in project.sources[cases.PCB].documents[-1].live().values()
                if r.type == "RULE" and r.fields["ruleState"] == "DEFAULT" and json.loads(r.id)[1] == "TRACK"]

    def test_decision_picks_the_default_and_keeps_both_rules(self):
        copies = cases.CASES["two-defaults"].build()
        c, = settle(*copies)[0].conflicts
        for take, name in (("ours", "copperThickness2oz"), ("theirs", "wide"), ("base", "copperThickness1oz")):
            with self.subTest(take):
                result = settle(*copies, {c.id: take})[0]
                self.assertEqual((result.conflicts, self.defaults(result.project)), ([], [name]))
                self.assertIn('["RULE","TRACK","wide"]', result.project.sources[cases.PCB].documents[-1].live())

    def test_one_side_or_the_same_choice(self):
        pick = cases._default_rule("copperThickness2oz")
        for theirs in (lambda e: None, pick):
            result = self.merge(pick, theirs)[1]
            self.assertEqual((result.conflicts, self.defaults(result.project)), ([], ["copperThickness2oz"]))

    def test_two_defaults_already_in_one_copy(self):
        def both(e):
            e.set(cases.PCB, next(r for r in e.find(cases.PCB, "RULE") if json.loads(r.id)[1:] == ["TRACK", "copperThickness2oz"]), ruleState="DEFAULT")
        self.assertEqual(self.merge(both, lambda e: e.via("GND", 300, 850))[1].conflicts, [])

    def test_dropped_rule_can_only_be_resolved_by_giving_up_the_choice(self):
        copies = cases.CASES["dropped-rule"].build()
        c, = settle(*copies)[0].conflicts
        self.assertEqual(c.choices, ("ours",))
        self.assertIn("theirs 的改动", c.detail)
        result = settle(*copies, {c.id: "ours"})[0]
        self.assertEqual(result.conflicts, [])
        self.assertFalse([r for r in result.project.sources[cases.PCB].documents[-1].live().values() if r.type == "RULE_SELECTOR"])

    def test_selector_that_never_resolved_is_left_alone(self):
        """公开工程里就有：长度公差的选择器写着 ["default", null]，工程里没有叫 default 的规则。"""
        old = lambda e: e.add(cases.PCB, "RULE_SELECTOR", {"ruleOrder": 1, "ruleKeyValue": {"NET_LENGTH_TOLERANCE": ["default", None]},
                                                           "copperValue": {}, "innerPlaneValue": {}}, '["RULE_SELECTOR",["NET",""]]')
        self.assertEqual(self.merge(old, cases._drop_rule)[1].conflicts, [])


class SameAdditions(unittest.TestCase):
    def notes(self, ours, theirs):
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        ours(edits[1]), theirs(edits[2])
        projects = [e.project for e in edits]
        result = check(merge_projects(*projects), *projects)
        self.assertEqual(result.conflicts, [])
        return [n for n in result.notes if "完全相同" in n]

    def test_identical_tracks_are_mentioned(self):
        """方向相反也算同一段；差一点就不是。"""
        note, = merge("same-track").notes
        self.assertIn("走线 GND 层1", note)
        track = lambda *ends: lambda e: e.track("GND", *ends)
        self.assertEqual(self.notes(track(100, 850, 200, 850), track(100, 850, 210, 850)), [])
        self.assertEqual(self.notes(lambda e: (e.track("GND", 100, 850, 200, 850), e.track("GND", 100, 850, 200, 850)), track(100, 900, 200, 900)), [])

    def test_identical_vias_count_once_each(self):
        note, = self.notes(cases._ground_pair(100), cases._ground_pair(100))
        self.assertIn("过孔 GND", note)
        self.assertEqual(note.count("GND"), 3)


class PartChanges(unittest.TestCase):
    """换了或清空了封装、器件、符号的器件：报告里列出位号和前后的名字。复验会核对原理图和 PCB，不复验时才提示只换了一处的。"""

    def merge(self, *steps, base=()):
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        for e, todo in zip(edits, ((), *steps)):
            for step in (*base, *todo):
                step(e)
        projects = [e.project for e in edits]
        result = check(merge_projects(*projects), *projects)
        self.assertFalse([n for n in result.notes if "封装" in n])
        return result, footprints_in_one_place(result)

    @staticmethod
    def clear(name, *rels):
        return lambda e: [e.set(rel, e.attr(rel, name, "Footprint"), value=None) for rel in rels]

    def test_changed_on_one_side(self):
        result, note = self.merge([cases._swap_footprint], [lambda e: e.value(cases.P1, "R1", "1k")])
        self.assertEqual((result.conflicts, note), ([], None))        # 原理图和 PCB 上换得一样
        self.assertEqual([(c["designator"], c["side"], c["in"], c["what"], c["from"], c["to"], c["replaced"]) for c in result.part_changes],
                         [("R3", "ours", "PCB", "封装", "SMD_2P", "HDR_1x2", False), ("R3", "ours", "原理图", "封装", "SMD_2P", "HDR_1x2", False)])

    def test_cleared(self):
        result, note = self.merge([], [self.clear("R3", cases.P2)])
        self.assertEqual((result.conflicts, note), ([], "没有复验，不知道这些器件在原理图和 PCB 上的封装是否还一致：R3（theirs）原理图上 SMD_2P → （没有写明）"))

    def test_changed_to_different_ones(self):
        """甲只改原理图、乙只改 PCB，换成了不同的封装。"""
        hdr = lambda e: e.set(cases.P2, e.attr(cases.P2, "R3", "Footprint"), value=e.attr(cases.PCB, "J1", "Footprint").fields["value"])
        result, note = self.merge([hdr], [self.clear("R3", cases.PCB)])
        self.assertEqual(result.conflicts, [])
        self.assertTrue(note.endswith("：R3（theirs）PCB 上 SMD_2P → （没有写明）；R3（ours）原理图上 SMD_2P → HDR_1x2"), note)

    def test_nothing_to_say(self):
        """没换、空值换成另一种空值、换成不同的已经报了冲突，都不提示。"""
        self.assertEqual(self.merge([lambda e: e.value(cases.P2, "R3", "2k")], [lambda e: e.move("R1", 640, 720)])[1], None)
        blank = lambda e: e.set(cases.P2, e.attr(cases.P2, "R3", "Footprint"), value="")
        self.assertEqual(self.merge([blank], [], base=[self.clear("R3", cases.P2)])[1], None)
        other = lambda e: e.set(cases.P2, e.attr(cases.P2, "R3", "Footprint"), value="0" * 16)
        swap = lambda e: e.set(cases.P2, e.attr(cases.P2, "R3", "Footprint"), value=e.attr(cases.PCB, "J1", "Footprint").fields["value"])
        result, note = self.merge([swap], [other])
        self.assertEqual((len(result.conflicts), note, result.part_changes), (1, None, []))

    def test_replaced_by_a_new_part(self):
        """编辑器里换器件常常是删掉重放，记录标识变了，按位号对应。"""
        def replace(e):
            old, hdr = e.part(cases.PCB, "R3"), e.attr(cases.PCB, "J1", "Footprint").fields["value"]
            attrs = list(cases.attributes(e.doc(cases.PCB).live())[old.id].values())
            e.delete(cases.PCB, old, *attrs)
            new = e.add(cases.PCB, "COMPONENT", old.body)
            for rec in attrs:
                e.add(cases.PCB, "ATTR", {**rec.body, "parentId": new, **({"value": hdr} if rec.fields["key"] == "Footprint" else {})})
        result, note = self.merge([replace], [])
        self.assertIn("R3（ours）PCB 上 SMD_2P → HDR_1x2", note)
        self.assertEqual([c["replaced"] for c in result.part_changes], [True])

    def test_a_long_list_is_cut_short(self):
        every = [self.clear(n, rel) for rel, names in ((cases.P1, ("J1", "C1", "R1", "R2")), (cases.P2, ("R3", "R4"))) for n in names]
        result, note = self.merge(every, [])
        self.assertTrue(note.count("→") == 5 and note.endswith("；其余见 JSON 报告的 part_changes"), note)
        self.assertEqual(len(result.part_changes), 6)


class Violations(unittest.TestCase):
    def test_pads_are_named_by_part_and_pin(self):
        """DRC 用「器件标识 + 封装里的焊盘标识」指代焊盘，报告要写成人看得懂的位号和引脚。"""
        result = merge_projects(*cases.CASES["swapped-footprint"].build())
        doc = result.project.sources[cases.PCB].documents[-1]
        rid = {name: tag.fields["parentId"] for name, tag in ((n, a["Designator"]) for n, a in tags(result.project, cases.PCB).items())}
        item = {"errorType": "Safe Spacing", "obj1": rid["R3"] + "e1", "obj1Type": "Hole", "obj2": rid["D1"] + "e2", "obj2Type": "SMD Pad"}
        a, b = _locate(item, doc.uuid, result, {})["objects"]
        self.assertEqual((a["what"], a["from"]), ("两边都改过的 器件 R3 的 1 脚的孔", "both"))       # 甲换封装，乙挪位置
        self.assertEqual((b["what"], b["from"]), ("原有的 器件 D1 的 2 脚的焊盘", None))
        unknown, = _locate({"obj1": "0123456789abcdefzz", "obj1Type": "Hole"}, doc.uuid, result, {})["objects"]
        self.assertEqual((unknown["what"], unknown["from"]), ("Hole 0123456789abcdefzz", None))


class NewPages(unittest.TestCase):
    def test_new_pages_get_different_order_numbers(self):
        """两边新页的排序号都是「当前最大 + 1」；合并后不能相同，否则编辑器一打开就重写其中一页。"""
        ours, theirs = cases.CASES["new-pages"].build()[1:]
        number = lambda p: {s["title"]: s["zIndex"] for s in p.index.data["profile"]["sheets"].values()}
        self.assertEqual((number(ours)["03_甲"], number(theirs)["04_乙"]), (3, 3))
        result = merge("new-pages")
        self.assertEqual(result.conflicts, [])
        self.assertEqual(list(number(result.project).values()), [1, 2, 3, 4])
        self.assertEqual(number(result.project)["04_乙"], 4)
        page = result.project.sources["sch/Schematic1/04_乙.esch2"].documents[-1].live()
        self.assertEqual(page["META"].fields["zIndex"], 4)

    def test_new_page_gets_the_next_auto_number(self):
        """两边的新页都以为自己是第 3 页，PCB 上存的都是 $3I1；合并后有一页成了第 4 页。"""
        result = merge("new-pages")
        self.assertEqual(sorted(self.stored(result.project, "R5", "R6")), ["$3I1", "$4I1"])
        self.assertEqual(self.stale(result.project), [])
        self.assertTrue(any("Channel ID" in n for n in result.notes))

    def test_auto_numbers_follow_parts_added_to_the_same_page(self):
        result = merge("same-page-pcb", renumber=True)
        self.assertEqual(self.stored(result.project, "R5", "R6"), ["$1I5", "$1I6"])
        self.assertEqual(self.stale(result.project), [])

    def test_numbers_that_were_already_stale_are_left_alone(self):
        base, ours, theirs = (cases.Edit(n) for n in ("base", "ours", "theirs"))
        for edit in (base, ours, theirs):
            old = edit.part(cases.PCB, "R1")
            edit.set(cases.PCB, old, attrs={**old.fields["attrs"], "Channel ID": "$9I9"})
        ours.add_resistor(cases.P1, 600, 450)
        theirs.value(cases.P2, "R4", "2k")
        projects = [e.project for e in (base, ours, theirs)]
        result = check(merge_projects(*projects), *projects)
        self.assertEqual(self.stored(result.project, "R1"), ["$9I9"])

    def test_schematic_only_change_does_not_touch_the_board(self):
        """甲只改了原理图、没有同步，乙只改了 PCB：编号在甲那边就已经对不上，不是合并引起的。"""
        base, ours, theirs = (cases.Edit(n) for n in ("base", "ours", "theirs"))
        doc = ours.doc(cases.P1)
        doc.records.remove(ours.part(cases.P1, "J1"))
        theirs.via("GND", 350, 850)
        projects = [e.project for e in (base, ours, theirs)]
        result = check(merge_projects(*projects), *projects)
        self.assertNotEqual(self.stale(result.project), [])
        self.assertEqual(result.project.sources[cases.PCB].dump(), theirs.project.sources[cases.PCB].dump())

    def test_deletion_markers_take_a_number(self):
        """编辑器删器件时留下标记占住原来的号，后面的器件不用改号。"""
        edit = cases.Edit("ours")
        before = channels(edit.project)
        edit.delete(cases.P1, edit.part(cases.P1, "C1"))
        after = channels(edit.project)
        self.assertEqual(after, {k: v for k, v in before.items() if k in after})
        self.assertEqual(len(before) - len(after), 1)

    @staticmethod
    def stored(project, *names):
        return [p.records["channel"][1] for name in names for p in parts(project).values()
                if p.key[0] == "PCB" and p.designator == name]

    @staticmethod
    def stale(project):
        numbers = channels(project)
        return [p.designator for p in parts(project).values()
                if p.key[0] == "PCB" and p.records["channel"][1] != numbers.get((p.scope, p.uid))]

    def test_new_pages_with_the_same_file_name_conflict(self):
        ours, theirs = cases.Edit("ours"), cases.Edit("theirs")
        ours.add_page("P3", "R5", "gge10")
        theirs.add_page("P3", "R6", "gge11")
        c = merge_projects(cases.Edit("base").project, ours.project, theirs.project).conflicts
        self.assertEqual([(i.kind, i.where) for i in c], [("file", "sch/Schematic1/P3.esch2")])

    def test_file_names_that_differ_only_in_case_conflict(self):
        ours, theirs = cases.Edit("ours"), cases.Edit("theirs")
        ours.add_page("Power", "R5", "gge10")
        theirs.add_page("power", "R6", "gge11")
        c = merge_projects(cases.Edit("base").project, ours.project, theirs.project).conflicts
        self.assertEqual([(i.kind, i.where) for i in c], [("file", "sch/Schematic1/power.esch2")])


class CommandLine(CommandCase):
    def configure(self, name, text):
        """把配置文件放进三份工程的根目录。"""
        for side, project in zip(("base", "ours", "theirs"), cases.CASES[name].build()):
            shutil.rmtree(self.root / side, ignore_errors=True)
            project.save(self.root / side)
            (self.root / side / cli.CONFIG).write_text(text, encoding="utf-8")

    def test_policy_file_in_the_project(self):
        self.configure("same-designator", '{"renumber": true}')
        self.assertEqual(self.run_case("same-designator", "--no-verify")[0], 0)
        out = Project.load(self.root / "out")
        self.assertIn("R6", tags(out, cases.P2))
        self.assertEqual(out.others[cli.CONFIG], b'{"renumber": true}')

    def test_command_line_overrides_the_policy_file(self):
        self.configure("same-designator", '{"renumber": true}')
        self.assertEqual(self.run_case("same-designator", "--no-verify", "--no-renumber")[0], 1)

    def test_strict_in_the_policy_file(self):
        self.configure("same-new-net", '{"strict": true}')
        self.assertEqual(self.run_case("same-new-net", "--no-verify")[0], 1)
        self.assertEqual(self.run_case("same-new-net", "--no-verify", "--no-strict")[0], 0)

    def test_bad_policy_file_is_refused(self):
        for text in ("{", "[]", '{"renumbr": true}', '{"strict": "yes"}'):
            with self.subTest(text):
                self.configure("separate", text)
                self.assertEqual(self.run_case("separate", "--no-verify")[0], 2)
                self.assertFalse((self.root / "out").exists())

    def test_confirmation_is_listed_in_text_and_json(self):
        code, text = self.run_case("same-new-net", "--no-verify")
        self.assertEqual(code, 0)
        self.assertIn("需要确认 1 处", text)
        item, = json.loads(self.report.read_text(encoding="utf-8"))["confirm"]
        self.assertEqual((item["kind"], item["net"], item["pins"]), ("same-new-net", "SCL", None))
        self.assertEqual([(p["side"], p["file"]) for p in item["places"]], [("ours", cases.P1), ("theirs", cases.P2)])
        self.assertIn("要复验后才知道", text)

    def test_conflict_leaves_the_output_directory_as_it_was(self):
        out = self.root / "work"
        cases.CASES["same-field"].build()[0].save(out)
        before = snapshot(out)
        code, text = self.run_case("same-field", out=out)
        self.assertEqual(code, 1)
        self.assertEqual(snapshot(out), before)
        for word in ("R3", "10k", "4.7k", "没有写出"):
            self.assertIn(word, text)
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual((report["exit_code"], report["conflicts"][0]["ours"]), (1, "10k"))

    def test_every_conflict_case_exits_1_without_output(self):
        for name, case in cases.CASES.items():
            if case.expect == "conflict":
                with self.subTest(name):
                    for side in ("base", "ours", "theirs"):
                        shutil.rmtree(self.root / side, ignore_errors=True)
                    self.assertEqual(self.run_case(name)[0], 1)
                    self.assertFalse((self.root / "out").exists())

    def test_renumber_command_can_be_run_as_printed(self):
        code, text = self.run_case("same-designator", "--no-verify")
        self.assertEqual(code, 1)
        command = json.loads(self.report.read_text(encoding="utf-8"))["renumber_command"]
        self.assertIn(command, text)
        # 测试里的 sys.argv[0] 是 unittest，所以打印的是 python3 -m eprj3_merge；换成同一个解释器，交给系统的命令行执行
        name, rest = command.split(" ", 1)
        self.assertTrue(rest.startswith("-m eprj3_merge merge"), command)
        done = subprocess.run(f'"{sys.executable}" {rest}', shell=True, cwd=ROOT, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("R6", tags(Project.load(self.root / "out"), cases.P2))

    def test_output_on_consoles_with_other_encodings(self):
        """中文 Windows 的 GBK 照原样输出；写不出中文的编码（英文 Windows 的管道）改用 UTF-8，不能报错退出。"""
        for encoding, expected in (("gbk", "gbk"), ("cp1252", "utf-8"), ("utf-8", "utf-8")):
            with self.subTest(encoding):
                done = subprocess.run([sys.executable, "-m", "eprj3_merge", "merge", "--help"], cwd=ROOT, capture_output=True,
                                      env={**os.environ, "PYTHONIOENCODING": encoding, "PYTHONUTF8": "0"})
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("复验不通过，没有写出", done.stdout.decode(expected))

    def test_output_in_git_bash(self):
        """Git Bash 的窗口按 UTF-8 显示，输出却被 Python 当成重定向、按 GBK 写；认出 Git Bash 时改用 UTF-8。
        别的 Windows 窗口、用 PYTHONIOENCODING 写明了编码的、不是 Windows 的，都不动。"""
        from eprj3_merge import output
        clean = {k: v for k, v in os.environ.items() if k not in ("MSYSTEM", "TERM_PROGRAM", "PYTHONIOENCODING")}
        for windows, more, expected in ((True, {"MSYSTEM": "MINGW64"}, "utf-8"), (True, {"TERM_PROGRAM": "mintty"}, "utf-8"),
                                        (True, {}, "gbk"), (True, {"TERM_PROGRAM": "vscode"}, "gbk"),
                                        (True, {"MSYSTEM": "MINGW64", "PYTHONIOENCODING": "gbk"}, "gbk"),
                                        (False, {"MSYSTEM": "MINGW64"}, "gbk")):
            with self.subTest(windows=windows, **more):
                out, err = (io.TextIOWrapper(io.BytesIO(), encoding="gbk") for _ in range(2))
                with mock.patch.dict(os.environ, {**clean, **more}, clear=True), mock.patch.object(output, "WINDOWS", windows), \
                        mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
                    output.fix_console()
                self.assertEqual((out.encoding, err.encoding), (expected, expected))

    def test_no_verify_writes_and_says_so(self):
        code, text = self.run_case("both-add", "--no-verify")
        self.assertEqual(code, 0)
        self.assertIn("没有复验", text)
        self.assertIn("需要重铺", text)

    def test_missing_client_exits_4_without_output(self):
        with mock.patch.dict(os.environ, {"LCEDA_CLI": str(self.root / "不存在")}):
            code, text = self.run_case("separate")
        self.assertEqual(code, 4)
        self.assertIn("无法完成复验", text)
        self.assertIn("LCEDA_CLI", text)
        self.assertNotIn("再运行一次", text)       # 没有客户端，重跑也没用
        self.assertFalse((self.root / "out").exists())

    def test_foreign_output_directory_is_refused(self):
        (self.root / "out").mkdir()
        (self.root / "out" / "笔记.txt").write_text("别的内容", encoding="utf-8")
        self.assertEqual(self.run_case("separate", "--no-verify")[0], 2)
        self.assertEqual(snapshot(self.root / "out"), {"笔记.txt": "别的内容".encode()})


class OutputInUse(CommandCase):
    """输出目录里有文件换不掉时（Windows 上别的程序开着它），目录原样不动，不留临时文件，提示说的是那个文件。"""

    def in_place(self, name="new-pages"):
        """输出目录就是 ours 的一份副本：new-pages 合并后要换掉两个文件、新添一个。"""
        cases.CASES[name].build()[1].save(self.root / "work")
        return snapshot(self.root / "work")

    def failing(self, which, at):
        """第 at 次做 which 那一步（挪开旧文件 old、放进新文件 new）时，像 Windows 上文件被占用那样失败。"""
        real, seen = os.replace, Counter()

        def replace(src, dst):
            step = "old" if str(dst).endswith(".eprj3-merge.old") else "new" if str(src).endswith(".eprj3-merge.tmp") else "back"
            seen[step] += 1
            if step == which and seen[step] == at:
                exc = PermissionError(13, "另一个程序正在使用此文件，进程无法访问。", str(src), 32, str(dst))
                exc.winerror = 32
                raise exc
            return real(src, dst)
        return mock.patch.object(cli.output.os, "replace", replace), seen

    def test_file_in_use_leaves_the_directory_as_it_was(self):
        before = self.in_place()
        patch, seen = self.failing("old", 2)
        with patch:
            code, text = self.run_case("new-pages", "--no-verify", out=self.root / "work")
        self.assertEqual(code, 2, text)
        self.assertEqual((seen["old"], seen["back"]), (2, 1))          # 挪开了一个，又放回去了
        self.assertEqual(snapshot(self.root / "work"), before)
        self.assertRegex(text, r"错误：没有写出：\S+ 换不掉（另一个程序正在使用此文件，进程无法访问。）。输出目录里的文件都没有动过。多半是别的程序开着它")
        self.assertNotIn(".eprj3-merge.", text)

    def test_failure_while_placing_new_files_is_undone(self):
        before = self.in_place()
        patch, seen = self.failing("new", 3)
        with patch:
            code, text = self.run_case("new-pages", "--no-verify", out=self.root / "work")
        self.assertEqual(code, 2, text)
        self.assertEqual((seen["new"], seen["back"]), (3, 2))
        self.assertEqual(snapshot(self.root / "work"), before)          # 新添的那一份也删掉了
        self.assertIn("放不进去", text)
        self.assertNotIn(".eprj3-merge.", text)

    def interrupted(self, at):
        """第 at 次改名刚做完，就收到中断信号。"""
        real, seen = os.replace, [0]

        def replace(src, dst):
            real(src, dst)
            seen[0] += 1
            if seen[0] == at:
                raise KeyboardInterrupt
        return mock.patch.object(cli.output.os, "replace", replace)

    def test_interrupt_right_after_a_rename_is_undone(self):
        """new-pages 就地合并要改 5 次名：挪开 2 个旧文件，放进 3 个新文件。停在哪一次之后，目录都要回到原样。"""
        for at in range(1, 6):
            with self.subTest(at=at):
                shutil.rmtree(self.root / "work", ignore_errors=True)
                before = self.in_place()
                with self.interrupted(at), self.assertRaises(KeyboardInterrupt):
                    self.run_case("new-pages", "--no-verify", out=self.root / "work")
                self.assertEqual(snapshot(self.root / "work"), before)

    def test_an_old_leftover_is_not_put_back(self):
        """旁边有以前没删掉的旧文件，这次又挪不动：放回去的不能是以前那份。"""
        before = self.in_place()
        for rel in before:
            (self.root / "work" / (rel + ".eprj3-merge.old")).write_bytes("很久以前的".encode())
        patch, _ = self.failing("old", 1)
        with patch:
            code, text = self.run_case("new-pages", "--no-verify", out=self.root / "work")
        self.assertEqual(code, 2, text)
        self.assertEqual({k: v for k, v in snapshot(self.root / "work").items() if k in before}, before)

    def test_killed_at_any_step_the_folder_is_whole_or_refused(self):
        """写出时在每一步被强行结束：目录要么还能当输入，读出来是完整的旧内容或者完整的新内容；要么被拒绝，照提示恢复以后也是这样。
        绝不能一半是新的一半是旧的。旁边有没有很久以前没删掉的旧文件，都一样。"""
        base, ours, theirs = cases.CASES["new-pages"].build()
        notes = {"说明.md": "说明".encode(), "清单.csv": "清单".encode()}
        copies = {"base": base, "ours": ours, "theirs": theirs, "两边合起来": merge("new-pages").project,
                  "base 加两个附件": Project.from_files({**base.files(), **notes})}
        seen, out = Counter(), self.root / "work"
        for ((was, old), (now, new)), stale in itertools.product(itertools.permutations(copies.items(), 2), (False, True)):
            before, after = old.files(), new.files()
            for steps in itertools.count():
                shutil.rmtree(out, ignore_errors=True)
                old.save(out)
                for rel in before if stale else ():
                    (out / (rel + ".eprj3-merge.old")).write_bytes("很久以前的".encode())
                if not killed_while_writing(new, out, before, steps):
                    break
                with self.subTest(was=was, now=now, stale=stale, steps=steps):
                    try:
                        found = Project.load(out).files()
                        seen["照常读"] += 1
                    except cli.FormatError as exc:
                        self.assertIn(f"{out}：工程目录里有写到一半留下的文件", str(exc))
                        follow_the_hint(str(exc), out, after.keys() - before.keys(), before.keys() - after.keys())
                        found = snapshot(out)
                        seen["新文件放齐了" if "已经放齐" in str(exc) else "还没放齐"] += 1
                    self.assertIn(found, (before, after))
        self.assertEqual(set(seen), {"照常读", "新文件放齐了", "还没放齐"})

    def test_without_trouble_nothing_is_left_behind(self):
        self.in_place()
        code, text = self.run_case("new-pages", "--no-verify", out=self.root / "work")
        self.assertEqual(code, 0, text)
        self.assertEqual(snapshot(self.root / "work"), cli.output.Project.load(self.root / "work").files())
        self.assertFalse([p for p in (self.root / "work").rglob("*.eprj3-merge.*")])

    def test_file_locked_while_reading_says_so(self):
        """读不了也一样：Windows 上别的程序独占打开或锁住时报的是没有权限，按占用说，指向那个文件。"""
        file = str(self.root / "ours" / "pcb" / "PCB1.epcb2")
        locked = PermissionError(13, "另一个程序正在使用此文件，进程无法访问。", file, 32)
        locked.winerror = 32
        said = cli.output.reason(locked)
        self.assertTrue(said.startswith(f"{file} 正被别的程序占用，读写不了（另一个程序正在使用此文件，进程无法访问。）"), said)
        self.assertNotIn("没有权限", said)
        self.assertEqual(cli.output.reason(PermissionError(13, "Permission denied", file)), f"没有权限读写 {file}")    # 真的没有权限时照旧

    @only_on(os.name == "nt", "只有 Windows 上锁住的文件别的程序读不了")
    def test_file_locked_on_windows(self):
        import msvcrt
        self.run_case("separate", "--no-verify")            # 先写出三份工程
        file = self.root / "ours" / "pcb" / "PCB1.epcb2"
        with open(file, "r+b") as held:
            msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, file.stat().st_size)
            try:
                code, text = self.run_case("separate", "--no-verify", out=self.root / "另一个")
            finally:
                held.seek(0)
                msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, file.stat().st_size)
        self.assertEqual(code, 2, text)
        self.assertIn(f"{file} 正被别的程序占用", text)
        self.assertNotIn("没有权限", text)

    def test_refused_reads_name_the_file_and_say_why(self):
        """读工程时被拒绝，提示写出是哪个文件。Windows 上 Python 只给「拒绝访问」，要再问系统：
        别的程序独占打开着（32），或者打开了却读不出、是锁住了一段（33），都按占用说；真的没有权限（5）照旧。"""
        from eprj3_merge import project as module
        self.run_case("separate", "--no-verify")
        file = self.root / "ours" / "pcb" / "PCB1.epcb2"
        real = Path.read_bytes
        busy, denied = f"{file} 正被别的程序占用", f"没有权限读写 {file}"
        for windows, at_open, system, expected in ((True, False, None, busy), (True, True, 32, busy), (True, True, 5, denied),
                                                    (False, False, None, denied), (False, True, None, denied)):
            def refuse(path):
                if path == file:
                    raise PermissionError(13, "Permission denied", *([str(path)] if at_open else []))
                return real(path)
            with self.subTest(windows=windows, at_open=at_open, system=system), mock.patch.object(module, "WINDOWS", windows), \
                    mock.patch.object(module, "_open_error", lambda path: system), mock.patch.object(Path, "read_bytes", refuse):
                code, text = self.run_case("separate", "--no-verify", out=self.root / "另一个")
                self.assertEqual(code, 2, text)
                self.assertIn(expected, text)

    @only_on(os.name == "nt", "只有 Windows 上能独占打开文件，不让别的程序读")
    def test_file_opened_exclusively_on_windows(self):
        """别的程序独占打开时，打开那一步就失败（WinError 32）。"""
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.run_case("separate", "--no-verify")
        file = self.root / "ours" / "pcb" / "PCB1.epcb2"
        handle = kernel32.CreateFileW(str(file), 0x80000000, 0, None, 3, 0, None)     # 只读、不共享、打开已有的
        self.assertNotIn(handle, (None, wintypes.HANDLE(-1).value), ctypes.get_last_error())
        try:
            code, text = self.run_case("separate", "--no-verify", out=self.root / "另一个")
        finally:
            kernel32.CloseHandle(handle)
        self.assertEqual(code, 2, text)
        self.assertIn(f"{file} 正被别的程序占用", text)
        self.assertNotIn("没有权限", text)

    @only_on(os.name == "nt", "只有 Windows 上别的程序开着的文件挪不动")
    def test_file_held_open_on_windows(self):
        before = self.in_place()
        with contextlib.ExitStack() as held:
            for file in (self.root / "work").rglob("*"):
                if file.is_file():
                    held.enter_context(open(file, "rb"))
            code, text = self.run_case("new-pages", "--no-verify", out=self.root / "work")
        self.assertEqual(code, 2, text)
        self.assertIn("换不掉", text)
        self.assertIn("多半是别的程序开着它", text)
        self.assertEqual(snapshot(self.root / "work"), before)


class CrashedSession(CommandCase):
    """客户端会话崩溃时换新会话重做一次。这里用假的观测代替客户端。"""

    def run_with(self, crashes, code="SESSION_DEAD", options=()):
        left = [crashes]
        lock = threading.Lock()

        def observer(project, pages):
            with lock:
                left[0] -= 1
                if left[0] >= 0:
                    raise eda.EdaError("render-process-gone", code)
            return Observation()

        fake = lambda *copies, **more: verify(*copies, observer=observer, **more)
        with mock.patch.object(cli, "verify", fake):
            return self.run_case("separate", *options)

    def test_one_crash_is_retried_and_reported(self):
        code, text = self.run_with(1)
        self.assertEqual(code, 0)
        self.assertIn("已重试一次", text)
        self.assertEqual(len(json.loads(self.report.read_text(encoding="utf-8"))["verification"]["retries"]), 1)

    def test_no_crash_says_nothing(self):
        code, text = self.run_with(0)
        self.assertEqual(code, 0)
        self.assertNotIn("重试", text)

    def test_repeated_crashes_exit_4_without_output(self):
        code, text = self.run_with(100)
        self.assertEqual(code, 4)
        self.assertIn("重试一次后仍然失败", text)
        self.assertIn("原样再运行一次", text)
        self.assertIn("--timeout", text)
        self.assertFalse((self.root / "out").exists())

    def test_broken_reply_is_retried_like_a_crash(self):
        """命令行偶尔返回不完整的 JSON：重做一次，报告里照实写；报错要带总长度和结尾，好判断是不是被截断。"""
        code, text = self.run_with(1, eda.BROKEN_REPLY)
        self.assertEqual(code, 0)
        self.assertIn("客户端的输出不完整，已重试一次", text)
        with mock.patch.object(eda, "locate", lambda: sys.executable), self.assertRaises(eda.EdaError) as caught:
            eda.call("-c", "print('{\"ok\": true, ' + 'x' * 900 + 'END')")
        self.assertEqual(caught.exception.code, eda.BROKEN_REPLY)
        self.assertRegex(str(caught.exception), r"(?s)退出码 0，共 91\d 个字符.*END")

    def test_no_answer_is_retried_like_a_crash(self):
        """一个会话崩溃时，同时开着的另一个会话有时会卡到超时。"""
        code, text = self.run_with(1, "REQUEST_TIMEOUT")
        self.assertEqual(code, 0)
        self.assertIn("客户端没有响应，已重试一次", text)

    def test_bridge_not_ready_is_retried_like_a_crash(self):
        """会话里的页面 20 秒内没有就绪（BRIDGE_NOT_READY），也从头再来一次。"""
        code, text = self.run_with(1, "BRIDGE_NOT_READY")
        self.assertEqual(code, 0)
        self.assertIn("客户端的脚本环境没有准备好，已重试一次", text)

    def test_empty_reads_are_retried_like_a_crash(self):
        """机器很忙时，同时开着的几个会话有时一起读不到工程里的文档（EMPTY_READ），也从头再来一次。"""
        code, text = self.run_with(1, eda.EMPTY_READ)
        self.assertEqual(code, 0)
        self.assertIn("客户端读回来一直是空的，已重试一次", text)

    def test_progress_goes_to_stderr_only(self):
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            with mock.patch.object(contextlib, "redirect_stderr", lambda stream: contextlib.nullcontext()):
                code, text = self.run_with(1)
        self.assertEqual(code, 0)
        for words in ("复验开始", "从头再来一次", "合并结果：编辑器已给出网表和 DRC", "（4/4）", "DRC 只看新增：通过"):
            self.assertIn(words, said.getvalue())
            self.assertNotIn(words, text)
        self.assertEqual(json.loads(self.report.read_text(encoding="utf-8"))["tool_version"], cli.__version__)

    def test_waiting_time_comes_from_the_option_or_the_environment(self):
        self.addCleanup(setattr, eda, "timeout", eda.timeout)
        patch = mock.patch.dict(os.environ)             # 外面可能设了这个变量，例如照 Windows 的说明跑验收时
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop(eda.TIMEOUT_VARIABLE, None)
        for env, options, expected in (({}, (), 120), ({eda.TIMEOUT_VARIABLE: "300"}, (), 300), ({eda.TIMEOUT_VARIABLE: "300"}, ("--timeout", "45"), 45)):
            with self.subTest(env=env, options=options), mock.patch.dict(os.environ, env):
                shutil.rmtree(self.root / "out", ignore_errors=True)
                self.assertEqual(self.run_with(0, options=options)[0], 0)
                self.assertEqual(eda.timeout, expected)
        for bad in ("0", "-5", "abc", "nan"):
            with self.subTest(bad), mock.patch.dict(os.environ, {eda.TIMEOUT_VARIABLE: bad}), self.assertRaises(SystemExit) as caught:
                self.run_with(0)
            self.assertEqual(caught.exception.code, 2)

    def test_scripts_that_use_the_module_directly_also_read_the_environment(self):
        """重放、DRC 对照、编辑器测试不经命令行；写错的值在这里不管，交给命令行去报。"""
        read = "from eprj3_merge import eda; print(eda.timeout)"
        for value, expected in (("600", "600.0"), ("", "120.0"), ("abc", "120.0"), ("0", "120.0")):
            with self.subTest(value):
                env = {**os.environ, eda.TIMEOUT_VARIABLE: value, "PYTHONPATH": str(ROOT)}
                said = subprocess.run([sys.executable, "-c", read], env=env, capture_output=True, encoding="utf-8", check=True)
                self.assertEqual(said.stdout.strip(), expected)

    def test_a_command_that_never_ends_counts_as_no_answer(self):
        self.addCleanup(setattr, eda, "timeout", eda.timeout)
        eda.timeout = -59.5         # 外层比客户端自己的超时多等 60 秒
        with mock.patch.object(eda, "locate", lambda: sys.executable), self.assertRaises(eda.EdaError) as caught:
            eda.call("-c", "import time; time.sleep(30)")
        self.assertEqual(caught.exception.code, "REQUEST_TIMEOUT")

    def test_other_errors_are_not_retried(self):
        code, text = self.run_with(1, "INVALID_ARGUMENT")
        self.assertEqual(code, 4)
        self.assertNotIn("重试", text)


class WholeBoardErrors(unittest.TestCase):
    def test_netlist_error_has_no_place_and_says_what_it_is(self):
        """编辑器的「网表对不上」没有层、没有对象，位置给的是 (0, 0)：不当作坐标，把编辑器的说明写上；飞线同样没有坐标。"""
        result = merge("separate")
        (pcb,) = result.project.index.data["profile"]["pcbs"]
        item = {"ruleName": "Import Changes", "errorType": "Netlist Error", "layerIds": [], "position": {"x": 0, "y": 0}, "obj1": "",
                "obj1Type": "Schematic Netlist", "obj2Type": "PCB Netlist", "explanation": "PCB and schematic netlist does not match."}
        key = "netlist"
        quiet = lambda: Observation(pcbs={pcb: {}}, pcb_drc={pcb: Counter()}, ratlines={pcb: Counter()})
        merged = Observation(pcbs={pcb: {}}, pcb_drc={pcb: Counter({key: 1})}, pcb_drc_items={pcb: {key: item}}, ratlines={pcb: Counter({"OUT": 1})})
        check = check_drc([quiet(), quiet(), quiet(), merged], result)
        self.assertEqual(check.problems, ["Netlist Error（编辑器的说明：PCB and schematic netlist does not match.）", "网络 OUT 多了 1 条飞线（未布通）"])
        self.assertEqual(check.unplaced, check.problems)
        self.assertNotIn("x", check.violations[0])
        spacing = _locate({"ruleName": "copperThickness1oz", "errorType": "Safe Spacing", "explanation": "copperThickness1oz", "layerIds": [1],
                           "position": {"x": 0, "y": 0}}, pcb, result, {})
        self.assertEqual((spacing["x"], "explanation" in spacing), (0, False))        # 有层的 (0, 0) 是真的坐标；说明只是规则名的不写


class NotListed(unittest.TestCase):
    def test_changed_documents_the_editor_does_not_list_are_named(self):
        """真实工程里见过有源文件、编辑器却不列出的 PCB：复验打不开它，合并又改过它时要列出来。"""
        result = merge("separate")          # ours 改了一张图页，theirs 改了 PCB
        profile = result.project.index.data["profile"]
        (pcb,), (page,) = profile["pcbs"], {key[1] for _, key, _ in result.origin if key[0] == "SCH_PAGE"}
        board = {"type": "PCB", "uuid": pcb, "file": cases.PCB, "title": profile["pcbs"][pcb]["title"]}
        names = lambda listed: [(d["type"], d["uuid"]) for d in not_opened(Observation(listed=listed), result)]
        self.assertEqual(not_opened(Observation(listed={page}), result), [board])
        self.assertEqual(names({pcb}), [("SCH_PAGE", page)])
        self.assertEqual(names(set()), [("PCB", pcb), ("SCH_PAGE", page)])
        self.assertEqual(names({pcb, page}), [])
        self.assertEqual(not_opened(Observation(), result), [])       # 没有读过列表（替身、旧的缓存）不说


class NotListedCommand(CommandCase):
    """总状态不能只写「复验通过」；--strict 时不写出，退出码 3。"""

    def run_listing(self, listed, *options):
        def observer(project, pages):
            return Observation(listed={d.uuid for s in project.sources.values() for d in s.documents if d.doc_type == "SCH_PAGE"} if listed else set())
        fake = lambda *copies, **more: verify(*copies, observer=observer, **more)
        with mock.patch.object(cli, "verify", fake):
            code, text = self.run_case("separate", *options)
        return code, text, json.loads(self.report.read_text(encoding="utf-8"))

    def test_written_but_the_status_says_what_was_not_verified(self):
        code, text, report = self.run_listing(True)
        self.assertEqual(code, 0)
        self.assertTrue((self.root / "out").exists())
        self.assertIn("，复验通过；有 1 份文档编辑器不列出，没有复验到：PCB「", report["status"])
        self.assertEqual([d["type"] for d in report["verification"]["not_verified"]], ["PCB"])
        self.assertIn("[没有复验到]", text)

    def test_strict_does_not_write(self):
        code, text, report = self.run_listing(False, "--strict")
        self.assertEqual(code, 3)
        self.assertFalse((self.root / "out").exists())
        self.assertTrue(report["status"].startswith("复验不通过：有 2 份文档编辑器不列出"), report["status"])

    def test_listed_documents_say_nothing(self):
        def observer(project, pages):
            return Observation(listed={d.uuid for s in project.sources.values() for d in s.documents})
        with mock.patch.object(cli, "verify", lambda *copies, **more: verify(*copies, observer=observer, **more)):
            code, _ = self.run_case("separate")
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual((code, report["status"][-6:], report["verification"]["not_verified"]), (0, "，复验通过。", []))


class AutomaticNames(unittest.TestCase):
    def test_renumbered_name_in_a_schematic_violation_is_not_new(self):
        """编辑器给没有位号的器件自动编号（$4I2），同一条违例在每份副本里号都不同。"""
        entry = lambda n: Observation(sch_drc={"s": Counter([f'{{"primitives": [{{"name": "$4I{n}", "primitiveId": "e69"}}]}}'])})
        result = merge("separate")
        self.assertTrue(check_drc([entry(1), entry(2), entry(3), entry(4)], result).ok)
        self.assertFalse(check_drc([Observation(), Observation(), Observation(), entry(4)], result).ok)


class MissingUniqueId(unittest.TestCase):
    """真实提交里有没存唯一 ID 的器件，编辑器打开时临时补一个，每份副本补的号可能不同。"""

    def test_part_is_known_by_its_record(self):
        edit = cases.Edit("t")
        self.assertEqual(_without_id(edit.project), {})
        filled = {cases.P1: edit.project.sources[cases.P1].dump()}          # 当作编辑器补号之后的文件
        tag, page = edit.attr(cases.P1, "R1", "Unique ID"), edit.doc(cases.P1).uuid
        given, part = tag.fields["value"], tag.fields["parentId"]
        edit.set(cases.P1, tag, value="")
        missing = _without_id(edit.project)
        self.assertEqual(missing, {(cases.P1, page): {part}})
        seen = Observation(schematics={"s": {given: {"1": "VIN"}}}, props={"s": {given: {"Designator": "R1"}}})
        _name_by_record(seen, missing, filled, {page: "s"})
        self.assertEqual((list(seen.schematics["s"]), list(seen.props["s"])), ([f"记录:{part}"], [f"记录:{part}"]))


class Names(unittest.TestCase):
    def test_boards_with_the_same_unique_ids_do_not_share_designators(self):
        seen = [Observation(props={"a": {"gge1": {"Designator": "C14"}}, "b": {"gge1": {"Designator": "C2"}}}) for _ in range(4)]
        self.assertEqual((_designators(seen, "a"), _designators(seen, "b")), ({"gge1": "C14"}, {"gge1": "C2"}))


class Footprints(unittest.TestCase):
    """原理图与 PCB 封装：合并凑出来的不一致不通过，某一边带来的写进提示，起点就有的只计数。"""

    def check(self, *sides, **more):
        merged = merge("separate").project
        profile = merged.index.data["profile"]
        (sch,), (pcb,) = profile["schematics"], profile["pcbs"]
        props = lambda pairs, n: {comp: {"Designator": comp, "FootprintName": pair[n]} for comp, pair in pairs.items()}
        seen = [Observation(schematics={sch: {}}, pcbs={pcb: {}}, props={sch: props(s, 0), pcb: props(s, 1)}) for s in sides]
        return check_footprints(seen, merged)

    def test_brought_by_the_merge(self):
        """起点两处不一致，甲把原理图改成 PCB 的，乙把 PCB 改成原理图的：各自都一致了，合起来又不一致。"""
        check = self.check({"R3": ("A", "B")}, {"R3": ("B", "B")}, {"R3": ("A", "A")}, {"R3": ("B", "A")})
        self.assertEqual(check.problems, ["R3：原理图上是 B，PCB 上是 A，两份副本里都不是这样"])
        self.assertEqual(check.footprints, [{"designator": "R3", "schematic": "B", "pcb": "A", "from": None}])
        same = {"R3": ("A", "A")}
        self.assertFalse(self.check(same, {"R3": ("B", "A")}, {"R3": ("A", "C")}, {"R3": ("B", "C")}).ok)      # 各改一处，换成了不同的

    def test_brought_by_one_side(self):
        same, apart = {"R3": ("A", "A")}, {"R3": ("", "A")}
        check = self.check(same, same, apart, apart)
        self.assertTrue(check.ok)
        self.assertEqual(check.notes, ["R3：原理图上没有封装，PCB 上是 A。theirs 的副本里就不一致，起点不是这样"])
        self.assertEqual(check.summary, "核对 1 个位号，合并新增的不一致 0 个，某一边带来的 1 个")
        self.assertEqual([f["from"] for f in self.check(same, apart, apart, apart).footprints], ["both"])

    def test_already_in_the_base(self):
        apart = {"R3": ("A", "B"), "R4": ("A", "A")}
        check = self.check(apart, apart, apart, apart)
        self.assertEqual((check.ok, check.notes, check.footprints), (True, [], []))
        self.assertEqual(check.summary, "核对 2 个位号，合并新增的不一致 0 个，起点就有的 1 个")

    def test_parts_are_paired_by_designator(self):
        """唯一 ID 相同、位号不同的是两个不相干的器件，不放在一起比；只在一处有的不比；几个部件共用位号时放在一起。"""
        merged = merge("separate").project
        (sch,), (pcb,) = merged.index.data["profile"]["schematics"], merged.index.data["profile"]["pcbs"]
        part = lambda name, footprint: {"Designator": name, "FootprintName": footprint}
        props = {sch: {"gge1": part("R1", "A"), "gge2": part("U1", "B"), "gge3": part("U1", ""), "gge4": {"FootprintName": "D"}},
                 pcb: {"gge1": part("U1", "B"), "gge4": part("C1", "C")}}
        seen = [Observation(schematics={sch: {}}, pcbs={pcb: {}}, props=props) for _ in range(4)]
        self.assertEqual(check_footprints(seen, merged).summary, "核对 1 个位号，合并新增的不一致 0 个")

    def test_renumbered_part_is_still_known_as_that_sides_own(self):
        """两边各放一个 R5，乙的 R5 在原理图上换了封装、还没有同步。改号成 R6 以后，仍要认得出这是乙带来的，只提示。"""
        def observer(project, pages):
            """假的编辑器：和真的一样用唯一 ID 称呼器件，网络表和属性里都有它；只给出位号和封装，不给网络。"""
            profile = project.index.data["profile"]
            at = {"SCH_PAGE": next(iter(profile["schematics"])), "PCB": next(iter(profile["pcbs"]))}
            docs = [d for src in project.sources.values() for d in src.documents]
            title = {d.uuid: next(r.fields["title"] for r in d.live().values() if r.type == "META") for d in docs if d.doc_type == "FOOTPRINT"}
            seen = Observation(schematics={at["SCH_PAGE"]: {}}, pcbs={at["PCB"]: {}}, props={uuid: {} for uuid in at.values()},
                               ratlines={at["PCB"]: Counter()})
            for (rel, key, rid), part in parts(project).items():
                used = attributes(project.sources[rel].by_key()[key].live())[rid].get("Footprint")
                (seen.schematics if key[0] == "SCH_PAGE" else seen.pcbs)[at[key[0]]][part.uid or rid] = {}
                seen.props[at[key[0]]][part.uid or rid] = {"Designator": part.designator, "FootprintName": title.get(used and used.fields["value"], "SMD_2P")}
            return seen

        for name in ("same-designator-pcb", "same-page-pcb"):
            with self.subTest(name), mock.patch.object(eda, "validate", lambda *a, **k: {"problems": []}):
                copies = cases.CASES[name].build()
                page = next(d for d in copies[2].sources[cases.P1 if name == "same-page-pcb" else cases.P2].documents if d.doc_type == "SCH_PAGE")
                rid, attrs = next((rid, a) for rid, a in attributes(page.live()).items() if "Designator" in a and a["Designator"].fields["value"] == "R5")
                other = attributes(next(d for d in copies[2].sources[cases.PCB].documents if d.doc_type == "PCB").live())
                header = next(a["Footprint"].fields["value"] for a in other.values() if "Designator" in a and a["Designator"].fields["value"] == "J1")
                page.records[page.records.index(attrs["Footprint"])] = attrs["Footprint"].replace(body={**attrs["Footprint"].fields, "value": header})
                result, sides = settle(*copies, policy=lambda merged: {"renumber": True})
                self.assertIn(("R5", "R6"), [(r["from"], r["to"]) for r in result.renames])
                found, = (c for c in verify(*copies, result, observer=observer, sides=sides).checks if c.name == "原理图与 PCB 封装")
                self.assertEqual((found.ok, [f["designator"] for f in found.footprints], [f["from"] for f in found.footprints]), (True, ["R6"], ["theirs"]), found)

    def test_a_long_list_is_cut_short(self):
        same, apart = ({f"R{n}": ("A", second) for n in range(1, 8)} for second in ("A", "B"))
        check = self.check(same, apart, same, apart)
        self.assertEqual((len(check.notes), check.notes[-1], len(check.footprints)), (6, "其余 2 个见 JSON 报告里这一项的 footprints", 7))


# 原理图和 PCB 上的网表：甲在原理图上把 MID 改名 SENSE，乙在 PCB 上把 OUT 改名 SENSE。
# TP1、TP2、J1 只在 PCB 上，所以起点里 PCB 的 MID、OUT 比原理图多几个引脚。
SCH_NETS = {"R1": {"2": "MID"}, "R2": {"1": "MID"}, "U1": {"3": "MID"}, "C1": {"1": "MID"}, "D1": {"1": "OUT"}, "R3": {"2": "OUT"}}
PCB_NETS = {**SCH_NETS, "TP1": {"1": "MID"}, "TP2": {"1": "MID"}, "J1": {"1": "MID", "2": "OUT"}}


def renamed(netlist, old, new, only=None):
    """把网络 old 改名 new；only 给出时只改这些器件。"""
    return {comp: {pin: new if net == old and (only is None or comp in only) else net for pin, net in pins.items()} for comp, pins in netlist.items()}


def sync_copies(sch_uuid, pcb_uuid, *sides):
    """sides 是四份 (原理图网表, PCB 网表)：起点、ours、theirs、合并结果。位号就是器件名。"""
    props = lambda netlist: {comp: {"Designator": comp} for comp in netlist}
    return [Observation(schematics={sch_uuid: s}, pcbs={pcb_uuid: p}, props={sch_uuid: props(s), pcb_uuid: props(p)},
                        ratlines={pcb_uuid: Counter()}) for s, p in sides]


class Sync(unittest.TestCase):
    """原理图与 PCB 同步：合并凑出来的不一致不通过，某一边带来的写进提示，起点就有的只计数；
    一边在原理图上、一边在 PCB 上改成同一个名字的，交给「需要确认」。"""

    def check(self, *sides):
        merged = merge("separate").project
        (sch,), (pcb,) = merged.index.data["profile"]["schematics"], merged.index.data["profile"]["pcbs"]
        return check_sync(sync_copies(sch, pcb, *sides), merged)

    def test_renamed_to_one_name_on_different_views(self):
        base, ours, theirs = (SCH_NETS, PCB_NETS), (renamed(SCH_NETS, "MID", "SENSE"), PCB_NETS), (SCH_NETS, renamed(PCB_NETS, "OUT", "SENSE"))
        check = self.check(base, ours, theirs, (ours[0], theirs[1]))
        self.assertTrue(check.ok)
        self.assertEqual(check.summary, "新增不一致 0 处，某一边带来的 6 处，起点就有的 3 处")
        self.assertEqual(check.notes, ["原理图 SENSE，PCB MID：C1.1、R1.2、R2.1、U1.3。ours 的副本里就不一致，起点不是这样",
                                       "原理图 OUT，PCB SENSE：D1.1、R3.2。theirs 的副本里就不一致，起点不是这样"])
        self.assertEqual([m["from"] for m in check.mismatches], ["ours", "theirs"])
        item, = check.renamed
        self.assertEqual(item["places"], [{"side": "ours", "view": "原理图", "old": ["MID"], "pins": ["C1.1", "R1.2", "R2.1", "U1.3"]},
                                          {"side": "theirs", "view": "PCB", "old": ["OUT"], "pins": ["D1.1", "J1.2", "R3.2"]}])
        self.assertIn("原理图上的 SENSE 是 ours 改的，原来是 MID（C1.1、R1.2、R2.1、U1.3），PCB 上的 SENSE 是 theirs 改的，原来是 OUT（D1.1、J1.2、R3.2）", item["text"])

    def test_one_side_renaming_both_views_is_its_own_business(self):
        """同一边在原理图和 PCB 上各改了一个网络、碰巧同名：它自己的副本就是这样，只提示，不用确认。"""
        mine = (renamed(SCH_NETS, "MID", "SENSE"), renamed(PCB_NETS, "OUT", "SENSE"))
        check = self.check((SCH_NETS, PCB_NETS), mine, (SCH_NETS, PCB_NETS), mine)
        self.assertEqual((check.ok, check.renamed, {m["from"] for m in check.mismatches}), (True, [], {"ours"}))

    def test_both_sides_on_the_pcb_are_not_this_check(self):
        """两边都在 PCB 上改成同一个名字，是逐网络比较里的「两个已有网络连在一起」，这里不另报。"""
        ours, theirs = (SCH_NETS, renamed(PCB_NETS, "MID", "SENSE")), (SCH_NETS, renamed(PCB_NETS, "OUT", "SENSE"))
        merged = (SCH_NETS, renamed(renamed(PCB_NETS, "MID", "SENSE"), "OUT", "SENSE"))
        self.assertEqual(self.check((SCH_NETS, PCB_NETS), ours, theirs, merged).renamed, [])
        # 乙在两处都把 OUT 改名 SENSE，甲在原理图上把 MID 改名 SENSE：原理图上两个网络连在一起，由逐网络比较报，这里也不另报
        theirs = (renamed(SCH_NETS, "OUT", "SENSE"), renamed(PCB_NETS, "OUT", "SENSE"))
        merged = (renamed(theirs[0], "MID", "SENSE"), theirs[1])
        self.assertEqual(self.check((SCH_NETS, PCB_NETS), (renamed(SCH_NETS, "MID", "SENSE"), PCB_NETS), theirs, merged).renamed, [])

    def test_unconnected_pins_are_said_so(self):
        """乙在 PCB 上把两个没接的引脚接到 SENSE。"""
        pcb = {**PCB_NETS, "J2": {"1": "", "2": ""}}
        theirs = {**pcb, "J2": {"1": "SENSE", "2": "SENSE"}}
        ours = renamed(SCH_NETS, "MID", "SENSE")
        item, = self.check((SCH_NETS, pcb), (ours, pcb), (SCH_NETS, theirs), (ours, theirs)).renamed
        self.assertIn("PCB 上的 SENSE 是 theirs 改的，原来没有接（J2.1、J2.2）", item["text"])

    def test_brought_by_the_merge(self):
        """起点里 R1.2 两处不同，甲把原理图改成 PCB 的，乙把 PCB 改成原理图的：各自都一致了，合起来又不一致。"""
        base = (SCH_NETS, {**PCB_NETS, "R1": {"2": "OUT"}})
        ours, theirs = ({**SCH_NETS, "R1": {"2": "OUT"}}, base[1]), (SCH_NETS, PCB_NETS)
        check = self.check(base, ours, theirs, (ours[0], theirs[1]))
        self.assertEqual(check.problems, ["R1.2：原理图 OUT，PCB MID"])
        self.assertEqual(check.summary, "新增不一致 1 处，起点就有的 3 处")

    def test_many_groups_are_folded(self):
        sch = {f"R{n}": {"1": f"N{n}"} for n in range(8)}
        ours = {comp: {"1": f"M{n}"} for n, comp in enumerate(sch)}
        check = self.check((sch, sch), (ours, sch), (sch, sch), (ours, sch))
        self.assertEqual(len(check.notes), 6)
        self.assertEqual(check.notes[-1], "其余 3 组见 JSON 报告里这一项的 mismatches")
        self.assertEqual(len(check.mismatches), 8)


class SyncConfirm(CommandCase):
    """从命令行走一遍：一边在原理图上、一边在 PCB 上改成同一个名字，默认是「需要确认」，--strict 时是冲突，写了 accept 就放行。
    编辑器换成假的，按上面的网表给出四份观测。"""

    def run_with(self, *options):
        def observer(project, pages):
            profile = project.index.data["profile"]
            (sch,), (pcb,) = profile["schematics"], profile["pcbs"]
            files = project.files()
            which = next((side for side in ("base", "ours", "theirs") if Project.load(self.root / side).files() == files), "merged")
            ours, theirs = renamed(SCH_NETS, "MID", "SENSE"), renamed(PCB_NETS, "OUT", "SENSE")
            nets = {"base": (SCH_NETS, PCB_NETS), "ours": (ours, PCB_NETS), "theirs": (SCH_NETS, theirs), "merged": (ours, theirs)}[which]
            return sync_copies(sch, pcb, nets)[0]

        fake = lambda *copies, **more: verify(*copies, observer=observer, **more)
        with mock.patch.object(cli, "verify", fake), mock.patch.object(eda, "validate", lambda *a, **k: {"problems": []}):
            code, text = self.run_case("separate", *options)
        return code, text, json.loads(self.report.read_text(encoding="utf-8"))

    def test_listed_for_confirmation(self):
        code, text, report = self.run_with()
        self.assertEqual(code, 0)
        item, = report["confirm"]
        self.assertEqual((item["kind"], item["where"], item["net"]), ("same-new-net", "原理图与 PCB", "SENSE"))
        self.assertIn("原理图上的 SENSE 是 ours 改的，原来是 MID", item["detail"])
        self.assertIn("PCB 上的 SENSE 是 theirs 改的，原来是 OUT", item["detail"])
        self.assertIn("需要确认 1 处", text)
        sync = next(c for c in report["verification"]["checks"] if c["name"] == "原理图与 PCB 同步")
        self.assertEqual(sync["summary"], "新增不一致 0 处，某一边带来的 6 处，起点就有的 3 处")
        self.assertEqual(len(sync["mismatches"]), 2)

    def test_a_conflict_when_strict(self):
        code, _, report = self.run_with("--strict")
        self.assertEqual((code, [c["where"] for c in report["conflicts"]], report["confirm"]), (1, ["原理图与 PCB"], []))

    def test_accepted(self):
        _, _, report = self.run_with("--strict")
        file = self.root / "裁决.json"
        file.write_text(json.dumps({report["conflicts"][0]["id"]: "accept"}), encoding="utf-8")
        code, _, report = self.run_with("--strict", "--resolve", str(file))
        self.assertEqual((code, report["conflicts"], [r["where"] for r in report["resolved"]]), (0, [], ["原理图与 PCB"]))


class Rewrites(unittest.TestCase):
    """打开时的改写：单边副本也有的不算，合并后多出来的才算。"""

    def check(self, *sides):
        seen = [Observation(changed_on_open=sorted({rel for rel, _ in s}), rewrites=Counter(s)) for s in sides]
        return check_untouched(seen)

    def test_rewrites_already_in_the_inputs(self):
        old = {("a.esch2", "Designator"): 2}
        check = self.check(old, old, old, old)
        self.assertTrue(check.ok)
        self.assertIn("没有合并引入的改写", check.summary)

    def test_rewrites_brought_by_the_merge_in_the_same_file(self):
        old = {("a.esch2", "Designator"): 2}
        check = self.check(old, old, old, {("a.esch2", "Designator"): 3})
        self.assertFalse(check.ok)
        self.assertIn("a.esch2（Designator 1 处）", check.problems[0])
        self.assertIn("位号或唯一 ID 重复", check.problems[0])

    def test_index_time_stamps_are_not_a_problem(self):
        """真实历史里的例子：索引的时间戳和文档头不一致，编辑器一打开就改成一致的。"""
        stamp = lambda t, title="P1": json.dumps({"profile": {"sheets": {"s": {"title": title, "version": str(t), "updateTime": t}}}}).encode()
        self.assertEqual(_rewrites("a.eprj3", stamp(5), stamp(3)), {("a.eprj3", STAMPS): 1})
        self.assertEqual(_rewrites("a.eprj3", stamp(5), stamp(5, "P2")), {("a.eprj3", "文件"): 1})
        check = self.check({}, {}, {}, {("a.eprj3", STAMPS): 1})
        self.assertTrue(check.ok)
        self.assertIn("时间戳", check.notes[0])
        self.assertFalse(self.check({}, {}, {}, {("a.eprj3", "文件"): 1}).ok)


class BadInput(CommandCase):
    """输入有误时：退出码 2、一句说明、没有调用栈，也不写任何文件。退出码 1 只留给「有冲突」。"""

    def setUp(self):
        super().setUp()
        for side, project in zip(("base", "ours", "theirs"), cases.CASES["both-add"].build()):
            project.save(self.root / side)
        self.index = self.root / "theirs" / "sensor-node.eprj3"
        self.page = self.root / "theirs" / cases.P1

    def run_main(self, *args):
        text = io.StringIO()
        with contextlib.redirect_stdout(text), contextlib.redirect_stderr(text):
            code = cli.main([str(a) for a in args])
        return code, text.getvalue()

    def refused(self, *words, theirs=None, out=None):
        before = snapshot(self.root)
        theirs = theirs or self.root / "theirs"
        for args in (["merge", "--base", self.root / "base", "--ours", self.root / "ours", "--theirs", theirs,
                      "--out", out or self.root / "out", "--no-verify"], *([] if out else [["inspect", theirs], ["roundtrip", theirs]])):
            code, said = self.run_main(*args)
            self.assertEqual(code, 2, said)
            self.assertTrue(said.startswith("错误："), said)
            self.assertEqual(said.count("\n"), 1, said)
            for word in words:
                self.assertIn(word, said)
        self.assertEqual(snapshot(self.root), before)

    def test_missing_path(self):
        self.refused("找不到", "没有这个", theirs=self.root / "没有这个")
        self.refused("找不到", theirs=self.root / "theirs" / "写错了.eprj3")

    def test_not_a_project(self):
        self.refused("不是工程目录", theirs=self.page)
        self.refused("顶层没有 .eprj3 索引", theirs=self.root / "theirs" / "pcb")

    def test_two_indexes(self):
        shutil.copy(self.index, self.index.with_name("另一个.eprj3"))
        self.refused("2 个 .eprj3 索引", "另一个.eprj3")

    def test_broken_index(self):
        for text, word in (("", "不是合法 JSON"), ('{"name": "x"', "不是合法 JSON"), ("[]", "不是 JSON 对象"), ('{"profile": 3}', "profile"),
                           ('{"profile": {"sheets": {"a": 1}}}', "profile.sheets")):
            with self.subTest(text):
                self.index.write_text(text, encoding="utf-8")
                self.refused("theirs", "sensor-node.eprj3", word)

    def test_broken_source_file(self):
        raw = self.page.read_bytes()
        half = raw.rindex(b"||{") + 8           # 断在最后一条记录的载荷中间，前面的行都是好的
        for data, word in ((b"", "没有任何文档"), (raw[:half], "没有写完整"), (b"\xff\xfe", "不是 UTF-8")):
            with self.subTest(word):
                self.page.write_bytes(data)
                self.refused("theirs", "01_输入.esch2", word)

    def test_page_lost_but_still_listed(self):
        """文件丢了、索引里还列着：是副本不完整，不是有意删掉这一页。"""
        self.page.unlink()
        code, said = self.run_main("merge", *(a for s in ("base", "ours", "theirs") for a in (f"--{s}", self.root / s)), "--out", self.root / "out", "--no-verify")
        self.assertEqual(code, 2, said)
        self.assertIn("可能不完整", said)
        self.assertFalse((self.root / "out").exists())

    def test_different_project(self):
        for file in (self.root / "theirs").rglob("*"):
            if file.is_file():
                for uuid in ("1eb8455b4e6adf5d", "561dc09690a8110a", "515df0f17566b6c0"):
                    file.write_bytes(file.read_bytes().replace(uuid.encode(), uuid[::-1].encode()))
        code, said = self.run_main("merge", *(a for s in ("base", "ours", "theirs") for a in (f"--{s}", self.root / s)), "--out", self.root / "out", "--no-verify")
        self.assertEqual((code, "不是同一个工程的副本" in said), (2, True), said)

    def test_output_in_use(self):
        (self.root / "用过的").mkdir()
        (self.root / "用过的" / "笔记.txt").write_text("x", encoding="utf-8")
        self.refused("用过的", "不为空", out=self.root / "用过的")
        self.refused("是一个文件", out=self.root / "用过的" / "笔记.txt")

    def test_missing_decision_and_claims_files(self):
        sides = [a for s in ("base", "ours", "theirs") for a in (f"--{s}", self.root / s)]
        for option in ("--resolve", "--claims"):
            code, said = self.run_main("merge", *sides, "--out", self.root / "out", "--no-verify", option, self.root / "没有.json")
            self.assertEqual((code, "找不到" in said, "Traceback" in said), (2, True, False), said)

    def test_unexpected_failure_is_not_a_conflict(self):
        with mock.patch.object(cli, "combine", side_effect=KeyError("x")):
            code, said = self.run_main("merge", *(a for s in ("base", "ours", "theirs") for a in (f"--{s}", self.root / s)), "--out", self.root / "out")
        self.assertEqual(code, 2)
        self.assertIn("KeyError", said)
        self.assertIn("这不是冲突", said)


@unittest.skipUnless(shutil.which("git"), "没有 git")
class PlainGit(unittest.TestCase):
    """对照：同样的改动交给没有配置合并驱动的 git merge。"""

    def git_merge(self, name):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *a, ok=True: subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false", *a],
                cwd=repo, capture_output=True, check=ok)
            git("init", "-q", "-b", "base")
            for branch, project in zip(("base", "ours", "theirs"), cases.CASES[name].build()):
                if branch != "base":
                    git("checkout", "-q", "-b", branch, "base")
                for rel, data in project.files().items():
                    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                    (repo / rel).write_bytes(data)
                git("add", "-A")
                git("commit", "-q", "-m", branch)
            git("checkout", "-q", "ours")
            return git("merge", "--no-edit", "theirs", ok=False).returncode

    def test_outcomes_match_the_readme_table(self):
        clean = {"separate", "deleted-pad", "deleted-widened", "same-designator", "same-new-net", "renamed-label", "crossing",
                 "split-net", "joined-nets", "joined-nets-pcb", "removed-label", "dropped-rule",
                 "pin-moved"}
        for name in cases.CASES:
            with self.subTest(name):
                self.assertEqual(self.git_merge(name), 0 if name in clean else 1)


if __name__ == "__main__":
    unittest.main()
