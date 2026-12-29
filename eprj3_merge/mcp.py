"""MCP 服务：Agent 用工具调用的方式使用查看工程、越界自查、合并和 Git 合并。走标准输入输出，一行一条消息。

每次调用都另起一个进程运行同名的命令行，带上 --json，返回的就是那份报告：两个入口走同一段代码，结构不会不一样。
进度从那个进程的标准错误逐行转成进度通知；取消时给它发中断，它会关掉自己开的客户端会话再退出，不写出结果。

同时支持两代协议：2026-07-28 起每个请求自带版本号；更早的版本先用 initialize 握手。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import __version__, eda
from .output import check_report, left_open, reason
from .programs import HOME
from .records import FormatError

MODERN = ("2026-07-28",)
LEGACY = ("2025-11-25", "2025-06-18", "2024-11-05")
META = "io.modelcontextprotocol/"
SERVER = {"name": "eprj3-merge", "title": "织板：.eprj3 并行改动合并", "version": __version__}
PARSE_ERROR, INVALID_REQUEST, NO_METHOD, INVALID_PARAMS, BAD_VERSION = -32700, -32600, -32601, -32602, -32022
BAD_INPUT, NO_CLIENT = 2, 4             # 命令行的退出码，见 cli.py

INSTRUCTIONS = """合并同一份嘉立创EDA .eprj3 工程的两份并行改动，用编辑器复验通过才写出。
顺序：check_scope 自查越界 → merge_projects 或 git_merge → 看 exit_code：0 已写出，1 有冲突，3 复验不通过，4 客户端中断可原样重来。
有冲突时读 conflicts，把 resolve_template 填好写成 JSON 文件，用 resolve 带上再调用一次。只能写该条 choices 里有的，空着等于没决定。
裁决里的 accept、stay、follow，以及两边都有道理的取舍，先问人，不要自己决定。不要直接改工程文件来绕过冲突。路径一律写绝对路径。"""


def _path(text: str) -> dict:
    return {"type": "string", "description": text + "。绝对路径"}


def _text(text: str) -> dict:
    return {"type": "string", "description": text}


def _flag(text: str) -> dict:
    return {"type": "boolean", "description": text}


MERGING = {
    "resolve": _path('裁决文件：{"冲突标识": "ours / theirs / base / accept / stay / follow"}，每条能写哪几种看冲突的 choices，空着的等于没有决定'),
    "ours_as": _text("ours 是认领范围里的谁；写明了才检查这一边有没有越界"),
    "theirs_as": _text("theirs 是认领范围里的谁"),
    "claims": _path("认领范围文件，默认用基线工程里的 eprj3-claims.json"),
    "renumber": _flag("两边新器件位号相撞时，保留 ours 的，把 theirs 的改成下一个空号。默认报冲突"),
    "strict": _flag("两边各自新建了同名网络时按冲突处理，默认放行，列在 confirm 里；合并改过的文档里有编辑器不列出、没有复验到的，按复验不通过处理，默认照常写出，列在 verification.not_verified 里"),
    "verify": _flag("用编辑器复验，默认 true。写 false 时不需要客户端，但查不出要靠复验才能发现的冲突，合并成功也会写出"),
    "timeout": {"type": "number", "minimum": 1, "maximum": 86400, "description": "复验时客户端每一步最多等多少秒，默认 120"},
    "report": _path("另外把报告存成这个 JSON 文件，报告很长时用。只写到新文件或以前的报告上，已有别的内容的文件不覆盖"),
}
RESULT = {"type": "object", "properties": {"tool_version": {"type": "string"}, "status": {"type": "string"}, "exit_code": {"type": "integer"}},
          "required": ["tool_version", "status", "exit_code"]}

# 工具名 -> (命令, 标题, 说明, 参数, 必填的, 只读)
TOOLS = {
    "inspect_project": ("inspect", "查看工程", "列出 .eprj3 工程里有哪些图页和 PCB、每份的标题和器件（位号、坐标、所在层）。只读，不需要客户端。"
                        "写认领范围、找器件时用。坐标和认领范围的 box 是同一套。",
                        {"project": _path("工程目录，或其中的 .eprj3 文件"), "only": _text("只看这一份图页或 PCB：标题、文件路径或 uuid。器件多的工程要写明才会逐个列出")}, ("project",), True),
    "check_scope": ("scope", "越界自查", "检查一份副本相对起点的改动，有没有改到自己的认领范围外面。只读，不需要客户端。交出改动之前先查一遍。"
                    "exit_code：0 没有越界，1 有越界，逐处列在 findings 里。",
                    {"copy": _path("改过的那份工程目录"), "base": _text("对照的起点：起点工程的目录（绝对路径），或者在 Git 仓库里要合并进去的分支名"),
                     "person": _text("这份副本是认领范围里的谁；在 Git 仓库里默认取和当前分支同名的那个"),
                     "claims": MERGING["claims"]}, ("copy", "base"), True),
    "merge_projects": ("merge", "合并两份工程", "三方合并同一份 .eprj3 工程的两份改动，用编辑器复验，通过才写到 out。通常要几十秒到几分钟。"
                       "exit_code：0 已写出，notes 和 verification.checks 各项的 notes 是要告诉人的提示；1 有冲突，见 conflicts；3 复验不通过，见 verification；4 客户端中断，可以原样再调用一次。不是 0 时什么都没有写出。",
                       {"base": _path("两份改动共同的起点"), "ours": _path("第一份改动"), "theirs": _path("第二份改动"),
                        "out": _path("输出目录：不存在的、空的，或者与三份输入之一完全相同的工程目录"), **MERGING}, ("base", "ours", "theirs", "out"), False),
    "git_merge": ("git-merge", "在 Git 仓库里合并", "把另一个分支上的 .eprj3 工程改动合并进当前分支，自动取共同基线，复验通过才生成合并提交。"
                  "exit_code 和 merge_projects 相同，不是 0 时仓库不变。工作区要没有未提交的改动。",
                  {"repo": _path("Git 仓库里的任意目录"), "branch": _text("要合并进来的分支；当前分支是 ours，它是 theirs"),
                   "base": _text("共同基线的提交，默认自动取；有不止一个时要写明"), "message": _text("合并提交的说明"), **MERGING}, ("repo", "branch"), False),
}
POSITIONAL = {"inspect_project": ("project",), "check_scope": ("copy",), "git_merge": ("branch",)}
OPTIONS = {"person": "--as"}            # 其余参数和命令行的选项同名


def tool_list() -> list[dict]:
    return [{"name": name, "title": title, "description": text,
             "inputSchema": {"type": "object", "properties": known, "required": list(required), "additionalProperties": False},
             "outputSchema": RESULT,
             "annotations": {"title": title, "readOnlyHint": reads, "destructiveHint": False, "idempotentHint": reads, "openWorldHint": False}}
            for name, (_, title, text, known, required, reads) in TOOLS.items()]


def problem(name: str, given) -> str | None:
    """参数哪里不对；没有问题时返回 None。写给模型看，让它改了再调用。"""
    _, _, _, known, required, _ = TOOLS[name]
    if not isinstance(given, dict):
        return "arguments 应该是对象"
    if missing := [k for k in required if k not in given]:
        return "缺少参数：" + "、".join(missing)
    if extra := [k for k in given if k not in known]:
        return f"没有这些参数：{'、'.join(extra)}。可以用的是：{'、'.join(known)}"
    kinds = {"string": (str, "文字"), "boolean": (bool, "true 或 false"), "number": ((int, float), "数字")}
    for key, value in given.items():
        kind, called = kinds[known[key]["type"]]
        if not isinstance(value, kind) or isinstance(value, bool) != (kind is bool):
            return f"{key} 应该是{called}"
        if isinstance(value, str) and (not value or value.startswith("-")):
            return f"{key} 不能是空的，也不能以 - 开头"
        if known[key]["description"].endswith("绝对路径") and not Path(value).is_absolute():
            return f"{key} 要写绝对路径，现在是 {value}"
        low, high = known[key].get("minimum"), known[key].get("maximum")
        if low is not None and not low <= value <= high:
            return f"{key} 应该在 {low} 到 {high} 之间，现在是 {value:g}"
    if given.get("report"):
        try:
            check_report(given["report"])
        except (FormatError, OSError) as exc:
            return str(exc)
    return None


def command(name: str, given: dict) -> list[str]:
    """同样意思的命令行参数。"""
    first = POSITIONAL.get(name, ())
    argv = [TOOLS[name][0]]
    for key, value in given.items():
        if key in first or key in ("report", "repo"):
            continue
        option = OPTIONS.get(key, "--" + key.replace("_", "-"))
        if key == "verify":
            argv += [] if value else ["--no-verify"]
        elif isinstance(value, bool):
            argv.append(option if value else option.replace("--", "--no-", 1))
        else:
            argv += [option, str(value)]
    return [*argv, *(str(given[key]) for key in first)]


GRACE = 71.0        # 取消以后最多等做合并的进程多少秒，到时还没退就强行结束它。怎么定的见 docs/agents.md
LAST_WORDS = 5.0    # 进程退出以后，再等它的输出读完多少秒


class Call:
    """正在进行的一次工具调用。"""

    def __init__(self):
        self.process: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.folder: Path | None = None         # 这次调用的临时目录，用完就删
        self.cancelled = False
        self.lock = threading.Lock()
        self.copies: Path | None = None         # 要复验的调用把工程副本放在这里，收尾时按它找这次开的会话
        self.busy = False                       # 取消的时候副本目录里有没有东西，有就可能开着会话
        self.tidying = threading.Lock()
        self.tidied = False

    def start(self, argv: list[str], **options) -> subprocess.Popen | None:
        with self.lock:
            if not self.cancelled:
                self.process = subprocess.Popen(argv, **options)
            return self.process

    def cancel(self) -> None:
        """Windows 上直接结束做合并的进程，它来不及关会话；macOS 和 Linux 上发中断信号，它自己关。两种都要再由 tidy() 兜底。
        中断信号可能正好落在 Python 标准库刚拿到锁的一瞬，那把锁就没有人放，进程永远退不出去，所以到时间还没退就强行结束它。
        信号只发一次：再发一次，可能打断它正在做的恢复。"""
        with self.lock:
            if self.cancelled:
                return
            self.cancelled = True
            self.busy = self.has_copies()
            if self.process and self.process.poll() is None:
                self.process.terminate() if os.name == "nt" else self.process.send_signal(signal.SIGINT)
                timer = threading.Timer(GRACE, self.kill)
                timer.daemon = True
                timer.start()

    def kill(self) -> None:
        with self.lock:
            if self.process.poll() is None:
                print(f"取消以后 {GRACE:g} 秒，做合并的进程还没有退出，强行结束了它", file=sys.stderr, flush=True)
                self.process.kill()

    def has_copies(self) -> bool:
        try:
            return self.copies is not None and any(self.copies.iterdir())
        except OSError:                         # 调用线程可能正在删掉临时目录
            return False

    def tidy(self) -> None:
        """按副本目录关掉这次调用留在客户端里的会话。只做一次；另一个线程正在做时，等它做完。
        副本目录一直是空的就不问客户端：还没开过会话，而客户端没开着时，问一次会把它拉起来。"""
        with self.tidying:
            if not self.tidied and self.process is not None and (self.busy or self.has_copies()):
                self.tidied = True
                tidy_up(self.copies)

    def settle(self) -> None:
        """服务退出前，取消以后：等做合并的进程退出（到时间不退，cancel() 里的计时会强行结束它），然后收尾。"""
        if self.process is not None:
            self.process.wait()
            self.tidy()


class Server:
    def __init__(self, source, target):
        self.source, self.target = source, target
        self.writing = threading.Lock()
        self.editor = threading.Lock()          # 复验要开好几个会话，两次合并同时跑容易让客户端崩溃，排队
        self.calls: dict = {}

    def send(self, message: dict) -> None:
        line = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.writing:
            try:
                self.target.write(line)
                self.target.flush()
            except (OSError, ValueError):       # 对方已经关掉了
                pass

    def error(self, rid, code: int, message: str, data=None) -> None:
        self.send({"id": rid, "error": {"code": code, "message": message, **({"data": data} if data is not None else {})}})

    def serve(self) -> None:
        """标准输入关掉（或者服务被中断）时，取消正在做的调用，等做合并的进程都退出，按副本目录收尾，再退出。
        不等的话，调用线程随服务一起没了，Windows 上被结束的进程留下的会话就没有人关。"""
        try:
            for line in self.source:
                if line.strip():
                    self.receive(line)
        finally:
            calls = list(self.calls.values())
            for call in calls:
                call.cancel()
            for call in calls:
                call.settle()
                call.thread.join(10)        # 等它把临时目录删完，不然服务一退出就停在半路，留下没删完的目录

    def receive(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:          # 包括不是 UTF-8 的
            return self.error(None, PARSE_ERROR, "不是合法的 JSON")
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return self.error(message.get("id") if isinstance(message, dict) else None, INVALID_REQUEST, "不是一条 JSON-RPC 请求")
        method, params, rid = message["method"], message.get("params") or {}, message.get("id")
        if "id" in message and (not isinstance(rid, (str, int)) or isinstance(rid, bool)):
            return self.error(None, INVALID_REQUEST, "请求的 id 应该是文字或整数")
        if not isinstance(params, dict):
            return self.error(rid, INVALID_PARAMS, "params 应该是对象") if "id" in message else None
        if "id" not in message:
            for call in [c for i, c in list(self.calls.items()) if i == params.get("requestId")] if method == "notifications/cancelled" else ():
                call.cancel()
            return None
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        version = meta.get(META + "protocolVersion")
        if version is not None and version not in MODERN:
            return self.error(rid, BAD_VERSION, "Unsupported protocol version", {"supported": [*MODERN, *LEGACY], "requested": version})
        if version is not None and not isinstance(meta.get(META + "clientCapabilities"), dict):
            return self.error(rid, INVALID_PARAMS, f"_meta 里缺少 {META}clientCapabilities")
        reply = lambda result: self.send({"id": rid, "result": result if version is None else {
            "resultType": "complete", **result, "_meta": {META + "serverInfo": SERVER}}})
        cached = {} if version is None else {"ttlMs": 3600000, "cacheScope": "public"}
        if method == "initialize" and version is None:
            asked = params.get("protocolVersion")
            return reply({"protocolVersion": asked if asked in LEGACY else LEGACY[0], "capabilities": {"tools": {}},
                          "serverInfo": SERVER, "instructions": INSTRUCTIONS})
        if method == "server/discover":
            if version is None:
                return self.error(rid, INVALID_PARAMS, f"_meta 里缺少 {META}protocolVersion")
            return reply({"supportedVersions": list(MODERN), "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS, **cached})
        if method == "ping" and version is None:
            return reply({})
        if method == "tools/list":
            return reply({"tools": tool_list(), **cached})
        if method != "tools/call":
            return self.error(rid, NO_METHOD, f"没有这个方法：{method}")
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return self.error(rid, INVALID_PARAMS, f"没有这个工具：{name}")
        call = self.calls[rid] = Call()
        token = meta.get("progressToken")
        call.thread = threading.Thread(target=self.answer, args=(rid, call, name, params.get("arguments") or {}, token, reply), daemon=True)
        call.thread.start()

    def answer(self, rid, call: Call, name: str, given: dict, token, reply) -> None:
        try:
            report = self.run(call, name, given, token)
        except Exception as exc:            # 服务自己的问题也要回一句，不能让对方一直等
            report = refused(f"MCP 服务出错：{type(exc).__name__}: {exc}")
        finally:
            if call.folder and call.folder.exists():
                print(f"收尾：临时目录 {call.folder} 没有删干净，可以自己删掉", file=sys.stderr, flush=True)
            self.calls.pop(rid, None)
        if not call.cancelled:
            reply({"content": [{"type": "text", "text": json.dumps(report, ensure_ascii=False)}], "structuredContent": report,
                   "isError": report["exit_code"] in (BAD_INPUT, NO_CLIENT)})

    def run(self, call: Call, name: str, given: dict, token) -> dict:
        wrong = problem(name, given)
        if wrong:
            return refused(wrong)
        with tempfile.TemporaryDirectory(prefix="eprj3-merge-mcp-", ignore_cleanup_errors=True) as tmp:
            call.folder = Path(tmp)
            file = call.folder / "report.json"
            argv = command(name, given)
            where = given.get("repo") or given.get("copy") or str(HOME)
            if not Path(where).exists():
                return refused(f"找不到 {where}")
            # 工作目录是用户的仓库，里面可能有别人写的 json.py 之类的同名文件。-P 不让 Python 从工作目录找模块；
            # PYTHONPATH 里空的一项也等于工作目录，-P 不管它，所以只留绝对路径
            paths = [str(HOME), *(p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if os.path.isabs(p))]
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": os.pathsep.join(paths)}
            uses_editor = name in ("merge_projects", "git_merge") and given.get("verify", True)
            copies = Path(tmp) / "copies"           # 这次调用的工程副本都放这里，事后靠它认出这次开的会话
            copies.mkdir()
            env[eda.SCRATCH_VARIABLE] = str(copies)
            call.copies = copies if uses_editor else None
            with self.editor if uses_editor else threading.Lock():
                process = call.start([sys.executable, "-P", "-m", "eprj3_merge", argv[0], "--json", str(file), *argv[1:]], env=env,
                                     cwd=where if Path(where).is_dir() else Path(where).parent,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
                if process is None:
                    return refused("已取消")
                said, spoken = [], []

                def listen() -> None:
                    for count, line in enumerate(process.stderr, 1):
                        said.append(line.rstrip("\n"))
                        if token is not None and not call.cancelled:
                            self.send({"method": "notifications/progress", "params": {
                                "progressToken": token, "progress": count, "message": re.sub(r"^\[ *[\d.]+ 秒\] ", "", said[-1])}})

                # 等的是进程退出，不是管道关闭：它起的程序要是还占着管道，它没了，管道也不会关
                readers = [threading.Thread(target=work, daemon=True) for work in (listen, lambda: spoken.append(process.stdout.read()))]
                for reader in readers:
                    reader.start()
                code = process.wait()
                end = time.monotonic() + LAST_WORDS
                for reader, pipe in zip(readers, (process.stderr, process.stdout)):
                    reader.join(max(0.0, end - time.monotonic()))
                    if not reader.is_alive():       # 还有线程在读的管道关不得，会一直等它
                        pipe.close()
                if call.cancelled or code not in range(5):
                    call.tidy()
            if not file.exists():           # 没有报告：输入有误，或者没有要合并的
                status = "\n".join(said[-20:] if code else [*spoken]).strip() or f"没有完成，退出码 {code}"
                return {"tool_version": __version__, "status": in_our_words(status, name), "exit_code": code}
            report = json.loads(file.read_text(encoding="utf-8"))
            report["status"] = in_our_words(report["status"], name)
            if isinstance(report.get("notes"), list):
                report["notes"] = [in_our_words(n, name) if isinstance(n, str) else n for n in report["notes"]]
            if given.get("report"):
                try:
                    check_report(given["report"])           # 开头查过，但合并结果可能刚好写在这个位置
                    shutil.copyfile(file, given["report"])
                except (FormatError, OSError) as exc:       # 结果已经有了，退出码照旧，和命令行一样
                    report.setdefault("notes", []).append(f"报告没有写成：{reason(exc)}")
            if report.get("renumber_command"):
                report["renumber_command"] = f"再调用一次 {name}，参数不变，加上 renumber: true"
            if report.get("next_command"):
                report["next_command"] = f"把 resolve_template 里空着的值填成对应冲突 choices 里的一种，写成 JSON 文件，再调用一次 {name}，参数不变，用 resolve 带上这个文件"
            return report


def tidy_up(copies: Path) -> None:
    """做合并的进程被取消或者半路退出以后（Windows 上取消是直接结束它），它开的无界面会话可能来不及关，这里替它关掉。
    只认工程在这次调用的副本目录里的；结果写进服务的标准错误，宿主的日志里看得到。"""
    found, left = eda.sweep(under=copies)
    if left is None:
        print("收尾：没能列出客户端里的会话，不知道做合并的进程有没有留下无界面会话", file=sys.stderr, flush=True)
    elif closed := len(found) - len(left):
        print(f"收尾：做合并的进程没有关掉自己的会话，替它关掉了客户端里 {closed} 个无界面会话", file=sys.stderr, flush=True)
    elif not found:
        print(f"收尾：客户端里没有这次调用留下的无界面会话（找的是 {copies} 下面的工程）", file=sys.stderr, flush=True)
    if left:
        print(left_open(left), file=sys.stderr, flush=True)


def in_our_words(text: str, name: str) -> str:
    """命令行的提示里写的是命令行的选项名，比如「要用 --as 写明」。经 MCP 调用时换成这个工具的参数名，Agent 照着才找得到：
    --as 写成 person，--ours-as 写成 ours_as，开关写成 verify: false 这样。不是这个工具参数的选项原样留着。"""
    known = TOOLS[name][3]

    def swap(found: re.Match) -> str:
        option = found.group(0)
        for key, spec in known.items():
            flag = OPTIONS.get(key, "--" + key.replace("_", "-"))
            if spec["type"] == "boolean" and option in (flag, flag.replace("--", "--no-", 1)):
                return f"{key}: {'true' if option == flag else 'false'}"
            if option == flag:
                return key
        return "report" if option == "--json" and "report" in known else option
    return re.sub(r"(?<![\w-])--[a-z][a-z-]*(?![\w-])", swap, text)


def refused(why: str) -> dict:
    return {"tool_version": __version__, "status": "错误：" + why, "exit_code": BAD_INPUT}


def serve() -> int:
    """标准输入关掉就退出。标准输出只能写协议消息，别处的 print 一律改到标准错误。
    标准错误固定按 UTF-8 写，和协议消息一样：宿主一般按 UTF-8 读服务的日志。不跟系统区域走（中文 Windows 上是 GBK），
    也不跟 PYTHONIOENCODING。命令行的其他命令照旧按 output.fix_console 的规则。"""
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    target, sys.stdout = sys.stdout.buffer, sys.stderr
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, signal.default_int_handler)    # 从后台脚本里启动时它是被忽略的，子进程会继承，取消就不起作用
    try:
        Server(sys.stdin.buffer, target).serve()
    except KeyboardInterrupt:
        pass
    return 0
