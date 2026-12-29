"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

from . import __version__, claims, doctor, draw, eda, gitrepo, mcp, output, resolve
from .merge import OURS, THEIRS, BadDecision, Result
from .observe import repour
from .output import reason
from .project import Project
from .records import FormatError, text_of
from .semantics import footprints_in_one_place, same_new_net
from .verify import Verification, unseen_names, verify

# merge 的退出码；2 与 argparse 的用法错误一致
OK, CONFLICT, BAD_INPUT, NOT_VERIFIED, NO_CLIENT = range(5)


def cmd_inspect(args) -> int:
    """列出工程里的图页、PCB 和上面的器件，以及各类记录的数量。"""
    project = Project.load(args.project)
    report = {"tool_version": __version__, "status": "读完了", "exit_code": OK, **claims.outline(project, args.only)}
    print(f"{project.index_name}：{len(project.sources)} 个源文件，另有 {len(project.others)} 个文件原样保留")
    for rel, src in project.sources.items():
        if args.only and not any(d["file"] == rel for d in report["documents"]):
            continue
        kinds = Counter(doc.doc_type for doc in src.documents)
        print(f"\n{rel}  " + "，".join(f"{k} {n}" for k, n in kinds.most_common()))
        for doc in (d for d in report["documents"] if d["file"] == rel):
            print(f"  {doc['type']} {doc['title']}（{doc['uuid']}）：" + "，".join(f"{k} {n}" for k, n in list(doc["records"].items())[:8]))
            if doc.get("parts"):
                print("    器件：" + "、".join(f"{p['designator'] or '（没有位号）'} ({p['x']:g},{p['y']:g})" for p in doc["parts"][:40])
                      + (f" 等 {len(doc['parts'])} 个" if len(doc["parts"]) > 40 else ""))
    for note in report["notes"]:
        print(f"\n提示：{note}")
    write_report(report, args)
    return OK


def cmd_roundtrip(args) -> int:
    """读入再序列化，逐字节与原文件比较；不写任何文件。"""
    path = Path(args.project)
    project = Project.load(path)
    root = path if path.is_dir() else path.parent
    files = project.files()
    bad = [rel for rel, data in files.items() if (root / rel).read_bytes() != data]
    for rel in bad:
        print(f"不一致：{rel}")
    count = sum(1 for src in project.sources.values() for _ in src.lines())
    print(f"{len(files)} 个文件、{count} 条记录，不一致 {len(bad)} 个")
    return 1 if bad else 0


def cmd_doctor(args) -> int:
    """检查这台机器能不能用：Python、客户端在不在、版本、能不能开无界面会话，逐项给出怎么修。"""
    eda.timeout = args.timeout

    def show_item(item) -> None:
        if isinstance(item, str):           # 等得久时的「还在等」
            print(item, file=sys.stderr, flush=True)
        else:
            print(f"[{item.state}] {item.name}：{item.found}" + (f"\n       怎么修：{item.fix}" if item.fix else ""), flush=True)

    try:
        with eda.waiting(show_item) as say:
            items = doctor.run(say)
    finally:
        left = eda.tidy()
    bad = [item.name for item in items if item.state == doctor.BAD]
    notes = doctor.about() + ([output.left_open(left)] if left else [])
    if [item.found for item in items if item.state == doctor.BAD] == [doctor.NOT_OPEN]:
        status = f"没有查完：客户端没有开着。{doctor.STARTS_ITSELF}。不带复验的合并（--no-verify）不需要客户端"
    else:
        status = ("要先修：" + "、".join(bad) + "。不带复验的合并（--no-verify）不需要客户端") if bad else "合并和复验都可以用。"
    for note in notes:
        print(f"提示：{note}")
    print(status)
    write_report({"tool_version": __version__, "status": status, "exit_code": NO_CLIENT if bad else OK,
                  "checks": [vars(item) for item in items], "notes": notes, "sessions_left_open": left}, args)
    return NO_CLIENT if bad else OK


def cmd_mcp(args) -> int:
    """启动 MCP 服务，由 Agent 所在的宿主运行，走标准输入输出。"""
    return mcp.serve()


CONFIG = "eprj3-merge.json"


def load_policy(project: Project, args) -> dict:
    """合并策略：命令行优先，其次是工程目录里的 eprj3-merge.json。配置文件随工程一起合并，读合并后的那份。"""
    policy = {"renumber": False, "strict": False}
    raw = project.others.get(CONFIG)
    if raw is not None:
        try:
            data = json.loads(text_of(raw, CONFIG))
        except FormatError:
            raise
        except ValueError as exc:
            raise FormatError(f"{CONFIG} 不是合法 JSON：{exc}") from None
        if not isinstance(data, dict) or any(k not in policy or not isinstance(v, bool) for k, v in data.items()):
            raise FormatError(f"{CONFIG} 只接受 {'、'.join(policy)}，取值为 true 或 false")
        policy.update(data)
    policy.update({k: getattr(args, k) for k in policy if getattr(args, k) is not None})
    return policy


def note_joined(result, verification, strict: bool) -> None:
    """把复验里看到的同名新网络并进「需要确认」；strict 时记为冲突。
    一边在原理图上、另一边在 PCB 上改成同一个名字的，也是这样处理。"""
    known = [*((c.where, c.data) for c in result.confirm), *((r["where"], r) for r in result.resolved if r["kind"] == "same-new-net")]
    for title, uuid, net, pins in (j for c in verification.checks for j in c.joined):
        mine = [d for where, d in known if (where, d["net"], d["scope"]) == (title, net, uuid)]
        for data in mine:
            data["pins"] = pins
        if not mine:
            same_new_net(result, title, uuid, net, f"两边各自新建了同名网络 {net}，合并后按名字相连（{title}）", strict, [], pins)
    for item in (r for c in verification.checks for r in c.renamed):
        same_new_net(result, "原理图与 PCB", item["pcb"], item["net"], item["text"], strict, item["places"], item["pins"],
                     target=("net", item["schematic"], item["pcb"], item["net"]))


# 这几类可能要等编辑器给出网表才发现
LATE = ("net-split", "net-join", "same-new-net")


def check_decisions(result: Result, verified: bool, args) -> None:
    """裁决文件里的每一条都要对上这次的某一处；对不上就不能写出结果。"""
    unknown = sorted(result.decisions.keys() - result.matched)
    late = [i for i in unknown if i.rsplit("-", 1)[0] in LATE] if not verified else []
    if len(unknown) > len(late):
        raise BadDecision("裁决文件里的标识和这次的冲突对不上，可能是输入改过了：" + "、".join(i for i in unknown if i not in late))
    if late and not result.conflicts:
        raise BadDecision("这些裁决要复验时才能核对，不能和 --no-verify 一起用：" + "、".join(late))
    if late:
        result.notes.append("这些裁决还没有核对，要等其余冲突解决、进入复验之后：" + "、".join(late))


def combine(base: Project, ours: Project, theirs: Project, args, extra=(), as_is=False) -> tuple[int, str, Result, Verification | None]:
    """合并并复验，不写任何文件。返回 (退出码, 一句话结论, 合并结果, 复验结果)。
    extra 是合并引擎以外发现的冲突；as_is 时，结果和某一边完全相同就不用复验。"""
    decisions = resolve.load(args.resolve) if args.resolve else {}
    named = Path(args.claims).read_bytes() if args.claims else None
    scope, said = claims.check(base, {OURS: (ours, args.ours_as), THEIRS: (theirs, args.theirs_as)}, named, args.claims or claims.CLAIMS)
    result, sides = resolve.settle(base, ours, theirs, decisions, lambda merged: load_policy(merged, args), scope)
    result.notes[:0] = said
    for conflict in extra:
        result.take(conflict)
        result.conflicts.append(conflict)
    same = as_is and not result.conflicts and result.project.files() in (ours.files(), theirs.files())
    if result.conflicts or args.no_verify or same:
        check_decisions(result, False, args)
    if result.conflicts:
        return CONFLICT, f"有 {len(result.conflicts)} 处冲突", result, None
    if same:
        return OK, "工程只有一边改过，直接取那一边，不用复验", result, None
    if args.no_verify:
        if result.stale_pours:
            result.notes.append("两边都动过铜，铺铜填充已过期，打开后需要重铺：" + "、".join(result.stale_pours))
        if note := footprints_in_one_place(result):
            result.notes.append(note)
        return OK, "**没有复验**", result, None
    verification, retries, start = None, [], time.monotonic()
    speak = lambda text: print(f"[{time.monotonic() - start:5.1f} 秒] {text}", file=sys.stderr, flush=True)
    eda.timeout = args.timeout
    try:
        with eda.waiting(speak, f"。每一步最多等 {args.timeout:g} 秒，还没有回应就自动重做一次") as say:
            if result.stale_pours:
                say("两边都动过铜，先用编辑器重铺：" + "、".join(result.stale_pours))
                eda.retry_crashed(lambda: repour(result.project, result.stale_pours), "重铺铜", retries, say)
                result.repoured, result.stale_pours = result.stale_pours, []
                result.notes.append("两边都动过铜，已用编辑器重铺：" + "、".join(result.repoured))
            verification = verify(base, ours, theirs, result, sides=sides, say=say)
        verification.retries[:0] = retries
        note_joined(result, verification, load_policy(result.project, args)["strict"])
        check_decisions(result, True, args)
        code, status = ((NOT_VERIFIED, "复验不通过") if not verification.ok
                        else (CONFLICT, f"有 {len(result.conflicts)} 处冲突") if result.conflicts else (OK, "复验通过"))
        if code == OK and verification.unseen:      # 没复验到的部分不能混在「通过」里；没有证据说明它错，默认不拦
            missed = f"有 {len(verification.unseen)} 份文档编辑器不列出，没有复验到：{unseen_names(verification.unseen)}"
            code, status = ((NOT_VERIFIED, f"复验不通过：{missed}（加了 --strict）") if load_policy(result.project, args)["strict"]
                            else (OK, f"复验通过；{missed}"))
        return code, status, result, verification
    except (eda.EdaError, OSError) as exc:
        if getattr(exc, "code", None) == eda.NOT_FOUND:
            result.notes.append("运行 eprj3-merge doctor，会逐项检查缺什么、怎么修")
        elif getattr(exc, "code", None) in (eda.NOT_READY, eda.UNSETTLED):
            result.notes.append("这不是冲突，也不是合并结果有问题，是客户端到时限还没有把工程准备好。没有准备好就不去读，所以没有结论。"
                                f"关掉一些占资源的程序，再运行一次这条命令；工程很大时可以用 --timeout 多等一会儿（这次每一步最多等 {args.timeout:g} 秒）")
        else:
            result.notes.append("这不是冲突，也不是合并结果有问题，是客户端中途出了状况。原样再运行一次这条命令就行；"
                                f"反复这样，就关掉一些占资源的程序，或者退出客户端重新打开；工程很大时也可以用 --timeout 多等一会儿（这次每一步最多等 {args.timeout:g} 秒）")
        if getattr(exc, "code", None) != eda.NOT_FOUND and (place := eda.slow_place()):
            result.notes.append(place)
        return NO_CLIENT, f"无法完成复验：{exc}", result, verification
    finally:                # 不管怎样结束，都关掉自己开的无界面会话；关不掉的写进报告
        if left := eda.tidy():
            result.left_open = left
            result.notes.append(output.left_open(left))


def describe(result: Result, verification: Verification | None, status: str, code: int, inputs: dict, args) -> dict:
    """JSON 报告；写了 --draw 就先把有坐标的冲突画成图。画不成只说一句，不影响结论。"""
    report = output.as_dict(result, verification, status, code, {**inputs, **who(args)}, args.argv)
    if args.draw:
        say = output.naming({OURS: args.ours_as, THEIRS: args.theirs_as})
        report["drawings"] = draw.save(result, verification, Path(args.draw), args.typed_draw, say, lambda text: print(text, file=sys.stderr))
    return report


def show(report: dict, args) -> None:
    """写出待填的裁决文件，打印报告，再写 JSON 报告。"""
    typed = args.typed_template         # 命令里原样写的路径；经 git 调用时，实际写的位置不一样
    if report["resolve_template"]:
        if typed:
            try:
                output.write_template(report["resolve_template"], args.resolve_template)
            except OSError as exc:
                print(f"待填的裁决文件没有写成：{reason(exc)}", file=sys.stderr)
                typed = None
        report["next_command"] = args.next_command(typed)
    report["inputs"]["resolve_template"] = typed if report["resolve_template"] else None
    print(output.as_text(report))
    write_report(report, args)


def write_report(report: dict, args) -> None:
    if args.json:
        try:
            output.check_report(args.json)          # 开头查过，但合并结果可能刚好写在这个位置
            Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        except (FormatError, OSError) as exc:       # 结果已经有了，退出码照旧
            print(f"报告没有写成：{reason(exc)}", file=sys.stderr)


def check_outputs(args) -> None:
    """--json、--resolve-template 指到别的文件上，或者 --draw 指到工程里面时，动手之前就拒绝。"""
    if getattr(args, "json", None):
        output.check_report(args.json)
    if getattr(args, "resolve_template", None):
        output.check_template(args.resolve_template, args.resolve)
    if getattr(args, "draw", None):
        draw.check_folder(args.draw, *(getattr(args, k) for k in ("base", "ours", "theirs", "out") if hasattr(args, "out")))


def who(args) -> dict:
    return {"resolve": args.resolve and str(args.resolve), "ours_as": args.ours_as, "theirs_as": args.theirs_as}


def failed(exc: Exception) -> int:
    """输入有误时说一句话；没料到的错误留下调用栈。都返回 2：解释器自己的 1 会被当成「有冲突」。"""
    if isinstance(exc, (FormatError, BadDecision, OSError)):
        print(f"错误：{reason(exc)}", file=sys.stderr)
    else:
        traceback.print_exc()
        print("错误：没有完成。输入里有读不懂的内容，或者是工具自己的缺陷；这不是冲突，请带上面的信息反馈。", file=sys.stderr)
    return BAD_INPUT


def cmd_merge(args) -> int:
    """三方合并两份改动，复验通过才写出结果。"""
    base, ours, theirs = (Project.load(p) for p in (args.base, args.ours, args.theirs))
    out = Path(args.out)
    current = output.check_target(out, [base, ours, theirs])
    code, status, result, verification = combine(base, ours, theirs, args)
    if code == OK:
        output.write(result.project, out, current)
    status = f"已合并到 {out}，{status}。" if code == OK else f"{status}。没有写出任何文件。"
    show(describe(result, verification, status, code, {"base": str(args.base), "ours": str(args.ours), "theirs": str(args.theirs), "out": str(out)}, args), args)
    return code


def merge_commits(repo: gitrepo.Repo, commits: tuple[str, str, str], names: tuple[str, str, str], args) -> tuple[int, str, dict, str | None]:
    """合并三个提交里的同一个工程，返回 (退出码, 一句话结论, 报告, 结果的 Git 树)；不成功时没有树。"""
    todo = gitrepo.plan(repo, commits)
    blocked = gitrepo.blocked(repo, *todo.trees)
    if blocked:
        raise gitrepo.GitError("工作区里有没纳入版本库的文件，会被合并结果盖掉，先挪走：" + "、".join(blocked[:5]))
    result, verification, project = Result(None), None, None
    if todo.root is not None:
        sides = [repo.project(tree, todo.root, name) for tree, name in zip(todo.trees, names)]
        code, status, result, verification = combine(*sides, args, todo.conflicts, as_is=True)
        project = result.project
    else:
        if args.resolve:
            raise BadDecision("这次没有工程要合并，裁决文件用不上")
        result.conflicts = todo.conflicts
        code, status = (CONFLICT, f"有 {len(result.conflicts)} 处冲突") if result.conflicts else (OK, "工程没有要合并的改动")
    result.notes[:0] = todo.notes
    tree = gitrepo.merged_tree(repo, todo, project) if code == OK else None
    inputs = {**dict(zip(("base", "ours", "theirs"), commits)), "project": todo.root}
    return code, status, describe(result, verification, status, code, inputs, args), tree


def guess_names(repo: gitrepo.Repo, base: str, args, ours: str | None, theirs: str | None) -> None:
    """没有写明两边各是谁时，分支名和认领范围里的名字相同就对上；远端分支去掉远端的名字再比。"""
    remotes = repo.text("remote").split()
    known = claimed_names(repo, base, args.claims)
    for option, branch in (("ours_as", ours), ("theirs_as", theirs)):
        if branch and getattr(args, option) is None:
            head, _, rest = branch.partition("/")
            setattr(args, option, next((n for n in (branch, rest if head in remotes else None) if n in known), None))


def claimed_names(repo: gitrepo.Repo, commit: str, file: str | None) -> set[str]:
    if file:
        return set(claims.load(Path(file).read_bytes(), file))
    found = [e.sha for name, e in repo.tree(commit).items() if name.rpartition("/")[2] == claims.CLAIMS]
    return set().union(*(claims.load(raw) for raw in repo.blobs(found))) if found else set()


def cmd_scope(args) -> int:
    """检查一份副本的改动有没有越出认领范围，供提交前自查；不合并，不用编辑器。"""
    copy = Project.load(args.copy)
    if Path(args.base).exists():
        base, start = Project.load(args.base), str(args.base)
    else:
        try:
            repo = gitrepo.Repo(args.copy if Path(args.copy).is_dir() else Path(args.copy).parent)
            head, start = repo.commit("HEAD"), repo.commit(args.base)
        except gitrepo.GitError as exc:
            raise FormatError(f"--base {args.base}：没有这个目录，也不能当作分支来用（{exc}）") from None
        commit = repo.merge_base(head, start)
        folder = Path(args.copy).resolve()
        root = (folder if folder.is_dir() else folder.parent).relative_to(repo.root.resolve()).as_posix()
        base = repo.project(repo.tree(commit), "" if root == "." else root, f"分叉点 {commit[:12]}")
        start = f"和 {args.base} 的分叉点 {commit[:12]}"
        args.name = args.name or (repo.branch() if repo.branch() in claimed_names(repo, commit, args.claims) else None)
    if not args.name:
        raise FormatError("要用 --as 写明这份副本是认领范围里的谁")
    named = Path(args.claims).read_bytes() if args.claims else None
    found, notes = claims.check(base, {args.name: (copy, args.name)}, named, args.claims or claims.CLAIMS)
    if args.json:
        report = {"tool_version": __version__, "status": "越界" if found else "没有越界", "exit_code": CONFLICT if found else OK, "base": start, "copy": str(args.copy), "person": args.name,
                  "findings": [{"kind": c.kind, "where": c.where, "what": c.what, "detail": c.detail, **c.data} for c in found], "notes": notes}
        write_report(report, args)
    for n, c in enumerate(found, 1):
        print(f"  {n}. {c.what}\n     {c.where}\n     {c.detail}")
    for note in notes:
        print(f"提示：{note}")
    against = start if start.startswith("和") else f" {start}"
    print(f"{args.name} 的改动有 {len(found)} 处越界（对照{against}）。" if found else f"{args.name} 的改动没有越界（对照{against}）。")
    return CONFLICT if found else OK


def merge_message(name: str, branch: str | None, status: str, report: dict) -> str:
    into = f" into {branch}" if branch and branch not in ("main", "master") else ""
    lines = [f"Merge branch '{name}'{into}", "", f"eprj3-merge {__version__}：{status.replace('*', '')}"]
    lines += [f"- {c['name']}：{c['summary']}" for c in (report["verification"] or {}).get("checks", [])]
    if report["resolved"]:
        lines += ["", "按裁决文件处理："] + [f"- {r['what']}：{r['take']}（{r['id']}）" for r in report["resolved"]]
    return "\n".join(lines) + "\n"


def cmd_git_merge(args) -> int:
    """在 Git 仓库里把另一个分支上的工程改动合并进当前分支，自动取共同基线。"""
    repo = gitrepo.Repo()
    repo.check_clean()
    ours, theirs = repo.commit("HEAD"), repo.commit(args.branch)
    base = repo.merge_base(ours, theirs, args.base)
    if base == theirs:
        print(f"当前分支已经包含 {args.branch}，没有要合并的。")
        return OK
    guess_names(repo, base, args, repo.branch(), args.branch)
    code, status, report, tree = merge_commits(repo, (base, ours, theirs), ("共同基线", "当前分支", args.branch), args)
    if code == OK:
        ahead = base == ours and tree == repo.text("rev-parse", theirs + "^{tree}")
        if ahead:
            repo.run("merge", "--ff-only", "--quiet", theirs)
            commit = theirs
        else:
            commit = gitrepo.advance(repo, tree, (ours, theirs), args.message or merge_message(args.branch, repo.branch(), status, report))
        report["inputs"]["commit"] = commit
        report["status"] = (f"当前分支没有新提交，已快进到 {args.branch}（{commit[:12]}）。" if ahead
                            else f"已生成合并提交 {commit[:12]}，{status}。")
    else:
        report["status"] = f"{status}。没有生成提交，工作区和暂存区没有动过。"
    show(report, args)
    return code


def strategy(argv: list[str] | None = None) -> int:
    """git merge -s eprj3 的入口。git 给的参数是：选项（来自 -X）、共同基线、--、当前分支、对方分支。

    退出码 0 是合好了，由 git 生成提交；2 是没有合成，git 会恢复到合并之前。有冲突时也用 2 而不用 1：
    1 会让仓库停在「合并到一半」，而冲突并没有写进文件，用户接着 git commit 就把对方的改动丢了。
    """
    output.fix_console()
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="git merge -s eprj3", description=strategy.__doc__.splitlines()[0])
    parser.add_argument("--base", metavar="提交", help="有不止一个共同基线时，写明用哪一个")
    add_merge_options(parser)
    parser.add_argument("bases", nargs="*")
    cut = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:cut])
    args.argv, args.typed_template, args.typed_draw = argv, args.resolve_template, args.draw
    for name in ("resolve", "resolve_template", "draw", "json", "claims"):        # git 在仓库顶层运行策略，相对路径要从用户所在的目录算
        if getattr(args, name):
            setattr(args, name, os.path.join(os.environ.get("GIT_PREFIX", ""), getattr(args, name)))
    heads = argv[cut + 1:]
    try:
        if len(heads) != 2:
            raise gitrepo.GitError("一次只能合并一个分支" if len(heads) > 2 else "这个命令由 git merge -s eprj3 调用，不能直接运行")
        check_outputs(args)
        repo = gitrepo.Repo()
        repo.check_clean()
        ours, theirs = map(repo.commit, heads)
        name = os.environ.get(f"GITHEAD_{theirs}") or "<分支>"
        options = [word for word in argv[:cut] if word.startswith("--")]        # 其余的是共同基线
        args.next_command = lambda typed: output.strategy_command(output.next_command(options, typed, bare=True), name)
        base = repo.merge_base(ours, theirs, args.base)
        guess_names(repo, base, args, repo.branch(), os.environ.get(f"GITHEAD_{theirs}"))
        code, status, report, tree = merge_commits(repo, (base, ours, theirs), ("共同基线", "当前分支", "对方分支"), args)
        if code == OK:
            repo.run("read-tree", "-m", "-u", ours, tree)
        report["status"] = f"{status}。" if code == OK else f"{status}。没有合并，由 git 恢复到合并之前。"
        report["renumber_command"] = report["renumber_command"] and output.strategy_command([*options, "--renumber"], name)
        show(report, args)
        return 0 if code == OK else 2
    except Exception as exc:        # 不能以 1 退出，git 会停在合并到一半
        return failed(exc)


def seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = 0
    if not 1 <= value <= 86400:
        raise argparse.ArgumentTypeError(f"{text!r} 不是 1 到 86400 之间的秒数（环境变量 {eda.TIMEOUT_VARIABLE} 也一样）")
    return value


def add_timeout(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--timeout", metavar="秒", type=seconds, default=os.environ.get(eda.TIMEOUT_VARIABLE) or eda.DEFAULT_TIMEOUT,
                     help=f"客户端每一步最多等多久，默认 {eda.DEFAULT_TIMEOUT:g}；也可以用环境变量 {eda.TIMEOUT_VARIABLE} 设置")


def add_merge_options(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--renumber", action=argparse.BooleanOptionalAction, help="两边新器件位号相撞时，把 theirs 的改成下一个空号")
    cmd.add_argument("--strict", action=argparse.BooleanOptionalAction,
                     help="两边各自新建了同名网络时按冲突处理；合并改过的文档编辑器不列出、没有复验到时不写出，退出码 3。默认都放行，报告里列出")
    cmd.add_argument("--resolve", metavar="文件", help="冲突裁决文件：{冲突标识: ours / theirs / base / accept / stay / follow}，空着的等于没有决定")
    cmd.add_argument("--resolve-template", metavar="文件", help="有冲突时写出待填的裁决文件，每处一行；已经用 --resolve 决定过的会带上")
    cmd.add_argument("--draw", metavar="目录", help="把 PCB 上有坐标的冲突各画一张 SVG，写进这个目录：走线相碰、器件叠放、复验里新增的 DRC 违例")
    cmd.add_argument("--ours-as", metavar="名字", help="ours 是认领范围里的谁；写明了才检查这一边有没有越界")
    cmd.add_argument("--theirs-as", metavar="名字", help="theirs 是认领范围里的谁")
    cmd.add_argument("--claims", metavar="文件", help=f"认领范围文件，默认用基线工程里的 {claims.CLAIMS}")
    cmd.add_argument("--no-verify", action="store_true", help="不用编辑器复验，直接写出")
    add_timeout(cmd)
    cmd.add_argument("--json", metavar="文件", help="把机器可读的报告写到这个文件")


EXIT_CODES = """退出码：
  0  已写出合并结果
  1  有冲突，没有写出
  2  参数或输入有误，或者程序出错，没有写出
  3  复验不通过，没有写出
  4  客户端不可用或复验中断，没有写出；中断的可以原样再运行一次"""


def main(argv: list[str] | None = None) -> int:
    output.fix_console()
    parser = argparse.ArgumentParser(prog="eprj3-merge", description="嘉立创EDA .eprj3 工程的并行改动合并工具")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(required=True, metavar="命令")
    for name, func in (("inspect", cmd_inspect), ("roundtrip", cmd_roundtrip)):
        cmd = sub.add_parser(name, help=func.__doc__.strip())
        cmd.add_argument("project", help="工程目录或其中的 .eprj3 文件")
        cmd.set_defaults(func=func)
        if func is cmd_inspect:
            cmd.add_argument("--only", metavar="标题", help="只看这一份图页或 PCB，写标题、文件路径或 uuid")
            cmd.add_argument("--json", metavar="文件", help="把机器可读的结果写到这个文件")
    cmd = sub.add_parser("doctor", help=cmd_doctor.__doc__.strip(), description=cmd_doctor.__doc__.strip(),
                         formatter_class=argparse.RawDescriptionHelpFormatter, epilog="退出码：\n  0  合并和复验都可以用\n  4  有要修的")
    add_timeout(cmd)
    cmd.add_argument("--json", metavar="文件", help="把机器可读的结果写到这个文件")
    cmd.set_defaults(func=cmd_doctor)
    cmd = sub.add_parser("mcp", help=cmd_mcp.__doc__.strip(), description=cmd_mcp.__doc__.strip())
    cmd.set_defaults(func=cmd_mcp)

    def merging(name: str, func) -> argparse.ArgumentParser:
        cmd = sub.add_parser(name, help=func.__doc__.strip(), formatter_class=argparse.RawDescriptionHelpFormatter,
                             description=func.__doc__.strip(), epilog=EXIT_CODES)
        cmd.set_defaults(func=func)
        return cmd

    cmd = sub.add_parser("scope", help=cmd_scope.__doc__.strip(), description=cmd_scope.__doc__.strip(),
                         formatter_class=argparse.RawDescriptionHelpFormatter, epilog="退出码：\n  0  没有越界\n  1  有越界\n  2  参数或输入有误")
    cmd.add_argument("copy", help="要检查的工程目录")
    cmd.add_argument("--base", required=True, metavar="目录或分支", help="对照的起点：另一份工程目录，或者要合并进去的分支（取和它的分叉点）")
    cmd.add_argument("--as", dest="name", metavar="名字", help="这份副本是认领范围里的谁；在 Git 仓库里，默认取和当前分支同名的那个")
    cmd.add_argument("--claims", metavar="文件", help=f"认领范围文件，默认用起点工程里的 {claims.CLAIMS}")
    cmd.add_argument("--json", metavar="文件", help="把机器可读的结果写到这个文件")
    cmd.set_defaults(func=cmd_scope)

    cmd = merging("merge", cmd_merge)
    cmd.add_argument("--base", required=True, help="两份改动共同的起点")
    cmd.add_argument("--ours", required=True, help="第一份改动；位号相撞时保留这一侧")
    cmd.add_argument("--theirs", required=True, help="第二份改动")
    cmd.add_argument("--out", required=True, help="输出目录：空目录，或与三份输入之一完全相同的工程目录")
    add_merge_options(cmd)
    cmd = merging("git-merge", cmd_git_merge)
    cmd.add_argument("branch", help="要合并进来的分支或提交；当前分支是 ours，它是 theirs")
    cmd.add_argument("--base", metavar="提交", help="共同基线，默认自动取；两个分支互相合并过、有不止一个时要写明")
    cmd.add_argument("-m", "--message", help="合并提交的说明")
    add_merge_options(cmd)
    args = parser.parse_args(argv)
    args.argv = sys.argv[1:] if argv is None else list(argv)
    args.typed_template, args.typed_draw = getattr(args, "resolve_template", None), getattr(args, "draw", None)
    args.next_command = lambda typed: output.next_command(args.argv, typed)
    try:
        check_outputs(args)
        return args.func(args)
    except Exception as exc:
        return failed(exc)


if __name__ == "__main__":
    sys.exit(main())
