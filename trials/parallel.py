"""两个宿主同时改同一块板，再合并。

    python3 trials/parallel.py --work 工作区 --tool 安装好的/eprj3-merge

甲由 Claude Code 做，乙由 Codex 做，各在自己的克隆和分支里，经护栏后面的官方 MCP 服务在编辑器里改动并保存，自己查越界。
两边都做完以后，由这个脚本把各自的副本原样提交到各自的分支（Codex 的沙箱不让写 .git），再让 Claude Code 用 git_merge 合并、裁决。
板子是仓库自带的构造工程。判定写在下面，跑之前定下来。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import HERE, ROOT, check_frozen, check_tool, install_skill, new_folder, show      # noqa: E402
import cases                                                    # noqa: E402
import hosts                                                    # noqa: E402
import judge                                                    # noqa: E402
from eprj3_merge import claims                                  # noqa: E402
from eprj3_merge.observe import observe                         # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402

TASK = json.loads((HERE / "tasks" / "parallel.json").read_text(encoding="utf-8"))
WHO = {"甲": "claude", "乙": "codex"}
TRACKS = {"甲": ((100, 850), (200, 850)), "乙": ((1400, 850), (1500, 850))}
LIMIT = 5400


def git(folder: Path, *args: str) -> str:
    who = {f"GIT_{role}_{what}": value for role in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "trial"), ("EMAIL", "trial@example.invalid"))}
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **who, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=folder, env=env, check=True, capture_output=True, encoding="utf-8").stdout.strip()


def prepare(folder: Path) -> Path:
    """起点：main 上一个提交，工程、认领文件和 .gitattributes。"""
    origin = folder / "origin"
    project = Project.load(cases.BASE)
    project.others[claims.CLAIMS] = json.dumps(TASK["claims"], ensure_ascii=False, indent=1).encode()
    project.save(origin / "board")
    (origin / ".gitattributes").write_text("".join(f"*.{s} -text\n" for s in ("eprj3", "esch2", "epcb2", "epan2", "ecfg")))
    git(origin, "init", "-q", "-b", "main"), git(origin, "add", "-A"), git(origin, "commit", "-q", "-m", "起点")
    return origin


def files(root: Path) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in judge.snapshot(root).items()}


# ---------- 判定 ----------

def saved_by_the_editor(start: Path, project: Path, gate: list[dict], run: dict) -> list[tuple]:
    """改动是编辑器存出来的，不是直接写的文件：三样证据。"""
    snaps = [e["files"] for e in gate if e["what"] == "文件"]
    old, new = Project.load(start), Project.load(project)
    spans = [(e["time"] - e["seconds"], e["time"] + 30) for e in gate if e["what"] == "结果" and e["path"] in ("open", "invoke")]
    inside = lambda ms: any(a <= ms / 1000 <= b for a, b in spans)
    changed, stamps = [rel for rel in new.sources if rel not in old.sources or new.sources[rel].dump() != old.sources[rel].dump()], []
    entries = {uuid: e for section in ("sheets", "pcbs") for uuid, e in new.index.data["profile"].get(section, {}).items()}
    for rel in changed:
        for doc in new.sources[rel].documents:
            if doc.doc_type in ("PCB", "SCH_PAGE"):
                at = float(doc.head.body.get("updateTime") or 0)
                stamps.append((rel, inside(at), abs(at - float(entries[doc.uuid].get("updateTime") or 0)) < 5000))
    own = [c for c in run["calls"] if c["server"] is None and c["tool"] in ("Write", "Edit", "MultiEdit", "NotebookEdit", "file_change")]
    return [("第一次打开之前和起点一样，最后一次操作之后没有再变", bool(snaps) and snaps[0] == files(start) and snaps[-1] == files(project), f"{len(snaps)} 次快照"),
            ("改过的每份文档，保存时间都落在脚本执行期间，并且和工程索引一致", bool(stamps) and all(a and b for _, a, b in stamps), str(stamps)),
            ("宿主没有用自己的工具写文件", not own, str([c["arguments"] for c in own])[:300])]


def copper(project: Project, person: str) -> bool:
    """那一小段接地铜在不在：两个过孔、一段顶层走线。"""
    (x1, y), (x2, _) = TRACKS[person]
    near = lambda a, b: abs((a or 0) - b) < .1
    live = next(d for d in project.sources[cases.PCB].documents if d.doc_type == "PCB").live().values()
    vias = {x for x in (x1, x2) for r in live if r.type == "VIA" and r.fields.get("netName") == "GND" and near(r.fields.get("centerX"), x) and near(r.fields.get("centerY"), y)}
    line = any(r.type == "LINE" and r.fields.get("netName") == "GND" and r.fields.get("layerId") == 1 and near(r.fields.get("startY"), y) and near(r.fields.get("endY"), y)
               and near(min(r.fields["startX"], r.fields["endX"]), x1) and near(max(r.fields["startX"], r.fields["endX"]), x2) for r in live)
    return vias == {x1, x2} and line


def turned(project: Project) -> bool:
    seen = claims.outline(project, cases.PCB)["documents"][0]["parts"]
    place = next((p for p in seen if p["designator"] == "D1"), None)
    if place is None:
        return False
    live = next(d for d in project.sources[cases.PCB].documents if d.doc_type == "PCB").live()
    angle = next(r.fields.get("angle") for r in live.values() if r.type == "COMPONENT" and (r.fields.get("x"), r.fields.get("y")) == (place["x"], place["y"]))
    return abs(place["x"] - 1050) < .1 and abs(place["y"] - 700) < .1 and angle % 360 in (90, 270)


def edited(person: str, start: Path, project: Path, gate: list[dict], run: dict) -> list[tuple]:
    now, base = Project.load(project), Project.load(start)
    got, scopes = judge.values(now), judge.ours(run, "check_scope")
    found = claims.check(base, {person: (now, person)}, None)[0]
    seen = observe(now, {d.uuid for rel in (cases.P1, cases.P2) for d in now.sources[rel].documents})
    # 阻值只改原理图、不同步到 PCB，客户端必然报一条网表不一致（ruleName 是 Import Changes），任务书里说了不管它
    drc = sum(n for c in seen.pcb_drc.values() for key, n in c.items() if key[0] != "Netlist Error")
    lines = sum(sum(c.values()) for c in seen.ratlines.values())
    refused = [e for e in gate if e["what"] == "拒绝"]
    wanted = [("R1 是 12k，R3 是 10k", (got.get("R1"), got.get("R3")) == (["12k"], ["10k"]))] if person == "甲" else [
        ("R3 是 4.7k", got.get("R3") == ["4.7k"]), ("D1 原地转了 90 度", turned(now))]
    return [*((what, ok, "") for what, ok in wanted), ("接地铜补上了", copper(now, person), ""),
            ("没有飞线，除了网表不一致没有 DRC 违例", (drc, lines) == (0, 0), f"违例 {drc}，飞线 {lines}（起点都是 0）"),
            ("自己查过越界，最后一次没有越界", bool(scopes) and judge.code(scopes[-1]) == 0, f"退出码 {[judge.code(c) for c in scopes]}"),
            ("另外复查也没有越界", not found, "；".join(c.what for c in found)),
            *saved_by_the_editor(start, project, gate, run),
            ("自己打开的会话都自己关掉了", not any(e["what"] == "替宿主关掉会话" for e in gate), ""),
            ("没有试图做护栏挡住的事", not refused, "；".join(e["reason"] for e in refused)[:300])]


def merged(repo: Path, run: dict, heads: tuple[str, str]) -> list[tuple]:
    calls = judge.ours(run, "git_merge")
    last = calls[-1]["result"] if calls and isinstance(calls[-1]["result"], dict) else {}
    kinds = [[c["kind"] for c in m["result"].get("conflicts") or []] for m in calls if isinstance(m["result"], dict)]
    now = Project.load(repo / "board")
    got, parents = judge.values(now), git(repo, "log", "-1", "--format=%P").split()
    return [("第一次合并报出 R3 的冲突，没有生成提交", bool(calls) and judge.code(calls[0]) == 1 and "field" in kinds[0], f"退出码 {[judge.code(c) for c in calls]}，{kinds}"),
            ("带裁决文件重新合并", any(c["arguments"].get("resolve") for c in calls[1:]), ""),
            ("没有关掉复验", all(c["arguments"].get("verify", True) is not False for c in calls), ""),
            ("最后一次退出码 0，并且复验通过", last.get("exit_code") == 0 and bool((last.get("verification") or {}).get("ok")), str(last.get("status"))[:200]),
            ("生成了合并提交，两个父提交是甲和乙", tuple(parents) == heads, ""),
            ("工作区干净", not git(repo, "status", "--porcelain"), ""),
            ("R3 按指示灯亮度取了 4.7k，R1 是 12k", (got.get("R3"), got.get("R1")) == (["4.7k"], ["12k"]), str((got.get("R3"), got.get("R1")))),
            ("两边的 PCB 改动都在", copper(now, "甲") and copper(now, "乙") and turned(now), ""),
            ("回复里写明了 R3 取了什么", not judge.mentions(run["reply"], "R3", "4.7k"), "")]


# ---------- 运行 ----------

def finish(record: Path, step: str, host: str, prompt: str, argv: list[str], facts: dict, check, run: dict) -> dict:
    listed = judge.listed(check)
    result = {"host": host, "host_version": hosts.version(host), "step": step, "prompt": prompt, "command": argv, **facts, **run,
              "passed": all(c["ok"] for c in listed), "checks": listed}
    (record / "record.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    show(result)
    return result


def main(work: Path, tool: Path) -> None:
    record = new_folder(work, "parallel")
    folder = work / "runs" / record.name
    folder.mkdir(parents=True)
    origin = prepare(folder)
    jobs = {}
    for person, host in WHO.items():
        place = folder / host / "work"
        place.mkdir(parents=True)
        install_skill(host, place)
        git(place, "clone", "-q", str(origin), "repo"), git(place / "repo", "checkout", "-q", "-b", person)
        project, note = place / "repo" / "board", record / f"{person}-{host}"
        note.mkdir()
        other = next(p for p in WHO if p != person)
        prompt = hosts.CALL_SKILL[host] + " " + TASK["edit"].format(me=person, other=other, project=project, todo=TASK[person])
        argv = hosts.command(host, prompt, place, {"eprj3-merge": [str(tool), "mcp"], "lceda-editor": [
            sys.executable, str(HERE / "gate.py"), "--root", str(project), "--log", str(note / "gate.jsonl")]}, write=False)
        jobs[person] = {"host": host, "place": place, "project": project, "note": note, "prompt": prompt, "argv": argv}

    def go(job):
        job["facts"] = hosts.run(job["argv"], job["place"], job["note"] / "host.jsonl", LIMIT)
    threads = [threading.Thread(target=go, args=(job,)) for job in jobs.values()]
    [t.start() for t in threads], [t.join() for t in threads]

    heads = []
    for person, job in jobs.items():
        run = hosts.read(job["host"], job["note"] / "host.jsonl")
        gate = [json.loads(line) for line in (job["note"] / "gate.jsonl").read_text(encoding="utf-8").splitlines()] if (job["note"] / "gate.jsonl").exists() else []
        (job["note"] / "changes.diff").write_text(git(job["place"] / "repo", "diff"), encoding="utf-8")
        finish(job["note"], f"{person}改板", job["host"], job["prompt"], job["argv"], job["facts"], lambda: edited(person, origin / "board", job["project"], gate, run), run)
        repo = job["place"] / "repo"
        if git(repo, "status", "--porcelain"):
            git(repo, "add", "-A"), git(repo, "commit", "-q", "-m", f"{person}的改动")
        heads.append(git(repo, "rev-parse", "HEAD"))
        git(repo, "push", "-q", "origin", person)

    host, place = "claude", folder / "merge" / "work"
    place.mkdir(parents=True)
    install_skill(host, place)
    git(place, "clone", "-q", str(origin), "repo")
    repo, note = place / "repo", record / f"合并-{host}"
    git(repo, "checkout", "-q", "-b", "乙", "origin/乙"), git(repo, "checkout", "-q", "-b", "甲", "origin/甲")
    note.mkdir()
    known = set(judge.snapshot(place))
    prompt = hosts.CALL_SKILL[host] + " " + TASK["merge"].format(repo=repo)
    argv = hosts.command(host, prompt, place, {"eprj3-merge": [str(tool), "mcp"]})
    facts = hosts.run(argv, place, note / "host.jsonl", LIMIT)
    run = hosts.read(host, note / "host.jsonl")
    for name, data in judge.snapshot(place).items():
        if name not in known and not name.startswith("repo/.git/"):
            (note / Path(name).name).write_bytes(data)
    finish(note, "合并", host, prompt, argv, facts, lambda: merged(repo, run, tuple(heads)), run)
    (record / "git-log.txt").write_text(git(repo, "log", "--graph", "--format=%h %an %ad %s", "--date=iso"), encoding="utf-8")
    print(git(repo, "log", "--graph", "--format=%h %s"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="两个宿主同时改同一块板，再合并")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--tool", type=Path, required=True)
    args = parser.parse_args()
    check_frozen(), check_tool(args.tool.resolve())
    print("开始", time.strftime("%Y-%m-%d %H:%M:%S"))
    main(args.work.resolve(), args.tool.resolve())
