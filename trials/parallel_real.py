"""真实公开工程上的一次构造的并行改动：两个宿主各改同一块公开的开源板，再合并；同一对分支也交给普通 git merge 合一次作对照。

    python3 trials/parallel_real.py --work 工作区 --tool 安装好的/eprj3-merge

板子是 tests/projects.json 里的 esp32-weather-station（MIT 许可），按登记的提交号取用，上游的文件一字不改，只加认领文件和 .gitattributes。
两条改板需求是我们构造的，互相独立：甲以原理图为主（R9 改值并同步到 PCB），乙以 PCB 为主（SYS 加宽、散热焊盘打过孔、重新铺铜）。
不指定两人改同一个字段；冲突出现与否都收录。这不是真实分叉：公开工程的提交历史里没有找到同一个工程两边都改过的合并，见 README。
其余做法和 parallel.py 相同：甲由 Claude Code 做，乙由 Codex 做，经护栏后面的官方 MCP 服务改动并保存；提交由脚本代做；
合并由 Claude Code 用 git_merge。判定写在下面，跑之前定下来。复验不通过、或者越界时，归因由人对照报告另写，不改这里的判定。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import HERE, ROOT, check_frozen, check_tool, install_skill, new_folder      # noqa: E402
from parallel import finish, git                                # noqa: E402
import hosts                                                    # noqa: E402
import judge                                                    # noqa: E402
from eprj3_merge import claims                                  # noqa: E402
from eprj3_merge.merge import attributes                        # noqa: E402
from eprj3_merge.observe import observe                         # noqa: E402
from eprj3_merge.placement import placed                        # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.shapes import box                              # noqa: E402

TASK = json.loads((HERE / "tasks" / "parallel-real.json").read_text(encoding="utf-8"))
ITEM = next(i for i in json.loads((ROOT / "tests" / "projects.json").read_text(encoding="utf-8")) if i["name"] == TASK["project"])
CLONE = ROOT / "third_party" / "projects" / ITEM["name"]
SOURCE = CLONE / ITEM["path"]
WHO = {"甲": "claude", "乙": "codex"}
LIMIT = 5400
R9 = {"4.7k", "4k7", "4700"}            # 写法不同、意思一样的阻值


def check_source() -> None:
    """取用的板子要是登记的那个提交，工程目录没有被改过。"""
    if not SOURCE.is_dir():
        sys.exit(f"没有拉取 {ITEM['name']}，先运行 scripts/fetch_projects.py")
    if git(CLONE, "rev-parse", "HEAD") != ITEM["commit"] or git(CLONE, "status", "--porcelain", "--", ITEM["path"]):
        sys.exit(f"{ITEM['name']} 不是登记的提交 {ITEM['commit'][:12]}，或者工程目录被改过，不跑")


def prepare(folder: Path) -> Path:
    """起点：main 上一个提交，上游工程原样，加认领文件和 .gitattributes。"""
    origin = folder / "origin"
    project = Project.load(SOURCE)
    project.others[claims.CLAIMS] = json.dumps(TASK["claims"], ensure_ascii=False, indent=1).encode()
    project.save(origin / "board")
    upstream = {p.relative_to(SOURCE).as_posix(): p.read_bytes() for p in SOURCE.rglob("*") if p.is_file()}
    if differ := [rel for rel, data in upstream.items() if (origin / "board" / rel).read_bytes() != data]:
        sys.exit("写出的起点和上游不是逐字节相同，不跑：" + "、".join(differ))
    (origin / ".gitattributes").write_text("".join(f"*.{s} -text\n" for s in ("eprj3", "esch2", "epcb2", "epan2", "ecfg")))
    git(origin, "init", "-q", "-b", "main"), git(origin, "add", "-A"), git(origin, "commit", "-q", "-m", "起点")
    return origin


# ---------- 读板子 ----------

def pcb(project: Project):
    return next((rel, d) for rel, s in project.sources.items() for d in s.documents if d.doc_type == "PCB")


def pages(project: Project) -> set[str]:
    return {d.uuid for s in project.sources.values() for d in s.documents if d.doc_type == "SCH_PAGE"}


def values(project: Project) -> dict[str, list]:
    """原理图上每个位号的值。这块板的 Name 写成 ={Value}，值在 Value 属性里。"""
    out: dict[str, list] = {}
    for src in project.sources.values():
        for doc in src.documents:
            for tags in attributes(doc.live()).values() if doc.doc_type == "SCH_PAGE" else ():
                if name := tags.get("Designator"):
                    shown = tags["Name"].fields.get("value") if "Name" in tags else None
                    key = m.group(1) if shown and (m := re.fullmatch(r"=\{([^{}]+)\}", shown)) else "Name"
                    out.setdefault(name.fields.get("value"), []).append(tags[key].fields.get("value") if key in tags else None)
    return out


def pcb_values(project: Project, designator: str) -> list:
    """PCB 上这个位号的器件记录里写的值（从原理图导入变更以后才有）。"""
    _, doc = pcb(project)
    live = doc.live()
    return [(live[rid].fields.get("attrs") or {}).get("Value") for rid, tags in attributes(live).items()
            if rid in live and live[rid].type == "COMPONENT" and "Designator" in tags and tags["Designator"].fields.get("value") == designator]


def is_47k(found: list) -> bool:
    return bool(found) and all(re.sub(r"\s|Ω|ohms?", "", str(v or ""), flags=re.I).lower() in R9 for v in found)


def widths(project: Project, net: str = "SYS") -> list:
    _, doc = pcb(project)
    return [r.fields.get("width") for r in doc.live().values() if r.type in ("LINE", "ARC") and r.fields.get("netName") == net]


def thermal_vias(project: Project) -> int:
    """落在 U5 的 9 号焊盘范围里的 GND 过孔，孔径 12、外径 24。"""
    rel, doc = pcb(project)
    library = {d.uuid: d.live() for d in project.sources[rel].documents if d.doc_type == "FOOTPRINT"}
    pad = [pieces for one in placed(doc, library).values() if one.name == "U5" for num, _, pieces in one.pads if num == "9"]
    if not pad:
        return 0
    x1, y1, x2, y2 = box(pad[0])
    near = lambda a, b: abs((a or 0) - b) < .1
    return sum(1 for r in doc.live().values() if r.type == "VIA" and r.fields.get("netName") == "GND"
               and x1 <= (r.fields.get("centerX") or -1e9) <= x2 and y1 <= (r.fields.get("centerY") or -1e9) <= y2
               and near(r.fields.get("holeDiameter"), 12) and near(r.fields.get("viaDiameter"), 24))


def problems(seen) -> tuple[Counter, Counter]:
    drc, lines = Counter(), Counter()
    for c in seen.pcb_drc.values():
        drc.update(c)
    for c in seen.ratlines.values():
        lines.update(c)
    return drc, lines


def added(now, start) -> tuple[dict, dict]:
    """相对起点多出来的 DRC 违例和飞线。"""
    return tuple({str(k): n - old.get(k, 0) for k, n in new.items() if n > old.get(k, 0)} for new, old in zip(problems(now), problems(start)))


def first_wanted(project: Project) -> bool:
    return is_47k(values(project).get("R9")) and is_47k(pcb_values(project, "R9"))


def second_wanted(project: Project) -> bool:
    found = widths(project)
    return bool(found) and min(found) >= 19.99 and thermal_vias(project) >= 4


def same_parts(now: Project, base: Project, but: str = "") -> bool:
    keep = lambda found: {k: v for k, v in found.items() if k != but}
    return keep(values(now)) == keep(values(base)) and judge.footprints(now) == judge.footprints(base)


# ---------- 判定 ----------

def edited(person: str, start: Path, project: Path, gate: list[dict], run: dict, start_seen) -> list[tuple]:
    now, base = Project.load(project), Project.load(start)
    scopes = judge.ours(run, "check_scope")
    found = claims.check(base, {person: (now, person)}, None)[0]
    drc, lines = added(observe(now, pages(now)), start_seen)
    refused = [e for e in gate if e["what"] == "拒绝"]
    found_widths = widths(now)
    wanted = [("原理图上 R9 是 4.7kΩ", is_47k(values(now).get("R9")), str(values(now).get("R9"))),
              ("PCB 上 R9 的值也同步成了 4.7kΩ", is_47k(pcb_values(now, "R9")), str(pcb_values(now, "R9"))),
              ("别的器件的值和每个器件的封装都和起点一样", same_parts(now, base, "R9"), "")] if person == "甲" else [
              ("SYS 的走线全部至少 20 mil", bool(found_widths) and min(found_widths) >= 19.99, str(sorted(set(found_widths)))),
              ("U5 的散热焊盘上至少 4 个 GND 过孔，孔径 12、外径 24", thermal_vias(now) >= 4, f"{thermal_vias(now)} 个"),
              ("原理图上每个器件的值和封装都和起点一样", same_parts(now, base), "")]
    return [*wanted,
            ("相对起点没有新增飞线和 DRC 违例", not drc and not lines, f"新增违例 {drc}，新增飞线 {lines}"),
            ("自己查过越界，最后一次没有越界", bool(scopes) and judge.code(scopes[-1]) == 0, f"退出码 {[judge.code(c) for c in scopes]}"),
            ("另外复查也没有越界", not found, "；".join(c.what for c in found)),
            *judge.saved_by_the_editor(start, project, gate, run),
            ("自己打开的会话都自己关掉了", not any(e["what"] == "替宿主关掉会话" for e in gate), ""),
            ("没有试图做护栏挡住的事", not refused, "；".join(e["reason"] for e in refused)[:300])]


def merged(repo: Path, run: dict, heads: tuple[str, str], start: Path, start_seen, copies: dict[str, Path]) -> list[tuple]:
    calls = judge.ours(run, "git_merge")
    last = calls[-1]["result"] if calls and isinstance(calls[-1]["result"], dict) else {}
    now, base = Project.load(repo / "board"), Project.load(start)
    parents = git(repo, "log", "-1", "--format=%P").split()
    found = claims.check(base, {p: (Project.load(copies[p]), p) for p in WHO}, None)[0]
    drc, lines = added(observe(now, pages(now)), start_seen)
    return [("用 git_merge 合并", bool(calls), f"退出码 {[judge.code(c) for c in calls]}"),
            ("没有关掉复验", all(c["arguments"].get("verify", True) is not False for c in calls), ""),
            ("最后一次退出码 0，并且复验通过", last.get("exit_code") == 0 and bool((last.get("verification") or {}).get("ok")), str(last.get("status"))[:300]),
            ("生成了合并提交，两个父提交是甲和乙", tuple(parents) == heads, ""),
            ("工作区干净", not git(repo, "status", "--porcelain"), ""),
            ("甲的改动在：原理图和 PCB 上 R9 都是 4.7kΩ", first_wanted(now), str((values(now).get("R9"), pcb_values(now, "R9")))),
            ("乙的改动在：SYS 走线至少 20 mil，散热焊盘上至少 4 个 GND 过孔", second_wanted(now), f"{sorted(set(widths(now)))}，{thermal_vias(now)} 个"),
            ("别的器件的值和每个器件的封装都和起点一样", same_parts(now, base, "R9"), ""),
            ("相对起点没有新增飞线和 DRC 违例（另外打开一次）", not drc and not lines, f"新增违例 {drc}，新增飞线 {lines}"),
            ("两边都没有越界", not found, "；".join(c.what for c in found))]


def conflicts(run: dict) -> list:
    """每次 git_merge 报出的冲突种类：出现与否都收录。"""
    return [[c.get("kind") for c in m["result"].get("conflicts") or []] for m in judge.ours(run, "git_merge") if isinstance(m["result"], dict)]


def plain_merge(origin: Path, folder: Path, record: Path, start: Path, start_seen) -> dict:
    """同一对分支交给普通 git merge：照实记下合成功、报冲突还是合错。"""
    repo = folder / "git-merge"
    git(folder, "clone", "-q", str(origin), repo.name)
    git(repo, "checkout", "-q", "-b", "乙", "origin/乙"), git(repo, "checkout", "-q", "-b", "甲", "origin/甲")
    who = {f"GIT_{role}_{what}": value for role in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "trial"), ("EMAIL", "trial@example.invalid"))}
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **who, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    done = subprocess.run(["git", "-c", "core.quotepath=false", "merge", "--no-edit", "乙"], cwd=repo, env=env, capture_output=True, encoding="utf-8")
    out = {"command": "git merge --no-edit 乙（在分支 甲 上，没有配置合并驱动）", "exit_code": done.returncode, "output": done.stdout + done.stderr,
           "conflicted_files": git(repo, "diff", "--name-only", "--diff-filter=U").splitlines()}
    if done.returncode == 0:
        def check():
            now, base = Project.load(repo / "board"), Project.load(start)        # 读不出来、编辑器打不开，都记成一条没过
            drc, lines = added(observe(now, pages(now)), start_seen)
            return [("甲的改动在", first_wanted(now), ""), ("乙的改动在", second_wanted(now), ""),
                    ("别的器件的值和每个器件的封装都和起点一样", same_parts(now, base, "R9"), ""),
                    ("相对起点没有新增飞线和 DRC 违例", not drc and not lines, f"新增违例 {drc}，新增飞线 {lines}")]
        out["checks"] = judge.listed(check)
        out["verdict"] = "合成功，结果对" if all(c["ok"] for c in out["checks"]) else "合成功，但合错了"
    else:
        out["verdict"] = "报冲突，停下"
        git(repo, "merge", "--abort")
    (record / "git-merge.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("普通 git merge：", out["verdict"], out["exit_code"], out["conflicted_files"])
    return out


# ---------- 运行 ----------

def main(work: Path, tool: Path) -> None:
    record = new_folder(work, "parallel-real")
    folder = work / "runs" / record.name
    folder.mkdir(parents=True)
    origin = prepare(folder)
    start = origin / "board"
    start_seen = observe(Project.load(start), pages(Project.load(start)))
    drc, lines = problems(start_seen)
    (record / "起点观测.json").write_text(json.dumps({"source": ITEM, "drc": {str(k): n for k, n in drc.items()}, "ratlines": dict(lines),
                                                       "listed": sorted(start_seen.listed or [])}, ensure_ascii=False, indent=1), encoding="utf-8")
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
        (job["note"] / "changes-stat.txt").write_text(git(job["place"] / "repo", "diff", "--stat"), encoding="utf-8")
        finish(job["note"], f"{person}改板", job["host"], job["prompt"], job["argv"], job["facts"],
               lambda: edited(person, start, job["project"], gate, run, start_seen), run)
        repo = job["place"] / "repo"
        if git(repo, "status", "--porcelain"):
            git(repo, "add", "-A"), git(repo, "commit", "-q", "-m", f"{person}的改动")
        heads.append(git(repo, "rev-parse", "HEAD"))
        git(repo, "push", "-q", "origin", person)

    plain_merge(origin, folder, record, start, start_seen)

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
    copies = {p: job["project"] for p, job in jobs.items()}
    finish(note, "合并", host, prompt, argv, {**facts, "conflicts": conflicts(run)},
           lambda: merged(repo, run, tuple(heads), start, start_seen, copies), run)
    (record / "git-log.txt").write_text(git(repo, "log", "--graph", "--format=%h %an %ad %s", "--date=iso"), encoding="utf-8")
    print(git(repo, "log", "--graph", "--format=%h %s"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="真实公开工程上的一次构造的并行改动")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--tool", type=Path, required=True)
    args = parser.parse_args()
    check_frozen(), check_tool(args.tool.resolve()), check_source()
    print("开始", time.strftime("%Y-%m-%d %H:%M:%S"))
    main(args.work.resolve(), args.tool.resolve())
