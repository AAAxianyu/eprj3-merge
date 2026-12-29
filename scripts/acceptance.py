#!/usr/bin/env python3
"""一键验收：照 docs/acceptance.md 逐条检查，打印一张表。

    python3 scripts/fetch_projects.py --history     先拉取公开工程和提交历史，约 340 MB
    python3 scripts/acceptance.py                   离线档，不需要客户端，几分钟
    python3 scripts/acceptance.py --full            完整档，再加上要客户端的，第一次要一个多小时
    python3 scripts/acceptance.py --only G3         只查这个目标，可以重复
    python3 scripts/acceptance.py --save            另外把结果存进 docs/acceptance/，去掉本机信息

退出码：0 这一档全部通过；1 有没过的；2 参数有误；4 没有没过的，但有没跑成的（没有客户端、没有拉取公开工程）。
每一条都由脚本当场跑出来，只有 G8.2 是核对仓库里已有的实测记录：重跑一次要用掉两个宿主的账号额度。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "examples"), str(ROOT / "trials")]
import cases                                            # noqa: E402
from eprj3_merge import __version__, eda                # noqa: E402
from eprj3_merge.output import fix_console              # noqa: E402

PASS, FAIL, NOT_RUN, CLIENT_ONLY = "通过", "没过", "没跑成", "要客户端"
NOT_HERE = "不适用"                     # 只在别的系统上有意义的测试，在这个系统上跳过
ELSEWHERE = "这个系统上不适用："        # 这类测试跳过时理由的开头，和 tests/support.py 里的一样
WATCH = "EPRJ3_ACCEPTANCE_SESSIONS"     # 设了就在每个测试之后查这个目录下有没有留下本工具的无界面会话
SAVED = ROOT / "docs" / "acceptance"
TRIALS = ROOT / "trials" / "results"
GOALS = {
    "G1": "解析并逐字节写回，不少于 3 个公开工程（10%）", "G2": "记录级三方合并，原理图和 PCB（20%）",
    "G3": "冲突识别不少于 8 类，语义冲突不少于 5 类，JSON 报告和裁决文件（15%）", "G4": "经官方 CLI 复验，不通过不写出（20%）",
    "G5": "PCB 空间冲突定位到坐标和来源（10%）", "G6": "Git 集成，一条命令合并两个分支上的工程（5%）", "G7": "真实提交历史重放，不少于 3 个公开工程，附复现脚本（10%）",
    "G8": "MCP 和 Skill，Claude Code 与 Codex 用同一版本、同一组用例实测（5%）", "G9": "并行工作流：认领范围和越界检查（5%）",
    "T": "测试案例", "S": "全部自动化测试",
}
# 九类冲突各有哪些用例，编号和 docs/semantic-conflicts.md 相同；前五类是 git merge 会静默合错的
CLASSES = {
    1: ("位号相撞", ("same-designator", "same-designator-pcb", "same-page-pcb")),
    2: ("同一引脚接到不同网络", ("pin-moved", "pin-two-nets", "pin-two-wires")),
    3: ("改名或删除与另一边新增的连接相撞", ("renamed-label", "renamed-net", "removed-label", "deleted-pad", "dropped-rule")),
    4: ("网络拆分与新增连接相撞", ("split-net",)),
    5: ("两个网络被并成同名", ("joined-nets", "joined-nets-pcb")),
    6: ("同字段冲突", ("same-field", "moved-rotated", "moved-flipped", "same-id")),
    7: ("一边删一边改", ("delete-modify",)),
    8: ("空间冲突", ("crossing", "too-close", "stacked-parts", "swapped-footprint", "pour-edge")),
    9: ("设计规则对不上", ("rule-crossed", "two-defaults")),
}


# ---------- 各种来源，用到才跑，每种只跑一次 ----------

class Recorder(unittest.TestResult):
    """记下每个测试的结果和用时。子测试算在所属的测试上，有一个没过就是没过。"""

    def __init__(self, watch: str | None = None):
        super().__init__()
        self.tests: dict[str, dict] = {}
        self.watch = watch

    def startTest(self, test):
        super().startTest(test)
        self.start = time.monotonic()
        print(f"  {test.id()}", file=sys.stderr, flush=True)

    def stopTest(self, test):
        super().stopTest(test)
        if self.watch:
            found, left = eda.sweep(under=self.watch)
            if found:
                self.note(test, FAIL, left_open(len(found), left))
        self.tests.setdefault(test.id(), {"state": NOT_RUN, "why": ""})["seconds"] = round(time.monotonic() - self.start, 1)

    def note(self, test, state, why=""):
        name = getattr(test, "test_case", test).id()
        old = self.tests.setdefault(name, {"state": state, "why": why})
        rank = (NOT_HERE, PASS, NOT_RUN, FAIL)
        if rank.index(state) > rank.index(old["state"]):
            old |= {"state": state, "why": why}

    def addSuccess(self, test):
        super().addSuccess(test)
        self.note(test, PASS)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.note(test, NOT_HERE if reason.startswith(ELSEWHERE) else NOT_RUN, reason)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.note(test, FAIL, self.failures[-1][1])

    def addError(self, test, err):
        super().addError(test, err)
        self.note(test, FAIL, self.errors[-1][1])

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self.note(test, FAIL, f"{subtest.id()}\n{self._exc_info_to_string(err, test)}")


def run_suite(folder: str, wanted: list[str], out: str) -> int:
    """在单独的进程里跑一个目录下的测试；wanted 非空时只跑名字以其中之一开头的。"""
    def flat(suite):
        for item in suite:
            yield from flat(item) if isinstance(item, unittest.TestSuite) else (item,)

    found = [t for t in flat(unittest.defaultTestLoader.discover(folder)) if not wanted or matches(t.id(), wanted)]
    recorder = Recorder(os.environ.get(WATCH))
    unittest.TestSuite(found).run(recorder)
    Path(out).write_text(json.dumps(recorder.tests, ensure_ascii=False), encoding="utf-8", newline="\n")
    return 0


def goal(row: str) -> str:
    return re.match(r"G\d|T|S", row)[0]


def matches(name: str, wanted) -> bool:
    return any(name == w or name.startswith(w + ".") for w in wanted)


def left_open(found: int, left: list[str] | None) -> str:
    return f"用完还开着本工具的 {found} 个无界面会话，" + (f"关不掉的：{'、'.join(left)}" if left else "已经替它关掉")


def child_encoding() -> str:
    """这边标准错误的编码，子进程照它写。main 开头的 fix_console 已经保证它写得出中文。"""
    return getattr(sys.stderr, "encoding", None) or "utf-8"


class Run:
    """一次验收：保存各来源的结果，表里的每一行从这里取。"""

    def __init__(self, full: bool, only: list[str]):
        self.full, self.tests, self.cases = full, {}, {}
        # 要客户端的各次运行跑完以后，客户端里还开着的本工具会话：名字 -> (找到的, 关完还开着的)；正在判的这一行用到了哪几次
        self.left: dict[str, tuple[list[str], list[str] | None]] = {}
        self.touched: set[str] = set()
        self.rows = [r for r in ROWS if not only or any(r.id == o or r.id.startswith(o + ".") or goal(r.id) == o for o in only)]
        self.tmp = tempfile.TemporaryDirectory(prefix="acceptance-")
        self.root = Path(self.tmp.name)

    def python(self, *args: str, timeout: float | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        """子进程的标准错误直接写进这边的标准错误（窗口或者重定向到的文件），所以和这边用同一个编码，免得一处混着两种编码；
        标准输出由这边读，按同一个编码解。"""
        encoding = child_encoding()
        env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": f"{encoding}:backslashreplace", **(env or {})}
        return subprocess.run([sys.executable, *args], cwd=ROOT, env=env, stdout=subprocess.PIPE, encoding=encoding, errors="replace",
                              timeout=timeout)

    def watched(self, name: str, *args: str) -> subprocess.CompletedProcess:
        """要客户端的一次运行。它的临时文件（工程副本、编辑器测试的目录）都放进这次验收里单独的一个目录，
        跑完按这个目录找客户端里还开着的本工具无界面会话，有就替它关掉，记在 name 名下：用到这次运行的各行都算没过。"""
        folder = tempfile.mkdtemp(prefix="t", dir=self.root)
        env = {**dict.fromkeys(("TMPDIR", "TEMP", "TMP", WATCH), folder), eda.SCRATCH_VARIABLE: ""}
        try:
            return self.python(*args, env=env)
        finally:
            self.left[name] = eda.sweep(under=folder)

    def sessions_left(self, state: str, seen: str) -> tuple[str, str]:
        """这一行用到的、要客户端的各次运行，跑完都不能在客户端里留下本工具开的无界面会话。"""
        mine = {n: self.left[n] for n in sorted(self.touched) if n in self.left}
        leaked = {n: (found, left) for n, (found, left) in mine.items() if found}
        if leaked:
            stuck = [sid for _, left in leaked.values() for sid in left or ()]
            return FAIL, seen + f"；{'、'.join(leaked)}" + left_open(sum(len(f) for f, _ in leaked.values()), stuck)
        unknown = [n for n, (_, left) in mine.items() if left is None]
        if unknown and state == PASS:
            return NOT_RUN, seen + f"；{'、'.join(unknown)}跑完没能列出客户端里的会话，没有核对有没有留下"
        return state, seen

    def suite(self, folder: str) -> dict[str, dict]:
        if folder not in self.tests:
            every = any(w.folder == folder and not w.names for w in self.wanted)
            names = [] if every else [n for w in self.wanted if w.folder == folder for n in w.names]
            out = self.root / f"{Path(folder).name}.json"
            if folder == "tests/editor":
                self.watched("编辑器测试", __file__, "--suite", folder, str(out), *names)
            else:
                self.python(__file__, "--suite", folder, str(out), *names)
            self.tests[folder] = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
        if folder == "tests/editor":
            self.touched.add("编辑器测试")
        return self.tests[folder]

    @property
    def wanted(self) -> list[Tests]:
        return [r.check for r in self.rows if isinstance(r.check, Tests) and (self.full or not r.client)]

    def case(self, name: str, verify: bool) -> dict:
        """从命令行合并一个用例，返回报告，外加有没有写出。"""
        if verify:
            self.touched.add(f"{name}（复验）")
        if (name, verify) not in self.cases:
            folder = self.root / f"{name}-{'verify' if verify else 'offline'}"
            self.python("examples/cases.py", name, str(folder))
            sides = [a for s in ("base", "ours", "theirs", "out") for a in (f"--{s}", str(folder / s))]
            merge = ["-m", "eprj3_merge", "merge", *sides, "--json", str(folder / "report.json")]
            done = self.watched(f"{name}（复验）", *merge) if verify else self.python(*merge, "--no-verify")
            report = folder / "report.json"
            self.cases[name, verify] = {**(json.loads(report.read_text(encoding="utf-8")) if report.exists() else {"status": "没有报告", "conflicts": [], "verification": None}),
                                        "exit_code": done.returncode, "written": (folder / "out").exists()}
        return self.cases[name, verify]

    @cached_property
    def client(self) -> dict:
        """doctor 的报告：带客户端的各行都以它可用为前提。"""
        out = self.root / "doctor.json"
        self.watched("体检", "-m", "eprj3_merge", "doctor", "--json", str(out))
        return json.loads(out.read_text(encoding="utf-8"))

    def replay(self, verify: bool) -> tuple[int, list[dict]]:
        key = "verify" if verify else "offline"
        if verify:
            self.touched.add("重放（复验）")
        if not hasattr(self, key):
            out = self.root / f"replay-{key}.json"
            replay = ["scripts/replay.py", "--json", str(out)]
            done = self.watched("重放（复验）", *replay, "--verify") if verify else self.python(*replay)
            setattr(self, key, (done.returncode, json.loads(out.read_text(encoding="utf-8")) if out.exists() else []))
        return getattr(self, key)


# ---------- 每一行怎么判 ----------

@dataclass(frozen=True)
class Tests:
    """这些测试都要跑到并通过；跳过的算没跑成。只在别的系统上有意义、在这里跳过的不算，写明个数；
    一项都没有在这里跑的，仍算没跑成。不写名字就是整个目录。"""
    names: tuple[str, ...] = ()
    folder: str = "tests"

    def __call__(self, run: Run) -> tuple[str, str]:
        found = {n: t for n, t in run.suite(self.folder).items() if not self.names or matches(n, self.names)}
        count = Counter(t["state"] for t in found.values())
        lost = [w for w in self.names if not any(matches(n, [w]) for n in found)]
        said = f"{len(found)} 项测试，通过 {count[PASS]}" + (f"，这个系统上不适用 {count[NOT_HERE]}" if count[NOT_HERE] else "")
        if count[FAIL]:
            return FAIL, said + "，没过：" + "、".join(n for n, t in found.items() if t["state"] == FAIL)
        if count[NOT_RUN] or lost or len(found) == count[NOT_HERE]:
            why = sorted({t["why"] for t in found.values() if t["state"] == NOT_RUN}) + [f"没有找到 {w}" for w in lost]
            why += ["这个系统上一项都不适用"] if found and len(found) == count[NOT_HERE] else []
            return NOT_RUN, said + f"，没跑成 {count[NOT_RUN]}：" + "；".join(why)[:300]
        return PASS, said


def tests(*names: str) -> Tests:
    return Tests(names)


def editor(*names: str) -> Tests:
    return Tests(names, "tests/editor")


LISTING = ROOT / "tests" / "projects.json"
PROJECTS = ROOT / "third_party" / "projects"


def roundtrip(run: Run) -> tuple[str, str]:
    """拉取到的工程每个文件都逐字节相同、而且不少于 3 个才通过。上游删了仓库、没拉到的列出名字，不算不一致。"""
    listed = json.loads(LISTING.read_text(encoding="utf-8"))
    files = records = bad = done = 0
    missing, wrong = [], []
    for item in listed:
        folder = PROJECTS / item["name"] / item["path"]
        if not folder.is_dir():
            missing.append(item["name"])
            continue
        said = run.python("-m", "eprj3_merge", "roundtrip", str(folder))
        numbers = re.search(r"(\d+) 个文件、(\d+) 条记录，不一致 (\d+) 个", said.stdout)
        f, r, b = map(int, numbers.groups()) if numbers else (0, 0, 1)
        b += said.returncode != 0 and not b
        files, records, bad, done = files + f, records + r, bad + b, done + 1
        wrong += [item["name"]] * bool(b)
    said = f"{done} 个工程，{files} 个文件、{records} 条记录，不一致 {bad} 个文件" + (f"（{'、'.join(wrong)}）" if wrong else "")
    if missing:
        said += f"；没拉到 {len(missing)} 个：{'、'.join(missing[:5])}" + (" 等" if len(missing) > 5 else "")
    if bad:
        return FAIL, said
    return (PASS, said) if done >= 3 else (NOT_RUN, said + "；先运行 scripts/fetch_projects.py")


def redone(what: str, retries) -> str:
    """客户端没有响应或崩溃、自动重做过一次的有几个。重做不算没过，但要写出来。"""
    n = sum(map(bool, retries))
    return f"；客户端没有响应或崩溃，重做过一次的有 {n} {what}" if n else ""


def outcomes(expect: str, verify: bool) -> Callable[[Run], tuple[str, str]]:
    """expect 是用例表里写的结局。merged：写出；conflict：退出码 1，报告列出冲突；rejected：不复验能合并，复验不通过，退出码 3。
    后两种都不写出。复验时也可能给出一条可以裁决的冲突（net-split），所以 rejected 不看有没有冲突，看是不是靠复验才发现。"""
    code = {"merged": 0, "conflict": 1, "rejected": 3}[expect]

    def check(run: Run) -> tuple[str, str]:
        names = [n for n, c in cases.CASES.items() if c.expect == expect]
        with ThreadPoolExecutor(1 if verify else 4) as pool:
            reports = dict(zip(names, pool.map(lambda n: run.case(n, verify), names)))
        wrong = [f"{n}（退出码 {r['exit_code']}，{r['status']}）" for n, r in reports.items()
                 if r["exit_code"] != code or r["written"] != (code == 0) or (verify and not r["verification"])
                 or (expect != "rejected" and (expect == "conflict") != bool(r["conflicts"]))]
        if expect == "rejected":
            early = {n: run.case(n, False) for n in names}
            wrong += [f"{n}（不复验时退出码 {r['exit_code']}，{r['status']}）" for n, r in early.items() if r["exit_code"] or r["conflicts"]]
        kinds = [title for title, members in CLASSES.values() if set(members) & set(names)]
        said = f"{len(names)} 个用例，符合 {len(names) - len(wrong)}" + (f"；分属 {len(kinds)} 类冲突" if code else "")
        said += redone("个", [(r["verification"] or {}).get("retries") for r in reports.values()])
        if expect == "conflict" and len(kinds) < 8:
            wrong.append("不到 8 类")
        if any(r["exit_code"] == 4 for r in reports.values()):
            return NOT_RUN, said + "：" + "、".join(wrong)[:300]
        return (FAIL, said + "，不符：" + "、".join(wrong)[:300]) if wrong else (PASS, said)
    return check


def scenario(name: str, code: int, *words: str, verify: bool = False) -> Callable[[Run], tuple[str, str]]:
    """立项文字里的一个测试案例：退出码、有没有写出、报告里有没有写明这些。"""
    def check(run: Run) -> tuple[str, str]:
        report = run.case(name, verify)
        text = json.dumps(report["conflicts"], ensure_ascii=False)
        good = report["exit_code"] == code and report["written"] == (code == 0) and all(w in text for w in words)
        said = f"退出码 {report['exit_code']}，{'写出' if report['written'] else '没有写出'}"
        if report["conflicts"]:
            first = report["conflicts"][0]
            values = "（" + " / ".join(str(first[k]) for k in ("base", "ours", "theirs")) + "）" if first["kind"] == "field" else ""
            said += f"；{first['what']}：{first['detail']}{values}"
        elif report["verification"]:
            said += "；" + "；".join(f"{c['name']}：{c['summary']}" for c in report["verification"]["checks"])
        return (PASS if good else NOT_RUN if report["exit_code"] == 4 else FAIL), said
    return check


def located(run: Run) -> tuple[str, str]:
    """走线相交、器件叠放的冲突，JSON 里要有层、坐标，以及两个对象各来自哪一边。"""
    said = []
    for name in ("crossing", "stacked-parts"):
        found = [c for c in run.case(name, False)["conflicts"] if {"x", "y"} <= {**c, **(c.get("places") or [{}])[0]}.keys()]
        if not found or not all(w in found[0]["detail"] for w in ("ours", "theirs")):
            return FAIL, f"{name} 的报告里没有坐标或来源"
        said.append(f"{found[0]['what']}：{found[0]['detail']}")
    return PASS, "；".join(said)


def replayed(verify: bool) -> Callable[[Run], tuple[str, str]]:
    """跑完三个工程的每一步，没有冲突剩下，和真实提交不同的地方、复验不通过的步骤都归得出原因。通过几步是测出来的数，不设门槛。"""
    def check(run: Run) -> tuple[str, str]:
        code, rows = run.replay(verify)
        if not rows:
            return NOT_RUN, "没有提交历史，先运行 scripts/fetch_projects.py --history" if code == 2 else f"没有跑完，退出码 {code}"
        done = [r for r in rows if r["status"] != "不适用"]
        said = f"{len({r['project'] for r in rows})} 个工程、{len({(r['project'], r['after']) for r in rows})} 次提交"
        for mode in dict.fromkeys(r["mode"] for r in done):
            mine = [r for r in done if r["mode"] == mode]
            changed, equal = (sum(r[k] for r in mine) for k in ("changed_records", "equal_records"))
            said += f"；{mode} {len(mine)} 步，记录一致 {equal / changed:.2%}"
            if verify:
                said += f"，编辑器所见相同 {sum(r.get('editor_differences') == [] for r in mine)}，复验通过 {sum(bool(r.get('verified')) for r in mine)}"
        if verify:
            from replay import footprints_said
            said += "；" + footprints_said(done) + redone("步", [r.get("retries") for r in done])
        unknown = [f"{r['after']} {r['mode']}" for r in done
                   if r["status"] == "冲突" or "待查" in json.dumps([r.get("different_because"), r.get("reasons")], ensure_ascii=False)]
        said += f"；归因后待查 {len(unknown)} 步"
        cut = [f"{r['after']} {r['mode']}" for r in done if verify and r.get("verified") is None]
        if unknown:
            return FAIL, said + "。有冲突或没有归类的：" + "、".join(unknown)
        if cut:
            return NOT_RUN, said + "。复验中断的：" + "、".join(cut)
        return (PASS if len({r["project"] for r in rows}) >= 3 else FAIL), said
    return check


def claimed(run: Run) -> tuple[str, str]:
    said = run.python("scripts/replay.py", "--claims")
    if said.returncode:
        return NOT_RUN, "没有提交历史，先运行 scripts/fetch_projects.py --history"
    line = said.stdout.strip().splitlines()[-1]
    return (PASS if line.endswith("待查 0") else FAIL), line


def drc(run: Run) -> tuple[str, str]:
    run.touched.add("DRC 对照")
    said = run.watched("DRC 对照", "scripts/compare_drc.py")
    rows = [[c.strip() for c in line.split("|")[1:-1]] for line in said.stdout.splitlines() if line.startswith("|") and "---" not in line][1:]
    total = [sum(int(r[n]) for r in rows) for n in (2, 3, 4)]
    text = f"{len(rows)} 块板子，离线报出 {total[0]} 对，原生 DRC 报出 {total[1]} 对，两者都有 {total[2]} 对"
    return {0: PASS, 1: FAIL if rows else NOT_RUN}.get(said.returncode, NOT_RUN), text


def trial_folder() -> Path:
    """最新的一组实测：results 下按工具版本命名的子目录里版本最高的那个；没有就是 results 本身（最早的那一组）。"""
    named = [d for d in TRIALS.iterdir() if d.is_dir() and re.fullmatch(r"\d+(\.\d+)+", d.name)] if TRIALS.is_dir() else []
    return max(named, key=lambda d: tuple(map(int, d.name.split(".")))) if named else TRIALS


def attempt(file: Path) -> tuple[str, int]:
    """同一个用例重跑过的，目录名后面带「-第 N 次」；按次序排，后一次排在后面。"""
    found = re.search(r"-第(\d+)次$", file.parent.name)
    return (file.parent.name[:found.start()], int(found.group(1))) if found else (file.parent.name, 1)


def trials(run: Run) -> tuple[str, str]:
    """核对两个宿主的实测记录：最新一组里同一组 7 个用例都有日志和判定，调用的是同一个工具版本。没过的照实列出，不影响这一条。
    编号后面带字母的用例（例如 6r）另外列出，不拿来替换 1 到 7 的结果。同一个用例重跑过的（只有客户端、网络或账号中断才重跑），按最后一次算，并写明。"""
    folder = trial_folder()
    versions, said, lost, scores, again, redone, why = set(), [], [], [], [], [], []
    for host, title in (("claude", "Claude Code"), ("codex", "Codex")):
        best, tries = {}, {}
        for file in sorted(folder.glob(f"{host}-case*/record.json"), key=attempt):
            record = json.loads(file.read_text(encoding="utf-8"))
            if record["calls"] and (file.parent / "host.jsonl").exists():       # 刚启动就中断、没有调用过工具的不算
                used = set(re.findall(r'"tool_version\W+([\d.]+)', json.dumps(record["calls"], ensure_ascii=False).replace("\\", "")))
                if record["case"] in range(1, 8):
                    best[record["case"]] = record
                    tries.setdefault(record["case"], []).append(file.parent)
                    versions |= used
                else:
                    again.append(f"{title} 用例 {record['case']}（{'、'.join(sorted(used))}）{'过' if record['passed'] else '没过'}")
        for n, runs in sorted(tries.items()):
            if len(runs) > 1:      # 前几次为什么没做成，写在那次目录的 说明.md 标题里（「# 这一次没过的原因：……」）
                notes = [(r / "说明.md").read_text(encoding="utf-8").partition("\n")[0] if (r / "说明.md").exists() else "" for r in runs[:-1]]
                reasons = sorted({re.sub(r"^#.*?原因：", "", line).strip().rstrip("。") or "没有写明的原因" for line in notes})
                first = "第一次" if len(runs) == 2 else f"前 {len(runs) - 1} 次"
                why.append(f"{title} 用例 {n} {first}因{'、'.join(reasons)}没做成，按跑前写定的规矩重跑")
                redone.append(f"{title} 用例 {n} 跑了 {len(runs)} 次，按最后一次算，前面的说明见 {'、'.join(r.name + '/说明.md' for r in runs[:-1])}")
        lost += [f"{title} 用例 {n}" for n in range(1, 8) if n not in best]
        failed = [f"{n}{'' if best[n]['host_exit_code'] == 0 else '（中途停掉）'}" for n in range(1, 8) if n in best and not best[n]["passed"]]
        scores.append(f"{7 - len(failed)}/7")
        said.append(f"{title} 7 个用例过 {7 - len(failed)}" + (f"，没过的是用例 {'、'.join(failed)}" if failed else ""))
    where = "" if folder == TRIALS else f"（记录在 trials/results/{folder.name}）"
    text = ("；".join(said) + f"；工具版本 {'、'.join(sorted(versions))}（现在是 {__version__}）{where}" + (f"。{'；'.join(redone)}" if redone else "")
            + (f"。{'单独重跑的' if folder == TRIALS else '同一组里另外跑的'}：{'、'.join(again)}" if again else ""))
    if lost:
        return FAIL, "没有记录：" + "、".join(lost)
    done = f"已实测，各 {scores[0]}" if len(set(scores)) == 1 else f"已实测，Claude Code {scores[0]}、Codex {scores[1]}"
    done += f"（{'；'.join(why)}）" if why else ""      # 重跑过的紧跟在几比几后面写明，不能只写几比几
    return (PASS if len(versions) == 1 else FAIL), f"{done}。{text}"


@dataclass(frozen=True)
class Row:
    id: str
    what: str                                   # 怎样算达到
    check: Callable[[Run], tuple[str, str]]
    client: bool = False


ROWS = [
    Row("G1.1", "拉取到的公开工程读入再写出，每个文件逐字节相同，不少于 3 个；没拉到的列出名字", roundtrip),
    Row("G1.2", "解析和写回的测试通过，含换行、转义、坏行、重复记录", tests("test_records", "test_project")),
    Row("G2.1", "三方合并的规则测试通过，同样的输入得到逐字节相同的输出", tests("test_merge", "test_cases.Offline", "test_cases.NewPages", "test_history.Reproducible")),
    Row("G2.2", "49 次真实提交，只有一边改、两边改得一样时，合并结果逐字节等于那次提交",
        tests("test_history.History.test_a_change_on_one_side_or_on_both_gives_exactly_that_commit")),
    Row("G2.3", "应当合并的用例全部写出", outcomes("merged", False)),
    Row("G2.4", "应当合并的用例全部通过编辑器复验并写出", outcomes("merged", True), True),
    Row("G3.1", "合并阶段能发现的冲突：退出码 1，报告列出冲突，不写出，不少于 8 类", outcomes("conflict", False)),
    Row("G3.2", "要靠复验发现的冲突：退出码 3，不写出", outcomes("rejected", True), True),
    Row("G3.3", "同样的改动交给 git merge，五类语义冲突都有用例合并成功、没有提示", tests("test_cases.PlainGit")),
    Row("G3.4", "JSON 报告、冲突标识和裁决文件的测试通过", tests("test_resolve", "test_cases.CommandLine", "test_cases.SemanticConflicts")),
    Row("G4.1", "没有客户端、客户端中断时退出码 4，不写出；比较器自己的测试通过", tests("test_cases.CommandLine.test_missing_client_exits_4_without_output", "test_cases.CrashedSession", "test_netcompare")),
    Row("G4.2", "编辑器测试：案例工程本身没有格式、改写和 DRC 问题；跳过合并阶段的检查，复验单独也拦得住；合起来才有的封装不一致拦得住",
        editor("test_editor.Editor.test_sample_project_is_clean", "test_editor.Editor.test_second_line_catches_a_renamed_net_on_its_own",
               "test_editor.Editor.test_second_line_catches_joined_nets_on_its_own", "test_editor.Editor.test_decided_conflicts_are_still_verified",
               "test_editor.Editor.test_footprints_apart_after_the_merge", "test_editor.Editor.test_a_cleared_footprint_is_pointed_out"), True),
    Row("G5.1", "走线相交、器件叠放：报告写明坐标和两边的来源", located),
    Row("G5.2", "几何计算和器件叠放的测试通过", tests("test_space", "test_placement")),
    Row("G5.3", "交点和形状与编辑器一致；间距不足的由 DRC 发现，写明来源",
        editor("test_editor.Editor.test_crossing_point_agrees_with_the_editor", "test_editor.Editor.test_crossing_shapes_agree_with_the_editor",
               "test_editor.Editor.test_tracks_too_close_are_traced_to_both_sides"), True),
    Row("G5.4", "公开工程的板子上随机造出的碰撞，离线检查和原生 DRC 逐对相同", drc, True),
    Row("G6.1", "一条命令合并两个分支并生成合并提交；有冲突时仓库不动", tests("test_git")),
    Row("G6.2", "同上，带编辑器复验", editor("test_editor.InGit"), True),
    Row("G7.1", "3 个公开工程的 49 次提交拆成两半再合并，没有剩下的冲突，不同之处都有原因", replayed(False)),
    Row("G7.2", "同上，合并结果用编辑器复验，不通过的每一步都归得出原因", replayed(True), True),
    Row("G8.1", "MCP 服务和 Skill 的测试通过", tests("test_mcp", "test_skill")),
    Row("G8.2", "两个宿主用同一工具版本各跑同一组 7 个用例，日志和判定在仓库里，没过的照实列出", trials),
    Row("G8.3", "Skill 里的脚本照抄出来能在编辑器里改动、保存、合并；取消调用会关掉会话",
        editor("test_editor.Editor.test_scripts_in_the_skill_work_and_merge", "test_editor.Editor.test_cancelled_call_closes_its_sessions"), True),
    Row("G9.1", "认领范围和越界检查的测试通过", tests("test_claims")),
    Row("G9.2", "真实提交按位置拆成两半，报出的越界都归得出原因", claimed),
    Row("G9.3", "编辑器里改了又改回原值，不报越界", editor("test_editor.Editor.test_a_value_changed_back_in_the_editor_is_no_trespass"), True),
    Row("T1.1", "正常：甲改两个阻值，乙调三段走线，自动合并", scenario("separate", 0)),
    Row("T1.2", "同上，复验通过", scenario("separate", 0, verify=True), True),
    Row("T2.1", "条件变化：两边各加一组走线和过孔，自动合并", scenario("both-add", 0)),
    Row("T2.2", "同上，复验通过", scenario("both-add", 0, verify=True), True),
    Row("T3", "异常一：同一电阻改成两个阻值，报冲突，不写出", scenario("same-field", 1, "R3", "10k", "4.7k")),
    Row("T4", "异常二：网络改名，另一边接到旧名字，报冲突并指出新名字", scenario("renamed-label", 1, "MID", "SENSE")),
    Row("T5", "异常三：两段不同网络的走线交叉，报冲突并指出交点和来源", scenario("crossing", 1, "交点", "ours", "theirs")),
    Row("S1", "全部离线测试", Tests()),
    Row("S2", "全部编辑器测试", Tests((), "tests/editor"), True),
]


# ---------- 汇总 ----------

def judge(run: Run, say=lambda text: None) -> list[dict]:
    out = []
    for row in run.rows:
        start = time.monotonic()
        say(f"{row.id} {row.what}")
        run.touched = {"体检"}
        if row.client and not run.full:
            state, seen = CLIENT_ONLY, "离线档不跑"
        elif row.client and run.client["exit_code"]:
            state, seen = run.sessions_left(NOT_RUN, run.client["status"])
        else:
            state, seen = row.check(run)
            if row.client:
                state, seen = run.sessions_left(state, seen)
        out.append({"id": row.id, "what": row.what, "state": state, "seen": seen, "seconds": round(time.monotonic() - start, 1)})
        say(f"  {state}：{seen}")
    return out


def exit_code(rows: list[dict]) -> int:
    states = {r["state"] for r in rows}
    return 1 if FAIL in states else 4 if NOT_RUN in states else 0


def as_table(rows: list[dict]) -> str:
    """G8.2 的判据是「实测过、照实列出」，不是「都过了」，所以结果一格写几比几，免得和没过的用例放在一起看着矛盾。"""
    lines = ["| 编号 | 怎样算达到 | 结果 | 看到的 |", "|---|---|---|---|"]
    tried = next((r["seen"].partition("。") for r in rows if r["id"] == "G8.2" and r["state"] == PASS), None)
    for name, title in GOALS.items():
        mine = [r for r in rows if goal(r["id"]) == name]
        states = [r["state"] for r in mine]
        whole = next((s for s in (FAIL, NOT_RUN) if s in states), "离线部分通过" if CLIENT_ONLY in states else "全部通过")
        if name == "G8" and tried and whole != FAIL and whole != NOT_RUN:
            whole = tried[0] + ("；其余通过" if len(mine) > 1 else "") + ("（离线部分）" if CLIENT_ONLY in states else "")
        lines += [f"| **{name if name[0] == 'G' else ''}** | **{title}** | **{whole}** | |".replace("****", "")] if mine else []
        for r in mine:
            state, seen = (tried[0], tried[2]) if tried and r["id"] == "G8.2" else (r["state"], r["seen"])
            lines.append(f"| {r['id']} | {r['what']} | {state} | {seen.replace('|', '/').replace(chr(10), ' ')} |")
    return "\n".join(lines)


def about(run: Run) -> dict:
    git = lambda *a: subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, encoding="utf-8").stdout.strip()
    return {"tier": "完整档" if run.full else "离线档", "date": time.strftime("%Y-%m-%d"), "commit": git("rev-parse", "--short=12", "HEAD"),
            "uncommitted_changes": bool(git("status", "--porcelain", "--", ":!docs/acceptance")), "tool_version": __version__,
            "python": platform.python_version(), "system": f"{platform.system()} {platform.machine()}",
            "client": next((c["found"] for c in run.client["checks"] if c["name"] == "客户端版本"), None) if run.full else None}


def save(run: Run, rows: list[dict], folder: Path) -> list[Path]:
    """存一份给人看的表和一份逐项明细。本机路径、用户名换成占位；换完还有残留就不写。"""
    from publish import cleaner
    _, clean, _ = cleaner(run.root)
    head = about(run)
    detail = {**head, "exit_code": exit_code(rows), "rows": rows, "tests": run.tests,
              # 要客户端的运行跑完以后核对过几次客户端里的会话；留下了会话、或者没能核对的列出来
              "sessions_checked": len(run.left), "sessions_left": {n: {"found": f, "still_open": l} for n, (f, l) in run.left.items() if f or l is None},
              "cases": {f"{name}{'（复验）' if v else ''}": {"exit_code": r["exit_code"], "written": r["written"], "status": r["status"],
                        "conflicts": [{k: c.get(k) for k in ("id", "kind", "where", "what", "detail")} for c in r["conflicts"]],
                        "checks": [{k: c[k] for k in ("name", "ok", "summary", "problems")} for c in (r["verification"] or {}).get("checks", [])],
                        "retries": (r["verification"] or {}).get("retries", [])}
                        for (name, v), r in run.cases.items()},
              # 重放里重做过的步，写明是哪一步、因为什么；复验结果取自缓存的步没有重新读，不会出现在这里
              "replay_retries": [{k: r[k] for k in ("project", "before", "after", "mode", "retries")}
                                 for r in getattr(run, "verify", (0, []))[1] if r.get("retries")]}
    dirty = "，有未提交的改动" if head["uncommitted_changes"] else ""
    left = detail["sessions_left"]
    sessions = (f"\n- 会话核对：要客户端的 {len(run.left)} 次运行，每次跑完都核对了客户端里本工具开的无界面会话，"
                + ("没有留下" if not left else f"{len(left)} 次留下了会话或者没能核对：{'、'.join(left)}") if run.full else "")
    text = (f"# 验收记录：{head['tier']}\n\n由 `python3 scripts/acceptance.py{' --full' if run.full else ''} --save` 生成，不是手写的。怎样算达到见 [acceptance.md](../acceptance.md)。\n\n"
            f"- 日期：{head['date']}\n- 提交：`{head['commit']}`{dirty}，工具版本 {head['tool_version']}\n- 环境：{head['system']}，Python {head['python']}"
            + (f"，客户端 {head['client']}" if head["client"] else "") + f"{sessions}\n- 退出码：{exit_code(rows)}\n\n{as_table(rows)}\n")
    stem = "full" if run.full else "offline"
    files = {folder / f"{stem}.json": json.dumps(clean(detail), ensure_ascii=False, indent=1) + "\n", folder / f"{stem}.md": clean(text)}
    leaks = [w for w in (str(Path.home()), os.environ.get("USER"), platform.node()) if w and any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", body) for body in files.values())]
    if leaks:
        raise SystemExit("结果里还有本机信息，没有写出文件")
    folder.mkdir(exist_ok=True)
    for path, body in files.items():
        path.write_text(body, encoding="utf-8", newline="\n")
    return list(files)


def main(argv: list[str] | None = None) -> int:
    fix_console()
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--suite"]:                 # 自己调用自己，在单独的进程里跑测试
        return run_suite(argv[1], argv[3:], argv[2])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--full", action="store_true", help="完整档：再加上要客户端的各行")
    parser.add_argument("--only", action="append", default=[], metavar="编号", help="只查这个目标或这一行，例如 G3、G3.1、T，可以重复")
    parser.add_argument("--save", action="store_true", help="把结果存进 docs/acceptance/；不能和 --only 一起用")
    args = parser.parse_args(argv)
    if args.save and args.only:
        parser.error("--save 要存整张表，不能和 --only 一起用")
    run = Run(args.full, args.only)
    if not run.rows:
        parser.error(f"没有这些编号：{'、'.join(args.only)}")
    with run.tmp:
        rows = judge(run, lambda text: print(text, file=sys.stderr, flush=True))
        print(as_table(rows))
        count = Counter(r["state"] for r in rows)
        print("\n" + "，".join(f"{state} {n}" for state, n in count.items()) + "。")
        if args.save:
            print("已存到 " + "、".join(p.relative_to(ROOT).as_posix() for p in save(run, rows, SAVED)))
    return exit_code(rows)


if __name__ == "__main__":
    sys.exit(main())
