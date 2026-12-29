"""官方 CLI 的薄封装：格式校验、无界面会话、在会话里执行脚本。

只关闭自己打开的会话；不登录、不切换运行模式、不停止客户端。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

from .programs import HOME, on_path

MAC_CLI = "/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro"


# 这几个代码是我们自己定的：找不到客户端；输出不是完整的 JSON；读取类调用重试了几次还是空的；
# 等满时限工程还没有就绪；等满时限原理图的各份文档还没有一致
NOT_FOUND, BROKEN_REPLY, EMPTY_READ = "NOT_FOUND", "BROKEN_REPLY", "EMPTY_READ"
NOT_READY, UNSETTLED = "NOT_READY", "UNSETTLED"
TIMEOUT_VARIABLE = "EPRJ3_MERGE_TIMEOUT"
SCRATCH_VARIABLE = "EPRJ3_MERGE_SCRATCH"     # 工程副本建在这个目录下；MCP 服务和验收脚本靠它认出一次运行开的会话
DEFAULT_TIMEOUT = 120.0


def _timeout_from_environment() -> float:
    """不经命令行、直接用这个模块的脚本（重放、DRC 对照、编辑器测试）也认 EPRJ3_MERGE_TIMEOUT。写错了这里不管，命令行会报。"""
    try:
        value = float(os.environ.get(TIMEOUT_VARIABLE) or DEFAULT_TIMEOUT)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if 1 <= value <= 86400 else DEFAULT_TIMEOUT


timeout = _timeout_from_environment()   # 客户端执行一步最多等多少秒；命令行的 --timeout 会改它
QUIET = 15.0                        # 等客户端时这么久没有新的进度，就说一声还在等
# 一个会话崩溃时，同时开着的另一个会话有时会卡住不回应，直到超时
# 读回来一直是空的：机器很忙时，同时开着的几个会话有时一起读不到工程里的文档，换新会话重做时实测都读到了（4.1.128）
RETRY = {"SESSION_DEAD": "客户端会话崩溃", "REQUEST_TIMEOUT": "客户端没有响应", BROKEN_REPLY: "客户端的输出不完整",
         "BRIDGE_NOT_READY": "客户端的脚本环境没有准备好",        # 会话里的页面 20 秒内没有就绪
         EMPTY_READ: "客户端读回来一直是空的",
         NOT_READY: "工程一直没有就绪", UNSETTLED: "原理图的各份文档一直没有一致"}


class EdaError(RuntimeError):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def locate() -> str:
    """客户端可执行文件的完整路径：环境变量 LCEDA_CLI > PATH > macOS 默认安装位置。"""
    given = os.environ.get("LCEDA_CLI")
    if given and os.path.dirname(given):
        return os.path.abspath(given)
    if given and not on_path(given):
        raise EdaError(f"环境变量 LCEDA_CLI 写的是 {given}，PATH 里没有它，请写完整路径", NOT_FOUND)
    for name in (given, "lceda-pro", "easyeda-pro"):
        if name and (found := on_path(name)):
            return found
    if sys.platform == "darwin" and Path(MAC_CLI).exists():
        return MAC_CLI
    raise EdaError("找不到嘉立创EDA专业版客户端，请用环境变量 LCEDA_CLI 指定可执行文件", NOT_FOUND)


def environment() -> dict[str, str]:
    """macOS 上 CLI 按 TMPDIR 找正开着的客户端，找不到就另起一个，而那一个用不了。
    有的宿主会给自己启动的程序换掉或去掉 TMPDIR，所以总是用系统给这个用户的那个目录。"""
    env = dict(os.environ)
    if sys.platform == "darwin":
        with suppress(OSError, ValueError):
            env["TMPDIR"] = os.confstr(65537) or env.get("TMPDIR", "/tmp")       # _CS_DARWIN_USER_TEMP_DIR
    return env


def call(*args: str, stdin: str | None = None):
    """执行一条 CLI 命令，返回 value；ok 不为真时抛 EdaError。
    CLI 不在用户的目录里起，所以参数里的路径都要是绝对路径。
    没有要给的输入时，CLI 的标准输入接空设备，不接这边的：MCP 服务的标准输入是协议管道，主线程一直在上面读，
    Windows 上子进程接了同一根管道，启动时就会卡住，直到管道里来了下一行。"""
    given = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:                # 多等一会儿：客户端自己先报超时，能说清是哪一步
        proc = subprocess.run([locate(), *args], **given, capture_output=True, encoding="utf-8", timeout=timeout + 60, env=environment(), cwd=HOME)
    except FileNotFoundError:
        raise EdaError(f"找不到客户端 {locate()}，请检查环境变量 LCEDA_CLI", NOT_FOUND) from None
    except subprocess.TimeoutExpired:
        raise EdaError(f"客户端命令 {' '.join(args[:2])} 等了 {timeout + 60:g} 秒没有结束", "REQUEST_TIMEOUT") from None
    try:
        reply = json.loads(proc.stdout)
    except ValueError:
        said = proc.stdout or proc.stderr
        raise EdaError(f"CLI 没有返回完整的 JSON（退出码 {proc.returncode}，共 {len(said)} 个字符）："
                       + (said if len(said) <= 400 else f"{said[:200]} …… {said[-200:]}"), BROKEN_REPLY) from None
    if not reply.get("ok"):
        error = reply.get("error")
        raise EdaError(json.dumps(error, ensure_ascii=False), error.get("code") if isinstance(error, dict) else None)
    return reply.get("value")


def validate(path: str | Path, lenient: bool = False, max_problems: int = 100000) -> dict:
    args = ["format", "validate", "--file", os.path.abspath(path), "--max-problems", str(max_problems)]
    if lenient:
        args += ["--lenient", "true"]
    return call(*args)


# CLI 的输出很长时，落在分块边界上的多字节字符会变成 U+FFFD（4.1.128 实测），
# 所以让脚本把结果转成纯 ASCII 的 JSON 文本再返回
ASCII_RESULT = """
const __value = await (async () => {
%s
})();
return JSON.stringify(__value === undefined ? null : __value)
  .replace(/[\\u007f-\\uffff]/g, c => '\\\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
"""


# CLI 一次最多返回 8 MB，超过时报 RESULT_TOO_LARGE（4.1.128 实测，大板子随机改动后的 DRC 明细）。
# 这时把同样的结果先存在会话页面的一个全局变量里，再分段取回；两次调用之间这个变量留得住（实测）。
KEEP = """
const __value = await (async () => {
%s
})();
globalThis[__CLI__.args.__keep] = JSON.stringify(__value === undefined ? null : __value)
  .replace(/[\\u007f-\\uffff]/g, c => '\\\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
return globalThis[__CLI__.args.__keep].length;
"""
PART = "return globalThis[__CLI__.args.__keep].slice(__CLI__.args.at, __CLI__.args.at + __CLI__.args.size);"
DROP = "delete globalThis[__CLI__.args.__keep]; return true;"
PART_SIZE = 3_000_000       # 字符；转成 JSON 时反斜杠要再转义一次，最多翻倍，仍在 8 MB 以内


class Session:
    def __init__(self, sid: str):
        self.sid = sid

    def run(self, code: str, args: dict | None = None):
        """在会话里执行一段异步函数体，返回它的返回值。结果太大时再执行一次，分段取回；
        只有读取类的脚本结果会这么大，再执行一次没有副作用。"""
        try:
            return json.loads(self._invoke(ASCII_RESULT % code, args))
        except EdaError as exc:
            if exc.code != "RESULT_TOO_LARGE":
                raise
        name = f"__eprj3_merge_{uuid.uuid4().hex}"
        size = self._invoke(KEEP % code, {**(args or {}), "__keep": name})
        try:
            return json.loads("".join(self._invoke(PART, {"__keep": name, "at": at, "size": PART_SIZE}) for at in range(0, size, PART_SIZE)))
        finally:
            with suppress(EdaError):
                self._invoke(DROP, {"__keep": name})

    def _invoke(self, script: str, args: dict | None):
        cmd = ["invoke", "--session", self.sid, "--timeout", str(round(timeout * 1000)), "--code-file", "-"]
        if args is not None:
            cmd += ["--args", json.dumps(args, ensure_ascii=False)]
        return call(*cmd, stdin=script)

    def retry(self, code: str, args: dict | None = None, tries: int = 10, wait: float = 1.0):
        """读取类调用：读回空的就隔一会儿再问，最多 tries 次（文档刚打开时第一次读取可能返回空）。
        脚本返回 {again: 代码} 时没有去读，是还没到能读的时候：这种不占次数，从第一次问起，一直问到每一步的时限。"""
        start, asked = time.monotonic(), 0
        while tries > 0:
            value = self.run(code, args)
            asked += 1
            if again := value.get("again") if isinstance(value, dict) else None:
                if (waited := time.monotonic() - start) >= timeout:
                    raise EdaError(f"{RETRY[again]}，等了 {waited:.0f} 秒、问了 {asked} 次，没有去读", again)
            elif value:
                return value
            else:
                tries -= 1
            time.sleep(wait)
        raise EdaError("读取一直为空", EMPTY_READ)


_lock = threading.Lock()
_open: dict[str, str] = {}          # 本进程开着、还没确认关掉的会话 id -> 工程索引文件
_asked: set[str] = set()            # 本进程让客户端打开过的工程索引文件，打开命令报错的也算


def scratch() -> tempfile.TemporaryDirectory:
    """放工程副本的临时目录。设了 EPRJ3_MERGE_SCRATCH 就建在那个目录下面。"""
    return tempfile.TemporaryDirectory(prefix="eprj3-merge-", dir=os.environ.get(SCRATCH_VARIABLE) or None)


def slow_place() -> str:
    """工程副本会不会建在实测偏慢的位置：macOS 的 /private/tmp 下面，TMPDIR 没有设或者设成 /tmp 时就在那里。是就返回一句提示。只提示，不替人换。
    不提 EPRJ3_MERGE_SCRATCH：经 MCP 调用时它由服务自己设，TMPDIR 两边都管用。"""
    where = os.path.realpath(os.environ.get(SCRATCH_VARIABLE) or tempfile.gettempdir())
    if sys.platform != "darwin" or not f"{where}/".startswith("/private/tmp/"):
        return ""
    return (f"工程副本现在建在 {where} 下面，macOS 上实测在 /private/tmp 下从打开工程到读出文档列表约 28 秒，放在别处约 13 秒；"
            "把环境变量 TMPDIR 设回 getconf DARWIN_USER_TEMP_DIR 给出的目录会快一些")


@contextmanager
def session(index_file: str | Path):
    """无界面打开一个工程，用完销毁这个会话。关不掉的先记着，由 tidy() 再关一次，还关不掉就报出来。"""
    path = str(Path(index_file).resolve())
    with _lock:
        _asked.add(path)
    sid = call("open", "--path", path, "--headless", "true")["sessionId"]
    with _lock:
        _open[sid] = path
    try:
        yield Session(sid)
    finally:                # 出错时会话可能已经不在了；关不掉也不盖住原来的错误
        close(sid)


def close(sid: str) -> bool:
    """销毁本工具开的一个会话，返回关没关成；出错不抛。"""
    try:
        call("session", "close", "--session", sid, "--destroy", "true")
    except (EdaError, OSError, subprocess.SubprocessError):
        return False
    with _lock:
        _open.pop(sid, None)
    return True


def alive(files=(), under: str | Path | None = None) -> list[str]:
    """客户端里还活着的、本工具开的无界面会话：工程是 files 里的某个索引文件，或者在 under 目录下面。
    别人开的、带窗口的、不在这些位置的一概不算。"""
    key = lambda path: os.path.normcase(os.path.realpath(path))
    wanted, root = {key(f) for f in files}, key(under) if under else None
    found = []
    for item in call("session", "list") or []:
        path = item.get("path")
        if item.get("status") != "alive" or item.get("origin") != "cli" or not item.get("headless") or not path:
            continue
        where = key(path)
        if where in wanted or root and where.startswith(root.rstrip(os.sep) + os.sep):
            found.append(item["sessionId"])
    return found


def sweep(files=(), under: str | Path | None = None) -> tuple[list[str], list[str] | None]:
    """关掉 alive() 找到的会话。返回 (找到的, 关完以后还活着的)；查不了会话列表时找到的是空的，还活着的是 None。"""
    try:
        found = alive(files, under)
        for sid in found:
            close(sid)
        return found, alive(files, under) if found else []
    except (EdaError, OSError, subprocess.SubprocessError):
        return [], None


def tidy() -> list[str]:
    """收尾：关掉本进程开过、还活着的无界面会话，包括关的时候出了错的，和打开命令报错、客户端却已经开出来的。
    只认本进程让客户端打开过的那几个工程文件。返回没关掉、或者没法确认关掉的会话 id。"""
    with _lock:
        files, remembered = set(_asked), list(_open)
        _asked.clear()
        _open.clear()
    if not files:
        return []
    _, left = sweep(files)
    return [sid for sid in remembered if not close(sid)] if left is None else left


@contextmanager
def waiting(say, more: str = ""):
    """等客户端的一段时间里，每隔 QUIET 秒没有新的进度就报一行「还在等」，免得被当成卡死。只说话，不影响等多久。
    给出的是包了一层的 say，进度都经它报。more 只在第一次说。"""
    lock, done = threading.Lock(), threading.Event()
    last, told = [time.monotonic()], [0]

    def tell(text: str) -> None:
        with lock:
            last[0], told[0] = time.monotonic(), 0
            say(text)

    def watch() -> None:
        first = True
        while not done.wait(min(1.0, QUIET / 5)):
            with lock:
                if done.is_set():           # 醒来以后才轮到它跑，这期间已经等完了
                    return
                quiet = int((time.monotonic() - last[0]) / QUIET)
                if quiet > told[0]:
                    told[0] = quiet
                    say(f"还在等客户端，已等 {quiet * QUIET:g} 秒" + (more if first else ""))
                    first = False

    threading.Thread(target=watch, daemon=True).start()
    try:
        yield tell
    finally:
        with lock:                          # 正在说的那句说完再结束；结束以后线程不会再说
            done.set()


def retry_crashed(work, what: str, log: list[str], say=lambda text: None):
    """客户端的会话进程崩溃、没有响应，或者输出不完整时，重做一次；再失败就报错。work 必须每次都从全新的副本开始。"""
    try:
        return work()
    except EdaError as exc:
        if exc.code not in RETRY:
            raise
        log.append(f"{what}时{RETRY[exc.code]}，已重试一次")
        say(f"{what}时{RETRY[exc.code]}，从头再来一次")
        try:
            return work()
        except EdaError as again:
            raise EdaError(f"{what}时{RETRY[exc.code]}，重试一次后仍然失败：{again}", again.code) from None
