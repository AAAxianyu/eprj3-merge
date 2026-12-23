"""需要嘉立创EDA专业版客户端的测试：案例工程走完整的 merge 流程。

    python3 -m unittest discover -s tests/editor -v

客户端不在时整个文件跳过。每个用例要开几个无界面会话，全部跑完约 5 分钟。
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import CommandCase, cases, snapshot, tags          # noqa: E402
from eprj3_merge import cli, eda                                # noqa: E402
from eprj3_merge.merge import merge_projects                    # noqa: E402
from eprj3_merge.observe import observe                         # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.verify import verify                           # noqa: E402


def sessions() -> set[str]:
    """还开着的会话；CLI 会把已关闭的也列出来。"""
    return {s["sessionId"] for s in eda.call("session", "list") if s["status"] != "closed"}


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

    def failed(self, report) -> list[str]:
        return [c["name"] for c in report["verification"]["checks"] if not c["ok"]]

    def test_sample_project_is_clean(self):
        """案例工程本身：格式校验通过，原样打开不会被改写，没有 DRC 违例。"""
        base = Project.load(cases.BASE)
        seen = observe(base, {d.uuid for rel in (cases.P1, cases.P2) for d in base.sources[rel].documents})
        self.assertEqual(seen.changed_on_open, [])
        self.assertEqual([sum(c.values()) for c in (*seen.pcb_drc.values(), *seen.ratlines.values())], [0, 0])
        for rel in base.sources:
            self.assertTrue(eda.validate(cases.BASE / rel, lenient=True)["ok"], rel)

    def test_separate_changes(self):
        before = sessions()
        code, _, report = self.merge("separate")
        self.assertEqual((code, self.failed(report)), (0, []))
        out = Project.load(self.root / "out")
        self.assertEqual(tags(out, cases.P1)["R1"]["Name"].fields["value"], "12k")
        self.assertEqual(sessions() - before, set(), "自己开的会话应该都已关闭")

    def test_both_add_and_output_is_reproducible(self):
        for name in ("out", "again"):
            code, _, report = self.merge("both-add", out=self.root / name)
            self.assertEqual((code, self.failed(report)), (0, []))
            self.assertEqual(report["repoured"], [cases.PCB])
        self.assertEqual(snapshot(self.root / "out"), snapshot(self.root / "again"))

    def test_same_part(self):
        self.assertEqual(self.merge("same-part")[0], 0)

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

    def test_crossing_tracks_fail_drc(self):
        self.rejected("crossing", "DRC 只看新增", "Safe Spacing", "间距 0.000 mm")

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


if __name__ == "__main__":
    unittest.main()
