"""把合并结果写进输出目录，以及生成报告。"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import unicodedata
from collections import Counter
from pathlib import Path

from . import __version__, eda
from .merge import Conflict, Result
from .project import ASIDE, STAGED, Project
from .records import FormatError
from .verify import Verification


def fix_console() -> None:
    """Windows 上输出被重定向时，编码可能写不出中文（英文系统是 cp1252），这时改用 UTF-8；写得出中文的编码不动。

    Git Bash 的窗口（mintty）按 UTF-8 显示，Python 却把它当成重定向，按系统的编码写（中文系统是 GBK），中文全成乱码。
    看到 Git Bash 设的 MSYSTEM 或者 TERM_PROGRAM=mintty 时也改用 UTF-8；用 PYTHONIOENCODING 写明了编码的照写明的来。"""
    git_bash = WINDOWS and (os.environ.get("MSYSTEM") or os.environ.get("TERM_PROGRAM") == "mintty") \
        and not os.environ.get("PYTHONIOENCODING")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                keep = not git_bash and bool("冲突".encode(stream.encoding))
            except UnicodeError:
                keep = False
            stream.reconfigure(**({"errors": "backslashreplace"} if keep else {"encoding": "utf-8"}))


WINDOWS = os.name == "nt"
SHARING = {32, 33}          # Windows：文件正被另一个程序使用、文件被锁住了一部分
IN_USE = {5, *SHARING}      # 挪动文件时，别的程序开着它报的常常是拒绝访问


def _quote_windows(word: str) -> str:
    """cmd.exe 和 PowerShell 都认的写法：加双引号，里面的双引号和紧挨着它的反斜杠按 Windows 程序读参数的规则转义。
    单引号在 cmd.exe 里不算引号，会原样传给程序。"""
    out, slashes = ['"'], 0
    for char in word:
        if char == "\\":
            slashes += 1
            continue
        out.append("\\" * (slashes * 2 + 1) + '"' if char == '"' else "\\" * slashes + char)
        slashes = 0
    return "".join(out) + "\\" * (slashes * 2) + '"'


def _join(words: list[str]) -> str:
    """拼成一条能粘贴运行的命令，引号按系统的习惯加。中文的名字和路径不加，只有真的带特殊字符时才加：
    shlex 会给所有非 ASCII 的字都加引号；Windows 上用双引号，Windows 的路径里本来就有的反斜杠和冒号不加。"""
    if WINDOWS:
        return " ".join(word if word and re.fullmatch(r"[\w@+=:,./\\-]+", word) else _quote_windows(word) for word in words)
    return " ".join(word if word and re.fullmatch(r"[\w@%+=:,./-]+", word) else shlex.quote(word) for word in words)


def _command(argv: list[str]) -> str:
    """可以原样粘贴运行的命令：程序名照这次运行的方式写。"""
    program = ["eprj3-merge"] if Path(sys.argv[0]).stem == "eprj3-merge" else [Path(sys.executable).stem, "-m", "eprj3_merge"]
    return _join([*program, *argv])


def check_target(out: Path, inputs: list[Project]) -> dict[str, bytes]:
    """输出目录必须不存在、为空，或者内容与某一份输入完全一致。返回目录里现有的文件。"""
    if not out.exists():
        return {}
    if not out.is_dir():
        raise FormatError(f"输出位置 {out} 是一个文件，应该是目录")
    if not any(p for p in out.iterdir() if p.name != ".git"):
        return {}
    try:
        current = Project.load(out).files()
    except FormatError:
        current = None          # 不是工程，或者读不出来：都不能覆盖
    if not any(current == p.files() for p in inputs):
        raise FormatError(f"输出目录 {out} 不为空，没有覆盖；请换一个空目录，或者用与 base/ours/theirs 之一完全相同的工程目录")
    return current


def reason(exc: Exception) -> str:
    """给人看的错误说明；系统给的文件错误换成中文。Windows 上往目录里写文件报的是没有权限，按目录说；
    文件被别的程序独占打开或锁住时报的也是没有权限，按占用说，和写出那一步换不掉时的说法一样。"""
    if isinstance(exc, PermissionError) and exc.filename and getattr(exc, "winerror", None) in SHARING:
        return f"{exc.filename} 正被别的程序占用，读写不了（{exc.strerror}）。比如编辑器还开着这个工程；关掉以后再运行一次"
    if isinstance(exc, PermissionError) and exc.filename and Path(exc.filename).is_dir():
        return f"{exc.filename} 是目录，应该是文件"
    for kind, text in ((FileNotFoundError, "找不到 {}"), (PermissionError, "没有权限读写 {}"),
                       (IsADirectoryError, "{} 是目录，应该是文件"), (NotADirectoryError, "{} 不是目录")):
        if isinstance(exc, kind) and exc.filename:
            return text.format(exc.filename)
    return str(exc)


def check_report(file: str | Path) -> None:
    """报告只写到新文件、空文件，或者盖掉本工具以前写的报告。别的文件一律不动：写错一个路径，盖掉的可能就是工程。"""
    path = Path(file)
    if not path.is_file() or not (data := path.read_bytes()):
        return
    try:
        found = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        found = None
    if not isinstance(found, dict) or not {"tool_version", "status", "exit_code"} <= found.keys():
        raise FormatError(f"{file} 里已经有内容，又不是本工具写的报告，没有覆盖；请换一个文件名")


def check_template(file: str | Path, resolve: str | Path | None) -> None:
    """待填的裁决文件只写到新文件、空文件、这次用的裁决文件（里面写过的会留着），或者盖掉一份还没有填过的。"""
    path = Path(file)
    if not path.is_file() or not (data := path.read_bytes()) or resolve and Path(resolve).is_file() and path.samefile(resolve):
        return
    try:
        found = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        found = None
    if not isinstance(found, dict) or not found or any(v != "" for v in found.values()):
        raise FormatError(f"{file} 里已经有内容，没有覆盖；请换一个文件名")


class NotWritten(OSError):
    """输出目录没有写成；里面的文件已经放回原样，临时文件也删掉了。"""


def write(project: Project, out: Path, current: dict[str, bytes]) -> None:
    """先把要改的文件都写成临时文件，再把要换掉、要删掉的旧文件挪到一边，都挪开了才放进新文件，最后删掉旧文件。

    Windows 上别的程序开着的文件挪不动（比如编辑器还开着这个工程）。哪一步不成，就把挪开的放回去、删掉临时文件，
    输出目录和原来一样，不会一半是新的一半是旧的。"""
    files = project.files()
    staged, moved, placed = [], [], []
    for rel in current:         # 以前没删掉的旧文件先删干净，不然回滚时、或者用户照提示恢复时，会把它当成这次挪开的放回去
        _quietly((out / (rel + ASIDE)).unlink, missing_ok=True)
    try:
        for rel, data in files.items():
            if current.get(rel) == data:
                continue
            target = out / rel
            tmp = target.with_name(target.name + STAGED)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                staged.append((tmp, target))
                tmp.write_bytes(data)
            except OSError as exc:
                raise NotWritten(f"没有写出：在 {target.parent} 里写不了文件（{exc.strerror or exc}）。输出目录里的文件都没有动过。") from exc
        for target in [t for _, t in staged if t.exists()] + [out / rel for rel in current.keys() - files.keys()]:
            old = target.with_name(target.name + ASIDE)
            moved.append((old, target))         # 先记下再动手：正好在两步之间被中断，也放得回去
            try:
                os.replace(target, old)
            except OSError as exc:
                hint = "多半是别的程序开着它，比如编辑器还开着这个工程；关掉以后再运行一次。" if getattr(exc, "winerror", None) in IN_USE else ""
                raise NotWritten(f"没有写出：{target} 换不掉（{exc.strerror or exc}）。输出目录里的文件都没有动过。{hint}") from exc
        for tmp, target in staged:
            placed.append(target)
            try:
                os.replace(tmp, target)
            except OSError as exc:
                raise NotWritten(f"没有写出：{target} 放不进去（{exc.strerror or exc}）。输出目录里的文件都没有动过。") from exc
    except BaseException:
        for target in placed:
            _quietly(target.unlink)
        for old, target in reversed(moved):
            if old.exists():
                _quietly(os.replace, old, target)
        for tmp, _ in staged:
            _quietly(tmp.unlink, missing_ok=True)
        raise
    for old, _ in moved:
        _quietly(old.unlink, missing_ok=True)


def _quietly(action, *args, **kwargs) -> None:
    """收拾的时候一步不成不要紧，接着收拾别的；真正的错误在外面报。"""
    try:
        action(*args, **kwargs)
    except OSError:
        pass


def as_dict(result: Result, verification: Verification | None, status: str, exit_code: int, inputs: dict,
            argv: list[str]) -> dict:
    """JSON 报告。每个字段的意思见 docs/report.md，增减字段时一起改。"""
    open_ids = [c.id for c in result.conflicts if c.choices]
    return {
        "tool_version": __version__,
        "status": status,
        "exit_code": exit_code,
        "inputs": inputs,
        "conflicts": [_conflict(c) for c in result.conflicts],
        "resolve_template": {**result.decisions, **dict.fromkeys(open_ids, "")} if open_ids else None,
        "renumber_command": (_command([*argv, "--renumber"])
                             if any(c.kind == "designator" for c in result.conflicts) else None),
        "next_command": None,
        "drawings": [],
        "verification": None if verification is None else {
            "ok": verification.ok, "seconds": verification.seconds, "retries": verification.retries,
            "checks": [{"name": c.name, "ok": c.ok, "summary": c.summary, "problems": c.problems, "notes": c.notes,
                        **{k: getattr(c, k) for k in ("violations", "footprints", "mismatches") if getattr(c, k)}} for c in verification.checks],
            "not_verified": verification.unseen},
        "resolved": [_plain(r) for r in result.resolved],
        "renames": result.renames,
        "confirm": [_conflict(c) for c in result.confirm],
        "notes": result.notes,
        "part_changes": result.part_changes,
        "repoured": result.repoured,
        "sessions_left_open": result.left_open,
        "stale_pours": result.stale_pours,
        "changes": result.stats,
        "normalized": result.normalized,
        "swept": result.swept,
    }


def left_open(ids: list[str]) -> str:
    """没能关掉的无界面会话：写明会话 id 和关掉它们的命令。"""
    try:
        program = eda.locate()
    except eda.EdaError:
        program = "客户端的可执行文件"
    commands = "\n".join("  " + _join([program, "session", "close", "--session", sid, "--destroy", "true"]) for sid in ids)
    return f"本工具开的 {len(ids)} 个无界面会话没能关掉，还开在客户端里，会一直占内存。逐个运行下面的命令可以关掉：\n{commands}"


def write_template(template: dict[str, str], file: str | Path) -> None:
    Path(file).write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


RESOLVING = ("--resolve", "--resolve-template")


def strategy_command(options: list[str], branch: str) -> str:
    """经 git 调用时，选项要写成 -X，去掉开头的两横。不知道分支名时，留着「<分支>」给人填。"""
    words = ["git", "merge", "-s", "eprj3", *(word for option in options for word in ("-X", option.removeprefix("--")))]
    return _join(words) + (f" {branch}" if branch == "<分支>" else f" {_join([branch])}")


def next_command(argv: list[str], written: str | None, bare: bool = False) -> str | list[str]:
    """有冲突时接下来运行的命令：还没有待填的裁决文件，就先写一份；写好了，就带上它重新合并。其余参数不变。
    bare 时只给出参数，选项和值写在一个词里。"""
    put = (lambda option, value: [f"{option}={value}"]) if bare else (lambda option, value: [option, value])
    kept, skip = [], False
    for word in argv:
        if not skip and word.partition("=")[0] not in RESOLVING:
            kept.append(word)
        skip = not skip and word in RESOLVING       # 选项的值是下一个词
    decided = next((argv[n + 1] for n, word in enumerate(argv[:-1]) if word == "--resolve"), None) \
        or next((word.partition("=")[2] for word in argv if word.startswith("--resolve=")), None)
    words = [*kept, *(put("--resolve", written) if written else
                      [*(put("--resolve", decided) if decided else []), *put("--resolve-template", decided or "resolve.json")])]
    return words if bare else _command(words)


def _conflict(c: Conflict) -> dict:
    skip = ("data", "target", "evidence")
    return {"id": c.id, **{k: _plain(v) for k, v in vars(c).items() if v is not None and k not in skip}, **_plain(c.data)}


def _plain(value):
    """换成 JSON 能表示的值；「这一边没有这个字段」写成文字。"""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value if isinstance(value, (str, int, float, bool, type(None))) else str(value)


def _value(value) -> str:
    text = "、".join(map(str, value)) if isinstance(value, list) else str(value)
    return text if len(text) <= 80 else text[:77] + "…"


def _width(text: str) -> int:
    """在终端里占几格；汉字占两格。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def naming(people: dict[str, str | None]):
    """返回一个函数：把说明文字里的 ours、theirs 换成「甲（ours）」。没有写明是谁的不换，已经那样写的、路径和选项里的也不动。"""
    known = {side: who for side, who in people.items() if who}
    if not known:
        return lambda text: text
    pattern = re.compile(rf"（(?:{'|'.join(known)})）|(?<![\w/.\\\-\"'])({'|'.join(known)})(?![\w/.\\\-\"'])( (?=[\u4e00-\u9fff]))?")
    return lambda text: pattern.sub(lambda m: f"{known[m[1]]}（{m[1]}）" if m[1] else m[0], text)


TAKES = {"ours": "取 ours", "theirs": "取 theirs", "base": "取基线，两边的改动都不要", "stay": "新接的引脚留在原网络",
         ("same-new-net", "accept"): "确认是同一个网络", ("net-join", "accept"): "确认要把它们连起来", ("placement", "accept"): "确认就这样放",
         ("scope", "accept"): "放行", ("scope", "base"): "不要，退回基线"}


def as_text(report: dict) -> str:
    """给人看的报告：要处理的放最前面，统计放在后面，最后是结论和下一步。"""
    people = {side: report["inputs"].get(f"{side}_as") for side in ("ours", "theirs")}
    say = naming(people)
    lines, pictures = [], {d["id"]: d["file"] for d in report["drawings"]}
    if report["conflicts"]:
        kinds = Counter(c["kind"] for c in report["conflicts"])
        lines.append(f"冲突 {len(report['conflicts'])} 处（{'，'.join(f'{k} {v}' for k, v in kinds.items())}）：")
        for n, c in enumerate(report["conflicts"], 1):
            lines.append(f"  {n}. {say(c['what'])}" + (f" 的 {c['field']}" if c.get("field") and c["kind"] in ("field", "both-added") else ""))
            lines.append(f"     {c['where']}")
            lines.append(f"     {say(c['detail'])}")
            if c["kind"] in ("field", "both-added", "delete-modify"):
                rows = [(say(side), _value(c[side])) for side in ("base", "ours", "theirs") if side in c]
                wide = max(7, *(_width(name) + 1 for name, _ in rows)) if rows else 0
                lines += [f"     {name}{' ' * (wide - _width(name))}{value}" for name, value in rows]
            if c["id"] in pictures:
                lines.append(f"     图：{pictures[c['id']]}")
            if c.get("hint"):
                lines.append(f"     建议：{say(c['hint'])}")
            lines.append(f"     标识：{c['id']}，" + (f"可裁决为 {' / '.join(c['choices'])}" if c["choices"] else "不能靠裁决解决，要改其中一份输入"))
    if report["renumber_command"]:
        lines.append(f"\n要自动改号，运行：\n  {report['renumber_command']}")
    check = report["verification"]
    if check:
        lines.append(f"\n复验（{check['seconds']} 秒）：")
        for c in check["checks"]:
            lines.append(f"  [{'通过' if c['ok'] else '不通过'}] {c['name']}：{c['summary']}")
            lines += [f"      - {say(p)}" for p in c["problems"][:20]]
            if len(c["problems"]) > 20:
                lines.append(f"      - 其余 {len(c['problems']) - 20} 条见 JSON 报告")
            lines += [f"      提示：{say(p)}" for p in c["notes"]]
        if check.get("not_verified"):
            lines.append("  [没有复验到] 合并改过这些文档，编辑器却不列出、打不开，网表和 DRC 都读不到：")
            lines += [f"      - {'PCB' if d['type'] == 'PCB' else '图页'}「{d['title']}」（{d['file']}）" for d in check["not_verified"]]
        if others := [d["file"] for d in report["drawings"] if d["id"] is None]:
            lines.append(f"  新增违例的图：{'、'.join(others)}")
        lines += [f"  注意：{r}" for r in check["retries"]]
    if report["resolved"]:
        lines.append(f"\n按裁决文件处理 {len(report['resolved'])} 处：")
        for n, item in enumerate(report["resolved"], 1):
            lines.append(f"  {n}. {say(item['what'])}：{say(TAKES.get((item['kind'], item['take'])) or TAKES[item['take']])}（{item['id']}）")
            lines.append(f"     {say(item['detail'])}" + "".join(f"；{say(side)} {_value(item[side])}" for side in ("base", "ours", "theirs") if side in item))
            if item["dropped"]:
                lines.append(f"     放弃了：{say('、'.join(item['dropped'][:8]))}" + (f" 等 {len(item['dropped'])} 处" if len(item["dropped"]) > 8 else ""))
    if report["renames"]:
        lines.append("\n自动改过的编号：")
        lines += [say(f"  {item['kind']}：theirs 的 {item['designator']} 由 {item['from']} 改为 {item['to']}（{'、'.join(item['places'])}）") for item in report["renames"]]
    if report["confirm"]:
        lines.append(f"\n需要确认 {len(report['confirm'])} 处（没有拦下；加 --strict 时按冲突处理）：")
        for n, item in enumerate(report["confirm"], 1):
            lines.append(f"  {n}. {say(item['detail'])}")
            if item["pins"]:
                lines.append(f"     相连的引脚：{'、'.join(item['pins'][:12])}" + (f" 等 {len(item['pins'])} 个" if len(item["pins"]) > 12 else ""))
            elif item["places"]:
                lines.append("     位置：" + "；".join(f"{say(p['side'])} 的 {p['what']}（{p['file']}）" for p in item["places"][:6])
                             + (f" 等 {len(item['places'])} 处" if len(item["places"]) > 6 else "") + "。相连的引脚要复验后才知道")
            lines.append(f"     标识：{item['id']}，确认过就在裁决文件里写 accept")
    if report["notes"]:
        lines += ["", *(f"提示：{say(n)}" for n in report["notes"])]
    lines += _statistics(report)
    lines.append(f"\n{report['status']}")
    if report["next_command"]:
        lines += ["", *_next_step(report)]
    return "\n".join(lines).lstrip("\n")


def _statistics(report: dict) -> list[str]:
    lines = []
    for rel, n in report["changes"].items():
        detail = "，".join(f"{k} {v}" for k, v in n.items() if v)
        lines.append(f"  {rel}：{detail or '无记录级改动'}")
    if lines:
        lines[:0] = ["", "改动的记录数（both 为两边都改过）："]
    if report["normalized"]:
        lines.append("客户端规范化（客户端保存时的改写，不是用户改动，按普通改动合并）：")
        for rel, n in report["normalized"].items():
            lines.append(f"  {rel}：" + "，".join(f"{k} {v} 处" for k, v in n.items()))
    for rel, what in report["swept"].items():
        lines.append(f"合并后没人再用、已清理（{rel}）：" + "、".join(what[:10]) + (f" 等 {len(what)} 个" if len(what) > 10 else ""))
    return lines


def _next_step(report: dict) -> list[str]:
    stuck = sum(not c["choices"] for c in report["conflicts"])
    file = report["inputs"].get("resolve_template")
    if file:
        lines = [f"下一步：打开 {file}，每处冲突一行，把空着的值填成上面「可裁决为」里的一种；留空的等于还没有决定。填好后运行："]
    else:
        lines = ["下一步：先写出一份待填的裁决文件，运行："]
    return [*lines, f"  {report['next_command']}", *([f"另有 {stuck} 处不能靠裁决解决，要改其中一份输入。"] if stuck else [])]
