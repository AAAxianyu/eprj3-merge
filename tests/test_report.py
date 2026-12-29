"""报告：先写要处理的、写明是谁、给出下一步；待填的裁决文件；写报告不盖掉别的文件；等得久时说一声。"""
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, CommandCase, cases, snapshot, tags     # noqa: E402
from eprj3_merge import cli, eda, output                         # noqa: E402
from eprj3_merge.observe import Observation                      # noqa: E402
from eprj3_merge.project import Project                          # noqa: E402
from eprj3_merge.records import FormatError                      # noqa: E402
from eprj3_merge.resolve import load                             # noqa: E402
from eprj3_merge.verify import verify                            # noqa: E402
from test_git import GitCase                                     # noqa: E402
from test_mcp import McpCase                                     # noqa: E402

CLAIMED = json.dumps({"甲": {"parts": ["R1-R3"]}, "乙": {"parts": ["R3-R4", "D1", "J2"]}}, ensure_ascii=False)


def windows_split(line: str) -> list[str]:
    """照 Windows 程序读命令行参数的规则拆开：反斜杠只在双引号前面才是转义。"""
    words, word, quoted, started, i = [], [], False, False, 0
    while i < len(line):
        char = line[i]
        if char == "\\":
            n = len(line[i:]) - len(line[i:].lstrip("\\"))
            i += n
            if line[i:i + 1] == '"':
                word.append("\\" * (n // 2))
                if n % 2:
                    word.append('"')
                    i += 1
            else:
                word.append("\\" * n)
            started = True
        elif char == '"':
            quoted, started, i = not quoted, True, i + 1
        elif char in " \t" and not quoted:
            if started:
                words.append("".join(word))
            word, started, i = [], False, i + 1
        else:
            word.append(char)
            started, i = True, i + 1
    if started:
        words.append("".join(word))
    return words


class ReportCase(CommandCase):
    def json(self):
        return json.loads(self.report.read_text(encoding="utf-8"))

    def people(self):
        file = self.root / "认领.json"
        file.write_text(CLAIMED, encoding="utf-8")
        return "--claims", str(file), "--ours-as", "甲", "--theirs-as", "乙"

    def printed(self, line, cwd=None):
        """照原样运行报告里打印的那条命令，只把 python 换成现在这个解释器。"""
        done = subprocess.run(f'"{sys.executable}" ' + line.split(" ", 1)[1], shell=True, cwd=cwd or self.root, capture_output=True, encoding="utf-8",
                              env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"})
        self.said = done.stdout + done.stderr
        return done.returncode


class Order(ReportCase):
    def test_conflicts_come_first_and_statistics_after(self):
        _, text = self.run_case("same-field", "--no-verify")
        self.assertTrue(text.startswith("冲突 1 处（field 1）：\n  1. R3 的 Name 的 value\n"), text)
        self.assertLess(text.index("标识：field-"), text.index("改动的记录数"))
        self.assertLess(text.index("改动的记录数"), text.index("有 1 处冲突。没有写出任何文件。"))
        self.assertLess(text.index("有 1 处冲突。"), text.index("下一步："))

    def test_nothing_to_handle(self):
        _, text = self.run_case("both-add", "--no-verify")
        self.assertTrue(text.startswith("提示：两边都动过铜"), text)
        self.assertNotIn("下一步", text)

    def test_people_are_named(self):
        _, text = self.run_case("same-field", "--no-verify", *self.people())
        self.assertRegex(text, r"\n     base +1k\n     甲（ours） +10k\n     乙（theirs） 4\.7k\n")
        self.assertIn("可裁决为 ours / theirs / base", text)         # 要写进裁决文件的词不换
        self.assertEqual(self.json()["conflicts"][0]["ours"], "10k")
        self.assertEqual([self.json()["inputs"][k] for k in ("ours_as", "theirs_as")], ["甲", "乙"])

    def test_names_only_replace_the_two_sides(self):
        say = output.naming({"ours": "甲", "theirs": "乙"})
        for text, expected in (("ours 的 走线 GND 和 theirs 的 走线 VIN 相交", "甲（ours）的 走线 GND 和 乙（theirs）的 走线 VIN 相交"),
                               ("甲（ours）修改了它；这里属于 乙 的范围", "甲（ours）修改了它；这里属于 乙 的范围"),
                               ("（原理图：ours 2 处，theirs 1 处）", "（原理图：甲（ours） 2 处，乙（theirs） 1 处）"),
                               ("用 --ours-as 和 --theirs-as 写明", "用 --ours-as 和 --theirs-as 写明"), ("/tmp/ours/pcb", "/tmp/ours/pcb"),
                               ("yours、theirs_x", "yours、theirs_x")):
            with self.subTest(text):
                self.assertEqual(say(text), expected)
        self.assertEqual(output.naming({"ours": None, "theirs": "乙"})("ours 和 theirs"), "ours 和 乙（theirs）")
        self.assertEqual(output.naming({"ours": r"a\1", "theirs": "ours"})("ours，theirs"), r"a\1（ours），ours（theirs）")


class Template(ReportCase):
    def test_from_conflict_to_result_by_the_printed_commands(self):
        """不看 JSON、不抄标识：照报告末尾的命令写出待填的文件，填一个词，再照末尾的命令合并。"""
        code, text = self.run_case("same-field", "--no-verify")
        self.assertEqual(code, 1)
        first = text.rstrip().splitlines()[-1].strip()
        self.assertEqual(first, self.json()["next_command"])
        self.assertEqual(self.printed(first), 1, self.said)
        file = self.root / "resolve.json"
        self.assertRegex(file.read_text(encoding="utf-8"), r'\A\{\n  "field-[0-9a-f]{10}": ""\n\}\n\Z')
        second = self.said.rstrip().splitlines()[-1].strip()
        self.assertIn("--resolve resolve.json", second)
        self.assertNotIn("--resolve-template", second)
        self.assertEqual(self.printed(second), 1)                   # 还空着，等于没有决定
        self.assertIn("可裁决为 ours / theirs / base", self.said)
        file.write_text(file.read_text(encoding="utf-8").replace('""', '"theirs"'), encoding="utf-8")
        self.assertEqual(self.printed(second), 0, self.said)
        self.assertEqual(tags(Project.load(self.root / "out"), cases.P2)["R3"]["Name"].fields["value"], "4.7k")

    def test_one_line_for_each_conflict_that_can_be_decided(self):
        for name, case in cases.CASES.items():
            if case.expect != "conflict":
                continue
            with self.subTest(name):
                self.root = self.root.parent / name
                self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
                self.root.mkdir()
                file = self.root / "r.json"
                self.assertEqual(self.run_case(name, "--no-verify", "--resolve-template", str(file))[0], 1)
                report = self.json()
                expected = dict.fromkeys((c["id"] for c in report["conflicts"] if c["choices"]), "")
                self.assertEqual(report["resolve_template"], expected or None)
                self.assertEqual(file.exists(), bool(expected))
                if expected:
                    self.assertEqual(json.loads(file.read_text(encoding="utf-8")), expected)

    def test_decisions_already_made_are_kept(self):
        """分几次写：写过的留着，新出现的补上空行；同一个文件可以就地更新。"""
        self.run_case("moved-flipped", "--no-verify", *self.people())
        ids = [c["id"] for c in self.json()["conflicts"]]
        self.assertGreater(len(ids), 1, "这个用例应当有不止一处冲突")
        scope = next(c for c in self.json()["conflicts"] if c["kind"] == "scope")
        file = self.root / "r.json"
        file.write_text(json.dumps({scope["id"]: "accept", ids[-1]: " "}), encoding="utf-8")
        code, text = self.run_case("moved-flipped", "--no-verify", *self.people(), "--resolve", str(file), "--resolve-template", str(file))
        self.assertEqual(code, 1, text)
        self.assertEqual(json.loads(file.read_text(encoding="utf-8")), {scope["id"]: "accept", **{i: "" for i in ids if i != scope["id"]}})

    def test_no_conflict_no_file(self):
        file = self.root / "r.json"
        self.assertEqual(self.run_case("both-add", "--no-verify", "--resolve-template", str(file))[0], 0)
        self.assertFalse(file.exists())
        self.assertEqual((self.json()["resolve_template"], self.json()["next_command"]), (None, None))

    def test_other_files_are_not_overwritten(self):
        file = self.root / "r.json"
        for text in ('{"field-0123456789": "ours"}', "{}", "笔记", '{"a": 0}'):
            with self.subTest(text):
                file.write_text(text, encoding="utf-8")
                code, said = self.run_case("same-field", "--no-verify", "--resolve-template", str(file))
                self.assertEqual((code, file.read_text(encoding="utf-8")), (2, text))
                self.assertIn("没有覆盖", said)
        file.write_text('{"field-0123456789": ""}', encoding="utf-8")       # 还没有填过的可以重写
        self.assertEqual(self.run_case("same-field", "--no-verify", "--resolve-template", str(file))[0], 1)
        self.assertNotIn("0123456789", file.read_text(encoding="utf-8"))

    def test_file_that_cannot_be_written(self):
        code, text = self.run_case("same-field", "--no-verify", "--resolve-template", str(self.root / "没有的目录" / "r.json"))
        self.assertEqual(code, 1)
        self.assertIn("待填的裁决文件没有写成", text)
        self.assertIn("先写出一份待填的裁决文件", text)

    def test_commands_keep_the_other_options(self):
        argv = ["merge", "--base", "b", "--resolve", "旧.json", "--resolve-template=x.json", "--renumber"]
        self.assertTrue(output.next_command(argv, None).endswith("merge --base b --renumber --resolve 旧.json --resolve-template 旧.json"), output.next_command(argv, None))
        self.assertEqual(output.next_command(argv, "新.json", bare=True), ["merge", "--base", "b", "--renumber", "--resolve=新.json"])

    def test_quotes_only_where_the_shell_needs_them(self):
        words = ["乙", "我的 副本", "a$b", "x;y", "it's", "", "*", "~/a", "甲（一）", "--ours-as=甲", "新的"]
        with mock.patch.object(output, "WINDOWS", False):
            text = output._join(words)
            self.assertEqual(shlex.split(text), words)
            self.assertEqual([w for w in text.split() if w in words], ["乙", "--ours-as=甲", "新的"])
            self.assertEqual(output.strategy_command(["--renumber"], "修 (1)"), "git merge -s eprj3 -X renumber '修 (1)'")
            self.assertTrue(output.strategy_command([], "<分支>").endswith(" <分支>"))

    def test_quotes_on_windows(self):
        """Windows 上用双引号：cmd.exe 不认单引号，会把它原样传给程序。Windows 路径里的反斜杠和冒号不用加引号。"""
        words = ["乙", "我的 副本", "it's", 'say "hi"', "C:\\有 空格\\", "a\\\\\"b", "", "feat(x)", "x&y", "..\\裁决.json", "C:\\a\\b.json", "--ours-as=甲"]
        with mock.patch.object(output, "WINDOWS", True):
            text = output._join(words)
            self.assertEqual(windows_split(text), words)
            self.assertNotIn("'it", text)
            self.assertEqual([w for w in text.split() if w in words], ["乙", "..\\裁决.json", "C:\\a\\b.json", "--ours-as=甲"])
            self.assertEqual(output.strategy_command(["--renumber"], "修 (1)"), 'git merge -s eprj3 -X renumber "修 (1)"')
            self.assertEqual(output.strategy_command(["--resolve=我的 裁决.json"], "乙"), 'git merge -s eprj3 -X "resolve=我的 裁决.json" 乙')
            self.assertEqual(output.next_command(["merge", "--out", "合并 结果"], None).split(" ", 1)[1].split(" ", 1)[1],
                             'eprj3_merge merge --out "合并 结果" --resolve-template resolve.json')

    def test_printed_words_reach_the_program(self):
        """打印出来的命令交给这台机器的 shell（Windows 上是 cmd.exe）运行，程序收到的参数和原来一样。"""
        echo = self.root / "回显.py"
        echo.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        words = ["乙", "我的 副本", "it's", 'say "hi"', "feat(x)", "x&y", "a;b", "C:\\有 空格\\", "..\\裁决.json", "--ours-as=甲"]
        done = subprocess.run(output._join([sys.executable, str(echo), *words]), shell=True, capture_output=True, encoding="utf-8")
        self.assertEqual(json.loads(done.stdout), words, done.stderr)

    def test_encodings_written_by_windows(self):
        """PowerShell 5 的 > 写出来的是带 BOM 的 UTF-16。认不出来的编码给一句能照做的话，不给解码器的原话。"""
        file = self.root / "r.json"
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            file.write_bytes('{"field-0123456789": "ours"}'.encode(encoding))
            self.assertEqual(load(file), {"field-0123456789": "ours"})
        for raw, guess in (('{"甲": "乙"}'.encode("gbk"), False), ('{"甲": "乙"}'.encode("utf-16-le"), True), ('{"甲": "乙"}'.encode("utf-16-be"), True)):
            file.write_bytes(raw)
            for option in ("--resolve", "--claims"):
                with self.subTest(raw=raw, option=option):
                    code, text = self.run_case("same-field", "--no-verify", option, str(file), "--ours-as", "甲")
                    self.assertEqual(code, 2)
                    self.assertIn("另存为 UTF-8", text)
                    self.assertEqual("没有 BOM 的 UTF-16" in text, guess)
                    self.assertNotIn("codec", text)
                    self.assertNotIn("Expecting", text)


class KeepFiles(ReportCase):
    """报告只写到新文件或以前的报告上。"""

    def test_report_on_top_of_a_project_file_is_refused(self):
        self.run_case("same-field", "--no-verify")
        index = next((self.root / "ours").glob("*.eprj3"))
        sides = [a for s in ("base", "ours", "theirs") for a in (f"--{s}", str(self.root / s))]
        decision = self.root / "裁决.json"
        decision.write_text(json.dumps({"field-74c3527922": "ours"}), encoding="utf-8")
        for target in (index, self.root / "ours" / cases.PCB, decision):
            for command in (["merge", *sides, "--out", str(self.root / "out"), "--no-verify"], ["inspect", str(self.root / "base")],
                            ["scope", str(self.root / "ours"), "--base", str(self.root / "base"), "--as", "甲", *self.people()[:2]],
                            ["doctor"]):
                with self.subTest(target=target.name, command=command[0]):
                    before, said = snapshot(self.root), io.StringIO()
                    with contextlib.redirect_stderr(said), contextlib.redirect_stdout(said):
                        self.assertEqual(cli.main([*command, "--json", str(target)]), 2)
                    self.assertEqual(snapshot(self.root), before)
                    self.assertIn("没有覆盖", said.getvalue())

    def test_new_empty_and_earlier_reports_are_fine(self):
        self.run_case("same-field", "--no-verify")
        self.assertEqual(self.run_case("same-field", "--no-verify", "--resolve-template", str(self.root / "r.json"))[0], 1)     # 盖掉上一次的报告
        self.assertTrue(self.json()["inputs"]["resolve_template"])
        self.report.write_bytes(b"")
        self.assertEqual(self.run_case("same-field", "--no-verify")[0], 1)
        self.assertEqual(self.json()["exit_code"], 1)

    def test_report_aimed_at_a_file_the_merge_creates(self):
        """动手之前那里还没有文件，合并完却有了：合并结果留着，报告不写。"""
        self.run_case("separate", "--no-verify", out=self.root / "先写一次")
        index = next((self.root / "base").glob("*.eprj3")).name
        sides = [a for s in ("base", "ours", "theirs") for a in (f"--{s}", str(self.root / s))]
        said = io.StringIO()
        with contextlib.redirect_stderr(said), contextlib.redirect_stdout(said):
            self.assertEqual(cli.main(["merge", *sides, "--out", str(self.root / "out"), "--no-verify", "--json", str(self.root / "out" / index)]), 0)
        self.assertIn("报告没有写成", said.getvalue())
        self.assertEqual(snapshot(self.root / "out"), snapshot(self.root / "先写一次"))


class Pours(ReportCase):
    """repoured 只列真的重铺过的，stale_pours 列还过期着的。"""

    def test_without_the_editor_nothing_was_repoured(self):
        code, text = self.run_case("both-add", "--no-verify")
        self.assertEqual((code, self.json()["repoured"], self.json()["stale_pours"]), (0, [], [cases.PCB]))
        self.assertIn("打开后需要重铺", text)
        self.run_case("separate", "--no-verify", out=self.root / "另一处")

    def test_repoured_by_the_editor(self):
        fake = lambda *copies, **more: verify(*copies, observer=lambda project, pages: Observation(), **more)
        with mock.patch.object(cli, "verify", fake), mock.patch.object(cli, "repour", lambda project, rels: None), \
                mock.patch.object(eda, "validate", lambda *a, **k: {"problems": []}):
            code, text = self.run_case("both-add")
        self.assertEqual((code, self.json()["repoured"], self.json()["stale_pours"]), (0, [cases.PCB], []))
        self.assertIn("已用编辑器重铺", text)

    def test_repouring_that_failed(self):
        def broken(project, rels):
            raise eda.EdaError("render-process-gone", "SESSION_DEAD")
        with mock.patch.object(cli, "repour", broken):
            code, _ = self.run_case("both-add")
        self.assertEqual((code, self.json()["repoured"], self.json()["stale_pours"]), (4, [], [cases.PCB]))


class Documented(ReportCase):
    def test_every_field_is_in_the_table(self):
        text = (ROOT / "docs" / "report.md").read_text(encoding="utf-8")
        table = text.split("## 合并报告")[1].split("\n## ")[0]
        listed = re.findall(r"^\| `(\w+)` \|", table, re.M)
        self.run_case("same-field", "--no-verify")
        self.assertEqual(sorted(listed), sorted(self.json()))


class Walkthrough(CommandCase):
    """README 和 docs/resolving.md 里上手的命令照着能跑通，抄的输出和程序打印的一样。"""

    def shell(self, block):
        """逐行运行一段命令，python3 换成现在这个解释器；返回最后一条的退出码和标准输出。"""
        for line in block.strip().splitlines():
            line = line.split("   #")[0].replace("python3 examples/cases.py", f'"{sys.executable}" "{ROOT / "examples" / "cases.py"}"').replace("python3 ", f'"{sys.executable}" ')
            done = subprocess.run(line, shell=True, cwd=self.root, capture_output=True, encoding="utf-8",
                                  env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "LCEDA_CLI": str(self.root / "没有客户端")})
        self.said = done.stdout + done.stderr
        return done.returncode, re.sub(r"^  python[\w.]* ", "  python3 ", done.stdout, flags=re.M)

    def test_readme(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        start = text.split("**三条命令上手**")[1]
        commands = start.split("```bash\n")[1].split("```")[0].splitlines()[1:]          # 第一行是克隆
        code, out = self.shell("\n".join(commands))
        self.assertEqual((code, out), (1, start.split("```text\n")[1].split("```")[0]), self.said)
        code, out = self.shell(out.rstrip().splitlines()[-1].strip())
        file = self.root / "resolve.json"
        file.write_text(file.read_text(encoding="utf-8").replace('""', '"ours"'), encoding="utf-8")
        self.assertEqual(self.shell(out.rstrip().splitlines()[-1].strip() + " --no-verify")[0], 0, self.said)
        second = "\n".join(commands).replace("renamed-label demo", "both-add demo2").replace("demo/", "demo2/")
        self.assertEqual(self.shell(second)[0], 4, self.said)               # 没有冲突，要复验，没有客户端
        self.assertIn("doctor", self.said)
        self.assertEqual(self.shell(second + " --no-verify")[0], 0, self.said)

    @unittest.skipIf(os.name == "nt" or not shutil.which("git"), "要 cp 和 git")
    def test_readme_git_merge(self):
        """README 上手那一段里 git merge 的输出：照折叠的命令跑，合并成功，输出和抄的一样。"""
        text = (ROOT / "README.md").read_text(encoding="utf-8").split("**三条命令上手**")[1]
        commands = text.split("```bash\n")[1].split("```")[0].splitlines()[1]
        self.shell(commands)
        who = {f"GIT_{r}_{w}": v for r in ("AUTHOR", "COMMITTER") for w, v in (("NAME", "t"), ("EMAIL", "t@example.invalid"))}
        with mock.patch.dict(os.environ, {**who, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}):
            code, out = self.shell(text.split("```bash\n")[2].split("```")[0])
        self.assertEqual((code, out), (0, text.split("```console\n")[1].split("```")[0]), self.said)

    def test_resolving(self):
        text = (ROOT / "docs" / "resolving.md").read_text(encoding="utf-8")
        first, template, again = text.split("```bash\n")[1:4]
        self.assertEqual(self.shell(first.split("```")[0])[0], 1, self.said)
        self.assertEqual(self.shell(template.split("```")[0])[0], 1, self.said)
        file = self.root / "resolve.json"
        self.assertEqual(file.read_text(encoding="utf-8"), template.split("```json\n")[1].split("```")[0])
        file.write_text(file.read_text(encoding="utf-8").replace('""', '"theirs"'), encoding="utf-8")
        self.assertEqual(self.shell(again.split("```")[0].rstrip() + " --no-verify")[0], 0, self.said)
        self.assertEqual(self.shell(text.split("```bash\n")[4].split("```")[0])[0], 1, self.said)
        self.assertEqual(len(list((self.root / "图").glob("*.svg"))), 1)

    def test_links_between_documents(self):
        """仓库里的文档互相链接的文件和小标题都在。"""
        slug = lambda title: re.sub(r"[^\w\- ]", "", title.strip().lower()).replace(" ", "-")
        for file in [ROOT / "README.md", *(ROOT / "docs").glob("**/*.md"), *(ROOT / "trials").glob("*.md")]:
            for target, anchor in re.findall(r"\]\((?!https?:)([^)#\s]*)(?:#([^)\s]*))?\)", file.read_text(encoding="utf-8")):
                path = (file.parent / target) if target else file
                with self.subTest(file=file.name, target=target, anchor=anchor):
                    self.assertTrue(path.exists())
                    if anchor:
                        self.assertIn(anchor, [slug(h) for h in re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.M)])


class Waiting(unittest.TestCase):
    """等客户端时超过一会儿没有新的进度，就说一声。"""

    def setUp(self):
        self.addCleanup(setattr, eda, "QUIET", eda.QUIET)
        eda.QUIET = 0.2

    def test_says_so_only_while_nothing_happens(self):
        said = []
        with eda.waiting(said.append, "。多说一句") as say:
            for n in range(6):
                say(f"第 {n} 步")
                time.sleep(0.05)
            self.assertEqual(len(said), 6, said)            # 一直有进度，不插话
            time.sleep(0.75)
        waits = said[6:]
        self.assertGreaterEqual(len(waits), 2, said)
        self.assertEqual(waits[0], "还在等客户端，已等 0.2 秒。多说一句")
        self.assertNotIn("多说一句", waits[1])
        count = len(said)
        time.sleep(0.4)
        self.assertEqual(len(said), count)                  # 等完了就不再说

    def test_nothing_is_said_after_the_wait_is_over(self):
        """线程醒来以后迟迟轮不到它跑，这期间等完了，它不能再说「还在等」。机器很忙时才会碰上，这里用一道闸门把那段空当固定下来。"""
        exited, Event = threading.Event(), threading.Event

        class Late(Event):
            def wait(self, timeout=None):
                woke = super().wait(timeout)
                if not woke:
                    exited.wait(5)                      # 醒来了，但要等主线程退出 with 才接着跑
                return woke

        said = []
        with mock.patch.object(eda.threading, "Event", Late):
            with eda.waiting(said.append) as say:
                say("开始")
                time.sleep(eda.QUIET * 1.5)             # 线程已经停在闸门上；这期间静了一个 QUIET 还多
            watcher = next(t for t in threading.enumerate() if t.name.endswith("(watch)"))
            exited.set()
            watcher.join(5)
        self.assertFalse(watcher.is_alive())
        self.assertEqual(said, ["开始"])

    def test_stops_when_the_work_fails(self):
        said = []
        with self.assertRaises(eda.EdaError), eda.waiting(said.append):
            raise eda.EdaError("断了")
        time.sleep(0.5)
        self.assertEqual(said, [])


class WaitingInAMerge(CommandCase):
    def test_goes_to_stderr_and_changes_nothing(self):
        self.addCleanup(setattr, eda, "QUIET", eda.QUIET)
        eda.QUIET = 0.2

        def slow(project, pages):
            time.sleep(0.8)
            return Observation()
        said = io.StringIO()
        with mock.patch.object(cli, "verify", lambda *copies, **more: verify(*copies, observer=slow, **more)), contextlib.redirect_stderr(said):
            with mock.patch.object(contextlib, "redirect_stderr", lambda stream: contextlib.nullcontext()):
                code, text = self.run_case("separate")
        self.assertEqual(code, 0)
        self.assertRegex(said.getvalue(), r"秒\] 还在等客户端，已等 0\.2 秒。每一步最多等 120 秒，还没有回应就自动重做一次")
        self.assertNotIn("还在等", text)


class InGit(GitCase):
    def test_printed_strategy_commands_work(self):
        """git merge -s eprj3 报冲突时，末尾打印的也是能直接用的 git 命令；路径从用户所在的目录算。"""
        self.fork("same-field")
        inner = self.repo / self.where
        run = lambda line: subprocess.run(shlex.split(line) if isinstance(line, str) else line, cwd=inner, env=self.env, capture_output=True, encoding="utf-8")
        said = run(["git", "merge", "-s", "eprj3", "-X", "no-verify", "other"]).stdout
        first = re.search(r"^  (git merge .*)$", said, re.M)[1]
        self.assertEqual(first, "git merge -s eprj3 -X no-verify -X resolve-template=resolve.json other")
        said = run(first).stdout
        file = inner / "resolve.json"
        self.assertTrue(file.is_file(), said)
        file.write_text(file.read_text(encoding="utf-8").replace('""', '"ours"'), encoding="utf-8")
        second = re.search(r"^  (git merge .*)$", said, re.M)[1]
        self.assertEqual(second, "git merge -s eprj3 -X no-verify -X resolve=resolve.json other")
        done = run([*shlex.split(second), "--no-edit"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_printed_strategy_command_with_a_space_runs_in_the_shell(self):
        """路径带空格时，末尾打印的 git 命令带着引号，交给这台机器的 shell（Windows 上是 cmd.exe）原样运行就能用。"""
        self.fork("same-field")
        inner = self.repo / self.where
        said = subprocess.run(["git", "merge", "-s", "eprj3", "-X", "no-verify", "-X", "resolve-template=我的 裁决.json", "other"],
                              cwd=inner, env=self.env, capture_output=True, encoding="utf-8").stdout
        file = inner / "我的 裁决.json"
        self.assertTrue(file.is_file(), said)
        file.write_text(file.read_text(encoding="utf-8").replace('""', '"ours"'), encoding="utf-8")
        line = re.search(r"^  (git merge .*)$", said, re.M)[1]
        self.assertIn("resolve=我的 裁决.json", line)
        done = subprocess.run(line + " --no-edit", shell=True, cwd=inner, env=self.env, capture_output=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, line + "\n" + done.stdout + done.stderr)

    def test_git_merge_takes_a_template(self):
        self.fork("same-field")
        file = self.tmp / "r.json"
        self.assertEqual(self.merge("other", "--no-verify", "--resolve-template", str(file)), 1, self.said)
        self.assertEqual(list(json.loads(file.read_text(encoding="utf-8")).values()), [""])
        self.assertIn("git-merge other --no-verify --resolve", self.said)


class Service(McpCase):
    """MCP：标着只读的工具不收写文件的参数；会写报告的不盖掉别的文件；返回里带待填的裁决。"""

    def test_reading_tools_cannot_write(self):
        client, sides = self.start(), self.demo("both-add")
        index = next(Path(sides["ours"]).glob("*.eprj3"))
        before = snapshot(self.root)
        for tool, given in (("inspect_project", {"project": sides["base"]}), ("check_scope", {"copy": sides["ours"], "base": sides["base"], "person": "甲"})):
            for target in (str(index), str(self.root / "新文件.json")):
                result = client.call(tool, **given, report=target)
                self.assertEqual((result["isError"], result["structuredContent"]["exit_code"]), (True, 2))
                self.assertIn("没有这些参数：report", result["structuredContent"]["status"])
        self.assertEqual(snapshot(self.root), before)
        for tool in client.ask("tools/list")["result"]["tools"]:
            if tool["annotations"]["readOnlyHint"]:
                self.assertFalse({"report", "out", "json", "resolve_template"} & tool["inputSchema"]["properties"].keys(), tool["name"])

    def test_merging_tools_leave_other_files_alone(self):
        client, sides = self.start(), self.demo("both-add")
        index = next(Path(sides["ours"]).glob("*.eprj3"))
        before = snapshot(self.root)
        result = client.call("merge_projects", **sides, verify=False, report=str(index))
        self.assertEqual((result["isError"], result["structuredContent"]["exit_code"]), (True, 2))
        self.assertIn("没有覆盖", result["structuredContent"]["status"])
        self.assertEqual(snapshot(self.root), before)               # 也没有开始合并
        saved = self.root / "报告.json"
        for _ in range(2):                                          # 以前的报告可以盖掉
            shutil.rmtree(sides["out"], ignore_errors=True)
            self.assertEqual(client.call("merge_projects", **sides, verify=False, report=str(saved))["structuredContent"]["exit_code"], 0)
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["exit_code"], 0)

    def test_template_and_next_step(self):
        client, sides = self.start(), self.demo("same-field")
        report = client.call("merge_projects", **sides, verify=False)["structuredContent"]
        self.assertEqual(report["resolve_template"], {report["conflicts"][0]["id"]: ""})
        self.assertIn("再调用一次 merge_projects", report["next_command"])
        file = self.root / "r.json"
        file.write_text(json.dumps(dict.fromkeys(report["resolve_template"], "ours")), encoding="utf-8")
        self.assertEqual(client.call("merge_projects", **sides, verify=False, resolve=str(file))["structuredContent"]["exit_code"], 0)

    def test_timeout_out_of_range_is_one_sentence(self):
        client, sides = self.start(), self.demo("separate")
        for value in (-5, 0, 0.001, 1e12):
            status = client.call("merge_projects", **sides, timeout=value)["structuredContent"]["status"]
            self.assertRegex(status, r"^错误：timeout 应该在 1 到 86400 之间，现在是 \S+$")


class Refused(unittest.TestCase):
    def test_what_counts_as_our_own_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "x"
            output.check_report(file)
            output.check_report(tmp)            # 是目录：留给写的时候报
            for text, fine in (("", True), ('{"tool_version": "0.7.0", "status": "", "exit_code": 0}', True), ("[]", False), ("{}", False),
                               ('{"status": "ok"}', False), ("\x00\x01", False), ('{"type":"DOCHEAD"}||{}|\n', False)):
                file.write_text(text, encoding="utf-8")
                with self.subTest(text), contextlib.nullcontext() if fine else self.assertRaises(FormatError):
                    output.check_report(file)


if __name__ == "__main__":
    unittest.main()
