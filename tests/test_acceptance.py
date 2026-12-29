"""验收脚本自己的检验：表和文档、用例、测试名对得上，没过和没跑成的混不过去，存出来的文件不带本机信息。"""
import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "examples")]
sys.path.insert(0, str(ROOT / "tests"))
import acceptance                                               # noqa: E402
import cases                                                    # noqa: E402
import support                                                  # noqa: E402
from acceptance import CLIENT_ONLY, FAIL, NOT_HERE, NOT_RUN, PASS  # noqa: E402
from test_sessions import FakeEditor                            # noqa: E402

SUITE = f'''
import unittest
class A(unittest.TestCase):
    def test_good(self): pass
    def test_bad(self): self.fail("不对")
    def test_skipped(self): self.skipTest("没有工程")
    def test_elsewhere(self): self.skipTest({support.ELSEWHERE + "只有别的系统上才有"!r})
    def test_one_part_bad(self):
        for n in range(3):
            with self.subTest(n): self.assertNotEqual(n, 1)
    def test_one_part_skipped(self):
        for n in range(3):
            with self.subTest(n):
                if n == 1: self.skipTest("少一个工程")
class B(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise OSError("起不来")
    def test_never(self): pass
'''


class Table(unittest.TestCase):
    def test_every_row_is_in_the_document(self):
        text = (ROOT / "docs" / "acceptance.md").read_text(encoding="utf-8")
        for row in acceptance.ROWS:
            with self.subTest(row.id):
                self.assertIn(f"| {row.id} | {row.what} | {'完整档' if row.client else '离线档'} |", text)
        self.assertEqual(sorted(re.findall(r"^\| ([GTS]\d(?:\.\d)?) \|", text, re.M)), sorted(r.id for r in acceptance.ROWS))

    def test_named_tests_exist(self):
        def ids(suite):
            for item in suite:
                yield from ids(item) if isinstance(item, unittest.TestSuite) else (item.id(),)
        known = {f: list(ids(unittest.TestLoader().discover(str(ROOT / f)))) for f in ("tests", "tests/editor")}
        for row in acceptance.ROWS:
            for name in row.check.names if isinstance(row.check, acceptance.Tests) else ():
                with self.subTest(name):
                    self.assertTrue(any(acceptance.matches(i, [name]) for i in known[row.check.folder]))

    def test_classes_cover_the_cases_and_agree_with_the_document(self):
        stopped = {n for n, c in cases.CASES.items() if c.expect in ("conflict", "rejected")}
        members = [n for _, names in acceptance.CLASSES.values() for n in names]
        self.assertEqual((sorted(members), len(members)), (sorted(stopped), len(stopped)))
        number, listed = None, {}
        for line in (ROOT / "docs" / "semantic-conflicts.md").read_text(encoding="utf-8").splitlines():
            if row := re.match(r"\| (?:(\d)\. ([^|]+?) )?\| `([\w-]+)` \|", line):
                number = int(row[1]) if row[1] else number
                listed.setdefault(number, set()).add(row[3])
            elif not line.startswith("|"):
                number = None
        listed[3].remove("deleted-widened")         # 放行的，列在那里作对照
        self.assertEqual({n: set(names) for n, (_, names) in acceptance.CLASSES.items()}, {n: v for n, v in listed.items() if n})


class Judging(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "test_made_up.py").write_text(SUITE, encoding="utf-8")
        self.addCleanup(sys.modules.pop, "test_made_up", None)          # 每个测试各写一份，别用上一份
        self.addCleanup(sys.path.__setitem__, slice(None), list(sys.path))

    def suite(self, *names):
        out = self.root / "out.json"
        with contextlib.redirect_stderr(io.StringIO()):
            acceptance.run_suite(str(self.root), list(names), str(out))
        return json.loads(out.read_text(encoding="utf-8"))

    def test_failures_and_skips_are_told_apart(self):
        done = acceptance.Run(False, [])
        self.addCleanup(done.tmp.cleanup)
        done.tests["tests"] = got = self.suite()
        states = {n.removeprefix("test_made_up."): t["state"] for n, t in got.items()}
        self.assertEqual({n: s for n, s in states.items() if n.startswith("A")},
                         {"A.test_good": PASS, "A.test_bad": FAIL, "A.test_skipped": NOT_RUN, "A.test_elsewhere": NOT_HERE,
                          "A.test_one_part_bad": FAIL, "A.test_one_part_skipped": NOT_RUN})
        self.assertIn(FAIL, [s for n, s in states.items() if "setUpClass" in n])       # 整个类起不来，也算没过
        for names, state in ((["A.test_good"], PASS), (["A.test_good", "A.test_skipped"], NOT_RUN), (["A.test_bad", "A.test_skipped"], FAIL),
                             (["A.test_good", "A.test_renamed"], NOT_RUN), ([], FAIL),
                             (["A.test_good", "A.test_elsewhere"], PASS), (["A.test_elsewhere"], NOT_RUN),
                             (["A.test_elsewhere", "A.test_skipped"], NOT_RUN)):
            with self.subTest(names):
                self.assertEqual(acceptance.tests(*(f"test_made_up.{n}" for n in names))(done)[0], state)

    def test_tests_skipped_elsewhere_are_counted(self):
        """只在别的系统上有意义的测试，跳过时写明个数，不混进没跑成；测试那边和验收脚本认同一个开头。"""
        self.assertEqual(acceptance.ELSEWHERE, support.ELSEWHERE)
        done = acceptance.Run(False, [])
        self.addCleanup(done.tmp.cleanup)
        done.tests["tests"] = self.suite()
        state, said = acceptance.tests("test_made_up.A.test_good", "test_made_up.A.test_elsewhere")(done)
        self.assertEqual((state, said), (PASS, "2 项测试，通过 1，这个系统上不适用 1"))
        state, said = acceptance.tests("test_made_up.A.test_elsewhere")(done)
        self.assertEqual(state, NOT_RUN)
        self.assertIn("这个系统上一项都不适用", said)

    def test_only_the_named_tests_run(self):
        self.assertEqual(list(self.suite("test_made_up.A.test_good")), ["test_made_up.A.test_good"])

    def test_exit_code(self):
        code = lambda *states: acceptance.exit_code([{"state": s} for s in states])
        self.assertEqual([code(PASS, CLIENT_ONLY), code(PASS, FAIL, NOT_RUN), code(PASS, NOT_RUN)], [0, 1, 4])

    def test_children_write_in_the_same_encoding(self):
        """重放、越界检查这些子进程的标准错误直接进同一个窗口或文件，要和这边的标准错误同一个编码；标准输出按同一个编码读回来。"""
        run = acceptance.Run(False, [])
        self.addCleanup(run.tmp.cleanup)
        for encoding in ("gbk", "utf-8"):
            with self.subTest(encoding), mock.patch.object(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding=encoding)):
                said = run.python("-c", "import sys; print(sys.stderr.encoding, sys.stdout.encoding, sys.stderr.errors, '跳过')")
            self.assertEqual(said.stdout.split(), [encoding, encoding, "backslashreplace", "跳过"])

    def test_one_goal_from_the_command_line(self):
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(acceptance.main(["--only", "T3"]), 0)
        self.assertIn("| T3 |", said.getvalue())
        self.assertIn("1k / 10k / 4.7k", said.getvalue())
        self.assertNotIn("| T4 |", said.getvalue())

    def test_what_only_verification_finds(self):
        """复验拦下的用例可以带一条要裁决的冲突；没靠复验就报出来的、退出码不对的、写出了的，都不算。"""
        names = [n for n, c in cases.CASES.items() if c.expect == "rejected"]
        late = {"exit_code": 3, "written": False, "status": "复验不通过", "conflicts": [], "verification": {"checks": []}}
        early = {"exit_code": 0, "written": True, "status": "没有复验", "conflicts": [], "verification": None}
        split = [{"kind": "net-split"}]
        for changed, state in (({}, PASS), ({("split-net", True): {**late, "conflicts": split}}, PASS),
                               ({("split-net", False): {**early, "exit_code": 1, "written": False, "conflicts": split}}, FAIL),
                               ({("too-close", True): {**late, "exit_code": 1}}, FAIL), ({("too-close", True): {**late, "written": True}}, FAIL),
                               ({("too-close", True): {**late, "verification": None}}, FAIL), ({("too-close", True): {**late, "exit_code": 4}}, NOT_RUN)):
            with self.subTest(changed):
                done = acceptance.Run(True, ["G3.2"])
                self.addCleanup(done.tmp.cleanup)
                done.cases = {(n, v): r for n in names for v, r in ((True, late), (False, early))} | changed
                self.assertEqual(acceptance.outcomes("rejected", True)(done)[0], state)

    def test_projects_not_fetched_are_named_not_failed(self):
        """G1.1：拉到的都一致且不少于 3 个就通过，没拉到的列出名字；拉到的有一个不一致就不过。工程用自带的案例代替。"""
        listing, store = self.root / "projects.json", self.root / "projects"
        for name in ("a", "b", "c", "d"):
            shutil.copytree(ROOT / "examples" / "sensor-node" / "base", store / name / "p")
        def judge(names):
            listing.write_text(json.dumps([{"name": n, "path": "p"} for n in names]), encoding="utf-8")
            done = acceptance.Run(False, ["G1.1"])
            self.addCleanup(done.tmp.cleanup)
            # 真跑时 main 开头的 fix_console 保证标准错误写得出中文；这里没有经过 main，英文 Windows 上会是 cp1252
            with mock.patch.object(acceptance, "LISTING", listing), mock.patch.object(acceptance, "PROJECTS", store), \
                    mock.patch.object(acceptance, "child_encoding", lambda: "utf-8"):
                return acceptance.roundtrip(done)
        state, said = judge(["a", "b", "c", "gone"])
        self.assertEqual(state, PASS)
        self.assertIn("没拉到 1 个：gone", said)
        self.assertEqual(judge(["a", "b", "gone"])[0], NOT_RUN)
        board = next((store / "d" / "p" / "pcb").glob("*.epcb2"))
        board.write_bytes(board.read_bytes() + b"not a record\n")      # 读不进来，和不一致一样算没过
        state, said = judge(["a", "b", "c", "d"])
        self.assertEqual(state, FAIL)
        self.assertIn("（d）", said)

    def test_a_retry_is_not_hidden(self):
        """客户端没有响应、重做一次才成的，表里写出个数，明细里写出是哪个用例的哪一步。"""
        names = [n for n, c in cases.CASES.items() if c.expect == "merged"]
        good = {"exit_code": 0, "written": True, "status": "复验通过", "conflicts": [], "verification": {"checks": [], "retries": []}}
        slow = {**good, "verification": {"checks": [], "retries": ["打开合并结果时客户端没有响应，已重试一次"]}}
        done = acceptance.Run(False, ["G2.4"])
        self.addCleanup(done.tmp.cleanup)
        done.cases = {(n, True): good for n in names}
        state, said = acceptance.outcomes("merged", True)(done)
        self.assertEqual((state, "重做" in said), (PASS, False))
        done.cases["both-add", True] = slow
        state, said = acceptance.outcomes("merged", True)(done)
        self.assertEqual(state, PASS)
        self.assertIn("重做过一次的有 1 个", said)
        detail, _ = acceptance.save(done, [{"id": "G2.4", "what": "x", "state": state, "seen": said, "seconds": 1.0}], self.root / "saved")
        kept = json.loads(detail.read_text(encoding="utf-8"))["cases"]
        self.assertEqual([n for n, c in kept.items() if c["retries"]], ["both-add（复验）"])

    def test_a_retry_in_the_replay_is_not_hidden(self):
        """重放里重做过的步，明细里也写出是哪一步、因为什么，不只写个数。"""
        step = {"project": "p", "before": "aaaaaaa", "mode": "file", "status": "自动合并", "changed_records": 1, "equal_records": 1,
                "editor_differences": [], "verified": True, "reasons": [], "footprints": [], "different_because": None}
        why = ["打开乙的工程时客户端没有响应，已重试一次"]
        done = acceptance.Run(False, ["G7.2"])
        self.addCleanup(done.tmp.cleanup)
        done.verify = (0, [{**step, "after": "bbbbbbb", "retries": []}, {**step, "after": "ccccccc", "retries": why}])
        _, said = acceptance.replayed(True)(done)
        self.assertIn("重做过一次的有 1 步", said)
        detail, _ = acceptance.save(done, [{"id": "G7.2", "what": "x", "state": PASS, "seen": said, "seconds": 1.0}], self.root / "saved")
        self.assertEqual(json.loads(detail.read_text(encoding="utf-8"))["replay_retries"],
                         [{"project": "p", "before": "aaaaaaa", "after": "ccccccc", "mode": "file", "retries": why}])

    def test_trials_are_counted_not_called_a_pass(self):
        """两个宿主的实测写几比几；单独重跑的另列，不替换原来的结果；日志少了或版本混了算没过。"""
        done = acceptance.Run(False, ["G8.2"])
        self.addCleanup(done.tmp.cleanup)

        def put(name, case, passed, version="0.6.0"):
            folder = self.root / "results" / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "host.jsonl").write_text("", encoding="utf-8")
            record = {"case": case, "passed": passed, "host_exit_code": 0, "calls": [{"reply": f'{{"tool_version": "{version}"}}'}]}
            (folder / "record.json").write_text(json.dumps(record), encoding="utf-8")
        for host in ("claude", "codex"):
            for n in range(1, 8):
                put(f"{host}-case{n}", n, n != 6)
        put("claude-case6s", "6s", True, "0.8.0")
        with mock.patch.object(acceptance, "TRIALS", self.root / "results"):
            rows = acceptance.judge(done)
            self.assertEqual(rows[0]["state"], PASS)
            table = acceptance.as_table(rows)
            self.assertIn("| **已实测，各 6/7** | |", table)
            self.assertRegex(table, r"\| G8\.2 \| [^|]+ \| 已实测，各 6/7 \| Claude Code 7 个用例过 6，没过的是用例 6；")
            self.assertIn("单独重跑的：Claude Code 用例 6s（0.8.0）过", table)
            put("codex-case5", 5, False)
            self.assertIn("已实测，Claude Code 6/7、Codex 5/7", acceptance.as_table(acceptance.judge(done)))
            put("codex-case5", 5, True, "0.8.0")
            self.assertEqual(acceptance.judge(done)[0]["state"], FAIL)
            (self.root / "results" / "codex-case5" / "host.jsonl").unlink()
            self.assertIn("没有记录：Codex 用例 5", acceptance.judge(done)[0]["seen"])

    def test_the_newest_set_of_trials_is_read(self):
        """results 下按版本命名的子目录是后来整组重跑的，读版本最高的那组；重跑过的用例按最后一次算，并写明。"""
        done = acceptance.Run(False, ["G8.2"])
        self.addCleanup(done.tmp.cleanup)

        def put(name, case, passed, version):
            folder = self.root / "results" / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "host.jsonl").write_text("", encoding="utf-8")
            record = {"case": case, "passed": passed, "host_exit_code": 0, "calls": [{"reply": f'{{"tool_version": "{version}"}}'}]}
            (folder / "record.json").write_text(json.dumps(record), encoding="utf-8")
        for host in ("claude", "codex"):
            for n in range(1, 8):
                put(f"{host}-case{n}", n, False, "0.6.0")
                for version in ("0.9.2", "0.10.0"):
                    put(f"{version}/{host}-case{n}", n, n != 6, version)
            put(f"0.10.0/{host}-case6r", "6r", True, "0.10.0")
        put("0.10.0/codex-case1", 1, False, "0.10.0")
        put("0.10.0/codex-case1-第2次", 1, True, "0.10.0")
        (self.root / "results" / "0.10.0" / "codex-case1" / "说明.md").write_text("# 这一次没过的原因：客户端超时\n\n- 两次合并都退出码 4。\n", encoding="utf-8")
        (self.root / "results" / "0.10.0" / "说明").mkdir()
        with mock.patch.object(acceptance, "TRIALS", self.root / "results"):
            (row,) = acceptance.judge(done)
            table = acceptance.as_table([row])
        self.assertEqual(row["state"], PASS)
        # 重跑过的，原因紧跟在几比几后面，表里的结果一格和总行都带着
        said = "已实测，各 6/7（Codex 用例 1 第一次因客户端超时没做成，按跑前写定的规矩重跑）"
        self.assertIn(said + "。Claude Code 7 个用例过 6，没过的是用例 6；Codex 7 个用例过 6，没过的是用例 6；工具版本 0.10.0", row["seen"])
        self.assertIn(f"| **{said}** | |", table)
        self.assertIn(f"| {said} | Claude Code 7 个用例过 6", table)
        self.assertIn("（记录在 trials/results/0.10.0）。Codex 用例 1 跑了 2 次，按最后一次算，前面的说明见 codex-case1/说明.md。同一组里另外跑的：Claude Code 用例 6r（0.10.0）过、Codex 用例 6r（0.10.0）过", row["seen"])
        # 没有说明的也照样写明重跑过，原因写「没有写明」
        put("0.10.0/claude-case2-第2次", 2, True, "0.10.0")
        with mock.patch.object(acceptance, "TRIALS", self.root / "results"):
            (row,) = acceptance.judge(done)
        self.assertIn("（Claude Code 用例 2 第一次因没有写明的原因没做成，按跑前写定的规矩重跑；Codex 用例 1 第一次因客户端超时没做成", row["seen"])

    def test_a_missing_client_is_not_a_pass(self):
        done = acceptance.Run(True, ["T1", "G4.2"])
        self.addCleanup(done.tmp.cleanup)
        done.client = {"exit_code": 4, "status": "要先修：客户端", "checks": []}
        rows = acceptance.judge(done)
        self.assertEqual({r["id"]: r["state"] for r in rows}, {"G4.2": NOT_RUN, "T1.1": PASS, "T1.2": NOT_RUN})
        self.assertEqual(acceptance.exit_code(rows), 4)

    def test_saved_files_say_nothing_about_this_computer(self):
        done = acceptance.Run(False, ["T3"])
        self.addCleanup(done.tmp.cleanup)
        rows = [{"id": "T3", "what": "x", "state": FAIL, "seen": f"{Path.home()}/x 和 {done.root}/y", "seconds": 1.0}]
        for path in acceptance.save(done, rows, self.root / "saved"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(str(Path.home()), text)
            self.assertNotIn(str(done.root), text)


LEAK = """
import pathlib, sys, tempfile
from eprj3_merge import eda
index = pathlib.Path(tempfile.mkdtemp(prefix="eprj3-merge-")) / "a.eprj3"
index.write_text("{}", encoding="utf-8")
eda.call("open", "--path", str(index), "--headless", "true")
"""


class SessionsLeft(FakeEditor, unittest.TestCase):
    """完整档的每次合并、复验、编辑器测试跑完，客户端里都不能留下本工具开的无界面会话；留下的替它关掉，用到它的行算没过。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start_editor(self.root)
        self.run_ = acceptance.Run(True, [])
        self.addCleanup(self.run_.tmp.cleanup)
        self.run_.client = {"exit_code": 0, "status": "都可用", "checks": []}
        self.someone_else("别人的", str(self.run_.root / "x" / "b.eprj3"), origin="user")

    def judge(self, *rows):
        self.run_.rows = [acceptance.Row(name, name, check, True) for name, check in rows]
        with contextlib.redirect_stderr(io.StringIO()):
            return {r["id"]: (r["state"], r["seen"]) for r in acceptance.judge(self.run_)}

    def test_a_row_that_left_a_session_fails_and_the_session_is_closed(self):
        def leaky(run):
            run.touched.add("漏的")
            run.watched("漏的", "-c", LEAK)
            return PASS, "合并了"

        def clean(run):
            run.touched.add("干净的")
            run.watched("干净的", "-c", "pass")
            return PASS, "合并了"
        got = self.judge(("A", leaky), ("B", clean), ("C", leaky))
        self.assertEqual({k: v[0] for k, v in got.items()}, {"A": FAIL, "B": PASS, "C": FAIL})     # 同一次运行的结果给第二行用，也算
        self.assertIn("漏的用完还开着本工具的 1 个无界面会话，已经替它关掉", got["A"][1])
        self.assertEqual(list(self.alive()), ["别人的"])
        rows = [{"id": "T1.2", "what": "x", "state": FAIL, "seen": got["A"][1], "seconds": 1.0}]
        detail, table = acceptance.save(self.run_, rows, self.root / "saved")
        kept = json.loads(detail.read_text(encoding="utf-8"))
        self.assertEqual((kept["sessions_checked"], list(kept["sessions_left"])), (2, ["漏的"]))
        self.assertIn("- 会话核对：要客户端的 2 次运行，每次跑完都核对了客户端里本工具开的无界面会话，1 次留下了会话或者没能核对：漏的\n",
                      table.read_text(encoding="utf-8"))

    def test_a_session_that_cannot_be_closed_is_named(self):
        self.plan(close="fail")

        def leaky(run):
            run.touched.add("漏的")
            run.watched("漏的", "-c", LEAK)
            return NOT_RUN, "客户端超时"
        state, seen = self.judge(("A", leaky))["A"]
        stuck = [sid for sid in self.alive() if sid != "别人的"]
        self.assertEqual((state, len(stuck)), (FAIL, 1))
        self.assertIn(f"关不掉的：{stuck[0]}", seen)

    def test_each_editor_test_is_checked_on_its_own(self):
        (self.root / "suite").mkdir()
        (self.root / "suite" / "test_leaky.py").write_text(f"""
import subprocess, sys, unittest
class A(unittest.TestCase):
    def test_leaks(self):
        subprocess.run([sys.executable, "-c", {LEAK!r}], check=True)
    def test_clean(self):
        pass
""", encoding="utf-8")
        out = self.root / "out.json"
        self.run_.watched("编辑器测试", acceptance.__file__, "--suite", str(self.root / "suite"), str(out))
        got = {n.rpartition(".")[2]: t for n, t in json.loads(out.read_text(encoding="utf-8")).items()}
        self.assertEqual({n: t["state"] for n, t in got.items()}, {"test_leaks": FAIL, "test_clean": PASS})
        self.assertIn("已经替它关掉", got["test_leaks"]["why"])
        self.assertEqual(self.run_.left["编辑器测试"], ([], []))
        self.assertEqual(list(self.alive()), ["别人的"])


if __name__ == "__main__":
    unittest.main()
