"""docs/agents.md 里各宿主的接入样例：格式对、启动的是这个服务，每个宿主都标明实测到哪一步。

这里只做离线的格式检查，不启动任何宿主。"""
import json
import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "agents.md"
TESTED, FORMAT_ONLY = "已实测", "只校验了格式，未在该宿主实测"
HOSTS = {"Claude Code": TESTED, "Codex": TESTED, "Claude Desktop": FORMAT_ONLY, "Cursor": FORMAT_ONLY, "Trae": FORMAT_ONLY, "Cline": FORMAT_ONLY}


def section() -> str:
    text = DOC.read_text(encoding="utf-8")
    return text[text.index("### 接到各宿主\n"):text.index("\n## ", text.index("### 接到各宿主\n"))]


class Hosts(unittest.TestCase):
    def test_every_host_says_how_far_it_was_tested(self):
        """表里和小标题里的说法一致，只用两种说法；已实测的只有 Claude Code 和 Codex。"""
        text = section()
        headings = dict(re.findall(r"^#### (.+?)（(.+?)）$", text, re.M))
        rows = {cells[0]: cells[1] for cells in (
            [c.strip() for c in line.strip("|").split("|")] for line in text.splitlines() if line.startswith("| ") and "---" not in line)}
        rows.pop("宿主")
        self.assertEqual(headings, HOSTS)
        self.assertEqual({host: label.split("（")[0] for host, label in rows.items()}, HOSTS)

    def test_samples_parse_and_start_this_server(self):
        blocks = re.findall(r"^#### (.+?)（.+?）\n\n```(json|toml)\n(.*?)```", section(), re.M | re.S)
        self.assertEqual([host for host, _, _ in blocks], list(HOSTS))
        for host, kind, body in blocks:
            with self.subTest(host):
                servers = json.loads(body)["mcpServers"] if kind == "json" else tomllib.loads(body)["mcp_servers"]
                self.assertEqual(list(servers), ["eprj3-merge"])
                server = servers["eprj3-merge"]
                self.assertEqual(Path(server["command"]).name, "eprj3-merge")
                self.assertEqual(server["args"], ["mcp"])

    def test_module_path_comes_with_the_safe_path(self):
        """凡是教人设 PYTHONPATH 的地方，同一段里都要设 PYTHONSAFEPATH，不然当前目录里的文件会被当成程序执行。"""
        found = 0
        for file in (ROOT / "README.md", *(ROOT / "docs").glob("*.md"), *(ROOT / "skills").rglob("*.md"), *(ROOT / "trials").glob("*.md")):
            for block in file.read_text(encoding="utf-8").split("\n\n"):
                if re.search(r"PYTHONPATH\W*[=:]|环境变量.*`PYTHONPATH`", block):
                    found += 1
                    self.assertIn("PYTHONSAFEPATH", block, file.name)
        self.assertGreaterEqual(found, 3)

    def test_skill_folder_matches_its_name(self):
        """多数宿主要求目录名和 SKILL.md 里的 name 一样；表里写的目录也都以这个名字结尾。"""
        folder, = (ROOT / "skills").iterdir()
        name = re.search(r"^name: (.+)$", (folder / "SKILL.md").read_text(encoding="utf-8"), re.M).group(1).strip()
        self.assertEqual(name, folder.name)
        for line in section().splitlines():
            if line.startswith("| ") and "---" not in line and not line.startswith("| 宿主"):
                for place in re.findall(r"`([^`]*skills/[^`]*)`", line.split("|")[4]):
                    self.assertTrue(place.rstrip("/").endswith(name) or place.rstrip("/").endswith("skills"), place)


if __name__ == "__main__":
    unittest.main()
