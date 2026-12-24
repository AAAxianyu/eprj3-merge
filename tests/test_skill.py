"""Agent Skill 里写的工具名、参数、裁决和退出码，要和程序对得上。"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT                                        # noqa: E402
from eprj3_merge import mcp                                     # noqa: E402

SKILL = ROOT / "skills" / "merge-lceda-projects"
KINDS = {"field", "delete-modify", "both-added", "file", "library", "designator", "reference", "overlap", "placement",
         "rule-default", "net-split", "net-join", "same-new-net", "scope", "outside"}


def scripts() -> dict[str, str]:
    """参考文件里的脚本：小标题的第一句 -> 可以直接执行的完整脚本（公共部分加具体改动）。"""
    text = (SKILL / "references" / "editing.md").read_text(encoding="utf-8")
    found = re.findall(r"\n([^\n]+)\n\n```js\n(.*?)```", text, re.S)
    common = found[0][1]
    return {re.split(r"[（。：]", title)[0]: common + code for title, code in found[1:]}


class Skill(unittest.TestCase):
    def setUp(self):
        self.text = (SKILL / "SKILL.md").read_text(encoding="utf-8")

    def test_front_matter_suits_both_hosts(self):
        head = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", self.text)
        self.assertEqual(head[1], SKILL.name)
        self.assertLess(len(head[2]), 1024)
        self.assertLess(len(self.text.splitlines()), 500)

    def test_tools_and_arguments_exist(self):
        for name in mcp.TOOLS:
            self.assertIn(f"`{name}`", self.text)
        known = {key for tool in mcp.TOOLS.values() for key in tool[3]}
        for key in ("copy", "base", "person", "ours", "theirs", "out", "repo", "branch", "ours_as", "theirs_as", "resolve", "renumber", "verify"):
            self.assertIn(key, known)
            self.assertRegex(self.text, rf"`{key}\b")

    def test_kinds_exist(self):
        table = self.text.split("## 交给人决定")[1]
        named = set(re.findall(r"`([a-z]+(?:-[a-z]+)*)`", table)) - {"what", "detail", "kind", "accept", "stay", "follow"}
        self.assertLessEqual(named, KINDS)
        self.assertGreaterEqual(named, KINDS - {"designator", "same-new-net", "outside"})     # 这几种在流程里单独说明

    def test_linked_files_exist(self):
        for target in re.findall(r"\]\((?!http)([^)#]+)\)", self.text):
            self.assertTrue((SKILL / target).is_file(), target)

    def test_scripts_are_found(self):
        self.assertEqual(list(scripts()), ["改一个器件的值", "挪动、旋转器件，或者翻到另一面", "画一段走线", "改网络名"])


if __name__ == "__main__":
    unittest.main()
