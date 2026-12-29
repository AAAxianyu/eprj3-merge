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

    def test_a_slow_place_for_the_copies_is_pointed_out(self):
        """macOS 上副本落在 /private/tmp 下面时提示换个目录（/tmp 是指过去的链接）；别的位置、别的系统上不说。"""
        for system, where, told in (("darwin", "/private/tmp", True), ("darwin", "/private/tmp/a/b", True), ("darwin", "/private/tmpfiles", False),
                                    ("darwin", "/private/var/folders/x/T", False), ("win32", "/private/tmp", False)):
            with self.subTest(system=system, where=where), mock.patch.object(eda.sys, "platform", system), \
                    mock.patch.object(eda.os.path, "realpath", lambda path: path), mock.patch.dict(os.environ, {eda.SCRATCH_VARIABLE: where}):
                self.assertEqual((where in eda.slow_place(), "TMPDIR" in eda.slow_place()), (told, told))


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
        self.assertNotIn("/private/tmp 下", text)

    def test_a_slow_place_is_mentioned_when_it_did_not_work_out(self):
        with mock.patch.object(eda, "slow_place", lambda: "副本的位置偏慢"):
            code, text = self.run_case("separate")
        self.assertEqual((code, "副本的位置偏慢" in text), (4, True), text)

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


LOADING = r'''
import json, os, re, time, uuid
log, plan = os.environ["FAKE_LOG"], json.loads(os.environ["FAKE_PLAN"])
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
    sys.exit()

def gave_up(ask, read):
    """脚本问了 ask 以后，在 read 之前有没有「没等到就返回」；有就给出它返回的东西。"""
    found = re.search(r"if \((?:await %s\(\) !== true|!(\w+) \|\| \1\.ok !== true)\) return \{again: '(\w+)'\};" % re.escape(ask), script)
    named = found and (not found[1] or f"const {found[1]} = await {ask}(" in script[:found.start()])
    return {"again": found[2]} if named and found.start() < script.index(read) else None

if args[0] == "open":
    sid = str(uuid.uuid4())
    note(do="open", sid=sid, path=named["--path"])
    answer({"sessionId": sid})
if args[:2] == ["session", "close"]:
    note(do="close", sid=named["--session"])
    answer(True)
if args[:2] == ["session", "list"]:
    closed = {e["sid"] for e in events() if e["do"] == "close"}
    answer([{"sessionId": e["sid"], "path": e["path"], "origin": "cli", "headless": True, "status": "closed" if e["sid"] in closed else "alive"}
            for e in events() if e["do"] == "open"])
if args[0] == "format":
    answer({"problems": []})

sid, script = named["--session"], sys.stdin.read()
mine = [e["do"] for e in events() if e.get("sid") == sid]
path = next(e["path"] for e in events() if e["do"] == "open" and e["sid"] == sid)
reply = "null"
if "getAllPcbsInfo" in script:
    note(do="ask-ready", sid=sid)
    if mine.count("ask-ready") < plan["ready_after"]:
        given = gave_up("eda.dmt_Project.waitForReady", "getAllPcbsInfo")
        if not given:                   # 没有就绪也去读：读回空的，而且这个会话从此不再回应
            note(do="read-too-early", sid=sid)
        reply = json.dumps(given)
    elif "read-too-early" in mine:
        answer(code="REQUEST_TIMEOUT")
    else:
        with open(path, encoding="utf-8") as f:
            profile = json.load(f)["profile"]
        reply = json.dumps({"pcbs": list(profile["pcbs"]), "schs": [
            {"uuid": s, "pages": [p for p, page in profile["sheets"].items() if page["schematic_uuid"] == s]} for s in profile["schematics"]]})
elif "getNetlistFile" in script:
    note(do="ask-settled", sid=sid)
    if mine.count("ask-settled") < plan["settled_after"]:
        given = gave_up("eda.sch_Document.waitForAllDocsConsistent", "getNetlistFile")
        if not given:
            note(do="taken-too-early", sid=sid)
        reply = json.dumps(given or {"netlist": "{}", "drc": []})
    else:
        note(do="taken", sid=sid)
        reply = json.dumps({"netlist": "{}", "drc": []})
elif "checkDetailed" in script:
    reply = json.dumps({"netlist": "{}", "violations": [], "total": 0, "ratlines": []})
elif "rebuildAllCopperRegions" in script:
    note(do="repour", sid=sid)
    reply = '"ok"'
elif "openDocument" in script:
    reply = '"tab"'
elif "closeDocument" in script:
    reply = "true"
answer(reply)
'''


class NotReadyYet(CommandCase):
    """工程没有就绪就不读文档列表，原理图没有一致就不取网表；都等到时限为止，等不到就退出码 4。

    假客户端按脚本里写的判断回话：脚本不看返回值、没等到也去读，就记一笔「读早了」，而且照实测的样子，这个会话以后不再回应。"""

    def setUp(self):
        super().setUp()
        self.log = self.root / "sessions.jsonl"
        client = fake_client(self.root, "loading_editor", LOADING)
        for patch in (mock.patch.dict(os.environ, {"LCEDA_CLI": str(client), "FAKE_LOG": str(self.log)}), mock.patch.object(eda, "_asked", set()),
                      mock.patch.object(eda, "_open", {}), mock.patch.object(eda.Session.retry, "__defaults__", (*eda.Session.retry.__defaults__[:-1], 0.0))):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(setattr, eda, "timeout", eda.timeout)

    def merge(self, name, *options, ready_after=0, settled_after=0):
        with mock.patch.dict(os.environ, {"FAKE_PLAN": json.dumps({"ready_after": ready_after, "settled_after": settled_after})}):
            code, text = self.run_case(name, *options)
        self.did = [json.loads(line)["do"] for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(self.did.count("open"), self.did.count("close"))
        return code, text, json.loads(self.report.read_text(encoding="utf-8"))

    def test_the_list_is_read_only_when_the_project_is_ready(self):
        """问到第 13 次才就绪，比读回空的最多 10 次还多：没有就绪不占次数，也一次都没有提前去读。"""
        code, text, report = self.merge("separate", ready_after=12)
        self.assertEqual((code, report["verification"]["retries"]), (0, []), text)
        self.assertNotIn("read-too-early", self.did)
        self.assertEqual((self.did.count("open"), self.did.count("ask-ready")), (4, 4 * 13))

    def test_repouring_waits_the_same_way(self):
        code, text, report = self.merge("new-pages", ready_after=12)
        self.assertEqual((code, report["verification"]["retries"], self.did.count("repour")), (0, [], 1), text)
        self.assertNotIn("read-too-early", self.did)
        self.assertEqual(self.did.count("ask-ready"), 5 * 13)           # 重铺一份，复验四份

    def test_a_project_that_never_gets_ready_exits_4(self):
        code, text, report = self.merge("separate", "--timeout", "1", ready_after=10 ** 6)
        self.assertEqual((code, report["exit_code"], report["verification"]), (4, 4, None), text)
        self.assertIn("无法完成复验", report["status"])
        self.assertIn("工程一直没有就绪，重试一次后仍然失败", report["status"])
        self.assertEqual(self.did.count("open"), 2 * 4)         # 每份换新会话重做过一次
        self.assertNotIn("通过", report["status"])
        self.assertIn("没有准备好就不去读", text)
        self.assertNotIn("read-too-early", self.did)
        self.assertFalse((self.root / "out").exists())

    def test_the_netlist_is_taken_only_when_the_schematic_has_settled(self):
        code, text, report = self.merge("separate", settled_after=12)
        self.assertEqual((code, report["verification"]["retries"]), (0, []), text)
        self.assertNotIn("taken-too-early", self.did)
        self.assertEqual((self.did.count("taken"), self.did.count("ask-settled")), (4, 4 * 13))

    def test_a_schematic_that_never_settles_exits_4(self):
        code, text, report = self.merge("separate", "--timeout", "1", settled_after=10 ** 6)
        self.assertEqual((code, report["exit_code"], report["verification"]), (4, 4, None), text)
        self.assertIn("原理图的各份文档一直没有一致", report["status"])
        self.assertNotIn("通过", report["status"])
        self.assertFalse({"taken", "taken-too-early"} & {*self.did})
        self.assertFalse((self.root / "out").exists())


class WaitingLimit(unittest.TestCase):
    """还没到能读的时候，按时间等，不按次数。"""

    def ask(self, reply, seconds, limit):
        """每问一次过 seconds 秒，返回 (报错或结果, 问了几次)。"""
        clock, asked = [0.0], []

        def call(*args, stdin=None):
            clock[0] += seconds
            asked.append(clock[0])
            return json.dumps(reply(clock[0]))
        with (mock.patch.object(eda, "call", side_effect=call), mock.patch.object(eda, "timeout", limit), mock.patch.object(eda.time, "sleep"),
              mock.patch.object(eda.time, "monotonic", lambda: clock[0])):
            try:
                return eda.Session("s").retry("…"), len(asked)
            except eda.EdaError as exc:
                return exc, len(asked)

    def test_it_lasts_as_long_as_one_step_may_take(self):
        for code in (eda.NOT_READY, eda.UNSETTLED):
            for seconds, limit, times in ((1, 120, 120), (4, 120, 30), (1, 30, 30), (60, 120, 2)):
                with self.subTest(code=code, seconds=seconds, limit=limit):
                    exc, asked = self.ask(lambda now: {"again": code}, seconds, limit)
                    self.assertEqual((exc.code, asked), (code, times))
                    self.assertIn(f"等了 {limit} 秒、问了 {times} 次，没有去读", str(exc))
                    self.assertIn(code, eda.RETRY)             # 换新会话重做一次，和别的中断一样

    def test_the_answer_counts_even_after_many_asks(self):
        self.assertEqual(self.ask(lambda now: {"again": eda.NOT_READY} if now < 100 else {"pcbs": ["p"]}, 1, 120), ({"pcbs": ["p"]}, 100))

    def test_waiting_does_not_use_up_the_tries_for_empty_reads(self):
        """先等 50 次才就绪，就绪以后读回空的照旧再问 10 次。"""
        exc, asked = self.ask(lambda now: {"again": eda.NOT_READY} if now <= 50 else None, 1, 120)
        self.assertEqual((exc.code, asked), (eda.EMPTY_READ, 60))


if __name__ == "__main__":
    unittest.main()
