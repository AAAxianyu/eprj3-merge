"""认领范围：三种划分方式各有越界和不越界的用例，另有裁决、提交前自查和 Git 里按分支名对应。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import cases, tags                                 # noqa: E402
from test_git import GitCase                                    # noqa: E402
from eprj3_merge import claims                                  # noqa: E402
from eprj3_merge.claims import CLAIMS, outside, shape           # noqa: E402
from eprj3_merge.merge import BadDecision                       # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.records import FormatError, Record             # noqa: E402
from eprj3_merge.resolve import settle                          # noqa: E402

P1, P2, PCB = cases.P1, cases.P2, cases.PCB
BY_PAGE = {"甲": {"pages": ["01_输入"]}, "乙": {"pages": ["02_指示与输出"]}}
BY_AREA = {"甲": {"areas": [{"in": "PCB1", "box": [0, 0, 800, 1000]}]}, "乙": {"areas": [{"in": "PCB1", "box": [800, 0, 1600, 1000]}]}}
BY_PART = {"甲": {"parts": ["J1", "C1", "R1-R2"]}, "乙": {"parts": ["R3-R4", "D1", "C2", "J2"]}}


def edit(*steps, who="ours"):
    e = cases.Edit(who)
    for step in steps:
        step(e)
    return e.project


def found(who, side, people=None, base=None):
    base = base or cases.Edit("base").project
    return claims.check(base, {"ours": (side, who)}, json.dumps(people).encode())[0]


def names(conflicts):
    return [c.what for c in conflicts]


def move(name, x, y):
    return lambda e: e.set(PCB, e.part(PCB, name), x=x, y=y)


class Divisions(unittest.TestCase):
    """按图页、按 PCB 区域、按器件集划分。"""

    def only(self, who, people, project, what, owners, **data):
        (one,) = found(who, project, people)
        self.assertEqual((one.kind, one.what, one.data["owners"]), ("scope", what, owners), one.detail)
        self.assertEqual({k: one.data[k] for k in data}, data)
        return one

    def test_by_page(self):
        own = edit(lambda e: e.value(P1, "R1", "1k"), lambda e: e.add_resistor(P1, 700, 300), move("R1", 640, 720))
        self.assertEqual(names(found("甲", own, BY_PAGE)), [])          # 图页上的器件，到了 PCB 上也是自己的
        one = self.only("甲", BY_PAGE, edit(lambda e: e.value(P2, "R3", "2k")), "器件 R3", ["乙"], page="02_指示与输出")
        self.assertIn("属于 乙 的范围", one.detail)
        self.only("甲", BY_PAGE, edit(move("R3", 860, 720)), "器件 R3", ["乙"], at=[860, 720], page="PCB1")

    def test_by_area(self):
        own = edit(move("R1", 640, 720), lambda e: e.via("GND", 700, 100), lambda e: e.track("GND", 700, 100, 800, 100))
        self.assertEqual(names(found("甲", own, BY_AREA)), [])          # 刚好到边线，算在里面
        self.only("甲", BY_AREA, edit(lambda e: e.via("GND", 900, 100)), "过孔 GND (900,100)", ["乙"], at=[900, 100])
        self.only("甲", BY_AREA, edit(lambda e: e.track("GND", 700, 100, 900, 100)), "走线 GND 层1 (700,100)-(900,100)", ["乙"], at=[900, 100])
        self.only("甲", BY_AREA, edit(move("R1", 900, 100)), "器件 R1", ["乙"], at=[900, 100])       # 自己的器件挪进别人的区域
        one = self.only("甲", BY_AREA, edit(move("R3", 700, 100)), "器件 R3", ["乙"], at=[850, 700], moved_to=[700, 100])       # 别人的器件挪到自己的区域
        self.assertIn("位置 PCB1 (850,700)，已挪到 (700,100)；", one.detail)          # 报的是原来的地方，要写明现在在哪里

    def test_board_outline_is_called_so(self):
        outline = lambda e: next(r for r in e.find(PCB, "POLY") if r.fields["layerId"] == 11)
        one, = found("甲", edit(lambda e: e.set(PCB, outline(e), path=[0, 0, "L", 0, 900, 1600, 900, 1600, 0, 0, 0])), BY_PART)
        self.assertTrue(one.what.startswith("板框（折线 "), one.what)

    def test_by_parts(self):
        (track,) = [r for r in cases.Edit("x").find(PCB, "LINE") if r.fields["netName"] == "LED_A"][:1] or [None]
        thicker = lambda e: e.set(PCB, next(r for r in e.find(PCB, "LINE") if r.id == track.id), width=20)
        own = edit(lambda e: e.value(P1, "R1", "1k"), move("R1", 640, 720), lambda e: e.track("GND", 700, 100, 900, 100))
        self.assertEqual(names(found("甲", own, BY_PART)), ["走线 GND 层1 (700,100)-(900,100)"])     # 没接着自己器件的走线不算自己的
        self.assertEqual(names(found("乙", edit(thicker), BY_PART)), [])                             # 走线接着 R3 和 D1
        self.only("甲", BY_PART, edit(thicker), names(found("甲", edit(thicker), BY_PART))[0], ["乙"])
        self.only("甲", BY_PART, edit(lambda e: e.value(P2, "R3", "2k")), "器件 R3", ["乙"])

    def test_wires_follow_their_parts(self):
        rename = lambda rel, name, pin: lambda e: e.set(rel, e.wire_of(rel, name, pin), value="NEW")
        self.assertEqual(found("甲", edit(rename(P1, "R1", 1)), BY_PART), [])
        (one,) = found("甲", edit(rename(P2, "R3", 1)), BY_PART)
        self.assertEqual(one.data["owners"], ["乙"])
        self.assertIn("导线", one.what)

    def test_adding_to_a_long_wire(self):
        """导线跨着分界线，只在自己这一侧加一段，不算越界；改网络名影响整根，算。"""
        base = cases.Edit("base")
        wire = base.wire_of(P1, "R1", 1).fields["parentId"]
        line, = base.find(P1, "LINE", lineGroup=wire)
        x, y = line.fields["startX"], line.fields["startY"]
        middle = (x + line.fields["endX"]) / 2
        people = {"甲": {"areas": [{"in": "01_输入", "box": [x - 100, y - 100, middle, y + 100]}]}}
        self.assertEqual(found("甲", edit(lambda e: e.add(P1, "LINE", {**line.body, "endX": x, "endY": y + 50})), people), [])
        self.assertEqual(len(found("甲", edit(lambda e: e.set(P1, e.wire_of(P1, "R1", 1), value="NEW")), people)), 1)

    def test_new_parts(self):
        """新器件看位号在不在认领的号段里；用了别人的号段要报，哪怕放在自己的图页上。"""
        people = {"甲": {"pages": ["01_输入"]}, "乙": {"parts": ["R5-R99"]}}
        add = edit(lambda e: e.add_resistor(P1, 700, 300))
        self.assertEqual(found("乙", add, people)[0:], [])
        people["甲"] = {"parts": ["J1"], "areas": [{"in": "01_输入", "box": [0, 0, 5000, 5000]}]}
        (one,) = [c for c in found("甲", add, people) if c.what.startswith("器件")]
        self.assertIn("用了 乙 认领的位号", one.detail)

    def test_settings(self):
        rule = edit(lambda e: e.set(PCB, e.find(PCB, "RULE")[0], ruleState="CHANGED"))
        self.assertEqual(len(found("甲", rule, {"甲": {"areas": BY_AREA["甲"]["areas"]}})), 1)      # 区域不包括整板的设置
        self.assertEqual(found("甲", rule, {"甲": {"settings": True}}), [])
        self.assertEqual(found("甲", rule, {"甲": {"pages": ["PCB1"]}}), [])                       # 认领整块 PCB 就包括
        self.assertEqual(found("甲", rule, {"甲": {"pages": [PCB]}}), [])                          # 写文件路径也行

    def test_new_page(self):
        """新图页可以先认领、后建；没认领的，整页算一处，裁决成 base 就整页退回去。"""
        base, side, other = cases.CASES["new-pages"].build()
        self.assertEqual(names(found("甲", side, {"甲": {"pages": ["03_甲"]}})), [])
        scope = found("甲", side, {"甲": {"parts": ["J1"]}})
        self.assertEqual(names(scope), ["器件 R5", "图页 03_甲"])
        result, sides = settle(base, side, other, {c.id: "base" for c in scope}, scope=scope)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(sides[1].files().keys(), base.files().keys())
        self.assertEqual(sides[1].index.data["profile"]["sheets"].keys(), base.index.data["profile"]["sheets"].keys())

    def test_what_the_editor_does_is_not_a_violation(self):
        """铺铜填充、显示状态、只差舍入的坐标、自动编号都不算改动。"""
        def quiet(e):
            comp = e.part(PCB, "R3")
            e.set(PCB, comp, x=comp.fields["x"] + 0.00001, attrs={**comp.fields["attrs"], "Channel ID": "$9I9"}, zIndex=77)
            for poured in e.find(PCB, "POURED")[:1]:
                e.set(PCB, poured, pourFill=[])
        self.assertEqual(found("甲", edit(quiet), BY_AREA), [])

    def test_what_the_editor_fills_into_an_old_index_is_not_a_violation(self):
        """编辑器保存旧版客户端的工程时，会补上 owner、两张空表，有时把空的 owner.uuid 补成自己的值；原来有值的被改了仍然算。"""
        def index(project, **profile):
            data = json.loads(json.dumps(project.index.data))
            for key, value in profile.items():
                data["profile"].pop(key, None) if value is None else data["profile"].__setitem__(key, value)
            project.index = project.index.with_data(data)
            return project
        filled = {"simSchematics": {}, "simulations": {}}
        for old, new in ((None, ""), ("", "99a5"), (None, "99a5")):
            base = index(cases.Edit("base").project, owner=old if old is None else {"uuid": old}, simSchematics=None, simulations=None)
            self.assertEqual(found("甲", index(edit(), owner={"uuid": new}, **filled), BY_AREA, base), [])
        base = index(cases.Edit("base").project, owner={"uuid": "99a5"})
        self.assertEqual(names(found("甲", index(edit(), owner={"uuid": "别人"}), BY_AREA, base)), ["工程索引 profile.owner.uuid"])
        base = index(cases.Edit("base").project, simSchematics=None, simulations=None)
        self.assertEqual(names(found("甲", index(edit(), simulations={"s1": {"title": "仿真"}}), BY_AREA, base)), ["工程索引 profile.simulations"])

    def test_a_value_changed_and_changed_back(self):
        """编辑器改到一条属性时会去掉空的 groupId、补上 strikeout，值改回去就不算改过；值不一样仍然算。"""
        def back(value):
            def steps(e):
                old = e.attr(P2, "R3", "Name")
                doc = e.doc(P2)
                body = {k: v for k, v in old.body.items() if k != "groupId"} | {"value": value, "strikeout": False, "zIndex": 99}
                doc.records[doc.records.index(old)] = old.replace(body=body)
            return steps
        old = cases.Edit("base").attr(P2, "R3", "Name")
        self.assertEqual(old.fields["groupId"], "")
        self.assertEqual(found("甲", edit(back(old.fields["value"])), BY_PART), [])
        self.assertEqual(names(found("甲", edit(back("10k")), BY_PART)), ["器件 R3"])

    def test_shared_library(self):
        """改了共用的库文档：自己有器件在用就算自己的，另外提示还有谁在用。"""
        def change_footprint(e):
            ref = e.attr(PCB, "R1", "Footprint").fields["value"]
            src = e.project.sources[PCB]
            doc = next(d for d in src.documents if d.uuid == ref)
            pad = next(r for r in doc.live().values() if r.type == "PAD")
            doc.records[doc.records.index(pad)] = pad.replace(body={**pad.body, "centerX": pad.body["centerX"] + 1})
        base, side = cases.Edit("base").project, edit(change_footprint)
        bad, notes = claims.check(base, {"ours": (side, "甲")}, json.dumps(BY_PART).encode())
        self.assertEqual(bad, [])
        self.assertTrue(any("范围外也有器件在用" in n and "R3" in n for n in notes), notes)
        bad, _ = claims.check(base, {"ours": (side, "甲")}, json.dumps({"甲": {"parts": ["J1"]}, "乙": {"parts": ["R1"]}}).encode())
        self.assertEqual([(c.what.split()[0], c.data["owners"]) for c in bad], [("库文档", ["乙"])])


class Decisions(unittest.TestCase):
    def setUp(self):
        self.base = cases.Edit("base").project
        self.ours = edit(lambda e: e.value(P1, "R1", "1k"), move("R3", 860, 720), lambda e: e.via("NEW_NET", 900, 100) or
                         e.add(PCB, "NET", e.find(PCB, "NET")[0].body, '["NET","NEW_NET"]'))
        self.theirs = edit(lambda e: e.value(P2, "R3", "2k"), who="theirs")
        self.scope = claims.check(self.base, {"ours": (self.ours, "甲"), "theirs": (self.theirs, "乙")}, json.dumps(BY_PART).encode())[0]

    def settle(self, decisions):
        return settle(self.base, self.ours, self.theirs, decisions, scope=self.scope)[0]

    def test_each_violation_needs_a_decision(self):
        self.assertEqual(names(self.scope), ["器件 R3", "过孔 NEW_NET (900,100)"])
        result = self.settle({})
        self.assertEqual([c.kind for c in result.conflicts], ["scope", "scope"])
        part, via = (c.id for c in self.scope)
        kept = self.settle({part: "accept", via: "accept"})
        self.assertEqual(kept.conflicts, [])
        self.assertEqual({r["take"] for r in kept.resolved}, {"accept"})
        self.assertEqual(kept.project.files(), settle(self.base, self.ours, self.theirs)[0].project.files())

    def test_base_undoes_only_that_side(self):
        part, via = (c.id for c in self.scope)
        result = self.settle({part: "base", via: "base"})
        self.assertEqual(result.conflicts, [])
        only = edit(lambda e: e.value(P1, "R1", "1k"))
        expected = settle(self.base, only, self.theirs)[0].project
        same = lambda p: {(rel, d.key, i): r.payload for rel, s in p.sources.items() for d in s.documents for i, r in d.live().items()}
        self.assertEqual(same(result.project), same(expected))       # 新建的网络也一并去掉
        self.assertEqual(tags(result.project, P2)["R3"]["Name"].fields["value"], "2k")

    def test_contradiction_is_refused(self):
        """不要 ours 对 R3 的改动，又在同一处冲突里选了 ours。"""
        theirs = edit(move("R3", 870, 730), who="theirs")
        scope = claims.check(self.base, {"ours": (self.ours, "甲"), "theirs": (theirs, "乙")}, json.dumps(BY_PART).encode())[0]
        run = lambda decisions: settle(self.base, self.ours, theirs, decisions, scope=scope)[0]
        clash = next(c for c in run({}).conflicts if c.kind == "field").id
        part, via = (c.id for c in scope)
        with self.assertRaisesRegex(BadDecision, "互相矛盾"):
            run({clash: "ours", part: "base", via: "base"})
        result = run({clash: "theirs", part: "base", via: "base"})
        self.assertEqual(result.conflicts, [])
        comp = next(r for r in result.project.sources[PCB].by_key().values() if r.doc_type == "PCB").live()[self.scope[0].target[2][0][1][0][2]]
        self.assertEqual((comp.fields["x"], comp.fields["y"]), (870, 730))


class Files(unittest.TestCase):
    def test_bad_claims(self):
        for text, said in (("{", "JSON"), ("{}", "对象"), ('{"甲": {"page": []}}', "只接受"), ('{"甲": {"parts": "R1"}}', "列表"),
                           ('{"甲": {"areas": [{"in": "PCB1", "box": [1, 2, 3]}]}}', "box"), ('{"甲": {"parts": ["R9-R1"]}}', "写反"),
                           ('{"甲": {"parts": ["R1-C9"]}}', "写反"), ('{"甲": {"settings": 1}}', "true")):
            with self.subTest(text), self.assertRaisesRegex(FormatError, said):
                claims.load(text.encode())

    def test_overlaps_and_typos_are_mentioned(self):
        people = {"甲": {"pages": ["01_输入", "没有这页"], "areas": [{"in": "PCB1", "box": [900, 0, 0, 1000]}], "parts": ["R1-R3"]},
                  "乙": {"pages": ["01_输入"], "areas": BY_AREA["乙"]["areas"], "parts": ["R3"]}}
        base = cases.Edit("base").project
        notes = claims.check(base, {"ours": (base, "甲")}, json.dumps(people).encode())[1]
        text = "\n".join(notes)
        for part in ("重叠的图页或 PCB 01_输入", "重叠的区域，在 PCB1", "重叠的器件 R3", "没有这页"):
            self.assertIn(part, text)

    def test_a_part_claimed_inside_someone_elses_page(self):
        """一人按位号、另一人按图页或区域认领了同一个器件，也提示；只提示，两个人改都不算越界。三个人时两两都比。"""
        base, side = cases.Edit("base").project, edit(lambda e: e.value(P2, "R3", "2k"))
        people = {"甲": {"pages": ["01_输入"], "parts": ["R3"]}, "乙": {"pages": ["02_指示与输出"]}, "丙": {"areas": BY_AREA["乙"]["areas"], "parts": ["D1"]}}
        bad, notes = claims.check(base, {"ours": (side, "甲")}, json.dumps(people).encode())
        self.assertEqual((bad, found("乙", side, people)), ([], []))
        self.assertEqual(sorted(notes), sorted([
            "甲 按位号认领的 R3 也在 乙 认领的 02_指示与输出里，两个人都可以改",
            "甲 按位号认领的 R3 也在 丙 认领的 PCB1 的区域里，两个人都可以改",
            "丙 按位号认领的 D1 也在 乙 认领的 02_指示与输出里，两个人都可以改"]))
        self.assertEqual(claims.check(base, {"ours": (side, "乙")}, json.dumps(BY_PART).encode())[1], [])     # 都按位号分，没有重叠

    def test_shapes(self):
        rec = lambda kind, **f: Record.new(kind, "a", 1, f)
        box = [(0, 0, 10, 10)]
        for body, ok in (({"path": ["R", 0, 10, 10, 10, 0, 0]}, True), ({"path": ["R", 0, 0, 10, 10, 0, 0]}, False),       # 左上角起，往 -y 画
                         ({"path": [["CIRCLE", 5, 5, 5]]}, True), ({"path": [["CIRCLE", 5, 5, 6]]}, False),
                         ({"path": [0, 0, "L", 10, 0, 10, 10, "ARC", 90, 0, 10]}, False), ({"path": [2, 2, "ARC", 180, 8, 2, "L", 2, 2]}, False),
                         ({"path": [2, 8, "ARC", 180, 8, 8, "L", 2, 8]}, True)):
            with self.subTest(body):
                self.assertEqual(outside(shape(rec("FILL", **body)), box) is None, ok)
        line = [[(1, 5), (19, 5)]]
        self.assertIsNone(outside(line, [(0, 0, 10, 10), (10, 0, 20, 10)]))        # 两块相接的区域连在一起
        self.assertEqual([round(v, 1) for v in outside(line, [(0, 0, 9, 10), (11, 0, 20, 10)])], [9, 5])       # 中间有缝，报走出去的地方
        self.assertEqual(outside(line, []), (1, 5))


class Outline(unittest.TestCase):
    """写认领范围之前看的概览。"""

    def test_parts_with_their_places(self):
        seen = claims.outline(edit(lambda e: None))
        self.assertEqual([(d["type"], d["title"], d["part_count"]) for d in seen["documents"]],
                         [("PCB", "PCB1", 9), ("SCH_PAGE", "01_输入", 4), ("SCH_PAGE", "02_指示与输出", 5)])
        self.assertEqual(seen["documents"][0]["parts"][1], {"designator": "C2", "x": 1050, "y": 450, "layer": "底层"})
        self.assertEqual(seen["documents"][1]["parts"][2], {"designator": "R1", "value": "10k", "x": 600, "y": 600})

    def test_one_document_by_title_path_or_uuid(self):
        project = edit(lambda e: None)
        whole = {d["title"]: d for d in claims.outline(project)["documents"]}
        for name in ("PCB1", whole["PCB1"]["file"], whole["PCB1"]["uuid"]):
            self.assertEqual(claims.outline(project, name)["documents"], [whole["PCB1"]])
        with self.assertRaisesRegex(FormatError, "没有 PCB9.*01_输入"):
            claims.outline(project, "PCB9")

    def test_a_project_without_pages_says_so(self):
        """有人只提交了工程索引和打包的 .epro2：没有图页和 PCB 可列，照实说出目录里有什么，不报「没有 None」。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "p"
            edit(lambda e: None).save(root)
            for path in [p for p in root.rglob("*") if p.is_file() and p.suffix != ".eprj3"]:
                path.unlink()
            (root / "打包的.epro2").write_bytes(b"PK")
            seen = claims.outline(Project.load(root))
        self.assertEqual(seen["documents"], [])
        self.assertEqual(seen["notes"], ["工程里没有图页和 PCB 的源文件（.esch2、.epcb2）；索引以外只有 打包的.epro2"])

    def test_large_projects_list_parts_only_on_request(self):
        project, limit = edit(lambda e: None), claims.MANY
        self.addCleanup(setattr, claims, "MANY", limit)
        claims.MANY = 17
        seen = claims.outline(project)
        self.assertFalse(any("parts" in d for d in seen["documents"]))
        self.assertIn("只给了数量", seen["notes"][0])
        self.assertEqual(len(claims.outline(project, "PCB1")["documents"][0]["parts"]), 9)


class InGit(GitCase):
    def begin(self, people=BY_PART, theirs=None, ours=None, name="乙"):
        base = cases.Edit("base").project
        base.others[CLAIMS] = json.dumps(people, ensure_ascii=False).encode()
        sides = [ours or edit(lambda e: e.value(P1, "R1", "1k")), theirs or edit(lambda e: e.value(P1, "R2", "1k"), who="theirs")]
        for side in sides:
            side.others[CLAIMS] = base.others[CLAIMS]
        self.fork([base, *sides])
        self.git("branch", "-m", "other", name)

    def test_branch_named_after_the_person(self):
        self.begin()
        self.assertEqual(self.merge("乙", "--no-verify", "--ours-as", "甲"), 1, self.said)
        self.assertIn("乙（theirs）修改了它", self.said)
        self.assertIn("属于 甲 的范围", self.said)
        self.assertNotIn("甲（ours）", self.said)
        self.assertEqual(self.git("merge", "-s", "eprj3", "-X", "no-verify", "乙", ok=False), 2)       # 策略也认分支名
        self.assertIn("乙（theirs）修改了它", self.said)

    def test_fast_forward_is_checked_too(self):
        self.begin()
        self.git("reset", "-q", "--hard", "HEAD~1")         # main 退回分叉点，没有新提交
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.merge("乙", "--no-verify"), 1, self.said)
        self.assertEqual(self.git("merge", "-s", "eprj3", "--no-ff", "-X", "no-verify", "乙", ok=False), 2, self.said)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_scope_against_something_that_does_not_exist(self):
        self.begin()
        self.assertEqual(self.merge(str(self.repo / self.where), "--base", "没有这个", "--as", "甲", command="scope"), 2)
        self.assertIn("没有这个目录，也不能当作分支", self.said)

    def test_no_names_means_no_check_but_says_so(self):
        self.begin(name="别的分支")
        self.assertEqual(self.merge("别的分支", "--no-verify"), 0, self.said)
        self.assertIn("没有检查越界", self.said)

    def test_changing_the_claims_is_reported(self):
        self.begin()
        self.git("checkout", "-q", "乙")
        path = self.repo / self.where / CLAIMS
        path.write_text(json.dumps({"乙": {"parts": ["R1-R99"]}, "甲": {"parts": ["J1"]}}), encoding="utf-8")
        self.commit("把认领改宽")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.merge("乙", "--no-verify"), 1)
        self.assertIn("认领文件", self.said)
        self.assertIn("器件 R2", self.said)          # 以基线里的认领为准，自己改宽不管用

    def test_check_before_committing(self):
        self.begin()
        self.git("checkout", "-q", "乙")
        where = str(self.repo / self.where)
        self.assertEqual(self.merge(where, "--base", "main", command="scope"), 1, self.said)
        self.assertRegex(self.said, r"（对照和 main 的分叉点 \w{12}）")
        self.assertIn("器件 R2", self.said)
        good = edit(lambda e: e.value(P2, "R3", "2k"))
        good.others[CLAIMS] = (self.repo / self.where / CLAIMS).read_bytes()
        self.put(good)                                  # 还没提交的改动也看得到
        self.assertEqual(self.merge(where, "--base", "main", command="scope"), 0, self.said)
        self.assertEqual(self.merge(where, "--base", "main", "--as", "丙", command="scope"), 2)
        self.assertIn("只有：甲、乙", self.said)


if __name__ == "__main__":
    unittest.main()
