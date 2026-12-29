"""离线测试和编辑器测试共用的部分。"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "examples")]
import cases                                                    # noqa: E402
from eprj3_merge import cli                                     # noqa: E402
from eprj3_merge.merge import attributes                        # noqa: E402

# 只在别的系统上有意义的测试，跳过的理由以它开头。一键验收认这个开头，记成「不适用」，不算没跑成；要和 scripts/acceptance.py 里的一样
ELSEWHERE = "这个系统上不适用："


def only_on(here: bool, why: str):
    """只在某些系统上有意义的测试：here 为假时跳过。缺 git、没拉取公开工程这类跳过不用它，那些仍算没跑成。"""
    return unittest.skipUnless(here, ELSEWHERE + why)


def fake_client(folder: Path, name: str, body: str) -> Path:
    """一段 Python 写的假客户端，返回放进 LCEDA_CLI 的路径。

    macOS 和 Linux 上是带 #! 的可执行文件。Windows 不认 #!，也不能直接运行 .py，就另写一个 .cmd，
    用现在这个解释器去运行同一段代码；标准输入输出照样接通，参数原样转过去。
    cmd.exe 按 OEM 代码页读 .cmd，名字用英文，路径里的 % 要写两遍。"""
    script = folder / f"{name}.py"
    script.write_text("import sys\nfor s in (sys.stdin, sys.stdout):\n    s.reconfigure(encoding='utf-8')\n" + body, encoding="utf-8")
    if os.name == "nt":
        wrapper = folder / f"{name}.cmd"
        quote = lambda path: '"' + str(path).replace("%", "%%") + '"'
        wrapper.write_text(f"@{quote(sys.executable)} {quote(script)} %*\r\n", encoding="oem")
        return wrapper
    runnable = folder / name
    runnable.write_text(f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"), encoding="utf-8")
    runnable.chmod(0o755)
    return runnable


# 假客户端记事用：note() 记一件，events() 按先后读出全部。复验时几个假客户端同时在跑，共用一个文件会丢行（Windows 上追加不是一步做完的），
# 也会读到别人写了一半的行（Linux 上遇到过），所以每件事各写一个文件，写完再改名。
JOURNAL = r'''
import json, os, time, uuid
def note(**event):
    os.makedirs(os.environ["FAKE_LOG"], exist_ok=True)
    name = os.path.join(os.environ["FAKE_LOG"], f"{time.time_ns():020d}-{uuid.uuid4().hex}")
    with open(name + ".tmp", "w", encoding="utf-8") as f:
        json.dump(event, f, ensure_ascii=False)
    os.rename(name + ".tmp", name + ".json")

def events():
    folder, found = os.environ["FAKE_LOG"], []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(".json"):
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                found.append(json.load(f))
    return found
'''


def journal(folder: Path) -> list[dict]:
    """假客户端记下的事，按先后。"""
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]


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
