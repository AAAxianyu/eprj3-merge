"""案例工程上的并行改动用例：离线部分。需要编辑器的部分在 tests/editor/。"""
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import CommandCase, cases, snapshot, tags          # noqa: E402
from eprj3_merge import cli                                     # noqa: E402
from eprj3_merge.merge import merge_projects                    # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.semantics import check                         # noqa: E402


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


class CommandLine(CommandCase):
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
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(shlex.split(command)[1:]), 0)
        self.assertIn("R6", tags(Project.load(self.root / "out"), cases.P2))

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
        self.assertFalse((self.root / "out").exists())

    def test_foreign_output_directory_is_refused(self):
        (self.root / "out").mkdir()
        (self.root / "out" / "笔记.txt").write_text("别的内容", encoding="utf-8")
        self.assertEqual(self.run_case("separate", "--no-verify")[0], 2)
        self.assertEqual(snapshot(self.root / "out"), {"笔记.txt": "别的内容".encode()})


@unittest.skipUnless(shutil.which("git"), "没有 git")
class PlainGit(unittest.TestCase):
    """对照：同样的改动交给没有配置合并驱动的 git merge。"""

    def git_merge(self, name):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *a, ok=True: subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false", *a],
                cwd=repo, capture_output=True, text=True, check=ok)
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
        clean = {"separate", "deleted-pad", "same-designator", "renamed-label", "crossing"}
        for name in cases.CASES:
            with self.subTest(name):
                self.assertEqual(self.git_merge(name), 0 if name in clean else 1)


if __name__ == "__main__":
    unittest.main()
