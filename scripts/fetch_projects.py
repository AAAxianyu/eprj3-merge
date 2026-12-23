#!/usr/bin/env python3
"""按提交哈希拉取测试用的公开工程到 third_party/projects/。

清单在 tests/projects.json。只检出工程所在目录，不执行其中任何代码。
这些工程不随本仓库分发，许可证以各自仓库为准。
"""
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "third_party" / "projects"


def git(repo: Path, *args: str) -> str:
    # autocrlf 和 symlinks 固定下来，保证检出的字节与仓库里的一致
    cmd = ["git", "-c", "core.autocrlf=false", "-c", "core.symlinks=false", "-C", str(repo), *args]
    return subprocess.run(cmd, check=True, capture_output=True, encoding="utf-8").stdout.strip()


def fetch(item: dict) -> str:
    repo = DEST / item["name"]
    if (repo / item["path"]).is_dir() and git(repo, "rev-parse", "HEAD") == item["commit"]:
        return f"{item['name']}：已存在"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    git(repo, "config", "remote.origin.url", item["url"])
    git(repo, "config", "remote.origin.promisor", "true")
    git(repo, "config", "remote.origin.partialclonefilter", "blob:none")
    git(repo, "sparse-checkout", "set", "--no-cone", f"/{item['path']}/")
    git(repo, "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", item["commit"])
    git(repo, "checkout", "-q", "--detach", item["commit"])
    return f"{item['name']}：{item['commit'][:10]}"


def main() -> int:
    items = json.loads((ROOT / "tests" / "projects.json").read_text(encoding="utf-8"))
    failed = 0
    with ThreadPoolExecutor(4) as pool:
        for item, job in [(i, pool.submit(fetch, i)) for i in items]:
            try:
                print(job.result())
            except subprocess.CalledProcessError as exc:
                failed += 1
                print(f"{item['name']}：失败 {exc.stderr.strip()[-300:]}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
