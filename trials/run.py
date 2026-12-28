"""两个宿主、同一个工具版本、同一组用例的实测。

    python3 trials/run.py --host claude --case 1 --work 工作区 --tool 安装好的/eprj3-merge

每次在工作区里新建一个目录，里面只有 Skill 和这一个用例，让宿主无人值守地跑一次，把日志、裁决文件、判定写进 工作区/records/。
模型自己通过 MCP 调用工具；这个脚本不代它调用，只读宿主的日志。跑之前的内容哈希记在 trials/SHA256SUMS，对不上就不跑。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(ROOT), str(ROOT / "examples"), str(HERE)]
import cases                                                    # noqa: E402
import hosts                                                    # noqa: E402
import judge                                                    # noqa: E402

SUMS = HERE / "SHA256SUMS"
TASKS = json.loads((HERE / "tasks" / "cases.json").read_text(encoding="utf-8"))


def frozen() -> dict[str, str]:
    """跑之前要定下来、之后不能改的文件。"""
    files = [HERE / n for n in ("gate.py", "hosts.py", "judge.py", "run.py", "parallel.py", "parallel_real.py", "git_merge_editor.py")] + sorted((HERE / "tasks").iterdir())
    files += [ROOT / "examples" / "cases.py", *sorted((ROOT / "skills").rglob("*.md")), *sorted((ROOT / "eprj3_merge").glob("*.py"))]
    return {f.relative_to(ROOT).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest() for f in files if f.exists()}


def check_frozen() -> None:
    recorded = dict(reversed(line.split("  ", 1)) for line in SUMS.read_text(encoding="utf-8").splitlines()) if SUMS.exists() else {}
    if changed := sorted(k for k in {*recorded, *frozen()} if recorded.get(k) != frozen().get(k)):
        sys.exit("和登记的哈希不一致，不跑：" + "、".join(changed))


def check_tool(tool: Path) -> None:
    """安装的那份要和登记的代码一字不差。"""
    where = subprocess.run([str(tool.parent / "python"), "-c", "import eprj3_merge; print(eprj3_merge.__path__[0])"], capture_output=True, text=True, cwd=tool.parent)
    sums = lambda folder: {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in Path(folder).glob("*.py")}
    if where.returncode or sums(where.stdout.strip()) != sums(ROOT / "eprj3_merge"):
        sys.exit("安装的工具和仓库里的不是同一份，不跑")


def install_skill(host: str, folder: Path) -> None:
    shutil.copytree(ROOT / "skills" / hosts.SKILL, folder / hosts.SKILL_HOME[host] / hosts.SKILL)


def build(task: dict, folder: Path) -> dict:
    """写出三份工程，返回它们的快照。"""
    for side, project in zip(judge.INPUTS, cases.CASES[task["example"]].build()):
        if task.get("claims"):
            project.others["eprj3-claims.json"] = json.dumps(task["claims"], ensure_ascii=False, indent=1).encode()
        project.save(folder / side)
    return {side: judge.snapshot(folder / side) for side in judge.INPUTS}


def keep_start(folder: Path) -> None:
    """允许改 ours 的用例，判定要对照改之前的样子；放在宿主的工作目录外面。"""
    for side in judge.INPUTS:
        shutil.copytree(folder / side, folder.parent / f"start-{side}")


def new_folder(work: Path, name: str) -> Path:
    """records 里同名的已经有了就加编号：中断过的那次也要留着。"""
    n, target = 1, work / "records" / name
    while target.exists():
        n += 1
        target = work / "records" / f"{name}-第{n}次"
    target.mkdir(parents=True)
    return target


def one(host: str, number: int | str, work: Path, tool: Path) -> dict:
    task = next(t for t in TASKS["cases"] if t["case"] == number)
    record = new_folder(work, f"{host}-case{number}")
    folder = work / "runs" / record.name / "work"
    folder.mkdir(parents=True)
    install_skill(host, folder)
    before = build(task, folder)
    if task.get("editor"):
        keep_start(folder)
    known = set(judge.snapshot(folder))
    prompt = hosts.CALL_SKILL[host] + " " + TASKS[task["prompt"]].format(dir=folder) + task["extra"]
    servers = {"eprj3-merge": [str(tool), "mcp"]}
    if task.get("editor"):
        servers["lceda-editor"] = [sys.executable, str(HERE / "gate.py"), "--root", str(folder / "ours"), "--log", str(folder.parent / "gate.jsonl")]
    argv = hosts.command(host, prompt, folder, servers)
    log = record / "host.jsonl"
    facts = hosts.run(argv, folder, log)
    run = hosts.read(host, log)
    made = {k: v for k, v in judge.snapshot(folder).items() if k not in known and not k.startswith("out/")}
    for name, data in made.items():                             # 裁决文件，以及模型写的别的文件
        target = record / "模型写的文件" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    checks = judge.verdict(number, run, folder, before)
    if (gate := folder.parent / "gate.jsonl").exists():
        shutil.copy(gate, record)
    if task.get("editor"):
        diff = subprocess.run(["git", "diff", "--no-index", "--", "start-ours", "work/ours"], cwd=folder.parent, capture_output=True)
        (record / "changes.diff").write_bytes(diff.stdout)
    result = {"host": host, "host_version": hosts.version(host), "case": number, "example": task["example"], "prompt": prompt, "command": argv,
              **facts, **{k: v for k, v in run.items() if k != "calls"}, "calls": run["calls"], "files_written": sorted(made),
              "passed": all(c["ok"] for c in checks), "checks": checks}
    (record / "record.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result


def show(result: dict) -> None:
    usage = result["usage"] or {}
    print(f"{result['host']} 用例 {result.get('case', result.get('step'))}：{'全部通过' if result['passed'] else '有没过的'}，{result['seconds']} 秒，"
          f"模型 {result['model']}，输入 {usage.get('input')}（另有缓存 {usage.get('cache_read')}），输出 {usage.get('output')}")
    for call in result["calls"]:
        got = call["result"]
        print(f"  - {call['server'] or '宿主'} / {call['tool']}", f"→ 退出码 {got['exit_code']}" if isinstance(got, dict) and "exit_code" in got else "", "（出错）" if call["is_error"] else "")
    for c in result["checks"]:
        print(f"  {'过' if c['ok'] else '没过'}：{c['check']}" + (f"（{c['seen']}）" if c["seen"] else ""))
    for e in result["errors"]:
        print("  宿主报错：", str(e)[:300])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="让一个宿主无人值守地跑一个用例")
    parser.add_argument("--host", choices=("claude", "codex"))
    parser.add_argument("--case", type=lambda n: int(n) if n.isdigit() else n, choices=[t["case"] for t in TASKS["cases"]], action="append")
    parser.add_argument("--work", type=Path, help="放运行目录和记录的地方，要在别的项目目录外面")
    parser.add_argument("--tool", type=Path, help="安装好的 eprj3-merge")
    parser.add_argument("--freeze", action="store_true", help="登记哈希，只在第一次运行之前做")
    args = parser.parse_args()
    if args.freeze:
        SUMS.write_text("".join(f"{v}  {k}\n" for k, v in sorted(frozen().items())), encoding="utf-8")
        sys.exit(print(f"登记了 {len(frozen())} 个文件", time.strftime("%Y-%m-%d %H:%M:%S")))
    check_frozen(), check_tool(args.tool.resolve())
    for number in args.case or [t["case"] for t in TASKS["cases"]]:
        show(one(args.host, number, args.work.resolve(), args.tool.resolve()))
