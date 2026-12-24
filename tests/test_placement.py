"""器件的几何、叠放检查和位姿成组。期望的位置按 docs/format-notes.md 里的实测规律算出。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import cases                                       # noqa: E402
from eprj3_merge.merge import BadDecision, attributes, merge_projects   # noqa: E402
from eprj3_merge.placement import meeting, placed               # noqa: E402
from eprj3_merge.records import Record                          # noqa: E402
from eprj3_merge.resolve import settle                          # noqa: E402
from eprj3_merge.semantics import check                         # noqa: E402
from eprj3_merge.shapes import body_outline, overlap, pad_outlines      # noqa: E402

PCB, BOTTOM = cases.PCB, cases.BOTTOM


def edited(ours, theirs, base=lambda e: None):
    edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
    for e, change in zip(edits, (base, ours, theirs)):
        if e.who != "base":
            base(e)
        change(e)
    return [e.project for e in edits]


def merge(ours, theirs, base=lambda e: None):
    copies = edited(ours, theirs, base)
    return check(merge_projects(*copies), *copies)


def look(project, name):
    live = next(d for d in project.sources[PCB].documents if d.doc_type == "PCB").live()
    rid = next(i for i, a in attributes(live).items() if a.get("Designator") and a["Designator"].fields["value"] == name)
    part, text = live[rid].fields, attributes(live)[rid]["Designator"].fields
    return (part["x"], part["y"], part["angle"], part["layerId"]), (text["x"], text["y"], text["layerId"])


def outline_on_every_footprint(half_width, half_height):
    """给案例的贴片封装画上元件外形，三份一起加，相当于基线里就有。"""
    def change(e):
        for src in e.project.sources.values():
            for doc in src.documents:
                if doc.doc_type == "FOOTPRINT" and any(r.type == "PAD" and r.fields["layerId"] == 1 for r in doc.live().values()):
                    x, y = half_width, half_height
                    doc.records.append(Record.new("POLY", "body", doc.max_ticket() + 1, {
                        "groupId": 0, "netName": "", "layerId": 48, "width": 4, "path": [-x, -y, "L", x, -y, x, y, -x, y, -x, -y],
                        "locked": False, "zIndex": 9}))
    return change


class Shapes(unittest.TestCase):
    def test_touching_edges_do_not_overlap(self):
        square = lambda x: [[(x, 0), (x + 10, 0), (x + 10, 10), (x, 10)]]
        self.assertIsNone(overlap(square(0), square(10)))
        self.assertIsNotNone(overlap(square(0), square(9.9)))
        self.assertIsNone(overlap(square(0), []))

    def test_concave_outline_is_not_filled_in(self):
        """L 形外形的缺口里放得下别的器件。"""
        ell = Record.new("POLY", "p", 1, {"layerId": 48, "path": [0, 0, "L", 100, 0, 100, 20, 20, 20, 20, 100, 0, 100, 0, 0]})
        pieces = body_outline({"p": ell})
        box = lambda x, y: [[(x, y), (x + 10, y), (x + 10, y + 10), (x, y + 10)]]
        self.assertIsNone(overlap(pieces, box(50, 50)))
        self.assertIsNotNone(overlap(pieces, box(5, 80)))
        self.assertIsNotNone(overlap(pieces, box(80, 5)))

    def test_pad_with_a_hole_takes_every_layer(self):
        pads = {r.id: r for d in cases.Edit("x").project.sources[PCB].documents if d.doc_type == "FOOTPRINT" for r in d.live().values() if r.type == "PAD"
                and r.fields["layerId"] == 12}
        self.assertEqual({layer for pad in pads.values() for layer, _ in pad_outlines(pad)}, {12})


class OnTheBoard(unittest.TestCase):
    def parts(self, change):
        e = cases.Edit("x")
        change(e)
        docs = e.project.sources[PCB].documents
        return {p.name: p for p in placed(docs[-1], {d.uuid: d.live() for d in docs if d.doc_type == "FOOTPRINT"}).values()}

    def centre(self, part, number):
        points = [p for n, _, pieces in part.pads if n == number for piece in pieces for p in piece]
        return tuple(round((min(v) + max(v)) / 2, 3) for v in zip(*points))

    def test_pads_follow_rotation_and_flip(self):
        """1 脚在封装的左边：转 90 度后在下边；翻到底层是沿 y 镜像，仍在左边。"""
        turned = self.parts(lambda e: e.move("R4", 850, 300, 90))["R4"]
        self.assertEqual((self.centre(turned, "1"), self.centre(turned, "2")), ((850, 270), (850, 330)))
        flipped = self.parts(lambda e: e.move("R4", 850, 300, 0, BOTTOM))["R4"]
        self.assertEqual((self.centre(flipped, "1"), {layer for _, layer, _ in flipped.pads}), ((820, 300), {BOTTOM}))

    def test_nothing_overlaps_on_the_example_board(self):
        parts = list(self.parts(lambda e: None).values())
        self.assertEqual(len(parts), 9)
        self.assertEqual([(a.name, b.name) for a in parts for b in parts if a is not b and meeting(a, b)], [])


class Stacking(unittest.TestCase):
    def one(self, *changes):
        c, = merge(*changes).conflicts
        self.assertEqual(c.kind, "placement")
        return c

    def test_report_says_which_parts_pads_nets_and_where(self):
        copies = cases.CASES["stacked-parts"].build()
        c, = settle(*copies)[0].conflicts
        self.assertEqual((c.data["touching"], c.data["designators"], c.data["from"]), ("pads", ["R3", "D1"], ["ours", "theirs"]))
        place, = c.data["places"]
        self.assertEqual((place["layer"], place["x"], place["y"], place["pins"]), (1, 980, 600, [["R3.2", "D1.1"]]))
        self.assertIn("R3.2（LED_A） 压着 D1.1（LED_A）", c.detail)

    def test_new_part_on_a_moved_part(self):
        c = self.one(lambda e: e.move("R3", 300, 850), lambda e: e.place_resistor(310, 860))
        self.assertEqual((sorted(c.data["designators"]), c.data["from"]), (["R3", "R5"], ["ours", "theirs"]))

    def test_other_side_of_the_board_is_free(self):
        self.assertEqual(merge(lambda e: e.move("R3", 300, 850), lambda e: e.move("R4", 300, 850, 0, BOTTOM)).conflicts, [])

    def test_through_hole_pads_reach_the_other_side(self):
        self.one(lambda e: e.move("J1", 300, 850), lambda e: e.move("R4", 330, 900, 0, BOTTOM))

    def test_place_made_free_by_the_other_side(self):
        self.assertEqual(merge(lambda e: e.move("R2", 600, 450, layer=BOTTOM), lambda e: e.place_resistor(600, 450)).conflicts, [])

    def test_overlap_already_in_one_copy_is_not_blamed_on_the_merge(self):
        """甲自己把 R3、R4 叠在一起；乙挪的是别的器件。"""
        self.assertEqual(merge(lambda e: (e.move("R3", 300, 850), e.move("R4", 310, 850)), lambda e: e.move("D1", 1300, 850)).conflicts, [])

    def test_only_one_side_moved_parts(self):
        self.assertEqual(merge(lambda e: e.move("R3", 860, 300), lambda e: e.value(cases.P1, "R1", "12k")).conflicts, [])

    def test_outlines_overlap_without_pads(self):
        """焊盘错开，外形叠上。"""
        body = outline_on_every_footprint(50, 60)
        c = self.one(lambda e: e.move("R3", 300, 850), lambda e: e.move("R4", 300, 780), body)
        self.assertEqual((c.data["touching"], c.data["places"][0]["pins"]), ("outlines", []))
        self.assertNotIn("没有画元件外形", c.detail)
        self.assertEqual(merge(lambda e: e.move("R3", 300, 850), lambda e: e.move("R4", 300, 720), body).conflicts, [])

    def test_undrawn_outline_falls_back_to_the_pads(self):
        """R4 的 1 脚正好卡在 R3 两个焊盘中间，焊盘只是挨着。"""
        c = self.one(lambda e: e.move("R3", 300, 850), lambda e: e.move("R4", 330, 850))
        self.assertEqual(c.data["touching"], "outlines")
        self.assertIn("没有画元件外形", c.detail)

    def test_part_without_a_footprint_is_mentioned(self):
        """真实工程里有这样的器件：没有封装属性，查不了，要说出来，不能当作查过了。"""
        def lose_footprint(e):
            doc = next(d for d in e.project.sources[PCB].documents if d.doc_type == "PCB")
            mine = next(a for a in attributes(doc.live()).values() if a["Designator"].fields["value"] == "R3")
            doc.records = [r for r in doc.records if r.id != mine["Footprint"].id]
        moved = merge(lambda e: e.move("R3", 950, 600), lambda e: e.move("D1", 1010, 600), lose_footprint)
        self.assertEqual(moved.conflicts, [])
        self.assertTrue(any("读不出器件 R3 的封装形状" in n for n in moved.notes), moved.notes)
        still = merge(lambda e: e.move("R4", 950, 600), lambda e: None, lose_footprint)
        self.assertFalse(any("读不出" in n for n in still.notes))

    def test_half_deleted_part_is_not_called_unreadable(self):
        """一边删掉、另一边挪动的器件，合出来只剩半截；已经按冲突报了，不再说读不出它的形状。"""
        torn = merge(lambda e: e.delete_part("R2"), lambda e: e.move("R2", 600, 440))
        self.assertIn("delete-modify", {c.kind for c in torn.conflicts})
        self.assertFalse(any("读不出" in n for n in torn.notes), torn.notes)

    def test_one_large_part_over_several_is_reported_once(self):
        body = outline_on_every_footprint(50, 60)
        c = self.one(lambda e: e.move("R3", 300, 850), lambda e: (e.move("R4", 230, 780), e.move("D1", 370, 780)), body)
        self.assertEqual((c.data["designators"], len(c.data["places"])), (["R3", "D1", "R4"], 2))

    def test_footprint_grew_into_a_part_moved_by_the_other_side(self):
        big = lambda e: e.set(PCB, e.attr(PCB, "R3", "Footprint"), value=e.attr(PCB, "J1", "Footprint").fields["value"])
        c = self.one(big, lambda e: e.move("R4", 850, 630))
        self.assertEqual(c.data["designators"], ["R3", "R4"])


class Pose(unittest.TestCase):
    def test_turned_and_moved_is_one_conflict(self):
        """位置和角度各取一边，得到的是谁都没摆过的样子。文字也被各挪各的，不另外报。"""
        for name, says in (("moved-rotated", "ours 转到 90 度；theirs 挪到 (850,200)"), ("moved-flipped", "ours 换到底层；theirs 挪到 (850,200)")):
            with self.subTest(name):
                copies = cases.CASES[name].build()
                c, = check(merge_projects(*copies), *copies).conflicts
                self.assertEqual((c.kind, c.what, c.choices), ("field", "器件 R4", ("ours", "theirs", "base")))
                self.assertIn(says, c.detail)

    def test_same_new_pose_is_fine(self):
        move = lambda e: e.move("R4", 850, 200, 90)
        self.assertEqual(merge(move, move).conflicts, [])

    def test_other_changes_to_the_part_still_combine(self):
        def rename(e):
            part = e.part(PCB, "R4")
            e.set(PCB, part, attrs={**part.body["attrs"], "Name": "220"})
        result = merge(lambda e: e.move("R4", 850, 200), rename)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(look(result.project, "R4")[0], (850, 200, 0, 1))

    def test_schematic_symbols_too(self):
        def shift(e):
            part = e.part(cases.P2, "R4")
            e.set(cases.P2, part, x=part.fields["x"] + 50)
        c, = merge(shift, lambda e: e.set(cases.P2, e.part(cases.P2, "R4"), rotation=90)).conflicts
        self.assertEqual((c.kind, c.what), ("field", "器件 R4"))


class Decisions(unittest.TestCase):
    def decide(self, copies, take):
        found = settle(*copies)[0].conflicts
        return settle(*copies, {c.id: take for c in found})[0]

    def test_pose_goes_with_its_texts(self):
        copies = cases.CASES["moved-flipped"].build()
        for take, source in (("ours", copies[1]), ("theirs", copies[2]), ("base", copies[0])):
            with self.subTest(take):
                result = self.decide(copies, take)
                self.assertEqual(result.conflicts, [])
                self.assertEqual(look(result.project, "R4"), look(source, "R4"))
                self.assertTrue(any("器件 R4" in n and "悬空" in n for n in result.notes))

    def test_stacked_parts(self):
        copies = cases.CASES["stacked-parts"].build()
        base, ours, theirs = copies
        for take, r3, d1 in (("ours", ours, ours), ("theirs", theirs, theirs), ("base", base, base), ("accept", ours, theirs)):
            with self.subTest(take):
                result = self.decide(copies, take)
                self.assertEqual(result.conflicts, [])
                self.assertEqual((look(result.project, "R3"), look(result.project, "D1")), (look(r3, "R3"), look(d1, "D1")))
                self.assertEqual([r["take"] for r in result.resolved], [take])

    def test_dropping_a_new_part_removes_all_of_it(self):
        copies = edited(lambda e: e.move("R3", 300, 850), lambda e: e.place_resistor(310, 860))
        result = self.decide(copies, "ours")
        self.assertEqual(result.conflicts, [])
        self.assertEqual(result.project.sources[PCB].documents[-1].live().keys(), copies[1].sources[PCB].documents[-1].live().keys())

    def test_contradicting_decisions_about_one_part(self):
        """R3 同时压着乙的两个器件：一条要留下甲的摆法，一条要放弃。"""
        copies = edited(lambda e: e.move("R3", 300, 850), lambda e: (e.move("R4", 250, 850), e.move("D1", 350, 850)))
        a, b = settle(*copies)[0].conflicts
        with self.assertRaises(BadDecision):
            settle(*copies, {a.id: "ours", b.id: "theirs"})
        self.assertEqual(settle(*copies, {a.id: "ours", b.id: "ours"})[0].conflicts, [])
        self.assertEqual([c.id for c in settle(*copies, {a.id: "accept"})[0].conflicts], [b.id])

    def test_id_changes_when_a_part_is_moved_again(self):
        make = lambda x: settle(*edited(lambda e: e.move("R3", x, 850), lambda e: e.move("R4", 300, 850)))[0].conflicts[0].id
        self.assertEqual(make(300), make(300))
        self.assertNotEqual(make(300), make(305))


if __name__ == "__main__":
    unittest.main()
