"""doctor 子命令：每一项缺了都说得出来、说得出怎么修。客户端是假的，回应照官方文档和实测抄。"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import CommandCase, cases, snapshot
from eprj3_merge import cli, doctor, eda
from eprj3_merge.observe import Observation

FAKE = '''
import json, sys
said = json.loads(open(__file__ + ".json", encoding="utf-8").read())
sys.stdout.reconfigure(encoding="utf-8")
reply = said.get(" ".join(sys.argv[1:3])) or said.get(sys.argv[1])
print(reply if isinstance(reply, str) else json.dumps(reply))
'''
HEADER = "JLCEDA Pro 4.1.128.eafc08c8\n\nUsage:\n  LCEDA-Pro <command> [options]"
CONNECTED = {"endpoint": "x", "connected": True, "bridgeVersion": "4.1.128.eafc08c8", "versionMatch": True, "resultChannel": None}
NOT_RUNNING = {**CONNECTED, "connected": False, "bridgeVersion": None, "versionMatch": None}
NAMES = ["Python", "Git", "客户端", "客户端版本", "正开着的客户端", "运行模式", "无界面会话"]


def fine(value):
    return {"ok": True, "value": value, "logs": [], "durationMs": 5}


class Doctor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(setattr, eda, "timeout", eda.timeout)

    def client(self, **changes) -> str:
        """假客户端：一个照着表回话的脚本。"""
        script = self.root / "client.py"
        script.write_text(FAKE, encoding="utf-8")
        replies = {"--help": HEADER, "doctor": fine(CONNECTED), "mode query": fine({"mode": "HALF_OFFLINE"}), **changes}
        Path(f"{script}.json").write_text(json.dumps(replies), encoding="utf-8")
        if sys.platform == "win32":
            run = self.root / "client.cmd"
            run.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        else:
            run = self.root / "client"
            run.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
            run.chmod(0o755)
        return str(run)

    def run_doctor(self, client, observe=None, **more):
        """返回 (退出码, 打印的文字, {名称: 这一项})。"""
        seen = Observation(schematics={"s": {"R1": {"1": "VIN", "2": "MID"}}}, pcbs={"p": {"R1": {"1": "VIN"}}})
        report, text = self.root / "doctor.json", io.StringIO()
        with (mock.patch.dict(os.environ, {"LCEDA_CLI": client}), mock.patch.object(doctor, "observe", observe or (lambda project: seen)),
              contextlib.redirect_stdout(text)):
            code = cli.main(["doctor", "--json", str(report)])
        self.report = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(self.report["exit_code"], code)
        self.assertEqual([c["name"] for c in self.report["checks"]], NAMES)
        return code, text.getvalue(), {c["name"]: c for c in self.report["checks"]}

    def test_everything_works(self):
        code, text, items = self.run_doctor(self.client())
        self.assertEqual(code, 0)
        self.assertEqual({i["state"] for n, i in items.items() if n != "Git"}, {doctor.OK})
        self.assertIn("4.1.128.eafc08c8", items["客户端版本"]["found"])
        self.assertIn("3 个引脚", items["无界面会话"]["found"])
        self.assertIn("合并和复验都可以用", text)

    def test_each_problem_stops_what_depends_on_it_and_says_how_to_fix(self):
        gone = {"ok": False, "error": {"code": "BRIDGE_NOT_READY", "message": "bridge not ready"}}
        for changes, broken, words in (
                ({"--help": "bash 5.2"}, "客户端版本", "4.1.128"),
                ({"--help": "JLCEDA Pro 4.1.60.aaaa"}, "客户端版本", "升级"),
                ({"--help": "JLCEDA Pro 4.1.127.aaaa"}, "客户端版本", "升级"),
                ({"doctor": gone}, "正开着的客户端", "打开客户端"),
                ({"doctor": fine({**CONNECTED, "versionMatch": False})}, "正开着的客户端", "重新打开")):
            with self.subTest(changes):
                self.check_broken(self.client(**changes), broken, words)
        self.check_broken(str(self.root / "没有这个文件"), "客户端", "LCEDA_CLI")

    def test_a_closed_client_is_no_reason_not_to_merge(self):
        """客户端没开着时后面两项查不了，可带复验的合并会自己把它带起来，所以不说「要先修」；也说清它会留在后台。"""
        def never(project):
            raise AssertionError("不该替人把客户端带起来")
        code, text, items = self.run_doctor(self.client(doctor=fine(NOT_RUNNING)), observe=never)
        self.assertEqual((code, items["正开着的客户端"]["state"]), (4, doctor.BAD))
        self.assertEqual({items[n]["state"] for n in ("运行模式", "无界面会话")}, {doctor.SKIPPED})
        self.assertIn("打开客户端", items["正开着的客户端"]["fix"])
        for said in (items["正开着的客户端"]["fix"], self.report["status"]):
            for words in ("自己在后台把客户端带起来", "没有窗口", "工具不替你结束它"):
                self.assertIn(words, said)
        self.assertNotIn("要先修", text)
        with mock.patch.object(doctor, "PYTHON", (99, 0)):
            _, text, _ = self.run_doctor(self.client(doctor=fine(NOT_RUNNING)), observe=never)
        self.assertIn("要先修：Python、正开着的客户端", text, "还有别的要修时照常列出来")

    def check_broken(self, client, broken, words):
        def never(project):
            raise AssertionError("前面没过，不该去开会话")
        code, text, items = self.run_doctor(client, observe=never)
        self.assertEqual(code, 4)
        self.assertEqual([n for n, i in items.items() if i["state"] == doctor.BAD], [broken])
        self.assertIn(words, items[broken]["fix"])
        self.assertEqual({items[n]["state"] for n in NAMES[NAMES.index(broken) + 1:]}, {doctor.SKIPPED})
        self.assertIn(f"要先修：{broken}", text)
        self.assertIn("怎么修：", text)

    def test_session_that_does_not_open(self):
        def crash(project):
            raise eda.EdaError("render-process-gone", "SESSION_DEAD")
        code, text, items = self.run_doctor(self.client(), observe=crash)
        self.assertEqual((code, items["无界面会话"]["state"]), (4, doctor.BAD))
        self.assertIn("render-process-gone", items["无界面会话"]["found"])
        self.assertIn("--timeout", items["无界面会话"]["fix"])

    def test_a_slow_session_is_a_reminder_and_does_not_ask_for_a_longer_timeout(self):
        """等不到回应的那一步等多久都不会回来，所以慢的时候不劝人把时限放大。"""
        clock = iter((0.0, 55.0))
        with mock.patch.object(doctor.time, "monotonic", lambda: next(clock, 55.0)):
            item = self.check_session()
        self.assertEqual(item.state, doctor.NOTE)
        self.assertIn("2.9 倍", item.found)
        self.assertNotIn("--timeout", item.fix)

    def test_a_slow_place_for_the_copies_is_pointed_out(self):
        clock = iter((0.0, 55.0))
        with mock.patch.object(doctor.time, "monotonic", lambda: next(clock, 55.0)), mock.patch.object(eda, "slow_place", lambda: "副本的位置偏慢"):
            self.assertIn("副本的位置偏慢", self.check_session().fix)
        with mock.patch.object(eda, "slow_place", lambda: "副本的位置偏慢"):
            self.assertEqual(self.check_session().fix, "", "不慢就不说")

    def check_session(self):
        with mock.patch.object(doctor, "observe", lambda project: Observation()):
            return doctor.check_session()

    def test_reminders_do_not_count_as_broken(self):
        """没有 Git 只影响 git-merge；别的运行模式只是没有实测过。"""
        with mock.patch.object(doctor.gitrepo, "on_path", lambda name: None):
            code, _, items = self.run_doctor(self.client(**{"mode query": fine({"mode": "ONLINE"})}))
        self.assertEqual((code, items["Git"]["state"], items["运行模式"]["state"]), (0, doctor.NOTE, doctor.NOTE))
        self.assertIn("半离线", items["运行模式"]["fix"])

    def test_old_python(self):
        with mock.patch.object(doctor, "PYTHON", (99, 0)):
            code, _, items = self.run_doctor(self.client())
        self.assertEqual((code, items["Python"]["state"], items["无界面会话"]["state"]), (4, doctor.BAD, doctor.OK))
        self.assertIn("99.0", items["Python"]["fix"])

    def test_untested_systems_are_told_so(self):
        for system, machine, told in (("darwin", "arm64", False), ("darwin", "x86_64", True), ("win32", "AMD64", True), ("linux", "x86_64", True)):
            with self.subTest(system), mock.patch.object(doctor.sys, "platform", system), mock.patch.object(doctor.platform, "machine", lambda: machine):
                self.assertEqual(bool(doctor.about()), told)
                self.assertNotIn("600", "".join(doctor.about()))

    def test_the_sample_is_the_example_project(self):
        self.assertEqual(snapshot(doctor.sample()), snapshot(cases.BASE))


class Merge(CommandCase):
    def test_a_missing_client_points_to_doctor(self):
        with mock.patch.dict(os.environ, {"LCEDA_CLI": str(self.root / "没有")}):
            code, text = self.run_case("separate")
        self.assertEqual(code, 4)
        self.assertIn("eprj3-merge doctor", text)


if __name__ == "__main__":
    unittest.main()
