"""MCP 服务：真的起一个服务进程，一行一条消息地和它说话。不用编辑器。"""
import contextlib
import io
import json
import os
import queue
import re
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, cases, fake_client, journal, only_on  # noqa: E402
from eprj3_merge import __version__, cli, eda, mcp, output      # noqa: E402
from test_git import GitCase                                    # noqa: E402

MODERN = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}


# 放在 PYTHONPATH 里，解释器启动时自动运行：把编辑器换成假的观测，只给出每个位号的封装。
# 没有写明封装时给 SMD_2P，和案例工程里 R3 在编辑器中的结果相同（见 docs/format-notes.md）。
NO_EDITOR = """
import functools
from collections import Counter
from eprj3_merge import cli, verify
from eprj3_merge.merge import attributes
from eprj3_merge.observe import Observation

def look(project, pages):
    profile = project.index.data["profile"]
    (sch,), (pcb,) = profile["schematics"], profile["pcbs"]
    docs = [doc for src in project.sources.values() for doc in src.documents]
    title = {d.uuid: next(r.fields["title"] for r in d.live().values() if r.type == "META") for d in docs if d.doc_type == "FOOTPRINT"}
    seen = Observation(schematics={sch: {}}, pcbs={pcb: {}}, props={sch: {}, pcb: {}},
                       pcb_drc={pcb: Counter()}, sch_drc={sch: Counter()}, ratlines={pcb: Counter()})
    for doc in docs:
        if doc.doc_type in ("SCH_PAGE", "PCB"):
            for part in attributes(doc.live()).values():
                if "Designator" in part:
                    name = part["Designator"].fields["value"]
                    used = title.get(part["Footprint"].fields.get("value"), "SMD_2P")
                    seen.props[pcb if doc.doc_type == "PCB" else sch][name] = {"Designator": name, "FootprintName": used}
    return seen

cli.verify = functools.partial(verify.verify, observer=look)
"""

# 同样放在 PYTHONPATH 里：服务把取消以后等多久改成 2 秒；输出目录名字里有 stuck 的那次合并收到中断信号也不退出，
# 有 held 的还另起一个占着标准输出和标准错误的程序，它比做合并的进程活得久。其余的合并照 NO_EDITOR 做完。
STUCK = """
import os, signal, subprocess, sys, time
given = sys.orig_argv
if "mcp" in given:
    from eprj3_merge import mcp
    mcp.GRACE = 2.0
elif any("stuck" in word for word in given):
    from eprj3_merge import cli
    def verify(*args, say, **more):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if any("held" in word for word in given):
            holder = subprocess.Popen([sys.executable, "-S", "-c", "import time; time.sleep(90)"], stdin=subprocess.DEVNULL)
            with open(os.environ["HOLDER"], "w") as f:
                f.write(str(holder.pid))
        say("停在这里")
        time.sleep(600)
    cli.verify = verify
elif "merge" in given:
""" + "".join("    " + line + "\n" for line in NO_EDITOR.strip().splitlines())


class Client:
    """测试用的最小客户端。"""

    def __init__(self, env=None, cwd=ROOT, before=None, argv=("-m", "eprj3_merge")):
        self.process = subprocess.Popen([sys.executable, *argv, "mcp"], cwd=cwd, env={**os.environ, "PYTHONFAULTHANDLER": "1", **(env or {})},
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, preexec_fn=before)
        self.lines, self.last, self.notices = queue.Queue(), 0, []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(json.loads(line))            # 标准输出上只能有协议消息，不是 JSON 就在这里出错
        self.lines.put(None)

    def send(self, message):
        self.process.stdin.write(message if isinstance(message, bytes) else json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def next(self, timeout=60):
        return self.lines.get(timeout=timeout)

    def ask(self, method, **params):
        self.last += 1
        self.send({"jsonrpc": "2.0", "id": self.last, "method": method, "params": params})
        while True:
            reply = self.next()
            if reply.get("id") == self.last:
                return reply
            self.notices.append(reply)

    def call(self, name, meta=MODERN, **arguments):
        return self.ask("tools/call", name=name, arguments=arguments, _meta=meta)["result"]

    def close(self, wait=30):
        """关掉服务的标准输入，等它退出。服务退出前会等做合并的进程退出、再收尾，带真实客户端时 wait 要放宽。"""
        if self.process.stdin.closed:
            return None
        self.process.stdin.close()
        try:
            code = self.process.wait(wait)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"关掉标准输入 {wait} 秒以后服务还没有退出\n{self.stuck()}") from None
        said = self.process.stderr.read().decode("utf-8")
        for stream in (self.process.stdout, self.process.stderr):
            stream.close()
        return code, said

    def stuck(self) -> str:
        """服务该退出却没有退出时，它下面还有哪些进程、各停在哪一行。看完就结束它们。"""
        if os.name == "nt":
            self.process.kill()
            return self.process.stderr.read().decode("utf-8", "replace")[-3000:]
        listed = subprocess.run(["ps", "-axo", "pid,ppid,etime,command"], capture_output=True, encoding="utf-8", errors="replace").stdout
        rows, mine = [line.split(None, 3) for line in listed.splitlines()[1:]], {str(self.process.pid)}
        for _ in range(5):
            mine |= {pid for pid, parent, *_ in rows if parent in mine}
        rows = [row for row in rows if row[0] in mine]
        for pid, _, _, command in rows:
            if "eprj3_merge" in command:        # PYTHONFAULTHANDLER：收到这个信号时把各个线程停在哪里写到标准错误再退出
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid), signal.SIGABRT)
        self.process.wait(10)
        return "\n".join(" ".join(row)[:200] for row in rows) + "\n" + self.process.stderr.read().decode("utf-8", "replace")[-6000:]


class McpCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def start(self, **options):
        client = Client(**options)
        self.addCleanup(client.close)
        return client

    def demo(self, name):
        shutil.rmtree(self.root / name, ignore_errors=True)
        sides = {side: self.root / name / side for side in ("base", "ours", "theirs")}
        for path, project in zip(sides.values(), cases.CASES[name].build()):
            project.save(path)
        return {**{k: str(v) for k, v in sides.items()}, "out": str(self.root / name / "out")}


class Protocol(McpCase):
    def test_old_clients_shake_hands_first(self):
        for asked, given in (("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"), ("1999-01-01", mcp.LEGACY[0])):
            with self.subTest(asked):
                client = self.start()
                result = client.ask("initialize", protocolVersion=asked, capabilities={}, clientInfo={"name": "t", "version": "0"})["result"]
                self.assertEqual((result["protocolVersion"], result["capabilities"], result["serverInfo"]["version"]), (given, {"tools": {}}, __version__))
                client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                self.assertEqual(client.ask("ping")["result"], {})
                self.assertNotIn("resultType", client.ask("tools/list")["result"])

    def test_new_clients_need_no_handshake(self):
        client = self.start()
        found = client.ask("server/discover", _meta=MODERN)["result"]
        self.assertEqual((found["resultType"], found["supportedVersions"]), ("complete", ["2026-07-28"]))
        self.assertEqual(client.ask("tools/list", _meta=MODERN)["result"]["resultType"], "complete")
        refused = client.ask("tools/list", _meta={**MODERN, "io.modelcontextprotocol/protocolVersion": "2030-01-01"})["error"]
        self.assertEqual((refused["code"], refused["data"]["requested"]), (-32022, "2030-01-01"))
        self.assertEqual(client.ask("tools/list", _meta={"io.modelcontextprotocol/protocolVersion": "2026-07-28"})["error"]["code"], -32602)

    def test_bad_messages_are_answered_and_the_service_goes_on(self):
        client = self.start()
        for line, code in ((b"{oops\n", -32700), (b"\xff\xfe\n", -32700), (b"[1]\n", -32600), (b'{"id": 5}\n', -32600),
                           (b'{"id": {}, "method": "ping"}\n', -32600)):
            client.send(line)
            self.assertEqual(client.next()["error"]["code"], code)
        client.send(b"\n")
        client.send({"jsonrpc": "2.0", "method": "notifications/unheard-of"})       # 通知不回
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": {}}})
        self.assertEqual(client.ask("nope")["error"]["code"], -32601)
        self.assertEqual(client.ask("tools/call", name=["x"], arguments={})["error"]["code"], -32602)
        self.assertEqual(client.ask("tools/call", name="rm", arguments={})["error"]["code"], -32602)
        self.assertEqual(client.close(), (0, ""))

    def test_guidance_fits_what_hosts_show(self):
        """Codex 只保证看得到开头 512 个字符，Claude Code 在 4096 个字符处截断。"""
        self.assertLess(mcp.INSTRUCTIONS.index("先问人"), 512)
        for tool in mcp.tool_list():
            self.assertLess(len(tool["description"]), 1000)
            self.assertRegex(tool["name"], r"^[a-z_]+$")


class Tools(McpCase):
    def test_same_report_as_the_command_line(self):
        """工具返回的就是命令行 --json 写出的那一份，只有改号和下一步的说法不同。"""
        client = self.start()
        for name in ("both-add", "same-designator", "joined-nets"):
            with self.subTest(name):
                sides = self.demo(name)
                result = client.call("merge_projects", **sides, verify=False)
                shutil.rmtree(sides["out"], ignore_errors=True)
                file = self.root / "cli.json"
                done = subprocess.run([sys.executable, "-m", "eprj3_merge", "merge", *(a for k, v in sides.items() for a in (f"--{k}", v)),
                                       "--no-verify", "--json", str(file)], cwd=ROOT, capture_output=True)
                expected = json.loads(file.read_text(encoding="utf-8"))
                got = result["structuredContent"]
                self.assertEqual(got["exit_code"], done.returncode)
                self.assertEqual(bool(expected.pop("renumber_command")), "renumber: true" in (got.pop("renumber_command") or ""))
                self.assertEqual(bool(expected.pop("next_command")), "用 resolve 带上" in (got.pop("next_command") or ""))
                self.assertEqual(got, expected)
                self.assertFalse(result["isError"])         # 有冲突是正常的结论，不是调用失败

    def test_text_is_the_same_json(self):
        result = self.start().call("inspect_project", project=str(cases.BASE), only="PCB1")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        doc, = result["structuredContent"]["documents"]
        self.assertEqual((doc["title"], doc["part_count"], doc["parts"][0]), ("PCB1", 9, {"designator": "C1", "x": 400, "y": 700, "layer": "顶层"}))

    def test_conflict_then_decision(self):
        client, sides = self.start(), self.demo("same-field")
        first = client.call("merge_projects", **sides, verify=False)["structuredContent"]
        self.assertEqual(first["exit_code"], 1)
        self.assertFalse(Path(sides["out"]).exists())
        decision = self.root / "resolve.json"
        decision.write_text(json.dumps({first["conflicts"][0]["id"]: "theirs"}), encoding="utf-8")
        saved = self.root / "报告.json"
        again = client.call("merge_projects", **sides, verify=False, resolve=str(decision), report=str(saved))["structuredContent"]
        self.assertEqual((again["exit_code"], len(again["resolved"])), (0, 1))
        self.assertTrue(Path(sides["out"]).exists())
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["resolved"], again["resolved"])

    def test_report_that_cannot_be_written(self):
        """report 指到目录上：合并已经写出，照实返回退出码 0，加一行「报告没有写成」，和命令行一样。"""
        client, sides = self.start(), self.demo("separate")
        folder = self.root / "报告目录"
        folder.mkdir()
        result = client.call("merge_projects", **sides, verify=False, report=str(folder))
        got = result["structuredContent"]
        self.assertEqual((got["exit_code"], result["isError"]), (0, False))
        self.assertTrue(Path(sides["out"]).exists())
        self.assertIn(f"报告没有写成：{folder} 是目录，应该是文件", got["notes"])
        self.assertEqual(output.reason(PermissionError(13, "Permission denied", str(folder))), f"{folder} 是目录，应该是文件")     # Windows 上报的是这个

    def test_options_reach_the_command_line(self):
        self.assertEqual(mcp.command("merge_projects", {"base": "/b", "renumber": True, "strict": False, "verify": False, "ours_as": "甲", "timeout": 300}),
                         ["merge", "--base", "/b", "--renumber", "--no-strict", "--no-verify", "--ours-as", "甲", "--timeout", "300"])
        self.assertEqual(mcp.command("check_scope", {"copy": "/c", "base": "main", "person": "乙"}), ["scope", "--base", "main", "--as", "乙", "/c"])
        self.assertEqual(mcp.command("git_merge", {"repo": "/r", "branch": "other", "message": "说明", "verify": True}),
                         ["git-merge", "--message", "说明", "other"])
        client, sides = self.start(), self.demo("same-designator")
        self.assertEqual(client.call("merge_projects", **sides, verify=False, renumber=True)["structuredContent"]["exit_code"], 0)

    def test_scope(self):
        client, sides = self.start(), self.demo("both-add")
        claims = self.root / "claims.json"
        claims.write_text(json.dumps({"甲": {"parts": ["R1"]}, "乙": {"settings": True}}), encoding="utf-8")
        found = client.call("check_scope", copy=sides["ours"], base=sides["base"], person="甲", claims=str(claims))
        self.assertEqual((found["isError"], found["structuredContent"]["exit_code"]), (False, 1))
        self.assertTrue(found["structuredContent"]["findings"])

    def test_hints_name_the_parameters_of_this_entry(self):
        """命令行的提示写的是选项名；经 MCP 调用时说的是工具的参数名，Agent 照着才找得到。"""
        client, sides = self.start(), self.demo("both-add")
        claims = self.root / "claims.json"
        claims.write_text(json.dumps({"甲": {"parts": ["R1"]}, "乙": {"settings": True}}), encoding="utf-8")
        missing = client.call("check_scope", copy=sides["ours"], base=sides["base"], claims=str(claims))["structuredContent"]
        self.assertEqual(missing["exit_code"], 2)
        self.assertIn("要用 person 写明", missing["status"])
        self.assertNotIn("--as", missing["status"])
        claimed = self.demo("both-add")                                    # 认领范围在工程里，没有写明两边各是谁
        for side in ("base", "ours", "theirs"):
            shutil.copyfile(claims, Path(claimed[side]) / "eprj3-claims.json")
        merged = client.call("merge_projects", **claimed, verify=False)["structuredContent"]
        self.assertEqual(merged["exit_code"], 0, merged["status"])
        self.assertIn("用 ours_as 和 theirs_as 写明", " ".join(merged["notes"]))
        self.assertNotIn("--ours-as", json.dumps(merged, ensure_ascii=False))
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            cli.main(["scope", sides["ours"], "--base", sides["base"], "--claims", str(claims)])
        self.assertIn("要用 --as 写明", said.getvalue())                    # 命令行照旧说选项名
        self.assertEqual(mcp.in_our_words("加 --no-verify、--renumber、--quiet", "merge_projects"), "加 verify: false、renumber: true、--quiet")

    def test_wrong_arguments_say_what_to_change(self):
        client, sides = self.start(), self.demo("separate")
        relative = {**sides, "base": "base"}
        for given, words in (({}, "缺少参数"), ({**sides, "resolv": "/x"}, "没有这些参数：resolv"), (relative, "绝对路径"),
                             ({**sides, "verify": "no"}, "true 或 false"), ({**sides, "timeout": True}, "数字"),
                             ({**sides, "ours_as": "--no-verify"}, "不能"), ({**sides, "base": str(self.root / "没有")}, "找不到"),
                             ({**sides, "timeout": 0, "verify": False}, "1 到 86400")):
            with self.subTest(words):
                result = client.call("merge_projects", **given)
                self.assertTrue(result["isError"])
                self.assertEqual(result["structuredContent"]["exit_code"], 2)
                self.assertIn(words, result["structuredContent"]["status"])
        self.assertFalse(Path(sides["out"]).exists())

    def test_missing_client_is_an_error_with_a_full_report(self):
        client, sides = self.start(env={"LCEDA_CLI": str(self.root / "不存在")}), self.demo("separate")
        result = client.call("merge_projects", meta={**MODERN, "progressToken": "p1"}, **sides)
        self.assertEqual((result["isError"], result["structuredContent"]["exit_code"]), (True, 4))
        self.assertIn("无法完成复验", result["structuredContent"]["status"])
        steps = [n["params"] for n in client.notices]
        self.assertTrue(steps and all(s["progressToken"] == "p1" for s in steps))
        self.assertEqual([s["progress"] for s in steps], sorted({s["progress"] for s in steps}))
        self.assertTrue(steps[0]["message"].startswith("复验开始"), steps[0])

    def test_footprints_apart_on_one_side_are_in_the_report(self):
        """一边清空了写明的封装，原理图和 PCB 不再一致：照样写出，返回的报告里写明是哪一边带来的。编辑器是假的。"""
        (self.root / "假的编辑器").mkdir()
        (self.root / "假的编辑器" / "sitecustomize.py").write_text(NO_EDITOR, encoding="utf-8")
        client = self.start(env={"PYTHONPATH": os.pathsep.join((str(self.root / "假的编辑器"), str(ROOT))), "LCEDA_CLI": str(self.root / "不存在")})
        for side in ("ours", "theirs"):
            with self.subTest(side):
                edits = {name: cases.Edit("起点") for name in ("base", "ours", "theirs")}       # 同一个名字，共同的起点里加的走线标识才相同
                for name, edit in edits.items():
                    cases._swap_footprint(edit)
                    if name == side:
                        edit.set(cases.P2, edit.attr(cases.P2, "R3", "Footprint"), value=None)
                    elif name != "base":
                        edit.value(cases.P1, "R1", "12k")
                    edit.project.save(self.root / side / name)
                result = client.call("merge_projects", **{name: str(self.root / side / name) for name in (*edits, "out")})
                report = result["structuredContent"]
                self.assertEqual((result["isError"], report["exit_code"]), (False, 0), report["status"])
                check, = (c for c in report["verification"]["checks"] if c["name"] == "原理图与 PCB 封装")
                self.assertEqual((check["ok"], check["notes"]), (True, [f"R3：原理图上是 SMD_2P，PCB 上是 HDR_1x2。{side} 的副本里就不一致，起点不是这样"]))
                self.assertEqual(check["footprints"], [{"designator": "R3", "schematic": "SMD_2P", "pcb": "HDR_1x2", "from": side}])
                self.assertEqual(json.loads(result["content"][0]["text"]), report)          # 只看文字的宿主也看得到

    @only_on(sys.platform == "darwin", "只有 macOS 的客户端按 TMPDIR 找")
    def test_client_is_found_when_the_host_changes_the_temp_directory(self):
        """宿主把 TMPDIR 换成自己的目录或者去掉时，仍然用系统给这个用户的那个目录去找客户端。"""
        echo = self.root / "客户端"
        echo.write_text("#!/bin/sh\nprintf '{\"ok\": true, \"value\": \"%s\"}' \"$TMPDIR\"\n", encoding="utf-8")
        echo.chmod(0o755)
        expected = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, check=True).stdout.strip()
        with mock.patch.dict(os.environ, {"LCEDA_CLI": str(echo), "TMPDIR": str(self.root)}):
            self.assertEqual(eda.call("doctor"), expected)
            del os.environ["TMPDIR"]
            self.assertEqual(eda.call("doctor"), expected)

    def test_cancelled_merge_writes_nothing(self):
        slow = fake_client(self.root, "slow_client", "import time\ntime.sleep(2)\nprint('{\"ok\": false}')\n")
        client, sides = self.start(env={"LCEDA_CLI": str(slow)}), self.demo("separate")
        client.send({"jsonrpc": "2.0", "id": "要取消的", "method": "tools/call", "params": {
            "name": "merge_projects", "arguments": sides, "_meta": {**MODERN, "progressToken": 1}}})
        self.assertEqual(client.next()["method"], "notifications/progress")
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "要取消的"}})
        self.assertEqual(client.call("inspect_project", project=str(cases.BASE))["structuredContent"]["exit_code"], 0)      # 不用等它收尾
        after = client.call("merge_projects", **self.demo("same-field"))            # 排在它后面，轮到时它已经退出
        self.assertEqual(after["structuredContent"]["exit_code"], 1)
        self.assertNotIn("要取消的", [n.get("id") for n in client.notices])
        self.assertFalse(Path(sides["out"]).exists())

    def cancel_a_stuck_merge(self, out):
        """取消一次怎么都不退出的合并，返回客户端。"""
        hook, valid = self.root / "hook", fake_client(self.root, "fine_client", "print('{\"ok\": true, \"value\": {\"problems\": []}}')\n")
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(STUCK, encoding="utf-8")
        holder = self.root / "holder"

        def let_go():
            with contextlib.suppress(OSError):      # 没有另起程序，或者已经结束了
                os.kill(int(holder.read_text()), signal.SIGTERM)
        self.addCleanup(let_go)
        client = self.start(env={"PYTHONPATH": os.pathsep.join((str(hook), str(ROOT))), "LCEDA_CLI": str(valid), "HOLDER": str(holder)})
        client.send({"jsonrpc": "2.0", "id": "要取消的", "method": "tools/call", "params": {
            "name": "merge_projects", "arguments": {**self.demo("separate"), "out": str(self.root / out)}, "_meta": {**MODERN, "progressToken": 1}}})
        self.assertIn("停在这里", client.next()["params"]["message"])
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "要取消的"}})
        return client

    def test_a_merge_that_will_not_stop_does_not_block_the_next_one(self):
        """中断信号落在标准库刚拿到锁的一瞬时，做合并的进程永远不退出。到时间要强行结束它，下一次要复验的合并才轮得到。
        它起的程序还占着管道时也一样：等的是它退出，不是管道关闭。"""
        for out in ("stuck", "stuck-held"):
            with self.subTest(out):
                shutil.rmtree(self.root / "hook", ignore_errors=True)
                client, start = self.cancel_a_stuck_merge(out), time.monotonic()
                after = client.call("merge_projects", **self.demo("separate"))["structuredContent"]
                self.assertLess(time.monotonic() - start, 40)
                self.assertEqual((after["exit_code"], after["verification"]["ok"]), (0, True), after["status"])
                code, said = client.close()
                self.assertEqual(code, 0)
                if os.name != "nt":                 # Windows 上取消就是直接结束，用不着等
                    self.assertIn("取消以后 2 秒，做合并的进程还没有退出，强行结束了它", said)
                self.assertFalse((self.root / out).exists())

    def test_closing_the_input_does_not_wait_long_for_a_cancelled_merge(self):
        """已经取消、又不退出的合并，关服务时也只等到同一个期限，不等每一步的时限。"""
        client, start = self.cancel_a_stuck_merge("stuck"), time.monotonic()
        self.assertEqual(client.close()[0], 0)
        self.assertLess(time.monotonic() - start, 20)

    def test_the_signal_is_sent_once(self):
        """取消以后又关掉服务，会再取消一次。信号不能再发：第一次的恢复可能正做到一半。"""
        call = mcp.Call()
        call.process = mock.Mock(**{"poll.return_value": None})
        with mock.patch.object(mcp.threading, "Timer") as timer:
            call.cancel(), call.cancel()
        sent = call.process.terminate if os.name == "nt" else call.process.send_signal
        self.assertEqual((sent.call_count, timer.call_count), (1, 1))

    def merge_with_sessions_open(self, env=None):
        """用会记账的假客户端开始一次要复验的合并，等它在客户端里开出会话；客户端每次执行脚本都要等 3 秒，然后报超时。"""
        from test_sessions import FAKE
        self.log = self.root / "sessions"
        editor = fake_client(self.root, "fake_editor", FAKE)
        client = self.start(env={"LCEDA_CLI": str(editor), "FAKE_LOG": str(self.log), "FAKE_PLAN": json.dumps({"invoke": "slow", "seconds": 3}), **(env or {})})
        client.send({"jsonrpc": "2.0", "id": "要取消的", "method": "tools/call", "params": {
            "name": "merge_projects", "arguments": self.demo("separate"), "_meta": {**MODERN, "progressToken": 1}}})
        deadline = time.monotonic() + 60
        while not self.sessions()[0] and time.monotonic() < deadline:
            time.sleep(0.2)
        time.sleep(1)                       # 几份副本是同时打开的，等都开出来
        self.assertTrue(self.sessions()[1], "还没有开出会话")
        return client

    def sessions(self) -> tuple[dict, set]:
        """开过的会话（id -> 工程路径），和其中还没关的。"""
        opened, closed = {}, set()
        for event in journal(self.log):
            if event["do"] == "open":
                opened[event["sid"]] = event["path"]
            elif event["do"] == "close":
                closed.add(event["sid"])
        return opened, {sid for sid in opened if sid not in closed}

    def test_sessions_of_a_cancelled_merge_are_closed(self):
        """取消一次要复验的合并，它在客户端里开的无界面会话最后都要关掉。macOS 和 Linux 上由做合并的进程收到中断信号后自己关；
        Windows 上那个进程是被直接结束的，由服务按这次调用的副本目录找出来关。"""
        client = self.merge_with_sessions_open()
        sessions, log = self.sessions, self.log
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "要取消的"}})
        # 等这次调用的临时目录删掉再看：那时做合并的进程已经退出，服务也收过尾。不能一看到都关了就算：手上的几份工程要重做时，
        # 会再开一批会话，两批之间有几十毫秒一个都没开着。中断信号撞上标准库的锁时，过了 GRACE 秒才强行结束，要等得比它长
        folders = {Path(path.split(os.sep + "copies" + os.sep)[0]) for path in sessions()[0].values()}
        deadline = time.monotonic() + mcp.GRACE + 30
        while any(f.exists() for f in folders) and time.monotonic() < deadline:
            time.sleep(0.5)
        (opened, alive), left = sessions(), sorted(str(f) for f in folders if f.exists())
        if alive or left:                   # 服务在取消以后出的错不回给客户端，只能看它的标准错误
            _, said = client.close()
            self.fail(f"还开着 {sorted(alive)}，没有收尾的临时目录 {left}\n服务的标准错误：\n{said[-3000:]}\n假客户端的日志：\n{str(journal(log))[-3000:]}")
        for path in opened.values():
            self.assertIn(os.sep + "copies" + os.sep, path)
            self.assertIn("eprj3-merge-mcp-", path)

    @only_on(os.name != "nt", "Windows 上取消是直接结束做合并的进程，不经过中断信号，没有要恢复的信号处理")
    def test_interrupts_reach_the_work_even_if_the_host_ignores_them(self):
        """宿主从后台脚本里启动时，中断信号是被忽略的，而且会一路继承下去；不恢复的话取消不起作用，合并照样写出。
        只在 macOS 和 Linux 上有这个问题：那里取消是给做合并的进程发中断信号，让它关掉自己开的客户端会话再退出。"""
        seen, fake = self.root / "信号", self.root / "假客户端"
        fake.write_text(f"#!{sys.executable}\nimport signal\nprint(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, file=open({str(seen)!r}, 'a'))\nprint('{{\"ok\": false}}')\n", encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        client = self.start(env={"LCEDA_CLI": str(fake)}, before=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
        client.call("merge_projects", **self.demo("separate"))
        self.assertEqual(set(seen.read_text().split()), {"False"})

    def test_closing_the_input_stops_the_work(self):
        """关掉标准输入，服务取消正在做的合并，等做合并的进程退出、查过一次客户端，然后退出，不写出结果。
        假客户端每一步都要 2 秒，所以几秒内就该退出；真实的客户端最多等 mcp.GRACE 秒。"""
        count = self.root / "次数"
        slow = fake_client(self.root, "slow_client", f"import time\ntime.sleep(2)\nopen({str(count)!r}, 'a').write('x\\n')\nprint('{{\"ok\": false}}')\n")
        client, sides = self.start(env={"LCEDA_CLI": str(slow)}), self.demo("separate")
        client.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "merge_projects", "arguments": sides, "_meta": {**MODERN, "progressToken": 1}}})
        client.next()
        start = time.monotonic()
        self.assertEqual(client.close()[0], 0)
        self.assertLess(time.monotonic() - start, 30)
        time.sleep(4)
        self.assertFalse(Path(sides["out"]).exists())

    def test_closing_the_input_closes_the_sessions(self):
        """开着会话时关掉标准输入：服务退出的时候，这次调用在客户端里开的会话都已经关了。
        Windows 上做合并的进程被直接结束，由服务关；macOS 和 Linux 上它收到中断信号自己关，服务等它退出再查一遍。"""
        client = self.merge_with_sessions_open()
        start = time.monotonic()
        code, said = client.close()
        opened, alive = self.sessions()
        self.assertEqual((code, alive), (0, set()), f"服务的标准错误：\n{said[-3000:]}")
        self.assertLess(time.monotonic() - start, 30)
        for path in opened.values():
            self.assertIn(os.sep + "copies" + os.sep, path)

    def test_closing_the_input_leaves_no_temporary_folder(self):
        """服务退出以前要等临时目录删完。删得慢的时候（这里每次多花 1 秒），以前服务先退出，留下删到一半的目录。"""
        hook, tmp = self.root / "hook", self.root / "tmp"
        hook.mkdir(), tmp.mkdir()
        (hook / "sitecustomize.py").write_text("import tempfile, time\nremove = tempfile.TemporaryDirectory._rmtree.__func__\n"
                                               "tempfile.TemporaryDirectory._rmtree = classmethod(lambda *a, **k: (time.sleep(1), remove(*a, **k)))\n", encoding="utf-8")
        env = {**dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp)), "PYTHONPATH": os.pathsep.join((str(hook), str(ROOT)))}
        client = self.merge_with_sessions_open(env=env)
        self.assertEqual(len(list(tmp.glob("eprj3-merge-mcp-*"))), 1)
        code, said = client.close()
        self.assertEqual((code, list(tmp.glob("eprj3-merge-mcp-*"))), (0, []), said[-3000:])

    def test_a_folder_that_cannot_be_removed_is_named(self):
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text("import tempfile\ntempfile.TemporaryDirectory._rmtree = classmethod(lambda *a, **k: None)\n", encoding="utf-8")
        env = {**dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(self.root)), "PYTHONPATH": os.pathsep.join((str(hook), str(ROOT)))}
        client = self.start(env=env)
        client.call("merge_projects", **self.demo("both-add"), verify=False)
        self.assertRegex(client.close()[1], r"收尾：临时目录 .*eprj3-merge-mcp-\w+ 没有删干净")

    def test_the_service_writes_its_log_in_utf8(self):
        """服务的标准错误是宿主读的日志，按 UTF-8 写。中文 Windows 上 Python 的标准错误默认跟系统区域走，是 GBK，
        宿主和这里的测试按 UTF-8 读就出错；这里用 PYTHONIOENCODING=gbk 在哪个系统上都造出这种情形。"""
        client = self.merge_with_sessions_open(env={"PYTHONIOENCODING": "gbk"})
        code, said = client.close()                 # 按 UTF-8 解；是 GBK 的话，「收尾」的第一个字节 0xCA 就解不开
        self.assertEqual(code, 0)
        self.assertIn("收尾：", said)


class InGit(GitCase):
    def test_merge_a_branch(self):
        self.fork("both-add")
        client = Client(env=self.env)
        self.addCleanup(client.close)
        before = self.git("rev-parse", "HEAD")
        report = client.call("git_merge", repo=str(self.repo), branch="other", verify=False)["structuredContent"]
        self.assertEqual(report["exit_code"], 0, report["status"])
        self.assertEqual(self.git("rev-parse", "HEAD^1", "HEAD^2").split(), [before, self.git("rev-parse", "other")])
        again = client.call("git_merge", repo=str(self.repo), branch="other", verify=False)["structuredContent"]
        self.assertEqual((again["exit_code"], "没有要合并的" in again["status"]), (0, True), again)

    def test_conflict_leaves_the_repository_alone(self):
        self.fork("same-field")
        client = Client(env=self.env)
        self.addCleanup(client.close)
        before = self.state()
        report = client.call("git_merge", repo=str(self.repo), branch="other", verify=False)["structuredContent"]
        self.assertEqual((report["exit_code"], report["conflicts"][0]["kind"]), (1, "field"))
        self.assertEqual(self.state(), before)


class FilesInTheRepository(GitCase):
    """在别人的仓库里工作时，里面的 Python 文件一个都不许执行：它们可能只是重名，也可能是故意放的。"""
    where = "board"
    BAITS = ("json.py", "eprj3_merge/__init__.py", "sitecustomize.py")

    def setUp(self):
        super().setUp()
        self.fork("both-add")
        self.mark = self.tmp / "执行过的"
        self.env.pop("PYTHONSAFEPATH", None)            # 外面设过的话，去掉 -P 也看不出来
        claims = self.tmp / "claims.json"
        claims.write_text(json.dumps({"甲": {"parts": ["R1"]}, "乙": {"settings": True}}), encoding="utf-8")
        self.calls = {"git_merge": {"repo": str(self.repo), "branch": "other", "verify": False},
                      "check_scope": {"copy": str(self.repo / self.where), "base": "other", "person": "甲", "claims": str(claims)}}

    def plant(self, name):
        for folder in (self.repo, self.repo / self.where):
            for old in self.BAITS:
                (folder / old).unlink(missing_ok=True)
            shutil.rmtree(folder / "eprj3_merge", ignore_errors=True)
            (folder / name).parent.mkdir(exist_ok=True)
            (folder / name).write_text(f"open({str(self.mark)!r}, 'a').write({name!r})\n", encoding="utf-8")

    def ran(self):
        """执行过哪一个；看完就清掉。"""
        said = self.mark.read_text() if self.mark.exists() else ""
        self.mark.unlink(missing_ok=True)
        return said

    def run_there(self, *argv, **env):
        return subprocess.run([sys.executable, *argv], cwd=self.repo, env={**self.env, **env}, capture_output=True, encoding="utf-8")

    def serve_and_call(self, name, argv=("-m", "eprj3_merge"), cwd=None, **env):
        client = Client(env={"PYTHONSAFEPATH": "", **{k: v for k, v in self.env.items() if k.startswith(("GIT_", "PYTHON"))}, **env}, cwd=cwd or ROOT, argv=argv)
        try:
            return client.call(name, **self.calls[name])["structuredContent"]
        finally:
            client.close()

    def test_the_baits_work(self):
        """对照：不加防护时它们真的会被执行。不然下面几项是绿的也说明不了什么。"""
        for name, env in ((self.BAITS[0], {}), (self.BAITS[1], {}), (self.BAITS[2], {"PYTHONPATH": str(ROOT) + os.pathsep, "PYTHONSAFEPATH": "1"})):
            with self.subTest(name):
                self.plant(name)
                self.run_there("-m", "eprj3_merge", "--version", **env)
                self.assertIn(name, self.ran())

    def test_tools_that_work_in_a_repository(self):
        """PYTHONPATH 里空的一项等于工作目录，-P 不管它，也要挡住。"""
        self.assertEqual(set(self.calls), {name for name, spec in mcp.TOOLS.items() if {"repo", "copy"} & set(spec[3])})
        for bait in self.BAITS:
            self.plant(bait)
            for name in self.calls:
                for paths in (str(ROOT), str(ROOT) + os.pathsep):
                    with self.subTest(bait, tool=name, paths=paths):
                        report = self.serve_and_call(name, PYTHONPATH=paths)
                        self.assertEqual(self.ran(), "", report["status"])
                        self.assertIn(report["exit_code"], (0, 1), report["status"])

    def test_installed_commands(self):
        """pip 装出来的命令是一个脚本，Python 从脚本所在的目录找模块，不从当前目录找。宿主在仓库里启动服务也一样。"""
        for command, func in (("eprj3-merge", "main"), ("git-merge-eprj3", "strategy")):
            (self.tmp / "bin" / f"{command}.py").write_text(f"import sys\nfrom eprj3_merge.cli import {func}\nif __name__ == '__main__':\n    sys.exit({func}())\n", encoding="utf-8")
        main, strategy = (str(self.tmp / "bin" / f"{c}.py") for c in ("eprj3-merge", "git-merge-eprj3"))
        for bait in self.BAITS:
            self.plant(bait)
            with self.subTest(bait):
                done = self.run_there(main, "git-merge", "other", "--no-verify")
                self.assertEqual((done.returncode, self.ran()), (0, ""), done.stderr)
                self.assertEqual((self.run_there(strategy).returncode, self.ran()), (2, ""))
                for name in self.calls:
                    self.assertIn(self.serve_and_call(name, argv=(main,), cwd=self.repo)["exit_code"], (0, 1))
                    self.assertEqual(self.ran(), "")

    def test_documented_use_without_installing(self):
        """照 README 和 docs/agents.md 写的环境变量，在仓库里直接用 python -m。"""
        shell = dict(re.findall(r"^export (PYTHON\w+)=(\S+)$", (ROOT / "README.md").read_text(encoding="utf-8"), re.M))
        sample = re.search(r"^```json\n(.*?\"PYTHONPATH\".*?)```", (ROOT / "docs" / "agents.md").read_text(encoding="utf-8"), re.M | re.S).group(1)
        server = json.loads(sample)["mcpServers"]["eprj3-merge"]
        self.assertEqual(server["args"][-1], "mcp")
        for env in (shell, server["env"]):
            self.assertIn("PYTHONPATH", env)
            env["PYTHONPATH"] = str(ROOT)
        for bait in self.BAITS:
            self.plant(bait)
            with self.subTest(bait):
                done = self.run_there("-m", "eprj3_merge", "git-merge", "other", "--no-verify", **shell)
                self.assertEqual((done.returncode, self.ran()), (0, ""), done.stderr)
                for name in self.calls:
                    self.assertIn(self.serve_and_call(name, argv=server["args"][:-1], cwd=self.repo, **server["env"])["exit_code"], (0, 1))
                    self.assertEqual(self.ran(), "")


class WorkingFolder(McpCase):
    def test_work_does_not_sit_in_the_temporary_folder(self):
        """Windows 上客户端带出来的辅助进程继承工作目录，占着临时目录几秒，用完就删不掉。"""
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(f"import os, sys\nif 'mcp' not in sys.orig_argv:\n    open({str(self.root / '在哪')!r}, 'a', encoding='utf-8').write(os.getcwd() + '\\n')\n", encoding="utf-8")
        client = self.start(env={"PYTHONPATH": os.pathsep.join((str(hook), str(ROOT)))})
        given = self.demo("both-add")
        client.call("merge_projects", **given, verify=False)
        client.call("inspect_project", project=given["base"])
        self.assertEqual((self.root / "在哪").read_text(encoding="utf-8").splitlines(), [str(ROOT)] * 2)


if __name__ == "__main__":
    unittest.main()
