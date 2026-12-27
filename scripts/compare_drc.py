#!/usr/bin/env python3
"""离线的碰撞检查与原生 DRC 逐对比较，需要客户端。

    python3 scripts/fetch_projects.py          先取公开工程
    python3 scripts/compare_drc.py             清单里标了 drc 的 4 个工程各跑一次，约 3 分钟
    python3 scripts/compare_drc.py --seed 2    换一组随机改动
    python3 scripts/compare_drc.py --all       清单里的全部工程，约 25 分钟

在真实的板子上随机挑一部分走线和过孔，一半给 ours、一半给 theirs，各自挪动一小段距离，造出大量碰撞。
**改动是随机造的，不是真实的设计。** 合并后，离线检查报出的每一对走线、过孔，应当正好是原生 DRC 里
间距为 0、一段来自 ours 一段来自 theirs、并且两份单边副本里都没有的那些。有任何一对对不上，退出码是 1。
位置分开比：中心线相交的比交点；没有相交、只是铜皮重叠的，重叠的是一段而不是一点，两边各取其中一点，可以不同。
客户端没有列出的 PCB 读不到 DRC，那上面的离线报出单列一栏，不算对不上。
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eprj3_merge import eda                                     # noqa: E402
from eprj3_merge.observe import Observation, observe            # noqa: E402
from eprj3_merge.output import fix_console                      # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.resolve import settle                          # noqa: E402
from eprj3_merge.space import copper, copper_layers             # noqa: E402

SHARE, FAR = 0.6, 25        # 挪动多少比例的走线和过孔；最多挪多远，单位 mil


def boards(project: Project):
    return [(rel, doc) for rel, src in project.sources.items() for doc in src.documents if doc.doc_type == "PCB"]


def scatter(path: Path, seed: int) -> tuple[list[Project], int]:
    """三份工程和挪动的条数。"""
    copies = [Project.load(path) for _ in range(3)]
    rng = random.Random(seed)
    plan = {}
    for rel, doc in boards(copies[0]):
        live = doc.live()
        for rid, rec in live.items():
            if copper(rec, copper_layers(live)) and rng.random() < SHARE:
                plan[rel, doc.key, rid] = rng.choice((1, 2)), rng.uniform(-FAR, FAR), rng.uniform(-FAR, FAR)
    for side in (1, 2):
        for rel, doc in boards(copies[side]):
            now = doc.live()
            for n, rec in enumerate(doc.records):
                who, dx, dy = plan.get((rel, doc.key, rec.id), (0, 0, 0))
                if who == side and now.get(rec.id) is rec:
                    doc.records[n] = rec.replace(body={k: round(v + (dx if k.endswith("X") else dy), 4) if k in (
                        "startX", "startY", "endX", "endY", "centerX", "centerY") else v for k, v in rec.body.items()})
    return copies, len(plan)


TOUCH = {"Safe Spacing", "Differential Pair Error"}      # 差分对的两根线碰在一起，DRC 报的是后者


def contacts(seen: Observation) -> dict[tuple, dict]:
    """原生 DRC 里间距为 0 的走线、过孔对，键是 (PCB uuid, 两条记录 id)。记录 id 只在一块 PCB 里唯一。"""
    return {(uuid, frozenset((v["obj1"], v["obj2"]))): v for uuid, items in seen.pcb_drc_items.items() for v in items.values()
            if v.get("errorType") in TOUCH and v.get("minDistance") == 0 and {v.get("obj1Type"), v.get("obj2Type")} <= {"Track", "Via"}}


def main() -> int:
    fix_console()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", action="append", help="只跑这个工程，可以重复")
    parser.add_argument("--all", action="store_true", help="跑清单里的全部工程")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    listed = json.loads((ROOT / "tests" / "projects.json").read_text(encoding="utf-8"))
    items = [i for i in listed if i["name"] in args.project] if args.project else listed if args.all else [i for i in listed if i.get("drc")]
    missing = [i["name"] for i in items if not (ROOT / "third_party" / "projects" / i["name"] / i["path"]).is_dir()]
    if missing:
        print(f"没有 {'、'.join(missing)}，先运行 scripts/fetch_projects.py", file=sys.stderr)
        return 2
    print("改动是随机造的，不是真实的设计。\n")
    print("| 工程 | 挪动的走线和过孔 | 离线报出 | 原生 DRC 报出 | 两者都有 | 只有离线 | 只有 DRC | 其中相交 | 交点最多相差 | 重叠处最多相差 "
          "| 客户端没列出的 PCB 上离线报出 |\n|---|---|---|---|---|---|---|---|---|---|---|")
    wrong = 0
    for item in items:
        copies, moved = scatter(ROOT / "third_party" / "projects" / item["name"] / item["path"], args.seed)
        result, _ = settle(*copies)
        found = {(c.target[1][0][1][1], frozenset(c.data["records"])): c for c in result.conflicts if c.kind == "overlap"}
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(eda.retry_crashed, lambda p=p: observe(p), "打开副本", []) for p in (*copies[1:], result.project)]
            seen = [job.result() for job in jobs]
        ours, theirs, merged = (contacts(s) for s in seen)
        mine = {pair: c.data for pair, c in found.items() if pair[0] in seen[2].pcbs}
        side = {(key[1], rid): who for (_, key, rid), who in result.origin.items() if key[0] == "PCB"}
        native = {pair: v["position"] for pair, v in merged.items()
                  if pair not in ours and pair not in theirs and {side.get((pair[0], rid)) for rid in pair[1]} == {"ours", "theirs"}}
        both = mine.keys() & native.keys()
        crossed = {pair for pair in both if "交点" in found[pair].detail}
        apart = [max((max(abs(mine[p][k] - native[p][k]) for k in "xy") for p in pairs), default=0) for pairs in (crossed, both - crossed)]
        wrong += len(mine.keys() ^ native.keys())
        print(f"| {item['name']} | {moved} | {len(mine)} | {len(native)} | {len(both)} | {len(mine) - len(both)} | {len(native) - len(both)} "
              f"| {len(crossed)} | {apart[0]:.4f} mil | {apart[1]:.1f} mil | {len(found) - len(mine)} |", flush=True)
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
