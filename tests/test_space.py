"""走线和过孔碰撞的几何计算。期望的位置来自原生 DRC 对同样图形的实测，见 docs/format-notes.md。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import cases                                       # noqa: E402
from eprj3_merge.records import Record                          # noqa: E402
from eprj3_merge.resolve import settle                          # noqa: E402
from eprj3_merge.space import copper, touching                  # noqa: E402

LAYERS = {1, 2, 15}


def line(x1, y1, x2, y2, width=10, layer=1, **more):
    return Record.new("LINE", "l", 1, {"layerId": layer, "startX": x1, "startY": y1, "endX": x2, "endY": y2, "width": width, **more})


def arc(x1, y1, x2, y2, angle):
    return Record.new("ARC", "a", 1, {**line(x1, y1, x2, y2).body, "angle": angle, "arcType": "DOT"})


def via(x, y, size=24, hole=12, **more):
    return Record.new("VIA", "v", 1, {"centerX": x, "centerY": y, "viaDiameter": size, "holeDiameter": hole, "viaType": "NORMAL", **more})


def hit(a, b):
    return touching(copper(a, LAYERS), copper(b, LAYERS))


class Geometry(unittest.TestCase):
    def at(self, a, b, x, y, places=1):
        for pair in ((a, b), (b, a)):
            found = hit(*pair)
            self.assertIsNotNone(found)
            self.assertAlmostEqual(found[1][0], x, places)
            self.assertAlmostEqual(found[1][1], y, places)

    def test_positions_reported_by_the_editor(self):
        self.at(line(100, 850, 200, 850), line(150, 800, 150, 900), 150, 850)
        self.at(line(1300, 850, 1400, 850), line(1300, 860, 1400, 860), 1300, 855)              # 刚好挨着，间距 0
        self.at(via(300, 850), line(310, 800, 310, 900), 310, 850)
        self.at(arc(600, 800, 700, 800, 90), line(650, 770, 650, 785), 650, 779.2893)           # 逆时针为正
        self.at(arc(1100, 850, 1200, 850, 90), line(1150, 820, 1150, 835), 1150, 829.2893)

    def test_clockwise_and_large_arcs(self):
        self.at(arc(600, 800, 700, 800, -90), line(650, 810, 650, 830), 650, 820.7107)
        self.at(arc(600, 800, 700, 800, 270), line(650, 600, 650, 700), 650, 679.2893)

    def test_gap_without_contact_is_left_to_the_editor(self):
        self.assertIsNone(hit(line(400, 850, 500, 850), line(400, 863, 500, 863)))
        self.assertIsNone(hit(line(0, 0, 100, 100), line(60, 0, 160, 100)))

    def test_only_shared_copper_layers_count(self):
        self.assertIsNone(hit(line(0, 0, 100, 0), line(50, -50, 50, 50, layer=2)))
        self.assertEqual(hit(via(50, 0), line(0, 0, 100, 0, layer=2))[0], [2])
        self.assertIsNone(copper(line(0, 0, 100, 0, layer=3), LAYERS))

    def test_via_with_a_hidden_pad_keeps_only_its_hole(self):
        near = line(58, -50, 58, 50, width=2, layer=15)
        self.assertEqual(hit(via(50, 0), near)[0], [15])
        self.assertIsNone(hit(via(50, 0, unusedInnerLayers=[15]), near))

    def test_unreadable_shapes_are_skipped(self):
        self.assertIsNone(copper(line(None, 0, 1, 1), LAYERS))
        self.assertIsNone(copper(via(0, 0, viaType="BLIND"), LAYERS))


class Merging(unittest.TestCase):
    def merge(self, ours, theirs):
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        ours(edits[1]), theirs(edits[2])
        return settle(*(e.project for e in edits))[0].conflicts

    def test_report_names_both_sides(self):
        c, = settle(*cases.CASES["crossing"].build())[0].conflicts
        self.assertEqual((c.kind, c.data["layers"], c.data["nets"], c.data["from"]), ("overlap", [1], ["GND", "VIN"], ["ours", "theirs"]))
        self.assertIn("交点 (630, 360)", c.detail)
        self.assertIn("ours 的 走线 GND", c.detail)
        self.assertIn("theirs 的 走线 VIN", c.detail)

    def test_same_net_may_touch(self):
        self.assertEqual(self.merge(lambda e: e.track("GND", 100, 850, 200, 850), lambda e: e.track("GND", 150, 800, 150, 900)), [])

    def test_track_without_a_net(self):
        c, = self.merge(lambda e: e.track("GND", 100, 850, 200, 850), lambda e: e.track("", 150, 800, 150, 900))
        self.assertEqual(c.kind, "overlap")

    def test_overlap_already_in_one_copy_is_not_blamed_on_the_merge(self):
        """甲自己就把两段画得碰在一起，乙只改了其中一段的线宽。"""
        old = cases.Edit("x").find(cases.PCB, "LINE", startX=630, startY=450)[0]
        self.assertEqual(self.merge(lambda e: (e.track("VIN", 600, 420, 660, 420), e.set(cases.PCB, e.find(cases.PCB, "LINE", startX=630, startY=450)[0], endY=380)),
                                    lambda e: e.set(cases.PCB, e.find(cases.PCB, "LINE", startX=630, startY=450)[0], width=old.fields["width"] + 2)), [])

    def test_via_on_a_track(self):
        c, = self.merge(lambda e: e.via("GND", 300, 850), lambda e: e.track("VIN", 310, 800, 310, 900))
        self.assertEqual((c.data["x"], c.data["y"], c.data["layers"]), (310, 850, [1]))


if __name__ == "__main__":
    unittest.main()
