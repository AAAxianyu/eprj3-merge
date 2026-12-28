"""经编辑器保存的两份改动，交给普通 git merge 会怎样：构造的用例，跑一次，不论结果都收录。

    python3 trials/git_merge_editor.py --work 工作区 --tool 安装好的/eprj3-merge

案例板 sensor-node（自己画的，不是真实产品）。甲、乙各开一个官方客户端的无界面会话，在不同的图页上各放一个电阻，
由编辑器自己编号、自己存盘（源数据接口 sch_SourcePrimitiveComponent.add，再等落盘）；脚本不碰工程文件，只做 git 提交。
然后在甲的分支上用普通 git merge 合进乙，不配置合并驱动。改动和判据写在 tasks/git-merge-editor.json 和下面，跑之前登记。

判据（跑之前定下）：
- 各自改：放上了一个新电阻，位号由编辑器给；相对起点只改了这一张图页和工程索引。做不到就照记，不往下判。
- 普通 git merge 退出码 0：直接判合并结果。
- 只在工程索引上冲突：按常见做法取一边解决（一次取甲的，一次取乙的，各在一份克隆里），提交以后判合并结果。
- 图页或 PCB 文件上也冲突：记为「git 报了图页或 PCB 文件的冲突」，不往下判。
- 判合并结果，读磁盘上的文件：两边的新电阻都在、位号相同，或者有一边的新电阻不在了，都记为「静默合错」，
  前提是 git 的输出里没有把图页文件列为冲突；两个都在、位号不同，记为「合并结果对」。
另外照记、不进判定：合并结果用编辑器打开以后的位号和原理图 DRC、打开时被改写的文件；同样的三份交给本工具合并的退出码和冲突种类。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import HERE, ROOT, check_frozen, check_tool, new_folder      # noqa: E402
from parallel import git                                        # noqa: E402
import judge                                                    # noqa: E402
from eprj3_merge import eda                                     # noqa: E402
from eprj3_merge.merge import MAIN_DOCS, attributes             # noqa: E402
from eprj3_merge.observe import observe                         # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402

TASK = json.loads((HERE / "tasks" / "git-merge-editor.json").read_text(encoding="utf-8"))
BASE = ROOT / "examples" / "sensor-node" / "base"
INDEX = "board/sensor-node.eprj3"

ADD = """
const a = __CLI__.args;
const sleep = ms => new Promise(done => setTimeout(done, ms));
for (let i = 0; !await eda.dmt_Project.waitForReady(); i++) {
  if (i > 60) throw new Error('工程没有就绪');
  await sleep(500);
}
const projectId = (await eda.dmt_Project.getCurrentProjectInfo()).uuid;
const libraryUuid = await eda.lib_LibrariesList.getProjectLibraryUuid();
const added = await eda.sch_SourcePrimitiveComponent.add({projectId, schematicName: a.schematic, pageName: a.page, libraryUuid, name: a.device, x: a.x, y: a.y});
if (!added || !added.ok) throw new Error('没有放上：' + JSON.stringify(added));
const saved = await eda.sch_SourceDocument.waitForPersistReady({projectId, timeoutMs: 60000});
if (!saved || !saved.ok) throw new Error('没有落盘：' + JSON.stringify(saved));
return {added: added.value, persisted: saved.value};
"""


def parts(project: Project) -> list[dict]:
    """每张图页上的器件：记录 id、位号、唯一 ID。"""
    out = []
    for rel, source in sorted(project.sources.items()):
        if not rel.endswith(".esch2"):
            continue
        for doc in source.documents:
            if doc.doc_type not in MAIN_DOCS:
                continue
            live = doc.live()
            for owner, attrs in attributes(live).items():
                if live[owner].type == "COMPONENT" and "Designator" in attrs:
                    out.append({"page": rel, "id": owner, "designator": attrs["Designator"].fields["value"],
                                "unique_id": attrs["Unique ID"].fields["value"] if "Unique ID" in attrs else None})
    return out


def new_parts(project: Project, start: Project) -> list[dict]:
    old = {(p["page"], p["id"]) for p in parts(start)}
    return [p for p in parts(project) if (p["page"], p["id"]) not in old]


def changed(repo: Path) -> list[str]:
    return git(repo, "diff", "--name-only", "HEAD~1", "HEAD").splitlines()


def edit(person: str, repo: Path, note: dict, start: Project) -> dict:
    """一边：开自己的会话，编辑器放一个电阻并存盘，关会话；脚本只提交。"""
    todo = TASK[person]
    began = time.strftime("%Y-%m-%d %H:%M:%S")
    with eda.session(repo / INDEX) as session:
        got = session.run(ADD, {"schematic": TASK["schematic"], "device": TASK["device"], **todo})
    out = {"person": person, "todo": todo, "started": began, "editor": got}
    git(repo, "add", "-A"), git(repo, "commit", "-q", "-m", f"{person}的改动")
    now = Project.load(repo / "board")
    out["new_parts"], out["files_changed"] = new_parts(now, start), changed(repo)
    wanted = {f"board/{p}" for p in (todo["file"], "sensor-node.eprj3")}
    out["checks"] = judge.listed(lambda: [
        ("放上了一个新电阻，位号由编辑器给", len(out["new_parts"]) == 1 and out["new_parts"][0]["page"] == todo["file"], json.dumps(out["new_parts"], ensure_ascii=False)),
        ("相对起点只改了这一张图页和工程索引", set(out["files_changed"]) == wanted, "、".join(out["files_changed"]))])
    note[person] = out
    return out


def verdict(merged: Project, start: Project, mine: dict, theirs: dict, conflicted: list[str]) -> tuple[str, list]:
    """合并结果：两边的新电阻都在、位号不同才算对。"""
    found = new_parts(merged, start)
    ids = {p["id"] for p in found}
    lost = [who for who, side in (("甲", mine), ("乙", theirs)) if not {p["id"] for p in side["new_parts"]} <= ids]
    names = [p["designator"] for p in found]
    sheets_flagged = [f for f in conflicted if f.endswith((".esch2", ".epcb2"))]
    if sheets_flagged:
        return "git 报了图页或 PCB 文件的冲突", found
    if lost:
        return f"静默合错：{'、'.join(lost)}的新电阻不在合并结果里", found
    if len(names) != len(set(names)):
        return f"静默合错：两个新电阻都叫 {'、'.join(sorted({n for n in names if names.count(n) > 1}))}", found
    return "合并结果对", found


def editor_view(project: Project) -> dict:
    """合并结果用编辑器打开一次：位号、原理图 DRC、打开时被改写的文件。只记录，不进判定。"""
    seen = observe(project, {page for page in project.index.data["profile"]["sheets"]})
    return {"designators": sorted(props.get("Designator", "") for sch in seen.schematics for props in seen.props.get(sch, {}).values()),
            "sch_drc": {sch: sorted(seen.sch_drc[sch]) for sch in seen.sch_drc},
            "changed_on_open": seen.changed_on_open, "rewrites": {f"{rel} {kind}": n for (rel, kind), n in seen.rewrites.items()}}


def plain_merge(origin: Path, folder: Path, start: Project, mine: dict, theirs: dict, resolve: str | None) -> dict:
    """在甲的分支上 git merge 乙；resolve 是 ours 或 theirs 时，只在索引上冲突就取那一边解决。"""
    repo = folder / f"git-merge{'-' + resolve if resolve else ''}"
    git(folder, "clone", "-q", str(origin), repo.name)
    git(repo, "checkout", "-q", "-b", "乙", "origin/乙"), git(repo, "checkout", "-q", "-b", "甲", "origin/甲")
    who = {f"GIT_{role}_{what}": value for role in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "trial"), ("EMAIL", "trial@example.invalid"))}
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **who, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    run = lambda *args: subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=repo, env=env, capture_output=True, encoding="utf-8")
    done = run("merge", "--no-edit", "乙")
    out = {"command": "git merge --no-edit 乙（在分支 甲 上，没有配置合并驱动）", "exit_code": done.returncode, "output": done.stdout + done.stderr,
           "conflicted_files": git(repo, "diff", "--name-only", "--diff-filter=U").splitlines()}
    if done.returncode != 0:
        if out["conflicted_files"] != [INDEX] or not resolve:
            out["verdict"] = "git 报了图页或 PCB 文件的冲突" if out["conflicted_files"] != [INDEX] else "只在工程索引上冲突"
            run("merge", "--abort")
            return out
        steps = [("checkout", f"--{resolve}", "--", INDEX), ("add", INDEX), ("commit", "--no-edit")]
        out["resolved"] = [{"command": "git " + " ".join(s), "exit_code": (r := run(*s)).returncode, "output": r.stdout + r.stderr} for s in steps]
    merged = Project.load(repo / "board")
    out["verdict"], out["new_parts_after_merge"] = verdict(merged, start, mine, theirs, out["conflicted_files"])
    out["editor_view"] = judge.listed(lambda: [("编辑器打开合并结果", True, json.dumps(editor_view(merged), ensure_ascii=False))])
    out["tree"] = git(repo, "log", "--graph", "--format=%h %s")
    return out


def ours_tool(tool: Path, folder: Path, repos: dict[str, Path], origin: Path) -> dict:
    """同样的三份交给本工具，照记退出码和冲突种类。"""
    base = folder / "base-export"
    git(folder, "clone", "-q", str(origin), base.name)
    out_dir, report = folder / "tool-out", folder / "tool-report.json"
    done = subprocess.run([str(tool), "merge", "--base", str(base / "board"), "--ours", str(repos["甲"] / "board"), "--theirs", str(repos["乙"] / "board"),
                           "--out", str(out_dir), "--json", str(report)], capture_output=True, encoding="utf-8")
    data = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    return {"exit_code": done.returncode, "conflicts": [c.get("kind") for c in data.get("conflicts") or []], "wrote": out_dir.exists(),
            "stdout_head": done.stdout[:2000]}


def main(work: Path, tool: Path) -> None:
    record = new_folder(work, "git-merge-editor")
    folder = work / "runs" / record.name
    folder.mkdir(parents=True)
    origin = folder / "origin"
    shutil.copytree(BASE, origin / "board")
    (origin / ".gitattributes").write_text("".join(f"*.{s} -text\n" for s in ("eprj3", "esch2", "epcb2", "epan2", "ecfg")))
    git(origin, "init", "-q", "-b", "main"), git(origin, "add", "-A"), git(origin, "commit", "-q", "-m", "起点")
    start = Project.load(origin / "board")
    note, repos = {"task": TASK, "started": time.strftime("%Y-%m-%d %H:%M:%S")}, {}
    try:
        for person in ("甲", "乙"):
            repo = folder / person
            git(folder, "clone", "-q", str(origin), person), git(repo, "checkout", "-q", "-b", person)
            edit(person, repo, note, start)
            git(repo, "push", "-q", "origin", person)
            repos[person] = repo
        if all(c["ok"] for p in ("甲", "乙") for c in note[p]["checks"]):
            first = plain_merge(origin, folder, start, note["甲"], note["乙"], None)
            note["git_merge"] = [first]
            if first["verdict"] == "只在工程索引上冲突":
                note["git_merge"] += [plain_merge(origin, folder, start, note["甲"], note["乙"], side) for side in TASK["resolve"]]
            note["eprj3_merge"] = ours_tool(tool, folder, repos, origin)
        else:
            note["git_merge"] = "两边的改动没有做成，没有往下判"
    except Exception as exc:            # 客户端中断等：照记，这次留着
        note["error"] = f"{type(exc).__name__}：{exc}"[:2000]
        raise
    finally:
        note["ended"] = time.strftime("%Y-%m-%d %H:%M:%S")
        (record / "record.json").write_text(json.dumps(note, ensure_ascii=False, indent=1), encoding="utf-8")
    for person in ("甲", "乙"):
        (record / f"{person}-changes.diff").write_text(git(repos[person], "diff", "HEAD~1", "HEAD", "--stat") + "\n\n" +
                                                      git(repos[person], "diff", "HEAD~1", "HEAD", "--", INDEX), encoding="utf-8")
    for step in note["git_merge"] if isinstance(note["git_merge"], list) else []:
        print("普通 git merge：", step["exit_code"], step["conflicted_files"], step.get("verdict"))
    print("本工具：", note.get("eprj3_merge", {}).get("exit_code"), note.get("eprj3_merge", {}).get("conflicts"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="经编辑器保存的两份改动交给普通 git merge")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--tool", type=Path, required=True)
    args = parser.parse_args()
    check_frozen(), check_tool(args.tool.resolve())
    print("开始", time.strftime("%Y-%m-%d %H:%M:%S"))
    main(args.work.resolve(), args.tool.resolve())
