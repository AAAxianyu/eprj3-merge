"""工程目录的读写。前半用构造样例，后半用公开真实工程。

真实工程先用 scripts/fetch_projects.py 拉取；没有拉取时对应测试跳过。
"""
import json
import tempfile
import unittest
from pathlib import Path

from eprj3_merge.project import Project
from eprj3_merge.records import FormatError

ROOT = Path(__file__).resolve().parents[1]
REAL = json.loads((ROOT / "tests" / "projects.json").read_text(encoding="utf-8"))
PCB = b'{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"p1"}'


def snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts}


class Layout(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "in"
        (self.root / "pcb").mkdir(parents=True)
        (self.root / "demo.eprj3").write_bytes(b'{"pcbs": {}}\n')
        (self.root / "pcb" / "PCB1.epcb2").write_bytes(PCB)
        (self.root / "logo.png").write_bytes(b"\x89PNG\x00\xff")

    def test_load_from_directory_or_index(self):
        for path in (self.root, self.root / "demo.eprj3"):
            project = Project.load(path)
            self.assertEqual(list(project.sources), ["pcb/PCB1.epcb2"])
            self.assertEqual(list(project.others), ["logo.png"])

    def test_save_copies_every_file(self):
        out = self.root.parent / "out"
        Project.load(self.root).save(out)
        self.assertEqual(snapshot(out), snapshot(self.root))

    def test_save_refuses_non_empty_directory(self):
        with self.assertRaises(FileExistsError):
            Project.load(self.root).save(self.root)

    def test_git_directory_is_ignored(self):
        (self.root / ".git").mkdir()
        (self.root / ".git" / "HEAD").write_bytes(b"x")
        self.assertNotIn(".git/HEAD", Project.load(self.root).files())

    def test_symlink_and_missing_index_are_rejected(self):
        (self.root / "link").symlink_to(self.root / "logo.png")
        with self.assertRaisesRegex(FormatError, "符号链接"):
            Project.load(self.root)
        (self.root / "link").unlink()
        (self.root / "demo.eprj3").unlink()
        with self.assertRaisesRegex(FormatError, "索引"):
            Project.load(self.root)

    def test_error_names_the_file(self):
        (self.root / "pcb" / "PCB1.epcb2").write_bytes(b"<<<<<<< HEAD\n")
        with self.assertRaisesRegex(FormatError, "PCB1.epcb2：第 1 行"):
            Project.load(self.root)


class RealProjects(unittest.TestCase):
    """读入再写出，逐字节一致；同时确认内容真的被解析，而不只是原样搬运。"""

    def check(self, item):
        root = ROOT / "third_party" / "projects" / item["name"] / item["path"]
        if not root.is_dir():
            self.skipTest("未拉取，先运行 scripts/fetch_projects.py")
        before = snapshot(root)
        project = Project.load(root)
        with tempfile.TemporaryDirectory() as tmp:
            project.save(Path(tmp) / "out")
            after = snapshot(Path(tmp) / "out")
        self.assertEqual(sorted(after), sorted(before))
        self.assertEqual([name for name in before if before[name] != after[name]], [])

        kinds, bad = set(), []
        for rel, src in project.sources.items():
            raw = before[rel]
            self.assertEqual(len(src.documents), raw.count(b'{"type":"DOCHEAD"'), rel)
            self.assertEqual(sum(1 for _ in src.lines()), raw.count(b"\n") + (not raw.endswith(b"\n")), rel)
            src.by_key()
            for doc in src.documents:
                kinds.add(doc.doc_type)
                for rec in doc.live().values():
                    try:
                        self.assertIsNotNone(rec.body, f"{rel} {rec!r}")
                    except FormatError as exc:
                        bad.append(f"{rel}：{exc}")
        self.assertLessEqual({"PCB", "SCH_PAGE"}, kinds)
        # 上游文件里本来就有的坏行，个数记在清单里
        self.assertEqual(len(bad), item.get("bad_payloads", 0), bad)


for _item in REAL:
    setattr(RealProjects, "test_" + _item["name"].replace("-", "_"),
            lambda self, item=_item: self.check(item))


if __name__ == "__main__":
    unittest.main()
