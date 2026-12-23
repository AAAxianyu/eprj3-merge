"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from . import __version__, eda, output, resolve
from .merge import BadDecision, Result
from .observe import repour
from .project import Project
from .records import FormatError
from .semantics import same_new_net
from .verify import Verification, verify

# merge 的退出码；2 与 argparse 的用法错误一致
OK, CONFLICT, BAD_INPUT, NOT_VERIFIED, NO_CLIENT = range(5)


def cmd_inspect(args) -> int:
    """列出工程里的文档和各类记录的数量。"""
    project = Project.load(args.project)
    print(f"{project.index_name}：{len(project.sources)} 个源文件，另有 {len(project.others)} 个文件原样保留")
    for rel, src in project.sources.items():
        kinds = Counter(doc.doc_type for doc in src.documents)
        print(f"\n{rel}  " + "，".join(f"{k} {n}" for k, n in kinds.most_common()))
        for doc in src.documents:
            if doc.doc_type in ("PCB", "SCH_PAGE", "PANEL"):
                types = Counter(rec.type for rec in doc.live().values())
                print(f"  {doc.doc_type} {doc.uuid}：" + "，".join(f"{k} {n}" for k, n in types.most_common(8)))
    return 0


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


CONFIG = "eprj3-merge.json"


def load_policy(project: Project, args) -> dict:
    """合并策略：命令行优先，其次是工程目录里的 eprj3-merge.json。配置文件随工程一起合并，读合并后的那份。"""
    policy = {"renumber": False, "strict": False}
    raw = project.others.get(CONFIG)
    if raw is not None:
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except ValueError as exc:
            raise FormatError(f"{CONFIG} 不是合法 JSON：{exc}") from None
        if not isinstance(data, dict) or any(k not in policy or not isinstance(v, bool) for k, v in data.items()):
            raise FormatError(f"{CONFIG} 只接受 {'、'.join(policy)}，取值为 true 或 false")
        policy.update(data)
    policy.update({k: getattr(args, k) for k in policy if getattr(args, k) is not None})
    return policy


def note_joined(result, verification, strict: bool) -> None:
    """把复验里看到的同名新网络并进「需要确认」；strict 时记为冲突。"""
    known = [*(c.data for c in result.confirm), *(r for r in result.resolved if r["kind"] == "same-new-net")]
    for title, uuid, net, pins in (j for c in verification.checks for j in c.joined):
        mine = [d for d in known if (d["net"], d["scope"]) == (net, uuid)]
        for data in mine:
            data["pins"] = pins
        if not mine:
            same_new_net(result, title, uuid, net, f"两边各自新建了同名网络 {net}，合并后按名字相连（{title}）", strict, [], pins)


# 这两类可能要等编辑器给出网表才发现
LATE = ("net-split", "same-new-net")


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


def cmd_merge(args) -> int:
    """三方合并两份改动，复验通过才写出结果。"""
    base, ours, theirs = (Project.load(p) for p in (args.base, args.ours, args.theirs))
    out = Path(args.out)
    current = output.check_target(out, [base, ours, theirs])
    decisions = resolve.load(args.resolve) if args.resolve else {}
    result, sides = resolve.settle(base, ours, theirs, decisions, lambda merged: load_policy(merged, args))
    verification, retries = None, []
    if result.conflicts or args.no_verify:
        check_decisions(result, False, args)
    if result.conflicts:
        code, status = CONFLICT, f"有 {len(result.conflicts)} 处冲突，没有写出任何文件。"
    elif args.no_verify:
        code, status = OK, f"已合并到 {out}，**没有复验**。"
        if result.stale_pours:
            result.notes.append("两边都动过铜，铺铜填充已过期，打开后需要重铺：" + "、".join(result.stale_pours))
    else:
        try:
            if result.stale_pours:
                eda.retry_crashed(lambda: repour(result.project, result.stale_pours), "重铺铜", retries)
                result.notes.append("两边都动过铜，已用编辑器重铺：" + "、".join(result.stale_pours))
            verification = verify(base, ours, theirs, result, sides=sides)
            verification.retries[:0] = retries
            note_joined(result, verification, load_policy(result.project, args)["strict"])
            check_decisions(result, True, args)
            code, status = ((NOT_VERIFIED, "复验不通过，没有写出任何文件。") if not verification.ok
                            else (CONFLICT, f"有 {len(result.conflicts)} 处冲突，没有写出任何文件。") if result.conflicts
                            else (OK, f"已合并到 {out}，复验通过。"))
        except (eda.EdaError, OSError) as exc:
            code, status = NO_CLIENT, f"无法完成复验，没有写出任何文件：{exc}"
    if code == OK:
        output.write(result.project, out, current)
    report = output.as_dict(result, verification, status, code,
                            {"base": str(args.base), "ours": str(args.ours), "theirs": str(args.theirs), "out": str(out),
                             "resolve": args.resolve and str(args.resolve)},
                            args.argv)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(output.as_text(report))
    return code


def main(argv: list[str] | None = None) -> int:
    output.fix_console()
    parser = argparse.ArgumentParser(prog="eprj3-merge", description="嘉立创EDA .eprj3 工程的并行改动合并工具（开发中）")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(required=True, metavar="命令")
    for name, func in (("inspect", cmd_inspect), ("roundtrip", cmd_roundtrip)):
        cmd = sub.add_parser(name, help=func.__doc__.strip())
        cmd.add_argument("project", help="工程目录或其中的 .eprj3 文件")
        cmd.set_defaults(func=func)
    cmd = sub.add_parser("merge", help=cmd_merge.__doc__.strip(), formatter_class=argparse.RawDescriptionHelpFormatter,
                         description=cmd_merge.__doc__.strip(), epilog="""退出码：
  0  已写出合并结果
  1  有冲突，没有写出
  2  参数或输入有误
  3  复验不通过，没有写出
  4  客户端不可用或复验中断，没有写出""")
    cmd.add_argument("--base", required=True, help="两份改动共同的起点")
    cmd.add_argument("--ours", required=True, help="第一份改动；位号相撞时保留这一侧")
    cmd.add_argument("--theirs", required=True, help="第二份改动")
    cmd.add_argument("--out", required=True, help="输出目录：空目录，或与三份输入之一完全相同的工程目录")
    cmd.add_argument("--renumber", action=argparse.BooleanOptionalAction, help="两边新器件位号相撞时，把 theirs 的改成下一个空号")
    cmd.add_argument("--strict", action=argparse.BooleanOptionalAction, help="两边各自新建了同名网络时按冲突处理；默认放行，报告里列为需要确认")
    cmd.add_argument("--resolve", metavar="文件", help="冲突裁决文件：{冲突标识: ours / theirs / base / accept / stay / follow}")
    cmd.add_argument("--no-verify", action="store_true", help="不用编辑器复验，直接写出")
    cmd.add_argument("--json", metavar="文件", help="把机器可读的报告写到这个文件")
    cmd.set_defaults(func=cmd_merge)
    args = parser.parse_args(argv)
    args.argv = sys.argv[1:] if argv is None else list(argv)
    try:
        return args.func(args)
    except (FormatError, BadDecision, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
