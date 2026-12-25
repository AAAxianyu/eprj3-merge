"""需要嘉立创EDA专业版客户端的测试：案例工程走完整的 merge 流程。

    python3 -m unittest discover -s tests/editor -v

客户端不在时整个文件跳过。每个用例要开几个无界面会话，全部跑完约 30 分钟。
"""
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import CommandCase, cases, snapshot, tags          # noqa: E402
from test_git import GitCase                                    # noqa: E402
from test_mcp import MODERN, Client                             # noqa: E402
from test_skill import scripts                                  # noqa: E402
from eprj3_merge import cli, eda                                # noqa: E402
from eprj3_merge import claims                                  # noqa: E402
from eprj3_merge.claims import CLAIMS                           # noqa: E402
from eprj3_merge.merge import merge_projects                    # noqa: E402
from eprj3_merge.observe import LIST, observe                   # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.resolve import settle                          # noqa: E402
from eprj3_merge.verify import verify                           # noqa: E402


# 在编辑器里改动并保存用的脚本，只用公开的扩展接口
EDITING = """
const {pages, old, new: now} = __CLI__.args;
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function open(uuid) {
  const tab = await eda.dmt_EditorControl.openDocument(uuid);
  if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab, 60000)) throw new Error('打不开 ' + uuid);
  await eda.dmt_EditorControl.activateDocument(tab);
}
async function until(read) {
  for (let i = 0; i < 20; i++) {
    const got = await read();
    if (got && got.length) return got;
    await sleep(500);
  }
  throw new Error('一直读不到');
}
"""
MOVE = """
await open(pages[0]);
const [part] = await until(async () => (await eda.pcb_PrimitiveComponent.getAll() || []).filter(c => c.getState_Designator() === old));
await eda.pcb_PrimitiveComponent.modify(part.getState_PrimitiveId(), now);
await sleep(1000);
if (!await eda.pcb_Document.save()) throw new Error('没有保存');
await sleep(1500);
return true;
"""
RENAME = """
let count = 0;
for (const page of pages) {
  await open(page);
  const wires = await until(async () => (await eda.sch_PrimitiveWire.getAll() || []).filter(w => w.getState_Net() === old));
  for (const wire of wires) {
    await eda.sch_PrimitiveWire.modify(wire.getState_PrimitiveId(), {net: now});
    count++;
  }
  if (!await eda.sch_Document.save()) throw new Error('没有保存');
  await sleep(1500);
}
return count;
"""


def sessions(root: Path) -> set[str]:
    """打开着 root 下面的工程的会话；CLI 会把已关闭的也列出来。客户端可能还有别人在用，所以只数自己的。"""
    return {s["sessionId"] for s in eda.call("session", "list")
            if s["status"] != "closed" and Path(s.get("path") or "/").is_relative_to(root.resolve())}


def setUpModule():
    try:
        eda.call("doctor")
    except (eda.EdaError, OSError) as exc:
        print(f"\n跳过需要客户端的测试：{exc}", file=sys.stderr)
        raise unittest.SkipTest(f"客户端不可用：{exc}")


class Editor(CommandCase):
    def merge(self, name, *options, out=None):
        code, text = self.run_case(name, *options, out=out)
        return code, text, json.loads(self.report.read_text(encoding="utf-8"))

    def setUp(self):
        """临时副本都放在这个测试自己的目录里，才分得清哪些会话是自己开的。
        MCP 服务也拿到这个改过的 TMPDIR，顺便检验它仍然能找到正开着的客户端。"""
        super().setUp()
        self.scratch = self.root / "临时副本"
        self.scratch.mkdir()
        self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
        tempfile.tempdir = str(self.scratch)
        self.env = {name: str(self.scratch) for name in ("TMPDIR", "TEMP", "TMP")}

    def failed(self, report) -> list[str]:
        self.assertIsNotNone(report["verification"], report["status"])      # 退出码 4：没有做成复验，写出原因
        return [c["name"] for c in report["verification"]["checks"] if not c["ok"]]

    def fresh(self):
        """同一个测试里换一个用例之前，换一个空目录。"""
        self.root = self.root / "下一个"
        self.root.mkdir()

    def test_sample_project_is_clean(self):
        """案例工程本身：格式校验通过，原样打开不会被改写，没有 DRC 违例。"""
        base = Project.load(cases.BASE)
        seen = observe(base, {d.uuid for rel in (cases.P1, cases.P2) for d in base.sources[rel].documents})
        self.assertEqual(seen.changed_on_open, [])
        self.assertEqual([sum(c.values()) for c in (*seen.pcb_drc.values(), *seen.ratlines.values())], [0, 0])
        for rel in base.sources:
            self.assertTrue(eda.validate(cases.BASE / rel, lenient=True)["ok"], rel)

    def test_separate_changes(self):
        code, _, report = self.merge("separate")
        self.assertEqual((code, self.failed(report)), (0, []))
        out = Project.load(self.root / "out")
        self.assertEqual(tags(out, cases.P1)["R1"]["Name"].fields["value"], "12k")
        self.assertEqual(sessions(self.root), set(), "自己开的会话应该都已关闭")

    def test_both_add_and_output_is_reproducible(self):
        for name in ("out", "again"):
            code, _, report = self.merge("both-add", out=self.root / name)
            self.assertEqual((code, self.failed(report)), (0, []))
            self.assertEqual(report["repoured"], [cases.PCB])
        self.assertEqual(snapshot(self.root / "out"), snapshot(self.root / "again"))

    def test_same_part(self):
        self.assertEqual(self.merge("same-part")[0], 0)

    def test_rule_limits_from_both_sides_take_effect(self):
        """甲改最小线宽、乙改最大线宽：合并后各画一段过窄和过宽的走线，原生 DRC 按新的限值各报一处，按原来的限值都不报。"""
        code, _, report = self.merge("rule-limits")
        self.assertEqual((code, self.failed(report)), (0, []))
        found = []
        for project in (Project.load(cases.BASE), Project.load(self.root / "out")):
            edit = cases.Edit("x")
            edit.project = project
            for y, width in ((850, 5.5), (950, 70)):
                edit.track("GND", 100, y, 200, y)
                edit.set(cases.PCB, edit.find(cases.PCB, "LINE", startY=y, endY=y)[0], width=width)
            seen = observe(project, set())
            found.append(sum(n for counts in seen.pcb_drc.values() for key, n in counts.items() if key[0] == "Track Error"))
        self.assertEqual(found, [0, 2], seen.pcb_drc)

    def test_renumber(self):
        code, _, report = self.merge("same-designator", "--renumber")
        self.assertEqual((code, self.failed(report)), (0, []))
        self.assertIn("R6", tags(Project.load(self.root / "out"), cases.P2))

    def test_renumber_on_schematic_and_pcb(self):
        code, text, report = self.merge("same-designator-pcb", "--renumber")
        self.assertEqual((code, self.failed(report)), (0, []))
        self.assertIn("合并后共 0 条", text)        # 原理图与 PCB 对不上时，DRC 会有一条网表不一致

    def test_auto_numbers_when_both_sides_grow_the_schematic(self):
        """同一页各加一个器件、各新建一页：后面的自动编号会移动，PCB 里存的要跟着改，否则 DRC 报网表不一致。"""
        for name in ("same-page-pcb", "new-pages"):
            with self.subTest(name):
                code, text, report = self.merge(name, "--renumber", out=self.root / name)
                self.assertEqual((code, self.failed(report)), (0, []))
                self.assertIn("合并后共 0 条", text)
                self.assertIn("Channel ID", text)

    def rejected(self, name, check, *words):
        out = self.root / "work"
        cases.CASES[name].build()[0].save(out)
        before = snapshot(out)
        code, _, report = self.merge(name, out=out)
        self.assertEqual((code, self.failed(report)), (3, [check]))
        self.assertEqual(snapshot(out), before)
        problems = " ".join(p for c in report["verification"]["checks"] for p in c["problems"])
        for word in words:
            self.assertIn(word, problems)

    def drc(self, *copies):
        """跳过合并阶段的检查，直接复验，返回新增的 DRC 违例。"""
        seen = verify(*copies, merge_projects(*copies))
        self.assertEqual([c.name for c in seen.checks if not c.ok], ["DRC 只看新增"])
        return next(c.violations for c in seen.checks if not c.ok)

    def test_crossing_point_agrees_with_the_editor(self):
        """合并阶段离线算出的交点、层和两段走线，与原生 DRC 报的一致。"""
        copies = cases.CASES["crossing"].build()
        c, = settle(*copies)[0].conflicts
        v, = self.drc(*copies)
        self.assertEqual((v["rule"], v["gap_mm"], v["layers"]), ("Safe Spacing", 0, c.data["layers"]))
        self.assertAlmostEqual(v["x"], c.data["x"], 3)
        self.assertAlmostEqual(v["y"], c.data["y"], 3)
        self.assertEqual({(o["record"], o["from"]) for o in v["objects"]}, set(zip(c.data["records"], c.data["from"])))

    def test_crossing_shapes_agree_with_the_editor(self):
        """过孔压线、圆弧、没有网络的走线：离线找到的碰撞和 DRC 报的一一对应。"""
        shape = {"partitionId": "", "groupId": 0, "layerId": 1, "width": 10, "locked": False, "zIndex": -1}
        def ours(e):
            e.via("GND", 300, 850)
            e.track("", 100, 850, 200, 850)
            for x, angle in ((600, 90), (1100, -90)):
                e.add(cases.PCB, "ARC", {**shape, "netName": "GND", "startX": x, "startY": 830, "endX": x + 100, "endY": 830,
                                         "angle": angle, "arcType": "DOT"})
        def theirs(e):
            for x, y in ((310, 850), (150, 850), (650, 810), (1150, 850)):
                e.track("VIN", x, y - 15, x, y + 15)
        edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
        ours(edits[1]), theirs(edits[2])
        copies = [e.project for e in edits]
        mine = {frozenset(c.data["records"]): (c.data["x"], c.data["y"]) for c in settle(*copies)[0].conflicts}
        self.assertEqual(len(mine), 4)
        native = {}
        for v in self.drc(*copies):
            if v["rule"] == "Safe Spacing" and v["layers"] == [1]:
                native[frozenset(o["record"] for o in v["objects"])] = (v["x"], v["y"])
        self.assertEqual(mine.keys(), native.keys())
        for pair, (x, y) in native.items():
            self.assertAlmostEqual(mine[pair][0], x, 0)
            self.assertAlmostEqual(mine[pair][1], y, 0)

    def test_tracks_too_close_are_traced_to_both_sides(self):
        """间距不足但没有相交：合并阶段不报，DRC 拦下，并指出两段走线各来自哪一边。"""
        self.rejected("too-close", "DRC 只看新增", "Safe Spacing", "间距 0.076 mm", "ours 改过的 走线 GND", "theirs 改过的 走线 OUT", "顶层")

    def test_moved_parts_and_pours(self):
        """器件换封装、换层、挪到别的导线上，铺铜改边框：该拦的在复验拦下，该合的合并。"""
        self.rejected("swapped-footprint", "DRC 只看新增", "两边都改过的 器件 R3 的 1 脚", "Safe Spacing")
        self.fresh()
        self.rejected("pour-edge", "DRC 只看新增", "网络 GND 多了 1 条飞线")
        self.fresh()
        self.rejected("pin-moved", "逐网络引脚比较", "两边把同一个引脚接到了不同网络", "R4.1")
        for name in ("flipped-away", "pour-and-via", "same-track"):
            with self.subTest(name):
                self.fresh()
                code, text, report = self.merge(name)
                self.assertEqual((code, self.failed(report)), (0, []), text)

    def test_parts_flipped_by_us_and_by_the_editor_are_stored_alike(self):
        """用例里翻面、旋转是脚本写的；和编辑器自己改、自己保存的逐项对照。"""
        base = Project.load(cases.BASE)
        base.save(self.root / "ours")
        board = next(d.uuid for d in base.sources[cases.PCB].documents if d.doc_type == "PCB")
        for name, layer, angle in (("R2", 2, 0), ("D1", 1, 90), ("R4", 2, 90)):
            self.in_editor("ours", MOVE, pages=[board], old=name, new={"layer": layer, "rotation": angle})
        edit = cases.Edit("ours")
        edit.move("R2", 600, 450, 0, 2), edit.move("D1", 1050, 700, 90), edit.move("R4", 850, 300, 90, 2)
        saved = Project.load(self.root / "ours")
        for name in ("R2", "D1", "R4"):
            with self.subTest(name):
                pick = lambda tag: {k: tag.fields[k] for k in ("x", "y", "angle", "layerId")}
                self.assertEqual(*(pick(tags(p, cases.PCB)[name]["Designator"]) for p in (saved, edit.project)))

    def test_split_net_needs_a_decision(self):
        """一边拆网络、另一边往原网络上接新引脚：默认不通过；写明留在原网络后通过；写成跟去新网络时仍不通过。"""
        code, text, report = self.merge("split-net")
        self.assertEqual((code, self.failed(report)), (3, ["逐网络引脚比较"]))
        item, = report["conflicts"]
        self.assertEqual((item["kind"], item["net"], item["new_net"], item["moved_by"], item["attached_by"]), ("net-split", "VIN", "VIN_SW", "ours", "theirs"))
        self.assertEqual((item["moved"], item["attached"], item["listed"]), (["C1.1", "R1.1"], ["R2.1"], "pins"))
        file = self.root / "裁决.json"
        for take, expected in (("follow", 3), ("stay", 0)):
            file.write_text(json.dumps({item["id"]: take}), encoding="utf-8")
            code, text, report = self.merge("split-net", "--resolve", str(file))
            self.assertEqual((code, (self.root / "out").exists()), (expected, expected == 0), text)
        self.assertEqual([(r["id"], r["take"], r["attached"]) for r in report["resolved"]], [(item["id"], "stay", ["R2.1"])])

    def test_decision_for_another_input_is_refused_after_verification(self):
        file = self.root / "裁决.json"
        file.write_text(json.dumps({"net-split-0000000000": "stay"}), encoding="utf-8")
        self.assertEqual(self.run_case("split-net", "--resolve", str(file))[0], 2)
        self.assertFalse((self.root / "out").exists())

    def test_decided_conflicts_are_still_verified(self):
        """裁决之后其余检查照常。crossing 取 ours 只放弃了乙的那一段斜线，和它相邻的一段还是改过的，网络断开，照样拦下。"""
        decided = {("crossing", "ours"): ["DRC 只看新增"], ("crossing", "theirs"): [], ("same-field", "theirs"): [], ("same-field", "base"): [],
                   ("renamed-label", "ours"): [], ("deleted-pad", "ours"): [], ("same-designator", "ours"): [],
                   # 叠在一起也确认放行：六项全过，说明这一类只有合并阶段看得见
                   ("stacked-parts", "accept"): [], ("moved-rotated", "ours"): [], ("two-defaults", "theirs"): []}
        for (name, take), bad in decided.items():
            with self.subTest(name=name, take=take):
                self.root = self.root.parent / f"{self.root.name}-{name}-{take}"
                self.root.mkdir()
                self.addCleanup(shutil.rmtree, self.root)
                self.run_case(name, "--no-verify")
                found = json.loads(self.report.read_text(encoding="utf-8"))["conflicts"]
                file = self.root / "裁决.json"
                file.write_text(json.dumps({c["id"]: take for c in found}), encoding="utf-8")
                code, text, report = self.merge(name, "--resolve", str(file))
                self.assertEqual((code, self.failed(report)), (3 if bad else 0, bad), text)

    def test_one_pin_wired_to_two_nets(self):
        """两边各画一根导线把同一个引脚接到不同网络：记录之间没有重叠，靠网表比较拦下。"""
        self.rejected("pin-two-wires", "逐网络引脚比较", "R4.1", "MID", "LED_A")

    def test_second_line_catches_a_renamed_net_on_its_own(self):
        """改名和新增连接相撞，合并阶段就会报冲突；这里跳过那道检查，确认复验单独也拦得住。"""
        copies = cases.CASES["renamed-label"].build()
        seen = verify(*copies, merge_projects(*copies))
        self.assertEqual([c.name for c in seen.checks if not c.ok], ["逐网络引脚比较"])
        text = " ".join(p for c in seen.checks for p in c.problems)
        self.assertIn("R4.1", text)
        self.assertIn("SENSE", text)

    def test_second_line_catches_joined_nets_on_its_own(self):
        """两个已有网络改成同名。跳过合并阶段的检查，复验单独拦下，不靠多出来的飞线；裁决过的放行。"""
        for name, places in (("joined-nets", ["原理图"]), ("joined-nets-pcb", ["原理图", "PCB"])):
            with self.subTest(name):
                copies = cases.CASES[name].build()
                merged = merge_projects(*copies)
                seen = verify(*copies, merged)
                self.assertIn("逐网络引脚比较", [c.name for c in seen.checks if not c.ok])
                self.assertEqual([(c.kind, c.where, c.data["old_nets"]) for c in merged.conflicts], [("net-join", p, ["MID", "OUT"]) for p in places])
                self.assertEqual({c.id for c in merged.conflicts}, {c.id for c in settle(*copies)[0].conflicts})
                self.assertEqual(sorted(merged.conflicts[0].data["pins"]), ["C2.1", "J2.1", "R1.2", "R2.1", "R3.1", "R4.2"])

    def test_joined_nets_after_a_decision(self):
        self.run_case("joined-nets", "--no-verify")
        found = json.loads(self.report.read_text(encoding="utf-8"))["conflicts"]
        file = self.root / "裁决.json"
        file.write_text(json.dumps({c["id"]: "accept" for c in found}), encoding="utf-8")
        code, text, report = self.merge("joined-nets", "--resolve", str(file))
        self.assertEqual((code, self.failed(report)), (0, []), text)
        self.assertEqual([r["pins"] is not None for r in report["resolved"]], [True])

    def in_editor(self, side, code, **args):
        """在编辑器里打开一份工程副本，执行 code 并保存。"""
        with eda.session(next((self.root / side).glob("*.eprj3"))) as session:
            session.retry(LIST)
            return session.run(EDITING + code, args)

    def test_scripts_in_the_skill_work_and_merge(self):
        """Skill 里给 Agent 的几段脚本照抄就能用：两个人各自在编辑器里改动并保存，自查不越界，经 MCP 工具合并并通过复验。"""
        base = Project.load(cases.BASE)
        base.others[CLAIMS] = json.dumps({"甲": {"parts": ["R1", "C1"]}, "乙": {"parts": ["R3", "R4", "D1"], "pages": ["02_指示与输出"], "areas": [
            {"in": "PCB1", "box": [700, 200, 1600, 1000]}]}}, ensure_ascii=False).encode()
        for side in ("base", "ours", "theirs"):
            base.save(self.root / side)
        uuids = {rel: next(d.uuid for d in base.sources[rel].documents if d.doc_type in ("SCH_PAGE", "PCB")) for rel in (cases.P1, cases.P2, cases.PCB)}
        script = scripts()

        def run(side, name, **args):
            with eda.session(next((self.root / side).glob("*.eprj3"))) as session:
                return session.run(script[name], args)
        self.assertEqual(run("ours", "改一个器件的值", page=uuids[cases.P1], part="R1", value="12k"), {"part": "R1", "key": "Name", "value": "12k"})
        self.assertEqual(run("theirs", "挪动、旋转器件，或者翻到另一面", page=uuids[cases.PCB], part="D1", to={"rotation": 90})["rotation"], 90)
        self.assertEqual(run("theirs", "画一段走线", page=uuids[cases.PCB], net="GND", layer=1, **{"from": [1300, 900], "to": [1400, 900]}, width=10)["net"], "GND")
        self.assertEqual(run("theirs", "改网络名", pages=[uuids[cases.P2]], old="OUT", new="SIGNAL"), 2)

        client = Client(env=self.env)
        self.addCleanup(client.close)
        folder = {side: str(self.root / side) for side in ("base", "ours", "theirs", "out")}
        for side, person in (("ours", "甲"), ("theirs", "乙")):
            found = client.call("check_scope", copy=folder[side], base=folder["base"], person=person)["structuredContent"]
            self.assertEqual((found["exit_code"], found["findings"]), (0, []), found["status"])
        merged = client.call("merge_projects", meta={**MODERN, "progressToken": 1}, **folder, ours_as="甲", theirs_as="乙")["structuredContent"]
        self.assertEqual((merged["exit_code"], self.failed(merged)), (0, []), merged["status"])
        self.assertTrue(client.notices)
        self.assertEqual(sessions(self.root), set())

    def test_changing_a_value_leaves_everything_else_alone(self):
        """Skill 里改阻值的脚本只动那一条属性的值：封装、位号位置和别的图元都不变。值写成「={Value}」引用时改的是 Value。"""
        start = cases.Edit("起点")
        name = start.attr(cases.P2, "R4", "Name")
        start.add(cases.P2, "ATTR", {**name.body, "key": "Value", "value": "100", "valueVisible": False})
        start.set(cases.P2, name, value="={Value}")
        page = start.doc(cases.P2).uuid
        skip = {"zIndex", "groupId"}                            # 绘制次序和空的分组标识，编辑器保存时自己会改写
        seen = lambda project: {r.id: {k: v for k, v in r.fields.items() if k not in skip} | {"类型": r.type}
                                for d in project.sources[cases.P2].documents if d.uuid == page for r in d.live().values() if r.type != "DOCHEAD"}
        for part, key in (("R3", "Name"), ("R4", "Value")):
            with self.subTest(part=part):
                start.project.save(self.root / part)
                with eda.session(next((self.root / part).glob("*.eprj3"))) as session:
                    self.assertEqual(session.run(scripts()["改一个器件的值"], {"page": page, "part": part, "value": "2.2k"}), {"part": part, "key": key, "value": "2.2k"})
                before, after = seen(start.project), seen(Project.load(self.root / part))
                changed = {rid: {k for k in {*before.get(rid, {}), *after.get(rid, {})} if before.get(rid, {}).get(k) != after.get(rid, {}).get(k)}
                           for rid in {*before, *after} if before.get(rid) != after.get(rid)}
                self.assertEqual(changed, {start.attr(cases.P2, part, key).id: {"value"}})

    def test_a_value_changed_back_in_the_editor_is_no_trespass(self):
        """改了别人的器件，自查报越界；在编辑器里改回原值再查，就不报了。编辑器会顺手增减空字段，不能算成改动。"""
        base, copy = cases.Edit("起点"), self.root / "甲的副本"
        base.project.save(copy)
        people = json.dumps({"甲": {"pages": ["01_输入"]}, "乙": {"parts": ["R3"]}}).encode()
        for value, bad in (("10k", ["器件 R3"]), (base.attr(cases.P2, "R3", "Name").fields["value"], [])):
            with self.subTest(value=value), eda.session(next(copy.glob("*.eprj3"))) as session:
                session.run(scripts()["改一个器件的值"], {"page": base.doc(cases.P2).uuid, "part": "R3", "value": value})
                found = claims.check(base.project, {"甲": (Project.load(copy), "甲")}, people)[0]
                self.assertEqual([c.what for c in found], bad)
        self.assertNotEqual(snapshot(copy), base.project.files(), "编辑器应该留下了痕迹")

    def test_footprints_apart_after_the_merge(self):
        """起点里 R3 在原理图上是直插、PCB 上是贴片。甲把原理图改成贴片，乙把 PCB 改成直插：两份各自一致，合起来又不一致。"""
        edits = [cases.Edit("起点") for _ in range(3)]         # 同一个名字，共同的起点里加的走线标识才相同
        hdr, smd = (edits[0].attr(cases.PCB, name, "Footprint").fields["value"] for name in ("J1", "R3"))
        for e in edits:
            cases._swap_footprint(e)
        for e in edits[:2]:             # PCB 上仍是贴片；接直插焊盘的两段走线留着，只是悬空
            e.set(cases.PCB, e.attr(cases.PCB, "R3", "Footprint"), value=smd)
        edits[1].set(cases.P2, edits[1].attr(cases.P2, "R3", "Footprint"), value=smd)
        copies = [e.project for e in edits]
        result, _ = settle(*copies)
        self.assertEqual(result.conflicts, [])
        self.assertNotEqual(hdr, smd)
        seen = verify(*copies, result)
        check, = (c for c in seen.checks if c.name == "原理图与 PCB 封装")
        self.assertEqual(check.problems, ["R3：原理图上是 SMD_2P，PCB 上是 HDR_1x2，两份副本里都不是这样"])

    def test_a_cleared_footprint_is_pointed_out(self):
        """写明的封装和器件默认的不同，一边清空了它：原理图上的封装真的变了，和 PCB 不再一致。是那一边自己带来的，提示，不拦。"""
        edits = [cases.Edit("起点") for _ in range(3)]
        for e in edits:
            cases._swap_footprint(e)
        edits[1].set(cases.P2, edits[1].attr(cases.P2, "R3", "Footprint"), value=None)
        edits[2].value(cases.P2, "R4", "1k")
        copies = [e.project for e in edits]
        result, _ = settle(*copies)
        seen = verify(*copies, result)
        self.assertTrue(seen.ok)
        check, = (c for c in seen.checks if c.name == "原理图与 PCB 封装")
        self.assertEqual(check.notes, ["R3：原理图上是 SMD_2P，PCB 上是 HDR_1x2。ours 的副本里就不一致，起点不是这样"])
        used = lambda project: {p["Designator"]: p["FootprintName"] for props in observe(project, set()).props.values() for p in props.values() if "Default" == p.get("PCB Layer")}
        self.assertEqual([used(p).get("R3") for p in (copies[0], result.project)], ["HDR_1x2", "SMD_2P"])

    def merging_in_the_service(self) -> Client:
        """经 MCP 服务开始一次要复验的合并，等它在客户端里开出会话。"""
        for side, project in zip(("base", "ours", "theirs"), cases.CASES["separate"].build()):
            project.save(self.root / side)
        client = Client(env=self.env)
        self.addCleanup(client.close)
        client.send({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {
            "name": "merge_projects", "arguments": {side: str(self.root / side) for side in ("base", "ours", "theirs", "out")}, "_meta": MODERN}})
        for _ in range(60):
            if sessions(self.root):
                break
            time.sleep(.5)
        self.assertTrue(sessions(self.root), "一直没有打开会话")
        return client

    def test_closed_input_closes_its_sessions(self):
        """复验中途关掉服务的标准输入：服务退出的时候，这次调用开的会话都已经关了，不写出结果。"""
        client = self.merging_in_the_service()
        self.assertEqual(client.close(wait=eda.timeout + 120)[0], 0)        # 服务最多等做合并的进程到每一步的时限再加 60 秒
        self.assertEqual(sessions(self.root), set())
        self.assertFalse((self.root / "out").exists())

    def test_cancelled_call_closes_its_sessions(self):
        """复验中途取消：不写出结果，自己打开的客户端会话都关掉。"""
        client = self.merging_in_the_service()
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
        for _ in range(120):
            time.sleep(1)
            if not sessions(self.root):
                break
        self.assertEqual(sessions(self.root), set())
        self.assertEqual(list(self.scratch.glob("**/eprj3-merge-*/project")), [], "临时副本应该都清掉了")      # MCP 服务把副本放在自己临时目录下的 copies 里
        self.assertFalse((self.root / "out").exists())

    def test_nets_renamed_in_the_editor(self):
        """同一种改名，两边都在编辑器里做并保存：导线的记录由编辑器自己写。"""
        base = Project.load(cases.BASE)
        for side in ("base", "ours", "theirs"):
            base.save(self.root / side)
        pages = {rel: next(d.uuid for d in base.sources[rel].documents if d.doc_type == "SCH_PAGE") for rel in (cases.P1, cases.P2)}
        self.assertEqual(self.in_editor("ours", RENAME, pages=list(pages.values()), old="MID", new="SENSE"), 4)
        self.assertEqual(self.in_editor("theirs", RENAME, pages=[pages[cases.P2]], old="OUT", new="SENSE"), 2)
        copies = [Project.load(self.root / side) for side in ("base", "ours", "theirs")]
        c, = settle(*copies)[0].conflicts
        self.assertEqual((c.kind, c.data["old_nets"]), ("net-join", ["MID", "OUT"]))
        merged = merge_projects(*copies)
        seen = verify(*copies, merged)
        self.assertEqual([c.name for c in seen.checks if not c.ok], ["逐网络引脚比较"])
        self.assertEqual([x.id for x in merged.conflicts], [c.id])

    def test_same_new_net_lists_the_joined_pins(self):
        code, text, report = self.merge("same-new-net")
        self.assertEqual((code, self.failed(report)), (0, []))
        item, = report["confirm"]
        self.assertEqual((item["net"], sorted(item["pins"])), ("SCL", ["C1.1", "R4.1"]))
        self.assertIn("需要确认 1 处", text)

    def test_track_of_a_deleted_part_may_change_its_width(self):
        code, _, report = self.merge("deleted-widened")
        self.assertEqual((code, self.failed(report)), (0, []))

    def test_policy_file_travels_with_the_project(self):
        for side, project in zip(("base", "ours", "theirs"), cases.CASES["same-designator"].build()):
            project.save(self.root / side)
            (self.root / side / cli.CONFIG).write_text('{"renumber": true}', encoding="utf-8")
        code, _, report = self.merge("same-designator")
        self.assertEqual((code, self.failed(report)), (0, []))
        self.assertTrue((self.root / "out" / cli.CONFIG).exists())

    def test_editor_renumbers_duplicates_when_we_do_not(self):
        """为什么要自己改号：位号和唯一 ID 重复的工程，编辑器一打开图页就把文件改写了。"""
        merged = merge_projects(*cases.CASES["same-designator"].build()).project
        pages = {d.uuid for rel in (cases.P1, cases.P2) for d in merged.sources[rel].documents if d.doc_type == "SCH_PAGE"}
        self.assertNotEqual(observe(merged, pages).changed_on_open, [])



class InGit(GitCase):
    """两个分支合并成一个提交，结果用编辑器复验。"""

    def test_merge_with_decision_and_claims(self):
        people = {"甲": {"pages": ["01_输入"], "parts": ["R3"]}, "乙": {"parts": ["R3", "R4"]}}
        copies = cases.CASES["same-field"].build()
        for copy in copies:
            copy.others[CLAIMS] = json.dumps(people, ensure_ascii=False).encode()
        extra = cases.Edit("theirs")
        extra.project = copies[2]
        extra.value(cases.P1, "R1", "3k")          # 乙没有认领 R1
        self.fork(copies, base={"说明": "a"}, theirs={"说明": "b"})
        report = self.tmp / "report.json"
        options = ("other", "--ours-as", "甲", "--theirs-as", "乙", "--json", str(report))
        before = self.state()
        self.assertEqual(self.merge(*options), 1, self.said)
        self.assertEqual(self.state(), before)
        found = {c["kind"]: c["id"] for c in json.loads(report.read_text(encoding="utf-8"))["conflicts"]}
        self.assertEqual(found.keys(), {"scope", "field"})
        takes = self.decide({found["scope"]: "base", found["field"]: "theirs"})
        self.assertEqual(self.merge(*options, "--resolve", takes), 0, self.said)
        self.assertIn("逐网络引脚比较", self.git("log", "-1", "--format=%b"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        values = [tags(self.merged(), rel)[name]["Name"].fields["value"] for rel, name in ((cases.P1, "R1"), (cases.P2, "R3"))]
        self.assertEqual(values, [tags(copies[0], cases.P1)["R1"]["Name"].fields["value"], "4.7k"])

    def test_failed_verification_changes_nothing(self):
        self.fork("too-close")
        before = self.state()
        self.assertEqual(self.merge("other"), 3, self.said)
        self.assertIn("没有生成提交", self.said)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.git("merge", "-s", "eprj3", "-m", "合并", "other", ok=False), 2)
        head, index, status, leftovers, files = self.state()
        self.assertEqual((head, index, status, leftovers), before[:4])
        self.assertEqual({k: v[0] for k, v in files.items()}, {k: v[0] for k, v in before[4].items()})

    def test_strategy_with_verification(self):
        self.fork("both-add")
        self.assertEqual(self.git("merge", "-s", "eprj3", "-m", "合并", "other", ok=False), 0, self.said)
        self.assertIn("复验通过", self.said)
        self.assertEqual(self.git("status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
