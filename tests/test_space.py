"""走线和过孔碰撞的几何计算。期望的位置来自原生 DRC 对同样图形的实测，见 docs/format-notes.md。"""
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import cases                                       # noqa: E402
from eprj3_merge.records import Record                          # noqa: E402
from eprj3_merge.resolve import settle                          # noqa: E402
from eprj3_merge.space import _foot, _gap, _point_arc, copper, touching     # noqa: E402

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

    def test_arcs_are_exact(self):
        """圆弧按真实的圆算。取自真实工程：这段圆弧和过孔差 0.0034 mil，原生 DRC 报的间距也是这么多；折成折线会算成碰上。"""
        bend = lambda width: Record.new("ARC", "a", 1, {**line(4267.288, -2575.0021, 4293.083, -2600.7971, width=width).body, "angle": 90})
        self.assertIsNone(hit(bend(8), via(4282.1167, -2579.336, size=20)))
        self.assertIsNotNone(hit(bend(8.01), via(4282.1167, -2579.336, size=20)))

    def test_distances_to_arcs_agree_with_dense_points(self):
        """随机的圆弧、线段、过孔两两比。沿一边按弧长密集取点，量每个点到另一边的距离：算出的距离不大于其中最小的，
        也最多小半个取点间隔（这个距离沿弧长每走一步最多变一步那么多）。点到圆弧的距离先单独和密集取点比过。"""
        rng = random.Random(7)
        def shape(kind):
            x, y = rng.uniform(-30, 30), rng.uniform(-30, 30)
            if kind == "via":
                return copper(via(x, y), LAYERS)
            ends = (x, y, x + rng.uniform(-40, 40), y + rng.uniform(-40, 40))
            turn = rng.choice((rng.uniform(10, 350) * rng.choice((1, -1)), 90, -90, 180))
            return copper(arc(*ends, turn) if kind == "arc" else line(*ends), LAYERS)
        def dots(c, n):
            """(点, 间隔)"""
            if c.arc:
                x, y, r, start, sweep = c.arc
                return [(x + r * math.cos(start + sweep * k / n), y + r * math.sin(start + sweep * k / n)) for k in range(n + 1)], r * abs(sweep) / n
            (x1, y1), (x2, y2) = c.points[0], c.points[-1]
            return [(x1 + (x2 - x1) * k / n, y1 + (y2 - y1) * k / n) for k in range(n + 1)], math.dist(c.points[0], c.points[-1]) / n
        def to(c, u):
            if c.arc:
                return _point_arc(u, c.arc, (c.points[0], c.points[-1]))[0]
            return math.dist(u, c.points[0]) if len(c.points) == 1 else math.dist(u, _foot(u, c.points[0], c.points[-1]))
        for _ in range(40):
            bend = shape("arc")
            u = (rng.uniform(-60, 60), rng.uniform(-60, 60))
            points, step = dots(bend, 20000)
            near = min(math.dist(u, v) for v in points)
            self.assertLessEqual(to(bend, u), near + 1e-9)
            self.assertGreaterEqual(to(bend, u), near - step / 2 - 1e-9)
        for kinds in [("arc", "via"), ("via", "arc"), ("arc", "line"), ("line", "arc"), ("arc", "arc")] * 12:
            a, b = shape(kinds[0]), shape(kinds[1])
            gap, p, q = _gap(a, b)
            self.assertAlmostEqual(math.dist(p, q), gap, 9)
            self.assertAlmostEqual(to(a, p), 0, 9)
            self.assertAlmostEqual(to(b, q), 0, 9)
            walk, other = (b, a) if len(a.points) == 1 else (a, b)
            points, step = dots(walk, 5000)
            near = min(to(other, v) for v in points)
            self.assertLessEqual(gap, near + 1e-9, kinds)
            self.assertGreaterEqual(gap, near - step / 2 - 1e-9, kinds)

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
