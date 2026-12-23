"""真实提交历史上的合并。三个有许可证的工程由 scripts/fetch_projects.py --history 拉取，没拉取的跳过。

这里的「两边」都是从一次真实提交造出来的，不是真实的分叉。
"""
import hashlib
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "examples")]
import cases                                                    # noqa: E402
import replay                                                   # noqa: E402
from eprj3_merge.merge import merge_projects                    # noqa: E402
from eprj3_merge.semantics import check                         # noqa: E402


class History(unittest.TestCase):
    def each_project(self):
        for item in replay.items():
            with self.subTest(item["name"]):
                if not replay.available(item):
                    self.skipTest(f"没有 {item['name']} 的提交历史，先运行 scripts/fetch_projects.py --history")
                yield item

    def test_a_change_on_one_side_or_on_both_gives_exactly_that_commit(self):
        """只有甲改、只有乙改、两边改得一样：合并结果都应当逐字节等于那次提交。"""
        for item in self.each_project():
            for before, after, x, y in replay.steps(item):
                for title, ours, theirs in (("只有 ours 改", y, x), ("只有 theirs 改", x, y), ("两边相同", y, y)):
                    with self.subTest(f"{before[:7]}→{after[:7]} {title}"):
                        result = check(merge_projects(x, ours, theirs), x, ours, theirs)
                        self.assertEqual(result.conflicts, [])
                        self.assertTrue(result.project.files() == y.files(), "与提交不同")

    def test_two_halves_of_a_commit_merge_back_into_it(self):
        """允许的不同只有一种：真实提交里存的自动编号已经过期，合并时更新成了当前的。"""
        stale = set()
        for item in self.each_project():
            for before, after, x, y in replay.steps(item):
                for mode in replay.MODES:
                    row = replay.replay(item["name"], before, after, x, y, mode)
                    if row["status"] != "不适用":
                        with self.subTest(f"{row['before']}→{row['after']} {mode}"):
                            self.assertEqual((row["status"], row["index_equal"], row["others_equal"]), ("自动合并", True, True))
                            self.assertIn(row["different_because"], (None, replay.STALE))
                            self.assertEqual(row["different_because"] is None, row["equal_records"] == row["changed_records"])
                            if row["different_because"]:
                                stale.add(row["after"])
        self.assertLessEqual(stale, {"6a975b7", "f23b8e1", "3c5d649"})


def digest() -> str:
    """全部用例和最小的历史工程，合并结果的总哈希。"""
    total = hashlib.sha256()
    todo = [case.build() for case in cases.CASES.values()]
    item, = [i for i in replay.items() if i["name"] == "optochess-v2"]
    if replay.available(item):
        halves = ((x, replay.split(x, y, mode)) for *_, x, y in replay.steps(item) for mode in replay.MODES)
        todo += [(x, *h) for x, h in halves if not isinstance(h, str)]
    for copies in todo:
        result = check(merge_projects(*copies), *copies, renumber=True)
        for name, data in sorted(result.project.files().items()):
            total.update(name.encode() + b"\0" + data)
        total.update(repr([(c.kind, c.where, c.what, c.detail) for c in result.conflicts]).encode())
    return f"{len(todo)} {total.hexdigest()}"


class Reproducible(unittest.TestCase):
    def test_same_input_gives_the_same_bytes_in_another_process(self):
        """换不同的哈希种子各跑一遍，集合的遍历顺序就会不同；结果里若有依赖顺序的地方会在这里露出来。"""
        runs = {subprocess.run([sys.executable, __file__, "digest"], env={**os.environ, "PYTHONHASHSEED": seed},
                               capture_output=True, encoding="utf-8", check=True).stdout for seed in ("1", "2", "3")}
        self.assertEqual(len(runs), 1)


if __name__ == "__main__":
    print(digest()) if sys.argv[1:] == ["digest"] else unittest.main()
