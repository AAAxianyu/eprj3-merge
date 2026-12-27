"""冲突位置的示意图：图上的位置要和报告里的坐标对得上；画不画、画没画成，都不影响合并的结论。"""
import io
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import CommandCase, cases, snapshot                 # noqa: E402
from eprj3_merge import draw                                     # noqa: E402
from eprj3_merge.merge import attributes                         # noqa: E402
from eprj3_merge.placement import placed                         # noqa: E402
from eprj3_merge.records import Document, Record                 # noqa: E402
from eprj3_merge.resolve import settle                           # noqa: E402
from eprj3_merge.verify import _fill_owner, _locate              # noqa: E402
from test_git import GitCase                                     # noqa: E402

SVG = "{http://www.w3.org/2000/svg}"
OURS, THEIRS = draw.COLORS["ours"], draw.COLORS["theirs"]


class Picture:
    """读回一张图，把像素换回 mil。换算只靠图上印的坐标刻度，不用画图的那段代码。"""

    def __init__(self, text: str):
        self.text, self.root = text, ElementTree.fromstring(text)
        self.axes = []
        for axis in "xy":
            ticks = sorted((float(t.get(axis)), float(t.text)) for t in self.root.iter(f"{SVG}text") if t.get("class") == f"tick-{axis}")
            (a, u), (b, v) = ticks[0], ticks[-1]
            self.axes.append((a, u, (v - u) / (b - a)))

    def mil(self, x, y):
        return tuple(u + (at - a) * k for at, (a, u, k) in zip((float(x), float(y)), self.axes))

    def marks(self):
        """[(写明的坐标, 圆心实际在哪里)]"""
        return [((float(g.get("data-x")), float(g.get("data-y"))), self.mil(g.find(f"{SVG}circle").get("cx"), g.find(f"{SVG}circle").get("cy")))
                for g in self.root.iter(f"{SVG}g") if g.get("class") == "marker"]

    def shapes(self, kind, color):
        return [[self.mil(*p.split(",")) for p in s.get("points").split()] for s in self.root.iter(f"{SVG}{kind}")
                if color in (s.get("fill"), s.get("stroke"))]


def near(case, one, two, places=0.05):
    case.assertEqual(len(one), len(two))
    for a, b in zip(one, two):
        case.assertAlmostEqual(a, b, delta=places)


class Places(unittest.TestCase):
    def draw(self, name):
        result, _ = settle(*cases.CASES[name].build())
        shot, = draw.shots(result, None)
        return result.conflicts[-1], Picture(draw.picture(result, shot)), result

    def test_crossing(self):
        conflict, seen, _ = self.draw("crossing")
        (said, at), = seen.marks()
        self.assertEqual(said, (conflict.data["x"], conflict.data["y"]))
        near(self, at, said)
        self.assertIn("(630, 360)", seen.text)
        for color, ends in ((OURS, [(630, 450), (630, 330)]), (THEIRS, [(250, 480), (820, 300)])):     # 报告里写的两段走线
            line, = seen.shapes("polyline", color)
            for point, end in zip(line, ends):
                near(self, point, end, 0.5)

    def test_stacked_parts(self):
        """标记落在两边各一个焊盘里面，焊盘的位置和叠放检查算的相同（那一套和编辑器核对过）。"""
        conflict, seen, result = self.draw("stacked-parts")
        place, = conflict.data["places"]
        (said, at), = seen.marks()
        self.assertEqual(said, (place["x"], place["y"]))
        near(self, at, said)
        src = result.project.sources[cases.PCB]
        parts = placed(next(d for d in src.documents if d.doc_type == "PCB"), {d.uuid: d.live() for d in src.documents if d.doc_type == "FOOTPRINT"})
        for color, rid in zip((OURS, THEIRS), conflict.data["records"]):
            drawn = [p for p in seen.shapes("polygon", color) if len(p) == 4][-2:]           # 外形在前，两个焊盘在后
            boxes = lambda shapes: sorted((min(x for x, _ in p), min(y for _, y in p), max(x for x, _ in p), max(y for _, y in p)) for p in shapes)
            expected = boxes(p for _, _, pieces in parts[rid].pads for p in pieces)
            for one, two in zip(boxes(drawn), expected):
                near(self, one, two)
            self.assertTrue(any(a <= at[0] <= c and b <= at[1] <= d for a, b, c, d in boxes(drawn)))

    def test_same_way_up_as_the_editor(self):
        """x 向右、y 向上，和编辑器里一样；SVG 的 y 是朝下的，漏了翻转刻度也会跟着错，数值上看不出来。"""
        _, seen, _ = self.draw("crossing")
        (_, _, right), (_, _, down) = seen.axes
        self.assertGreater(right, 0)
        self.assertLess(down, 0)
        self.assertAlmostEqual(right, -down, places=3)              # 横竖一样比例

    def test_legend_matches_the_colors(self):
        conflict, seen, _ = self.draw("crossing")
        items = list(seen.root)
        legend = {(items[n + 1].text or "").split("：")[0]: r.get("fill") for n, r in enumerate(items[:-1]) if r.get("rx") == "2"}
        self.assertEqual(legend, {"ours": OURS, "theirs": THEIRS})

    def test_every_drawing_says_what_it_is(self):
        for name in ("crossing", "stacked-parts"):
            _, seen, _ = self.draw(name)
            self.assertIn("不是编辑器截图", seen.text)
            self.assertIn("别的铜层、铺铜、填充、丝印没有画", seen.text)
            self.assertIn("两边合起来的样子", seen.text)

    def test_only_what_is_in_view_is_written(self):
        """大板子上，画面以外的对象不写进文件。"""
        _, seen, _ = self.draw("stacked-parts")
        x0, y0, x1, y1 = 1000 - 260, 600 - 160, 1000 + 260, 600 + 160
        for s in (*seen.root.iter(f"{SVG}polyline"), *seen.root.iter(f"{SVG}polygon")):
            points = [seen.mil(*p.split(",")) for p in s.get("points").split()]
            if s.get("stroke") != "#111827":        # 板框除外
                self.assertTrue(any(x >= x0 for x, _ in points) and any(x <= x1 for x, _ in points)
                                and any(y >= y0 for _, y in points) and any(y <= y1 for _, y in points), points)


class Violations(unittest.TestCase):
    """复验报出的新增 DRC 违例。违例是按原生 DRC 的格式造的，没有开编辑器。"""

    def seen(self, name, first, second, at, **more):
        result, _ = settle(*cases.CASES[name].build())
        doc = next(d for d in result.project.sources[cases.PCB].documents if d.doc_type == "PCB")
        pick = lambda find: next(r.id for r in doc.live().values() if r.type in ("LINE", "VIA") and find(r.fields)) if callable(find) else find(doc)
        item = {"errorType": "Clearance Error", "position": {"x": at[0], "y": at[1]}, "layerIds": [1], "minDistance": 0.3, "clearance": 0.6,
                "obj1": pick(first), "obj1Type": "Track", "obj2": pick(second), "obj2Type": "Track", **more}
        violation = _locate(item, doc.uuid, result, _fill_owner(result.project)[doc.uuid])
        return result, SimpleNamespace(checks=[SimpleNamespace(violations=[violation])])

    def test_two_tracks_too_close(self):
        result, verification = self.seen("too-close", lambda f: f.get("startX") == 1080 and f.get("endX") == 1250, lambda f: f.get("startY") == 627, (1225, 633.5))
        shot, = draw.shots(result, verification)
        self.assertEqual((shot.name, shot.id, set(shot.whose.values())), ("drc-1", None, {"ours", "theirs"}))
        seen = Picture(draw.picture(result, shot))
        (said, at), = seen.marks()
        self.assertEqual(said, (1225, 633.5))
        near(self, at, said)
        self.assertRegex(seen.text, r"间距 \S+ mm，要求 \S+ mm")
        self.assertEqual([len(seen.shapes("polyline", c)) for c in (OURS, THEIRS)], [1, 1])

    def test_one_pad_of_a_part(self):
        """违例写的是某个焊盘时，只给那一个焊盘上色，别的焊盘和外形照旧是灰的。"""
        result, _ = settle(*cases.CASES["swapped-footprint"].build())
        src = result.project.sources[cases.PCB]
        doc = next(d for d in src.documents if d.doc_type == "PCB")
        part, used = next((rid, a["Footprint"].fields["value"]) for rid, a in attributes(doc.live()).items() if "Designator" in a and a["Designator"].fields["value"] == "R3")
        pad = next(r.id for d in src.documents if d.uuid == used for r in d.live().values() if r.type == "PAD")
        track = next(r.id for r in doc.live().values() if r.type == "LINE")
        result, verification = self.seen("swapped-footprint", lambda f: True, lambda f: True, (850, 600))
        verification.checks[0].violations[0]["objects"] = [{"record": track, "from": None, "what": "原有的 走线"}, {"record": part + pad, "from": "ours", "what": "ours 改过的 焊盘"}]
        shot, = draw.shots(result, verification)
        seen = Picture(draw.picture(result, shot))
        filled = [s for s in seen.root.iter(f"{SVG}polygon") if s.get("fill") == OURS]
        rings = [s for s in seen.root.iter(f"{SVG}polygon") if s.get("stroke") == OURS and s.get("fill") == "none"]
        self.assertEqual((len(filled), len(rings)), (1, 1))         # 这个焊盘，和它的孔的轮廓
        self.assertNotEqual(seen.root.findall(f".//{SVG}polygon")[-1].get("fill"), "#ffffff")      # 孔不再盖在最上面

    def hole_and_pad(self):
        """甲把 R3 换成直插封装，乙把 R4 挪过来，R4 的 1 脚焊盘正压在 R3 的 1 脚的孔上：违例写的是这个孔和这个焊盘。"""
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        cases._swap_footprint(edits[1])
        result, _ = settle(*(e.project for e in edits))
        src = result.project.sources[cases.PCB]
        doc = next(d for d in src.documents if d.doc_type == "PCB")
        found = {a["Designator"].fields["value"]: (rid, a["Footprint"].fields["value"]) for rid, a in attributes(doc.live()).items() if "Designator" in a}
        parts = placed(doc, {d.uuid: d.live() for d in src.documents if d.doc_type == "FOOTPRINT"})
        number, _, (ring, *_) = parts[found["R3"][0]].pads[0]
        cx, cy = (min(v) / 2 + max(v) / 2 for v in zip(*ring))
        edits[2].move("R4", cx + 30, cy)
        result, _ = settle(*(e.project for e in edits))
        doc = next(d for d in result.project.sources[cases.PCB].documents if d.doc_type == "PCB")
        first = lambda name: found[name][0] + next(r.id for d in src.documents if d.uuid == found[name][1] for r in d.live().values() if r.type == "PAD")
        item = {"errorType": "Safe Spacing", "position": {"x": cx, "y": cy}, "layerIds": [1], "minDistance": 0, "clearance": 0.6,
                "obj1": first("R3"), "obj1Type": "Hole", "obj2": first("R4"), "obj2Type": "SMD Pad"}
        violation = _locate(item, doc.uuid, result, _fill_owner(result.project)[doc.uuid])
        shot, = [s for s in draw.shots(result, SimpleNamespace(checks=[SimpleNamespace(violations=[violation])])) if s.id is None]
        return shot, Picture(draw.picture(result, shot))

    def test_a_hole_in_a_violation_is_drawn_on_top_and_see_through(self):
        """孔参与违例时，孔用那一边的颜色、半透明、画在最上面；它外面的铜照旧是灰的。对方的焊盘伸进孔里的那一段看得见。"""
        shot, seen = self.hole_and_pad()
        self.assertEqual(len(shot.holes), 1)
        polygons = seen.root.findall(f".//{SVG}polygon")
        color = draw.COLORS[shot.whose[next(iter(shot.holes))]]
        bore, = [p for p in polygons if p.get("fill") == color]
        self.assertEqual((bore.get("fill-opacity"), bore.get("stroke")), ("0.3", color))
        other, = {draw.COLORS[w] for w in shot.whose.values()} - {color}
        self.assertGreater(polygons.index(bore), max(polygons.index(p) for p in polygons if p.get("fill") == other))
        self.assertFalse([p for p in polygons[polygons.index(bore):] if p.get("fill") == "#ffffff"])
        swatch = next(r for r in seen.root.iter(f"{SVG}rect") if r.get("rx") == "2" and r.get("stroke") == color)
        self.assertEqual(swatch.get("fill-opacity"), "0.3")         # 图例和图上的孔一个样子


    def test_not_drawn_when_an_object_cannot_be(self):
        """有一个对象画不出来（例如铺铜），整张不画，说一句。"""
        result, verification = self.seen("too-close", lambda f: f.get("startX") == 1080 and f.get("endX") == 1250, lambda f: f.get("startY") == 627, (1225, 633.5))
        pour = next(r.id for d in result.project.sources[cases.PCB].documents for r in d.live().values() if r.type == "POUR")
        verification.checks[0].violations[0]["objects"][1] |= {"record": pour}
        said = []
        self.assertEqual(draw.save(result, verification, Path("不会建的目录"), "x", str, said.append), [])
        self.assertIn("没有画图：画不出", said[0])
        self.assertFalse(Path("不会建的目录").exists())

    def test_fills_belong_to_their_own_board(self):
        """几块 PCB 可以用同样的填充块 id（真实工程里见过）；违例里的填充块归到本板的铺铜上。"""
        project = cases.Edit("base").project
        src = project.sources[cases.PCB]
        doc = next(d for d in src.documents if d.doc_type == "PCB")
        poured = next(r for r in doc.live().values() if r.type == "POURED")
        copy = [Record({**r.head, "id": '["POURED","0000000000000001"]'}, r.payload) if r.id == poured.id else r for r in doc.records]
        src.documents.append(Document(doc.head.replace(body={**doc.head.body, "uuid": "0000000000000002"}), copy))
        fills, part = _fill_owner(project), poured.fields["pourFill"][0]["id"]
        self.assertEqual((fills[doc.uuid][part], fills["0000000000000002"][part]), ("铺铜:" + json.loads(poured.id)[1], "铺铜:0000000000000001"))


class Stacked(unittest.TestCase):
    def test_parts_exactly_on_top_of_each_other(self):
        """甲把 R3、乙把 R4 挪到同一个位置，两个电阻一模一样：后列出的那个只画虚线轮廓，图例也这样画。"""
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        edits[1].move("R3", 1000, 600)
        edits[2].move("R4", 1000, 600)
        result, _ = settle(*(e.project for e in edits))
        shot, = [s for s in draw.shots(result, None) if "叠在一起" in s.title]
        seen = Picture(draw.picture(result, shot))
        mine, other = (shot.whose[i] for i in shot.whose)
        late = draw.COLORS[other]
        self.assertTrue(seen.shapes("polygon", late))
        for p in seen.root.iter(f"{SVG}polygon"):
            if late in (p.get("fill"), p.get("stroke")):
                self.assertEqual((p.get("fill"), p.get("stroke-dasharray")), ("none", "6 4"))
        self.assertTrue([p for p in seen.root.iter(f"{SVG}polygon") if p.get("fill") == draw.COLORS[mine]])
        self.assertIn("（虚线）", seen.text)
        swatch = next(r for r in seen.root.iter(f"{SVG}rect") if r.get("rx") == "2" and r.get("stroke") == late)
        self.assertEqual(swatch.get("fill"), "none")
        _, crossing = Places().draw("stacked-parts")[:2]
        self.assertNotIn("（虚线）", crossing.text)          # 只是部分叠着的，照常画

class Unplaced(unittest.TestCase):
    def test_problems_without_a_place_are_mentioned(self):
        """飞线、整块板的网表错误没有坐标，画不了图；标准错误里说一句，不建目录。"""
        result, _ = settle(*cases.CASES["separate"].build())
        lines = ["网络 OUT 多了 1 条飞线（未布通）", "Netlist Error（编辑器的说明：PCB and schematic netlist does not match.）"]
        check = SimpleNamespace(violations=[{"rule": "Netlist Error", "objects": []}], unplaced=lines)
        said = []
        self.assertEqual(draw.save(result, SimpleNamespace(checks=[check]), Path("不会建的目录"), "x", str, said.append), [])
        self.assertEqual(said, ["复验里有 2 处问题没有坐标，没有画图：" + "；".join(lines)])
        self.assertFalse(Path("不会建的目录").exists())


class Option(CommandCase):
    def test_nothing_else_changes(self):
        """画不画，结论、退出码和报告的其余内容都一样；没有可画的就不建目录。"""
        folder = self.root / "图"
        for name, pictures in (("crossing", 1), ("stacked-parts", 1), ("same-field", 0)):
            with self.subTest(name):
                reports = []
                for more in ((), ("--draw", str(folder))):
                    for side in ("base", "ours", "theirs"):
                        shutil.rmtree(self.root / side, ignore_errors=True)
                    code, text = self.run_case(name, "--no-verify", *more)
                    reports.append((code, json.loads(self.report.read_text(encoding="utf-8"))))
                (_, plain), (_, drawn) = reports
                self.assertEqual((reports[0][0], reports[1][0]), (1, 1))
                self.assertEqual((plain.pop("drawings"), len(drawn["drawings"])), ([], pictures))
                for item in drawn.pop("drawings"):
                    self.assertTrue(Path(item["file"]).is_file())
                    self.assertIn(f"     图：{item['file']}\n", text)
                    self.assertEqual(item["id"], drawn["conflicts"][0]["id"])
                self.assertIn("--draw", drawn.pop("next_command"))
                plain.pop("next_command")
                self.assertEqual(plain, drawn)
                self.assertEqual(folder.exists(), bool(pictures))
                shutil.rmtree(folder, ignore_errors=True)

    def test_text_files_end_lines_with_lf(self):
        """报告、待填的裁决文件和示意图在 Windows 上也只用 \\n 换行，同一输入写出同一串字节。

        Windows 上没指定换行就按 \\r\\n 写。这里把这个行为装到 io.open 上，在 macOS 和 Linux 上也能查出漏写的地方。"""
        real = io.open

        def windows_open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, *more, **named):
            if "b" not in mode and set(mode) & set("wax") and newline is None:
                newline = "\r\n"
            return real(file, mode, buffering, encoding, errors, newline, *more, **named)

        folder, template = self.root / "图", self.root / "裁决.json"
        with mock.patch("io.open", windows_open):
            code, text = self.run_case("crossing", "--no-verify", "--draw", str(folder), "--resolve-template", str(template))
        self.assertEqual(code, 1, text)
        files = [self.report, template, *folder.iterdir()]
        self.assertEqual(len(files), 3, text)
        for file in files:
            self.assertNotIn(b"\r", file.read_bytes(), file.name)

    def test_refuses_to_write_into_a_project(self):
        self.run_case("crossing", "--no-verify")
        before = snapshot(self.root / "ours")
        for folder in (self.root / "ours", self.root / "ours" / "图", self.root / "out", self.report):
            code, text = self.run_case("crossing", "--no-verify", "--draw", str(folder))
            self.assertEqual(code, 2, text)
            self.assertIn("--draw", text)
        self.assertEqual(snapshot(self.root / "ours"), before)

    def test_keeps_files_it_did_not_draw(self):
        folder = self.root / "图"
        self.run_case("crossing", "--no-verify", "--draw", str(folder))
        file, = folder.iterdir()
        first = file.read_bytes()
        self.assertEqual(self.run_case("crossing", "--no-verify", "--draw", str(folder))[0], 1)       # 自己画的可以重画，内容相同
        self.assertEqual(file.read_bytes(), first)
        file.write_text("<svg>别人的图</svg>", encoding="utf-8")
        code, text = self.run_case("crossing", "--no-verify", "--draw", str(folder))
        self.assertEqual((code, file.read_text(encoding="utf-8")), (1, "<svg>别人的图</svg>"))
        self.assertIn("没有覆盖", text)

    def test_a_failure_changes_nothing(self):
        with mock.patch.object(draw, "picture", side_effect=ZeroDivisionError):
            code, text = self.run_case("crossing", "--no-verify", "--draw", str(self.root / "图"))
        self.assertEqual(code, 1)
        self.assertIn("没有画图：ZeroDivisionError", text)
        self.assertIn("冲突 1 处（overlap 1）", text)


class InGit(GitCase):
    def test_folder_is_relative_to_where_the_user_is(self):
        self.fork("crossing")
        inner = self.repo / "说明"
        inner.mkdir()
        done = subprocess.run(["git", "merge", "-s", "eprj3", "-X", "no-verify", "-X", "draw=图", "other"], cwd=inner, env=self.env, capture_output=True, encoding="utf-8")
        self.assertNotEqual(done.returncode, 0)
        file, = (inner / "图").iterdir()
        self.assertRegex(done.stdout, rf"图：图[/\\]{re.escape(file.name)}")


if __name__ == "__main__":
    unittest.main()
