"""拉取公开工程的脚本：用户 Git 配置里的地址改写（url.*.insteadOf）不能把清单里的地址改掉。

不联网：拿本机临时目录里的一个仓库当远端，用 file:// 地址；全局配置里写一条改写，把这个地址改到不存在的地方。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import fetch_projects                                           # noqa: E402


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, encoding="utf-8").stdout.strip()


class Rewrite(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        source = root / "source"
        (source / "工程").mkdir(parents=True)
        (source / "工程" / "a.txt").write_bytes(b"one\r\ntwo\n")
        (source / "other.txt").write_text("不检出", encoding="utf-8")
        git("init", "-q", str(source))
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("uploadpack.allowAnySHA1InWant", "true"),
                           ("uploadpack.allowFilter", "true"), ("core.autocrlf", "false")):
            git("-C", str(source), "config", key, value)
        git("-C", str(source), "add", "-A")
        git("-C", str(source), "commit", "-q", "-m", "x")
        url = source.as_uri() + "/"
        self.item = {"name": "demo", "url": url, "path": "工程", "commit": git("-C", str(source), "rev-parse", "HEAD"), "history": True}
        # 像把 https 改写成 SSH 那样，把这个地址的前缀改到一个不存在的地方
        config = root / "global.gitconfig"
        config.write_text(f'[url "{(root / "不存在").as_uri()}/"]\n\tinsteadOf = {root.as_uri()}/\n', encoding="utf-8")
        for patch in (mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}),
                      mock.patch.object(fetch_projects, "DEST", root / "projects"),
                      mock.patch.object(fetch_projects, "HISTORY", root / "history")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_rewrite_would_break_a_plain_fetch(self):
        """先确认这条改写真的生效：不加固定的 git fetch 取不到。"""
        bare = self.root / "plain.git"
        git("init", "-q", "--bare", str(bare))
        done = subprocess.run(["git", "-C", str(bare), "fetch", "-q", self.item["url"], self.item["commit"]], capture_output=True)
        self.assertNotEqual(done.returncode, 0)

    def test_projects_and_history_ignore_the_rewrite(self):
        self.assertEqual(fetch_projects.fetch(self.item), f"demo：{self.item['commit'][:10]}")
        checked = self.root / "projects" / "demo"
        self.assertEqual((checked / "工程" / "a.txt").read_bytes(), b"one\r\ntwo\n")
        self.assertFalse((checked / "other.txt").exists())
        self.assertEqual(fetch_projects.fetch(self.item), "demo：已存在")
        self.assertEqual(fetch_projects.fetch_history(self.item), f"demo 的历史：到 {self.item['commit'][:10]} 为止")
        self.assertEqual(fetch_projects.fetch_history(self.item), "demo 的历史：已存在")


if __name__ == "__main__":
    unittest.main()
