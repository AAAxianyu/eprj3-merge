"""在临时的 Git 仓库里合并两个分支。不用编辑器复验（--no-verify），带复验的在 tests/editor 里。"""
import contextlib
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import JOURNAL, ROOT, cases, fake_client, follow_the_hint, journal, killed_while_writing, only_on, tags  # noqa: E402
from eprj3_merge import doctor, eda                             # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402

P2 = cases.P2


class GitCase(unittest.TestCase):
    where = "硬件/板子"          # 工程在仓库里的位置，空字符串是根目录

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        (self.tmp / "gitconfig").write_bytes(b"[init]\n\tdefaultBranch = main\n[core]\n\tquotePath = false\n")
        (self.tmp / "bin").mkdir()
        wrapper = self.tmp / "bin" / "git-merge-eprj3"
        wrapper.write_bytes(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" -c "import sys; from eprj3_merge.cli import strategy; sys.exit(strategy())" "$@"\n'.encode())
        wrapper.chmod(0o755)
        who = {f"GIT_{role}_{what}": value for role in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))}
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **who, "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig"),
                    "GIT_CONFIG_NOSYSTEM": "1", "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "LC_ALL": "C",
                    "PATH": str(self.tmp / "bin") + os.pathsep + os.environ["PATH"]}
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")

    def git(self, *args, ok=True) -> str:
        done = subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, encoding="utf-8", errors="replace")
        if ok:
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.said = done.stdout + done.stderr
        return done.stdout.strip() if ok else done.returncode

    def put(self, project: Project, **files):
        """工作区换成这份工程，外加几个别的文件。"""
        root = self.repo / self.where
        for rel, data in project.files().items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(data)
        for name, text in files.items():
            (self.repo / f"{name}.txt").write_bytes(text.encode())

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def fork(self, name, base=None, ours=None, theirs=None):
        """main 上是 ours，other 分支上是 theirs，分叉点是 base。"""
        copies = cases.CASES[name].build() if isinstance(name, str) else name
        for project, files, message, before in ((copies[0], base, "基线", ()), (copies[2], theirs, "theirs 的改动", ("checkout", "-q", "-b", "other")),
                                                (copies[1], ours, "ours 的改动", ("checkout", "-q", "main"))):
            if before:
                self.git(*before)
            self.put(project, **(files or {}))
            self.commit(message)
        return copies

    def merge(self, *options, cwd=None, command="git-merge"):
        done = subprocess.run([sys.executable, "-m", "eprj3_merge", command, *(options or ("other", "--no-verify"))],
                              cwd=cwd or self.repo, env=self.env, capture_output=True, encoding="utf-8")
        self.said = done.stdout + done.stderr
        return done.returncode

    def state(self):
        """分支、暂存区和工作区的全部内容；用来确认什么都没有动过。"""
        files = {p.relative_to(self.repo).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                 for p in self.repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(self.repo).parts}
        leftovers = [n for n in ("MERGE_HEAD", "MERGE_MSG", "index.lock") if (self.repo / ".git" / n).exists()]
        return self.git("rev-parse", "HEAD"), self.git("ls-files", "-s"), self.git("status", "--porcelain"), leftovers, files

    def merged(self) -> Project:
        return Project.load(self.repo / self.where)

    def ids(self, *options):
        report = self.tmp / "report.json"
        self.assertEqual(self.merge("other", "--no-verify", "--json", str(report), *options), 1, self.said)
        return [c["id"] for c in json.loads(report.read_text(encoding="utf-8"))["conflicts"]]

    def decide(self, takes, name="裁决.json"):
        (self.tmp / name).write_text(json.dumps(takes), encoding="utf-8")
        return str(self.tmp / name)


class OneCommand(GitCase):
    def test_two_branches_become_one_commit(self):
        base = {"说明": "a", "固件": "b"}
        copies = self.fork("both-add", base=base, ours={"说明": "ours 改了说明"}, theirs={"固件": "theirs 改了固件", "新文件": "c"})
        ours, theirs = self.git("rev-parse", "main"), self.git("rev-parse", "other")
        self.assertEqual(self.merge(), 0, self.said)
        self.assertEqual(self.git("log", "-1", "--format=%P"), f"{ours} {theirs}")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "main")
        self.assertIn("Merge branch 'other'", self.git("log", "-1", "--format=%s"))
        self.assertIn("没有复验", self.git("log", "-1", "--format=%b"))
        self.assertEqual({n: (self.repo / f"{n}.txt").read_text(encoding="utf-8") for n in ("说明", "固件", "新文件")},
                         {"说明": "ours 改了说明", "固件": "theirs 改了固件", "新文件": "c"})
        from eprj3_merge.resolve import settle
        self.assertEqual(self.merged().files(), settle(*copies)[0].project.files())
        self.assertEqual(self.merge(), 0)
        self.assertIn("没有要合并的", self.said)

    def test_conflict_leaves_everything_alone_and_a_decision_finishes_it(self):
        self.fork("same-field", base={"说明": "a"}, theirs={"说明": "b"})
        (self.repo / "草稿.txt").write_text("没有纳入版本库", encoding="utf-8")
        before = self.state()
        found = self.ids()
        self.assertIn("工作区和暂存区没有动过", self.said)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.merge("other", "--no-verify", "--resolve", self.decide({found[0]: "theirs"})), 0, self.said)
        self.assertEqual(tags(self.merged(), P2)["R3"]["Name"].fields["value"], "4.7k")
        self.assertIn(f"theirs（{found[0]}）", self.git("log", "-1", "--format=%b"))
        self.assertEqual(self.git("status", "--porcelain"), "?? 草稿.txt")

    def test_files_outside_the_project(self):
        same = {"两边改得一样": "x"}
        self.fork("separate", base={"共用": "a", "两边改得一样": "o", "删掉": "d"}, ours={"共用": "b", **same}, theirs={"共用": "c", **same})
        before = self.state()
        self.assertEqual(self.merge(), 1)
        self.assertIn("共用.txt", self.said)
        self.assertNotIn("两边改得一样.txt", self.said)
        self.assertEqual(self.state(), before)
        self.git("checkout", "-q", "other")
        (self.repo / "共用.txt").write_text("b", encoding="utf-8")
        (self.repo / "删掉.txt").unlink()
        self.commit("改成一致，另删一个文件")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.merge(), 0, self.said)
        self.assertFalse((self.repo / "删掉.txt").exists())

    def test_uncommitted_and_untracked_files_stop_it(self):
        self.fork("both-add", base={"说明": "a"}, theirs={"新文件": "theirs"})
        for name, text in (("说明", "改了一半"), ("新文件", "还没提交")):
            with self.subTest(name):
                (self.repo / f"{name}.txt").write_text(text, encoding="utf-8")
                before = self.state()
                self.assertEqual(self.merge(), 2)
                self.assertIn(f"{name}.txt", self.said)
                self.assertEqual(self.state(), before)
                self.git("checkout", "-q", "--", "说明.txt")
        (self.repo / "说明.txt").write_text("已经暂存", encoding="utf-8")
        self.git("add", "说明.txt")
        before = self.state()
        self.assertEqual(self.merge(), 2)
        self.assertEqual(self.state(), before)

    def test_unwritable_report_does_not_change_the_outcome(self):
        self.fork("both-add")
        self.assertEqual(self.merge("other", "--no-verify", "--json", str(self.tmp)), 0, self.said)
        self.assertIn("报告没有写成", self.said)

    def test_fast_forward(self):
        self.put(cases.Edit("base").project)
        self.commit("基线")
        self.git("checkout", "-q", "-b", "other")
        self.put(cases.CASES["both-add"].build()[2])
        self.commit("theirs")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.merge(), 0, self.said)
        self.assertEqual(self.git("rev-parse", "main"), self.git("rev-parse", "other"))

    def test_only_one_side_touched_the_project(self):
        self.fork([cases.Edit("a").project, cases.Edit("a").project, cases.CASES["both-add"].build()[2]], ours={"说明": "x"})
        self.assertEqual(self.merge("other"), 0, self.said)          # 不加 --no-verify：不用开编辑器
        self.assertIn("不用复验", self.said)
        self.assertEqual(self.merged().files(), cases.CASES["both-add"].build()[2].files())

    def test_ambiguous_or_missing_base(self):
        self.fork("both-add")
        first, second = self.git("rev-parse", "main"), self.git("rev-parse", "other")
        tree = self.git("rev-parse", "main^{tree}")
        for branch, parents in (("main", (first, second)), ("other", (second, first))):       # 两个分支互相合并
            self.git("update-ref", f"refs/heads/{branch}", self.git("commit-tree", tree, "-p", parents[0], "-p", parents[1], "-m", "m"))
        self.git("reset", "-q", "--hard")
        before = self.state()
        self.assertEqual(self.merge(), 2)
        self.assertIn("--base", self.said)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.merge("other", "--no-verify", "--base", first), 0, self.said)
        self.git("checkout", "-q", "--orphan", "alone")
        self.commit("没有共同历史")
        self.assertEqual(self.merge("main", "--no-verify"), 2)
        self.assertIn("共同基线", self.said)
        self.assertEqual(self.merge("没有这个分支"), 2)
        self.assertIn("找不到分支", self.said)

    def test_base_must_be_a_common_ancestor(self):
        self.fork("both-add")
        self.assertEqual(self.merge("other", "--no-verify", "--base", "other"), 2)
        self.assertIn("不是两个分支共同的祖先", self.said)

    def test_project_folder_moved_on_one_side(self):
        self.fork("both-add")
        self.git("checkout", "-q", "other")
        self.git("mv", "硬件", "新位置")
        self.commit("挪了目录")
        self.git("checkout", "-q", "main")
        before = self.state()
        self.assertEqual(self.merge(), 2)
        self.assertIn("删除或移走了", self.said)
        self.assertEqual(self.state(), before)

    def test_same_new_project_on_both_sides(self):
        (self.repo / "说明.txt").write_text("a", encoding="utf-8")
        self.commit("基线里还没有工程")
        copies = cases.CASES["both-add"].build()
        self.git("checkout", "-q", "-b", "other")
        self.put(copies[2])
        self.commit("theirs")
        self.git("checkout", "-q", "main")
        self.put(copies[1])
        self.commit("ours")
        self.assertEqual(self.merge(), 2)
        self.assertIn("各自新建", self.said)

    def test_half_done_cherry_pick(self):
        self.fork("separate", base={"共用": "a"}, ours={"共用": "b"}, theirs={"共用": "c"})
        self.assertNotEqual(self.git("cherry-pick", "other", ok=False), 0)
        self.assertEqual(self.merge(), 2)
        self.assertIn("没有做完的拣选", self.said)

    def test_line_endings_and_modes_survive(self):
        """检出时会换行的仓库里，合并看的是提交里的内容，不是工作区里换过行的内容。"""
        self.git("config", "core.autocrlf", "true")
        self.fork("both-add", base={"脚本": "#!/bin/sh\n"})
        self.assertEqual(self.merge(), 0, self.said)
        self.assertEqual(self.git("status", "--porcelain"), "")
        blob = subprocess.run(["git", "cat-file", "blob", f"HEAD:{self.where}/{cases.PCB}"], cwd=self.repo, env=self.env, capture_output=True).stdout
        self.assertNotIn(b"\r\n", blob)

    def test_attributes_in_the_readme_keep_the_bytes(self):
        """README 里给的 .gitattributes：检出会换行的仓库里，工程文件仍然逐字节不变。"""
        text = (ROOT / "README.md").read_text(encoding="utf-8").split("```gitattributes\n")[1].split("```")[0]
        copies = cases.CASES["both-add"].build()
        for attributes, same in (("", False), (text, True)):
            with self.subTest(attributes=attributes):
                self.git("config", "core.autocrlf", "false")
                self.put(copies[0])
                (self.repo / ".gitattributes").write_text(attributes, encoding="utf-8", newline="\n")
                self.git("add", "-A")
                self.git("commit", "-q", "--allow-empty", "-m", "工程")
                self.git("config", "core.autocrlf", "true")
                self.git("rm", "--cached", "-r", "-q", ".")
                self.git("reset", "-q", "--hard")
                root = self.repo / self.where
                self.assertEqual({rel: (root / rel).read_bytes() for rel in copies[0].files()} == copies[0].files(), same)

    def test_two_projects(self):
        copies = cases.CASES["both-add"].build()
        for branch, copy in (("main", copies[0]), ("other", copies[2]), ("main", copies[1])):
            if self.git("rev-parse", "--verify", "-q", "main", ok=False) == 0:
                self.git("checkout", "-q", *(["-b"] if branch == "other" else []), branch)
            for self.where in ("甲板", "乙板"):
                self.put(copy)
            self.commit(branch)
        self.assertEqual(self.merge(), 2)
        self.assertIn("一次只能合并一个：乙板、甲板", self.said)

    def test_lfs_pointer_is_explained(self):
        self.fork("both-add")
        self.git("checkout", "-q", "other")
        (self.repo / self.where / cases.PCB).write_bytes(b"version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 1\n")
        self.commit("存进 LFS")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.merge(), 2)
        self.assertIn("Git LFS", self.said)

    def test_half_written_project_in_a_commit(self):
        """写出到一半被强行结束的目录提交进了分支：拒绝，说清是哪一边的提交，照提示恢复、重新提交以后合得成。
        只剩旧文件没删完的照常合并，旧文件不带进结果。"""
        from eprj3_merge.resolve import settle
        copies = self.fork("new-pages")
        whole, theirs, root, seen = settle(*copies)[0].project, copies[2].files(), self.repo / self.where, set()
        start = self.git("rev-parse", "main")
        for steps in itertools.count(1):
            self.git("checkout", "-q", "-B", "half", "other")
            if not killed_while_writing(whole, root, theirs, steps):
                break
            if self.git("status", "--porcelain") == "":
                continue        # 还没动到文件
            self.commit("写到一半的")
            left = "\n".join(p.name for p in root.rglob("*.eprj3-merge.*"))
            self.git("checkout", "-q", "main")
            with self.subTest(steps=steps):
                before = self.state()
                code = self.merge("half", "--no-verify")
                if code:
                    self.assertIn(f"half 的 {self.where}：工程目录里有写到一半留下的文件", self.said)
                    self.assertIn("要重新提交，再合并", self.said)
                    self.assertEqual(self.state(), before)
                    self.git("checkout", "-q", "half")
                    follow_the_hint(self.said, root, whole.files().keys() - theirs.keys(), theirs.keys() - whole.files().keys())
                    self.commit("恢复了")
                    self.git("checkout", "-q", "main")
                    code = self.merge("half", "--no-verify")
                    seen.add("索引挪开了" if ".eprj3.eprj3-merge.old" in left else "拒绝")
                else:
                    self.assertIn(".eprj3-merge.old", left)
                    seen.add("只剩旧文件")
                self.assertEqual(code, 0, self.said)
                self.assertEqual({p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}, whole.files())
            self.git("checkout", "-q", "main")
            self.git("reset", "-q", "--hard", start)
        self.assertEqual(seen, {"索引挪开了", "拒绝", "只剩旧文件"})

    def test_not_a_repository(self):
        self.assertEqual(self.merge("other", cwd=self.tmp), 2)


class AtTheRoot(GitCase):
    where = ""

    def test_project_at_the_root(self):
        """工程就在仓库根目录：别的文件也算工程里的文件，两边都改时可以裁决。"""
        self.fork("both-add", base={"说明": "a"}, ours={"说明": "b"}, theirs={"说明": "c"})
        found, = self.ids()
        self.assertEqual(self.merge("other", "--no-verify", "--resolve", self.decide({found: "theirs"})), 0, self.said)
        self.assertEqual((self.repo / "说明.txt").read_text(encoding="utf-8"), "c")
        self.assertEqual(self.git("status", "--porcelain"), "")


class Strategy(GitCase):
    """git merge -s eprj3：git 负责提交和恢复，我们只给出结果。"""

    def strategy(self, *options):
        return self.git("merge", "-s", "eprj3", "-X", "no-verify", *options, "-m", "合并", "other", ok=False)

    def test_merges_and_git_commits(self):
        copies = self.fork("both-add", base={"固件": "a"}, theirs={"固件": "b"})
        heads = self.git("rev-parse", "main", "other").split()
        self.assertEqual(self.strategy(), 0, self.said)
        self.assertEqual(self.git("log", "-1", "--format=%P").split(), heads)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "合并")
        self.assertEqual(self.git("status", "--porcelain"), "")
        from eprj3_merge.resolve import settle
        self.assertEqual(self.merged().files(), settle(*copies)[0].project.files())

    def test_hooks_still_run(self):
        self.fork("both-add")
        for name in ("pre-merge-commit", "commit-msg"):
            hook = self.repo / ".git" / "hooks" / name
            hook.parent.mkdir(exist_ok=True)
            hook.write_bytes(f'#!/bin/sh\necho ran > "$(git rev-parse --git-dir)/{name}.ran"\n'.encode())
            hook.chmod(0o755)
        self.assertEqual(self.strategy(), 0, self.said)
        self.assertEqual([p.name for p in sorted((self.repo / ".git").glob("*.ran"))], ["commit-msg.ran", "pre-merge-commit.ran"])

    def test_conflict_goes_back_to_where_it_was(self):
        self.fork("same-field", base={"说明": "a"})
        found, = self.ids()
        head, index, status, leftovers, files = self.state()
        contents = {k: v[0] for k, v in files.items()}
        self.assertNotIn(self.strategy(), (0, 1))
        self.assertIn(found, self.said)
        after = self.state()
        self.assertEqual((after[:4], {k: v[0] for k, v in after[4].items()}), ((head, index, status, leftovers), contents))
        self.assertEqual(self.strategy("-X", f"resolve={self.decide({found: 'theirs'})}"), 0, self.said)
        self.assertEqual(tags(self.merged(), P2)["R3"]["Name"].fields["value"], "4.7k")

    def test_a_crash_is_not_taken_for_a_conflict(self):
        """策略自己出错时不能返回 1：git 会停在合并到一半，接着一次提交就丢了对方的改动。"""
        self.fork("both-add")
        wrapper = self.tmp / "bin" / "git-merge-eprj3"
        wrapper.write_bytes(wrapper.read_bytes().replace(b"from eprj3_merge.cli import strategy;", b"from eprj3_merge.cli import strategy, gitrepo; gitrepo.plan = None;"))
        before = self.state()
        self.assertEqual(self.strategy(), 2)
        self.assertIn("TypeError", self.said)
        self.assertEqual(self.state()[:4], before[:4])

    def test_unfinished_work_is_kept(self):
        self.fork("both-add", base={"说明": "a", "暂存": "a"})
        (self.repo / "说明.txt").write_text("改了一半", encoding="utf-8")
        (self.repo / "暂存.txt").write_text("已经暂存", encoding="utf-8")
        self.git("add", "暂存.txt")
        before = self.git("status", "--porcelain"), self.git("diff"), self.git("diff", "--cached"), self.git("rev-parse", "HEAD")
        self.assertNotEqual(self.strategy(), 0)
        self.assertEqual((self.git("status", "--porcelain"), self.git("diff"), self.git("diff", "--cached"), self.git("rev-parse", "HEAD")), before)

    def test_from_a_subdirectory_and_with_abort(self):
        self.fork("same-field")
        found, = self.ids()
        inner = self.repo / self.where
        self.decide({found: "ours"})
        done = subprocess.run(["git", "merge", "-s", "eprj3", "-X", "no-verify", "-X", f"resolve={os.path.relpath(self.tmp / '裁决.json', inner)}", "--no-commit", "other"],
                              cwd=inner, env=self.env, capture_output=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        head = self.git("rev-parse", "HEAD")
        self.git("merge", "--abort")
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (head, ""))


class Layouts(GitCase):
    """调 git 时不许它认裸仓库（safe.bareRepository=explicit）。正常的仓库不管怎么放，两个入口都要照常合并。"""

    def there(self, folder, *args):
        done = subprocess.run(["git", "-c", "protocol.file.allow=always", *args], cwd=folder, env=self.env, capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout.strip()

    def places(self):
        """(说法, 合并时所在的目录)。每处当前分支的内容是 main，另有一个分支 other。"""
        source, tmp = self.repo, self.tmp
        yield "普通仓库", self.copy("普通")
        yield "子目录", self.copy("子目录") / self.where
        home = self.copy("主工作树")
        self.there(home, "worktree", "add", "-q", "-b", "mine", str(tmp / "链接工作树"))
        yield "链接工作树", tmp / "链接工作树"
        self.there(tmp, "clone", "-q", "--bare", str(source), "裸.git")
        self.there(tmp / "裸.git", "worktree", "add", "-q", str(tmp / "裸仓库的工作树"), "main")
        yield "链接工作树，主仓库是裸仓库", tmp / "裸仓库的工作树"
        (tmp / "一处").mkdir()
        self.there(tmp / "一处", "clone", "-q", "--bare", str(source), ".bare")
        (tmp / "一处" / ".git").write_text("gitdir: ./.bare\n", encoding="utf-8")
        self.there(tmp / "一处", "worktree", "add", "-q", "main", "main")
        yield "链接工作树，和裸仓库放在一个目录里", tmp / "一处" / "main" / self.where
        outer = tmp / "外层"
        self.there(tmp, "init", "-q", str(outer))
        self.there(outer, "submodule", "add", "-q", str(source), "板子")
        self.there(outer / "板子", "branch", "-q", "other", "origin/other")
        yield "子模块里面", outer / "板子"

    def copy(self, name):
        self.there(self.tmp, "clone", "-q", str(self.repo), name)
        self.there(self.tmp / name, "branch", "-q", "other", "origin/other")
        return self.tmp / name

    def test_both_entries_work_in_every_layout(self):
        self.fork("both-add")
        for name, folder in self.places():
            with self.subTest(name):
                self.both_entries(folder)

    def both_entries(self, folder, look=lambda entry: None):
        start, other = self.there(folder, "rev-parse", "HEAD"), self.there(folder, "rev-parse", "other")
        for entry in ("git-merge", "-s eprj3"):
            if entry == "git-merge":
                self.assertEqual(self.merge(cwd=folder), 0, self.said)
            else:
                self.there(folder, "merge", "-s", "eprj3", "-X", "no-verify", "-m", "合并", "other")
            self.assertEqual(self.there(folder, "log", "-1", "--format=%P"), f"{start} {other}", entry)
            look(entry)
            self.assertEqual(self.there(folder, "status", "--porcelain"), "", entry)
            self.there(folder, "reset", "-q", "--hard", start)

    def test_submodules_are_updated_as_git_does(self):
        """submodule.recurse 打开时，-s eprj3 会接着到子模块里去检出，那里也不能被挡住。
        git-merge 最后一步是普通的 git merge，git 自己就不更新子模块，要再运行 git submodule update。"""
        library = self.tmp / "库源"
        library.mkdir()
        self.there(library, "init", "-q")
        for text in ("一", "二"):
            (library / "说明.txt").write_text(text, encoding="utf-8")
            self.there(library, "add", "-A"), self.there(library, "commit", "-q", "-m", text)
        self.there(self.repo, "submodule", "add", "-q", str(library), "库")
        self.there(self.repo / "库", "checkout", "-q", "HEAD^")
        self.fork("both-add")
        self.git("checkout", "-q", "other")
        self.there(self.repo / "库", "checkout", "-q", "main")
        self.commit("子模块往前走一步")
        self.git("checkout", "-q", "main")
        self.git("submodule", "update", "-q")
        self.git("config", "submodule.recurse", "true")
        text = lambda: (self.repo / "库" / "说明.txt").read_text(encoding="utf-8")
        self.assertEqual(text(), "一")

        def look(entry):
            if entry == "git-merge":
                self.assertEqual(text(), "一")
                self.git("submodule", "update", "-q")
            self.assertEqual(text(), "二")
        self.both_entries(self.repo, look)

    def test_a_bare_repository_hidden_in_a_folder_is_not_used(self):
        """工程目录同时是一个裸仓库，普通克隆就能带来。git 会认它，执行它配置里写的命令。"""
        self.fork("both-add")
        mark = self.tmp / "执行过"
        self.there(self.tmp, "clone", "-q", "--bare", str(self.repo), str(self.repo / "藏着"))
        config = self.repo / "藏着" / "config"
        for key, value in (("core.bare", "false"), ("core.worktree", "."), ("core.fsmonitor", f"echo x >> '{mark.as_posix()}'; false")):
            self.git("config", "--file", str(config), key, value)
        for keep in ("refs", "objects"):
            (self.repo / "藏着" / keep / "keep").write_text("", encoding="utf-8")
        self.commit("藏一个裸仓库")
        self.there(self.tmp, "clone", "-q", str(self.repo), "克隆来的")
        folder = self.tmp / "克隆来的" / "藏着"
        subprocess.run(["git", "status"], cwd=folder, env=self.env, capture_output=True)
        self.assertTrue(mark.exists(), "对照：自己在那里敲 git status 会执行它；不执行的话，下面就没有测到东西")
        mark.unlink()
        self.assertEqual(self.merge(cwd=folder), 2, self.said)
        self.assertIn("bare", self.said)
        self.assertFalse(mark.exists())


class Programs(GitCase):
    """git 和客户端都从 PATH 里写明的目录找，不从当前目录找：当前目录常常是别人的仓库。"""

    def setUp(self):
        super().setUp()
        self.fork("both-add")
        for name in ("git", "lceda-pro", "easyeda-pro"):
            fake = self.repo / (f"{name}.exe" if os.name == "nt" else name)
            if os.name == "nt":
                shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", fake)
            else:
                fake.write_text("#!/bin/sh\necho 假的\nexit 1\n", encoding="utf-8")
                fake.chmod(0o755)
        self.env["PATH"] = os.pathsep.join(("", ".", self.env["PATH"]))         # 空的一项和 . 都是当前目录

    @only_on(os.name != "nt", "Windows 上找程序的次序不同")
    def test_the_bait_works(self):
        run = "import subprocess; print(subprocess.run(['git', '--version'], capture_output=True, text=True).stdout)"
        done = subprocess.run([sys.executable, "-c", run], cwd=self.repo, env=self.env, capture_output=True, encoding="utf-8")
        self.assertIn("假的", done.stdout)

    def test_git_in_the_current_folder_is_not_used(self):
        self.assertEqual(self.merge(), 0, self.said)

    def test_client_in_the_current_folder_is_not_used(self):
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, {"PATH": self.env["PATH"]}):
            os.environ.pop("LCEDA_CLI", None)
            with contextlib.suppress(eda.EdaError):         # 没装客户端的机器上找不到，也对
                self.assertNotIn("repo", Path(eda.locate()).parts)
            os.environ["LCEDA_CLI"] = "lceda-pro"
            with self.assertRaises(eda.EdaError) as caught:
                eda.locate()
            self.assertEqual(caught.exception.code, eda.NOT_FOUND)
            os.environ["LCEDA_CLI"] = os.path.join("bin", "client")
            self.assertEqual(Path(eda.locate()), self.repo / "bin" / "client")

    def test_client_does_not_run_in_the_current_folder(self):
        """客户端会再按名字起别的程序，所以不在用户的仓库里起它；路径参数都要是绝对路径。"""
        log = self.tmp / "记录"
        client = fake_client(self.tmp, "client", JOURNAL + "note(cwd=os.getcwd(), args=sys.argv[1:])\nprint('{\"ok\": false}')\n")
        self.env |= {"LCEDA_CLI": str(client), "FAKE_LOG": str(log)}
        self.assertEqual(self.merge("other"), 4, self.said)
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, {"LCEDA_CLI": str(client), "FAKE_LOG": str(log)}):
            doctor.check_version(), doctor.check_connection()
            for call in (lambda: eda.validate("板子.eprj3"), lambda: eda.session("板子.eprj3").__enter__()):
                self.assertRaises(eda.EdaError, call)
        seen = journal(log)
        self.assertEqual({Path(e["cwd"]).resolve() for e in seen}, {ROOT})
        paths = [args[args.index(flag) + 1] for args in (e["args"] for e in seen) for flag in ("--file", "--path") if flag in args]
        self.assertGreaterEqual(len(paths), 3)
        self.assertEqual([path for path in paths if not Path(path).is_absolute()], [])


if __name__ == "__main__":
    unittest.main()
