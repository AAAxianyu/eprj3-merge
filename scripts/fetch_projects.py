#!/usr/bin/env python3
"""按提交哈希拉取测试用的公开工程到 third_party/projects/。

    python3 scripts/fetch_projects.py              只取测试用的那一次提交，25 个工程，检出后约 280 MB
    python3 scripts/fetch_projects.py --history    再取其中三个工程的提交历史，多约 58 MB，合计约 340 MB，历史重放要用

清单在 tests/projects.json。只检出工程所在目录，不执行其中任何代码；历史存成不检出的裸库，放在 third_party/history/。
这些工程不随本仓库分发，许可证以各自仓库为准。
"""
import argparse
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eprj3_merge.output import fix_console      # noqa: E402

DEST = ROOT / "third_party" / "projects"
HISTORY = ROOT / "third_party" / "history"


def git(repo: Path, *args: str, url: str = "") -> str:
    # autocrlf 和 symlinks 固定下来，保证检出的字节与仓库里的一致。
    # 用户的 Git 配置可能用 url.<别处>.insteadOf 把 https 地址改写成 SSH，没配好就取不到。Git 只改写一次，
    # 取匹配得最长的那条；把清单里的整个地址映射成它自己，比任何前缀都长，地址就原样不动。
    pin = ["-c", f"url.{url}.insteadOf={url}"] if url else []
    cmd = ["git", "-c", "core.autocrlf=false", "-c", "core.symlinks=false", *pin, "-C", str(repo), *args]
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
    git(repo, "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", item["commit"], url=item["url"])
    git(repo, "checkout", "-q", "--detach", item["commit"], url=item["url"])     # 部分克隆检出时还要回远端取文件内容
    return f"{item['name']}：{item['commit'][:10]}"


def fetch_history(item: dict) -> str:
    repo = HISTORY / f"{item['name']}.git"
    if repo.is_dir():
        try:
            git(repo, "cat-file", "-e", item["commit"] + "^{commit}")
            return f"{item['name']} 的历史：已存在"
        except subprocess.CalledProcessError:
            pass
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "--bare")
    git(repo, "fetch", "-q", "--no-tags", item["url"], f"{item['commit']}:refs/heads/pinned", url=item["url"])
    return f"{item['name']} 的历史：到 {item['commit'][:10]} 为止"


def main() -> int:
    fix_console()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--history", action="store_true", help="同时取提交历史")
    args = parser.parse_args()
    items = json.loads((ROOT / "tests" / "projects.json").read_text(encoding="utf-8"))
    failed = 0
    with ThreadPoolExecutor(4) as pool:
        jobs = [(i, pool.submit(fetch, i)) for i in items]
        jobs += [(i, pool.submit(fetch_history, i)) for i in items if args.history and i.get("history")]
        for item, job in jobs:
            try:
                print(job.result())
            except subprocess.CalledProcessError as exc:
                failed += 1
                print(f"{item['name']}：失败 {exc.stderr.strip()[-300:]}", file=sys.stderr)
    if failed:
        print("取不到时，可以先不用自己的全局 Git 配置再试一次（不改配置文件，只对这一次有效）：\n"
              "  Windows 的 cmd：set GIT_CONFIG_GLOBAL=NUL，PowerShell：$env:GIT_CONFIG_GLOBAL=\"NUL\"，再运行本脚本\n"
              "  macOS 和 Linux：GIT_CONFIG_GLOBAL=/dev/null python3 scripts/fetch_projects.py\n"
              "全局配置里的代理设置这时也不生效；要走代理的，用 HTTPS_PROXY 环境变量。", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
