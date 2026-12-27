"""本工具在客户端里开的无界面会话，不管怎样结束都要关掉；关不掉的写进报告。别人开的会话一个也不碰。

用一个假客户端：开、关会话记进日志，session list 照日志回答；打开、关闭、执行脚本会不会出错由 FAKE_PLAN 决定。"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import CommandCase, fake_client                    # noqa: E402
from eprj3_merge import eda                                     # noqa: E402

FAKE = r'''
import json, os, time, uuid
log, plan = os.environ["FAKE_LOG"], json.loads(os.environ.get("FAKE_PLAN") or "{}")
args = sys.argv[1:]
named = dict(zip(args[2::2], args[3::2])) if args[:1] == ["session"] else dict(zip(args[1::2], args[2::2]))

def events():
    try:
        with open(log, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []

def note(**event):
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")

def answer(value=None, code=None):
    print(json.dumps({"ok": code is None, "value": value, **({"error": {"code": code, "message": code}} if code else {})}))

if args[:1] == ["open"]:
    sid = str(uuid.uuid4())
    note(do="open", sid=sid, path=named["--path"])
    if plan.get("open") == "timeout":           # 客户端报超时，会话却已经开出来了
        answer(code="REQUEST_TIMEOUT")
    else:
        answer({"sessionId": sid, "path": named["--path"], "headless": True})
elif args[:2] == ["session", "close"]:
    sid = named["--session"]
    failed = [e for e in events() if e["do"] == "close-failed" and e["sid"] == sid]
    if plan.get("close") == "fail" or plan.get("close") == "fail-once" and not failed:
        note(do="close-failed", sid=sid)
        answer(code="REQUEST_TIMEOUT")
    else:
        note(do="close", sid=sid)
        answer({"closed": True})
elif args[:2] == ["session", "list"]:
    seen = {}
    for e in events():
        if e["do"] == "open":
            seen[e["sid"]] = {"sessionId": e["sid"], "renderId": 1, "status": "alive", "headless": e.get("headless", True),
                              "origin": e.get("origin", "cli"), "path": e["path"], "title": None}
        elif e["do"] == "close" and e["sid"] in seen:
            seen[e["sid"]]["status"] = "closed"
    answer(list(seen.values()))
elif args[:1] == ["invoke"]:
    if plan.get("invoke") == "slow":
        time.sleep(plan.get("seconds", 3))
    answer(code="REQUEST_TIMEOUT")
else:
    answer(code="UNKNOWN_COMMAND")
'''


class FakeEditor:
    def start_editor(self, root: Path, plan: dict | None = None):
        self.log = root / "sessions.jsonl"
        client = fake_client(root, "fake_editor", FAKE)
        for patch in (mock.patch.dict(os.environ, {"LCEDA_CLI": str(client), "FAKE_LOG": str(self.log), "FAKE_PLAN": json.dumps(plan or {})}),
                      mock.patch.object(eda, "_asked", set()), mock.patch.object(eda, "_open", {})):
            patch.start()
            self.addCleanup(patch.stop)

    def plan(self, **plan):
        os.environ["FAKE_PLAN"] = json.dumps(plan)

    def alive(self) -> dict[str, str]:
        """会话 id -> 工程路径，只算还活着的。"""
        seen = {}
        for line in self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []:
            event = json.loads(line)
            if event["do"] == "open":
                seen[event["sid"]] = event["path"]
            elif event["do"] == "close":
                seen.pop(event["sid"], None)
        return seen

    def someone_else(self, sid: str, path: str, **more):
        with self.log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"do": "open", "sid": sid, "path": path, **more}, ensure_ascii=False) + "\n")


class LargeResults(unittest.TestCase):
    """CLI 一次最多返回 8 MB，超过时报 RESULT_TOO_LARGE。这时结果先存在会话里，再分段取回，取完删掉。"""

    def client(self, value):
        self.kept, self.parts, self.given = {}, 0, []
        def call(*args, stdin=None):
            given = json.loads(dict(zip(args[1::2], args[2::2])).get("--args", "null")) or {}
            self.given.append(given)
            if "__keep] = JSON.stringify" in stdin:
                self.kept[given["__keep"]] = json.dumps(value)        # 和脚本一样转成纯 ASCII
                return len(self.kept[given["__keep"]])
            if ".slice(" in stdin:
                self.parts += 1
                return self.kept[given["__keep"]][given["at"]:given["at"] + given["size"]]
            if "delete globalThis" in stdin:
                return self.kept.pop(given["__keep"]) and True
            raise eda.EdaError('{"code": "RESULT_TOO_LARGE"}', "RESULT_TOO_LARGE")
        return mock.patch.object(eda, "call", side_effect=call)

    def test_a_large_result_comes_in_parts(self):
        value = {"netlist": "网表" * 30, "violations": list(range(25))}
        with self.client(value), mock.patch.object(eda, "PART_SIZE", 17):
            self.assertEqual(eda.Session("s").run("return big;", {"uuid": "p"}), value)
        self.assertEqual(self.kept, {})
        self.assertEqual(self.parts, -(-len(json.dumps(value)) // 17))
        self.assertEqual(self.given[1]["uuid"], "p")            # 脚本自己的参数照样带上

    def test_other_errors_are_not_retried(self):
        with mock.patch.object(eda, "call", side_effect=eda.EdaError("x", "SESSION_DEAD")) as call:
            with self.assertRaises(eda.EdaError):
                eda.Session("s").run("return 1;")
        self.assertEqual(call.call_count, 1)

    def test_reads_that_stay_empty_say_so_with_their_own_code(self):
        """读取类调用一直为空时带上 EMPTY_READ，复验靠它换新会话重做一次。"""
        with mock.patch.object(eda, "call", return_value="null") as call, mock.patch.object(eda.time, "sleep"):
            with self.assertRaises(eda.EdaError) as caught:
                eda.Session("s").retry("return null;", tries=3)
        self.assertEqual((caught.exception.code, str(caught.exception), call.call_count), (eda.EMPTY_READ, "读取一直为空", 3))
        self.assertIn(eda.EMPTY_READ, eda.RETRY)


class Sessions(FakeEditor, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start_editor(self.root)
        self.index = self.root / "工程" / "a.eprj3"
        self.index.parent.mkdir()
        self.index.write_text("{}", encoding="utf-8")

    def test_closed_after_use_and_when_the_work_fails(self):
        with eda.session(self.index):
            self.assertEqual(len(self.alive()), 1)
        with self.assertRaises(eda.EdaError), eda.session(self.index) as session:
            session.run("return 1")
        self.assertEqual(self.alive(), {})
        self.assertEqual(eda.tidy(), [])

    def test_a_failed_open_that_still_opened_is_closed_afterwards(self):
        """打开命令报了超时，客户端却把会话开出来了：拿不到 id，收尾时按工程路径找出来关掉。"""
        self.plan(open="timeout")
        with self.assertRaises(eda.EdaError), eda.session(self.index):
            pass
        self.assertEqual(len(self.alive()), 1)
        self.assertEqual(eda.tidy(), [])
        self.assertEqual(self.alive(), {})

    def test_a_close_that_failed_is_tried_again(self):
        self.plan(close="fail-once")
        with eda.session(self.index):
            pass
        self.assertEqual(len(self.alive()), 1)
        self.assertEqual(eda.tidy(), [])
        self.assertEqual(self.alive(), {})

    def test_sessions_that_cannot_be_closed_are_named(self):
        self.plan(close="fail")
        with eda.session(self.index):
            pass
        self.assertEqual(eda.tidy(), list(self.alive()))
        self.assertEqual(len(self.alive()), 1)
        self.assertEqual(eda.tidy(), [], "收过一次尾就不再管")

    def test_sessions_of_others_are_left_alone(self):
        """用户开的、带窗口的、别的程序在别处开的无界面会话，都不关。"""
        others = {"user": str(self.root / "用户" / "b.eprj3"), "window": str(self.root / "窗口" / "c.eprj3"),
                  "elsewhere": str(self.root / "别处" / "d.eprj3")}
        self.someone_else("user", others["user"], origin="user", headless=False)
        self.someone_else("window", others["window"], headless=False)
        self.someone_else("elsewhere", others["elsewhere"])
        self.plan(open="timeout")
        with self.assertRaises(eda.EdaError), eda.session(self.index):
            pass
        self.assertEqual(eda.tidy(), [])
        self.assertEqual(self.alive(), {k: v for k, v in others.items()})
        self.assertEqual(eda.sweep(under=self.root / "别处"), (["elsewhere"], []))
        self.assertEqual(set(self.alive()), {"user", "window"})

    def test_the_service_closes_what_a_stopped_worker_left(self):
        """MCP 服务：做合并的进程被直接结束（Windows 上的取消）以后，按这次调用的副本目录找出它开的会话关掉，别处的不动。"""
        from eprj3_merge import mcp
        copies = self.root / "copies"
        self.someone_else("ours", str(copies / "eprj3-merge-1" / "project" / "x.eprj3"))
        self.someone_else("theirs", str(self.root / "别处" / "y.eprj3"))
        with contextlib.redirect_stderr(io.StringIO()) as said:
            mcp.tidy_up(copies)
        self.assertEqual(set(self.alive()), {"theirs"})
        self.assertIn("替它关掉了客户端里 1 个无界面会话", said.getvalue())
        self.someone_else("stuck", str(copies / "eprj3-merge-2" / "project" / "x.eprj3"))
        self.plan(close="fail")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            mcp.tidy_up(copies)
        self.assertIn("session close --session stuck --destroy true", said.getvalue())

    def test_the_client_does_not_get_our_standard_input(self):
        """MCP 服务的标准输入是协议管道，一直开着、没有数据。CLI 接了它的话，读一下就会一直等；
        Windows 上更糟，主线程在管道上读的时候，接了同一根管道的子进程启动时就卡住。"""
        client = fake_client(self.root, "reads_input", 'import json\nprint(json.dumps({"ok": True, "value": len(sys.stdin.read())}))\n')
        run = "import sys; from eprj3_merge import eda; print(eda.call('anything'))"
        env = {**os.environ, "LCEDA_CLI": str(client), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        service = subprocess.Popen([sys.executable, "-c", run], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
        for stream in (service.stdin, service.stdout):
            self.addCleanup(stream.close)
        self.addCleanup(lambda: service.poll() is None and service.kill())
        try:
            code = service.wait(60)         # 标准输入一直开着，不写也不关
        except subprocess.TimeoutExpired:
            self.fail("CLI 在等这边的标准输入")
        self.assertEqual((code, service.stdout.read().strip()), (0, "0"))

    def test_without_opening_anything_the_client_is_not_asked(self):
        with mock.patch.object(eda, "call", side_effect=AssertionError("不该调用客户端")):
            self.assertEqual(eda.tidy(), [])

    def test_copies_go_into_the_scratch_folder_when_one_is_given(self):
        with mock.patch.dict(os.environ, {eda.SCRATCH_VARIABLE: str(self.root)}), eda.scratch() as tmp:
            self.assertEqual(Path(tmp).parent, self.root)


class MergeExits(FakeEditor, CommandCase):
    """整条合并命令：复验时客户端一直超时，退出码 4；自己开的会话都关掉，关不掉的写进报告和屏幕。"""

    def setUp(self):
        super().setUp()
        self.start_editor(self.root)
        self.addCleanup(setattr, eda, "timeout", eda.timeout)

    def test_timeouts_leave_no_session_behind(self):
        code, text = self.run_case("separate")
        self.assertEqual(code, 4, text)
        self.assertTrue(self.log.exists())
        self.assertEqual(self.alive(), {})
        self.assertEqual(json.loads(self.report.read_text(encoding="utf-8"))["sessions_left_open"], [])
        self.assertNotIn("没能关掉", text)

    def test_sessions_that_cannot_be_closed_are_in_the_report(self):
        self.plan(close="fail")
        code, text = self.run_case("separate")
        self.assertEqual(code, 4, text)
        left = json.loads(self.report.read_text(encoding="utf-8"))["sessions_left_open"]
        self.assertEqual(sorted(left), sorted(self.alive()))
        self.assertTrue(left)
        self.assertIn("没能关掉", text)
        for sid in left:
            self.assertIn(f"session close --session {sid} --destroy true", text)


if __name__ == "__main__":
    unittest.main()
