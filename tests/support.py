"""离线测试和编辑器测试共用的部分。"""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "examples")]
import cases                                                    # noqa: E402
from eprj3_merge import cli                                     # noqa: E402
from eprj3_merge.merge import attributes                        # noqa: E402


def snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def tags(project, rel):
    live = next(d for d in project.sources[rel].documents if d.doc_type in ("PCB", "SCH_PAGE")).live()
    return {a["Designator"].fields["value"]: a for a in attributes(live).values() if "Designator" in a}


class CommandCase(unittest.TestCase):
    """把一个用例的三份工程写到临时目录，再从命令行入口跑 merge。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_case(self, name, *options, out=None):
        for side, project in zip(("base", "ours", "theirs"), cases.CASES[name].build()):
            if not (self.root / side).exists():
                project.save(self.root / side)
        self.report = self.root / "report.json"
        args = ["merge", *(a for s in ("base", "ours", "theirs") for a in (f"--{s}", str(self.root / s))),
                "--out", str(out or self.root / "out"), "--json", str(self.report), *options]
        text = io.StringIO()
        with contextlib.redirect_stdout(text), contextlib.redirect_stderr(text):
            code = cli.main(args)
        return code, text.getvalue()
