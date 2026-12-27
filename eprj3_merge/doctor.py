"""环境自查：合并和复验要用的东西在不在、能不能用，缺了怎么修。

会用自带的案例工程开一个无界面会话再关掉，走的是复验同一段代码。不登录，不切换运行模式，不关客户端。
"""
from __future__ import annotations

import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import eda
from .observe import observe
from .output import SLOW_WINDOWS
from .project import Project

PYTHON = (3, 12)                    # 自动测试覆盖的最低版本
OLDEST, TESTED = (4, 1, 70), (4, 1, 128)        # 官方文档写明带命令行的最低版本；带客户端实测过的版本
OK, BAD, NOTE, SKIPPED = "可用", "要修", "提醒", "没查"
MODES = {"HALF_OFFLINE": "半离线", "OFFLINE": "全离线", "ONLINE": "全在线"}
INSTALL = "到 lceda.cn 下载安装专业版客户端"
WHERE = {
    "darwin": f"没有装就{INSTALL}；装在别的位置，用 export LCEDA_CLI=… 写明 .app 里 Contents/MacOS/ 下的可执行文件",
    "win32": f"没有装就{INSTALL}，装完重新打开终端；仍然找不到，用环境变量 LCEDA_CLI 写明 lceda-pro.exe 的完整路径",
}
ELSEWHERE = f"没有装就{INSTALL}；已经装了，用 export LCEDA_CLI=… 写明可执行文件（要有执行权限）"
# 打开自带案例的无界面会话要多久，拿来和这台机器比。参考值：2026-12-24 在 macOS arm64（Apple 芯片）、客户端 4.1.128 上实测 19 秒。
# 2026-12-25 在一台 Windows 11（16 GB，无桌面的 SSH 会话）上是 55 秒，那台机器上复验一步常常超过默认的 120 秒，放到 600 秒才都做完。
REFERENCE_SECONDS, SLOWER = 19, 2


@dataclass
class Item:
    name: str
    state: str
    found: str
    fix: str = ""


def _dotted(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def check_python() -> Item:
    now = sys.version_info[:3]
    if now >= PYTHON:
        return Item("Python", OK, _dotted(now))
    return Item("Python", BAD, f"{_dotted(now)}，低于 {_dotted(PYTHON)}，没有测试过",
                f"装 Python {_dotted(PYTHON)} 或以上，用它来运行，例如 python{_dotted(PYTHON)} -m eprj3_merge doctor")


def check_git() -> Item:
    fix = "只用 merge 时不需要。要用 git-merge，就装上 Git，并让 git 命令在 PATH 里"
    if not shutil.which("git"):
        return Item("Git", NOTE, "没有找到", fix)
    said = subprocess.run(["git", "--version"], capture_output=True, encoding="utf-8", errors="replace")
    return Item("Git", OK, said.stdout.strip().removeprefix("git version ")) if not said.returncode else Item("Git", NOTE, said.stderr.strip()[:200], fix)


def check_client() -> Item:
    try:
        path = eda.locate()
    except eda.EdaError:
        return Item("客户端", BAD, "没有找到", WHERE.get(sys.platform, ELSEWHERE))
    if not shutil.which(path):
        return Item("客户端", BAD, f"{path} 不存在，或者不能执行", "改正环境变量 LCEDA_CLI；" + WHERE.get(sys.platform, ELSEWHERE))
    return Item("客户端", OK, path)


def check_version() -> Item:
    """帮助的第一行是产品名和版本，例如 JLCEDA Pro 4.1.128.eafc08c8。这条命令不需要客户端开着。"""
    try:
        said = subprocess.run([eda.locate(), "--help"], stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                              env=eda.environment())
        lines = (said.stdout or said.stderr).strip().splitlines()
    except (OSError, subprocess.TimeoutExpired) as exc:
        lines = [str(exc)]
    found = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", lines[0]) if lines else None
    if not found:
        return Item("客户端版本", BAD, "读不出来：" + (lines[0][:200] if lines else "没有输出"),
                    f"确认上面那个文件是专业版客户端的可执行文件，版本在 {_dotted(TESTED)} 或以上")
    version = tuple(map(int, found.groups()))
    if version < TESTED:
        why = "没有命令行" if version < OLDEST else f"低于实测过的 {_dotted(TESTED)}"
        return Item("客户端版本", BAD, f"{lines[0].strip()}，{why}", f"把客户端升级到 {_dotted(TESTED)} 或以上")
    return Item("客户端版本", OK, lines[0].strip() + ("" if version == TESTED else f"（带复验的流程在 {_dotted(TESTED)} 上实测过）"))


def check_connection() -> Item:
    try:
        reply = eda.call("doctor")
    except (eda.EdaError, OSError) as exc:
        return Item("正开着的客户端", BAD, f"没有回应：{exc}", "打开客户端，等主窗口出来以后再运行一次")
    if not reply.get("connected"):
        return Item("正开着的客户端", BAD, "没有连上", "打开客户端，等主窗口出来以后再运行一次")
    if reply.get("versionMatch") is False:
        return Item("正开着的客户端", BAD, f"正开着的是 {reply.get('bridgeVersion')}，和可执行文件的版本不同", "退出客户端再重新打开；还不行就升级客户端")
    return Item("正开着的客户端", OK, "已连上")


def check_mode() -> Item:
    try:
        mode = eda.call("mode", "query").get("mode")
    except (eda.EdaError, OSError, AttributeError) as exc:
        return Item("运行模式", NOTE, f"读不出来：{exc}", "不影响使用，下面的无界面会话能开就行")
    if mode in ("HALF_OFFLINE", "OFFLINE"):
        return Item("运行模式", OK, MODES[mode] + "，不用登录")
    return Item("运行模式", NOTE, MODES.get(mode, str(mode)), "带复验的流程只在半离线模式下实测过。这里不替你切换")


def sample() -> Path:
    """自带的案例工程：装成命令时在包里，在仓库里运行时用 examples 下的那份。"""
    here = Path(__file__).resolve().parent
    return next(p for p in (here / "sample" / "base", here.parent / "examples" / "sensor-node" / "base") if p.is_dir())


def check_session() -> Item:
    start = time.monotonic()
    try:
        seen = observe(Project.load(sample()))
    except (eda.EdaError, OSError) as exc:
        return Item("无界面会话", BAD, f"没有做成：{exc}",
                    "原样再运行一次；反复不行，就退出客户端重新打开，关掉一些占资源的程序，或者用 --timeout 加大等待时间"
                    + (f"。{SLOW_WINDOWS}" if sys.platform == "win32" else ""))
    seconds = time.monotonic() - start
    pins = sum(len(p) for nets in (seen.schematics, seen.pcbs) for net in nets.values() for p in net.values())
    found = f"打开自带的案例工程，读到 {pins} 个引脚的网表和 DRC，用了 {seconds:.0f} 秒，会话已关闭"
    if seconds > REFERENCE_SECONDS * SLOWER and eda.timeout < 600:
        return Item("无界面会话", NOTE, f"{found}；比参考的 {REFERENCE_SECONDS} 秒（macOS arm64）慢 {seconds / REFERENCE_SECONDS:.1f} 倍",
                    f"复验时一步可能超过现在的 {eda.timeout:g} 秒：用 --timeout 600 或设 EPRJ3_MERGE_TIMEOUT=600")
    return Item("无界面会话", OK, found)


def run(say=lambda item: None) -> list[Item]:
    """依次检查；前面的不行，靠它的后面几项就不查。"""
    items: list[Item] = []

    def add(item: Item) -> bool:
        items.append(item)
        say(item)
        return item.state != BAD

    add(check_python())
    add(check_git())
    ready = True
    for name, check in (("客户端", check_client), ("客户端版本", check_version), ("正开着的客户端", check_connection),
                        ("运行模式", check_mode), ("无界面会话", check_session)):
        ready = add(check() if ready else Item(name, SKIPPED, "前面一项没过")) and ready
    return items


def about() -> list[str]:
    """这台机器的系统有没有带客户端测过，如实说。"""
    if sys.platform == "darwin" and platform.machine() == "arm64":
        return []
    if sys.platform == "win32":
        return ["Windows 11 上带复验实测过（SSH 无桌面会话、16 GB 机器、客户端 4.1.128）：doctor 通过，客户端不锁工程文件，"
                "工程开着时就地合并与带复验合并通过；doctor 的会话检查每次是 macOS 的 2.7 到 2.9 倍，带复验的一次合并用过 53 到 865 秒、随用例不同（macOS 上 32 到 73 秒），原因没有查明；先把超时放大到 600 秒（--timeout 600 或设 EPRJ3_MERGE_TIMEOUT=600）；"
                "完整档没有入库结果。工具和客户端要在同一个登录会话里，不然无界面会话读回为空"]
    return ["带复验的流程只在 macOS arm64 和一台 Windows 11 上实测过；这个系统只自动测试了不带客户端的部分。上面都可用时应当能用，但没有验证过"]
