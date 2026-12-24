"""实测用的护栏：架在官方客户端的 MCP 服务前面，只放行实测要用到的调用。不是作品功能。

    python3 trials/gate.py --root 允许打开的目录 --log 日志.jsonl

官方 MCP 的 call 是通用入口，连 stop（关掉整个客户端）都能执行，而无人值守时没有人逐条批准。所以在代码里挡住：
- 工具只有 help、discover、call 三个；call 只放行 ALLOWED 里的几条，写法要一字不差。
- open 只能打开 --root 下面的工程，一律无界面。
- invoke、session.close 只能用于经这一层打开的会话。
- invoke 的脚本里出现下单、登录之类的字样，或者用 eda[…] 动态取接口，一律拒绝。这是按文字查的，挡得住误用，挡不住存心绕过。
每次调用和处理结果都写进日志。宿主断开时还没关的会话由这一层关掉，并记一笔。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eprj3_merge import eda                                     # noqa: E402

READ_ONLY = {"doc.api", "doc.format", "session.list", "format.validate"}
ALLOWED = {"open", "invoke", "session.close"} | READ_ONLY
TOOLS = ("help", "discover", "call")
FORBIDDEN = re.compile(r"OrderUrl|place\w*Order|下单|log_?in\b|log_?out\b|sign_?in\b|登录|eda\s*\[|\beval\b|\bFunction\s*\(|\bimport\s*\(", re.I)
METHODS = {"initialize", "ping", "tools/list", "server/discover"}


class Gate:
    def __init__(self, root: Path, log: Path):
        self.root, self.log = root.resolve(), log.open("a", encoding="utf-8")
        self.lock = threading.Lock()
        self.sessions: set[str] = set()
        self.pending: dict = {}             # 请求标识 -> (路径, 开始时间, 会话)
        self.upstream = subprocess.Popen([eda.locate(), "--mcp", "stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, env=eda.environment())

    def note(self, what: str, **fields) -> None:
        with self.lock:
            self.log.write(json.dumps({"time": round(time.time(), 3), "what": what, **fields}, ensure_ascii=False) + "\n")
            self.log.flush()

    def files(self) -> None:
        """记下这时磁盘上每个文件的哈希，用来核对改动是不是都经过编辑器。"""
        self.note("文件", files={p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                               for p in sorted(self.root.rglob("*")) if p.is_file()})

    def up(self, message: dict) -> None:
        self.upstream.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        self.upstream.stdin.flush()

    def down(self, message: dict) -> None:
        with self.lock:
            sys.stdout.buffer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            sys.stdout.buffer.flush()

    def judge(self, name, given) -> tuple[str | None, dict]:
        """(为什么不放行, 要转发的参数)。放行时第一项是 None。"""
        tool = str(name).rpartition(".")[2]
        if tool not in TOOLS or not isinstance(given, dict):
            return f"没有这个工具：{name}", {}
        if tool != "call":
            return None, given
        path, data = given.get("path"), given.get("input") or {}
        if not isinstance(path, str) or path not in ALLOWED:
            return f"护栏不放行 {path}；可以用的是 {'、'.join(sorted(ALLOWED))}", {}
        if not isinstance(data, dict):
            return "input 应该是对象", {}
        if path == "open":
            target = data.get("path")
            if not isinstance(target, str) or not Path(target).resolve().is_relative_to(self.root):
                return f"只能打开自己目录下的工程：{self.root}", {}
            data = {**data, "headless": True}
        elif path in ("invoke", "session.close"):
            if str(data.get("session")) not in self.sessions:
                return "这个会话不是经这里打开的，不能动它", {}
            if path == "session.close":
                data = {**data, "destroy": True}
            elif found := FORBIDDEN.search(json.dumps(data, ensure_ascii=False)):
                return f"脚本里有不允许的内容：{found[0]}", {}
            elif "code-file" in data or "codeFile" in data or "code_file" in data:
                return "脚本要直接写在 code 里", {}
        return None, {**given, "input": data}

    def from_host(self, message: dict) -> None:
        method, rid, params = message.get("method"), message.get("id"), message.get("params") or {}
        if method != "tools/call":
            if rid is None or method in METHODS:
                return self.up(message)
            return self.down({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"护栏不转发 {method}"}})
        given = params.get("arguments") or {}
        why, given_on = self.judge(params.get("name"), given)
        path = given.get("path") if isinstance(given, dict) else None
        self.note("拒绝" if why else "放行", id=rid, tool=params.get("name"), arguments=given, **({"reason": why} if why else {}))
        if why:
            return self.down({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": why}], "isError": True}})
        is_call = str(params.get("name")).endswith("call")
        self.pending[rid] = (path if is_call else None, time.time(), (given.get("input") or {}).get("session") if is_call else None)
        self.up({**message, "params": {**params, "arguments": given_on}})

    def from_client(self) -> None:
        for line in self.upstream.stdout:
            message = json.loads(line)
            if message.get("id") in self.pending:
                path, start, session = self.pending.pop(message["id"])
                text = "".join(c.get("text", "") for c in (message.get("result") or {}).get("content", []))
                try:
                    reply = json.loads(text)
                except ValueError:
                    reply = {}
                if path == "open" and reply.get("ok"):
                    self.sessions.add(reply["data"]["sessionId"])
                elif path == "session.close" and reply.get("ok"):
                    self.sessions.discard(session)
                self.note("结果", id=message["id"], path=path, seconds=round(time.time() - start, 2),
                          reply=text if path in ("open", "invoke", "session.close") else f"（{len(text)} 个字符）", error=message.get("error"))
                if path in ("open", "invoke", "session.close"):
                    self.files()
            self.down(message)

    def run(self) -> None:
        self.note("开始", root=str(self.root))
        self.files()
        threading.Thread(target=self.from_client, daemon=True).start()
        try:
            for line in sys.stdin.buffer:
                if line.strip():
                    self.from_host(json.loads(line))
        finally:
            for sid in sorted(self.sessions):       # 宿主走了还开着的
                self.note("替宿主关掉会话", session=sid)
                try:
                    eda.call("session", "close", "--session", sid, "--destroy", "true")
                except eda.EdaError as exc:
                    self.note("没有关成", session=sid, error=str(exc))
            self.upstream.stdin.close()
            try:
                self.upstream.wait(15)
            except subprocess.TimeoutExpired:
                self.upstream.terminate()
            self.files()
            self.note("结束")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="实测用的护栏：只放行实测要用到的官方 MCP 调用")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    Gate(args.root, args.log).run()
