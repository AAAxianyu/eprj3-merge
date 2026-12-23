"""冲突裁决文件：标识稳定、裁决生效、写错时拒绝。需要编辑器的部分在 tests/editor/。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import CommandCase, cases, snapshot, tags          # noqa: E402
from eprj3_merge.merge import BadDecision                       # noqa: E402
from eprj3_merge.project import Project                         # noqa: E402
from eprj3_merge.resolve import load, settle                    # noqa: E402

PCB, P1, P2 = cases.PCB, cases.P1, cases.P2


def ids(copies, **policy):
    return [c.id for c in settle(*copies, policy=lambda merged: policy)[0].conflicts]


def decide(copies, take, **policy):
    """把每一处冲突都裁决为 take。"""
    return settle(*copies, {i: take for i in ids(copies, **policy)}, lambda merged: policy)[0]


def built(name):
    return cases.CASES[name].build()


def edited(ours, theirs):
    edits = [cases.Edit(n) for n in ("base", "ours", "theirs")]
    ours(edits[1]), theirs(edits[2])
    return [e.project for e in edits]


def board(project):
    return next(d for d in project.sources[PCB].documents if d.doc_type == "PCB").live()


class Identifiers(unittest.TestCase):
    def test_same_input_gives_the_same_ids(self):
        for name, case in cases.CASES.items():
            with self.subTest(name):
                first = ids(built(name))
                self.assertEqual(first, ids(built(name)))
                self.assertEqual(len(first), len(set(first)))

    def test_id_changes_with_the_content(self):
        """输入改过之后，旧裁决不能套到新的冲突上。"""
        make = lambda value: edited(lambda e: e.value(P2, "R3", "10k"), lambda e: e.value(P2, "R3", value))
        self.assertNotEqual(ids(make("4.7k")), ids(make("5.1k")))

    def test_split_id_changes_when_either_side_edits_the_sheet_again(self):
        def make(extra):
            def theirs(e):
                e.set(P1, e.wire_of(P1, "R2", 1), value="VIN")
                extra(e)
            def ours(e):
                for tag in e.find(P1, "ATTR", key="NET", value="VIN"):
                    e.set(P1, tag, value="VIN_SW")
            return edited(ours, theirs)
        first, second = ids(make(lambda e: None)), ids(make(lambda e: e.value(P2, "R4", "2k")))
        self.assertTrue(first[0].startswith("net-split-"))
        self.assertNotEqual(first, second)


class Decisions(unittest.TestCase):
    def test_field(self):
        for take, value in (("ours", "10k"), ("theirs", "4.7k"), ("base", "1k")):
            with self.subTest(take):
                result = decide(built("same-field"), take)
                self.assertEqual(result.conflicts, [])
                self.assertEqual(tags(result.project, P2)["R3"]["Name"].fields["value"], value)
                self.assertEqual([r["take"] for r in result.resolved], [take])

    def test_whichever_side_wins_the_rest_of_the_merge_is_unchanged(self):
        """只裁决一个字段，另一边在别处的改动照样保留。"""
        copies = edited(lambda e: (e.value(P2, "R3", "10k"), e.value(P1, "R1", "12k")),
                        lambda e: (e.value(P2, "R3", "4.7k"), e.value(P1, "R2", "15k")))
        parts = tags(decide(copies, "ours").project, P1)
        self.assertEqual([parts[n]["Name"].fields["value"] for n in ("R1", "R2")], ["12k", "15k"])

    def test_deleted_track(self):
        track, = [r.id for r in cases.Edit("x").find(PCB, "LINE", netName="LED_A")]
        for take, width in (("ours", None), ("theirs", 15), ("base", 10)):
            with self.subTest(take):
                rec = board(decide(built("delete-modify"), take).project).get(track)
                self.assertEqual(rec and rec.fields["width"], width)

    def test_deleted_part_comes_back_whole(self):
        """甲删掉 C2，乙挪动了它。取 theirs 时属性、焊盘网络要一起回来；取 ours 时一起消失。"""
        move = lambda e: e.set(PCB, e.part(PCB, "C2"), x=1100)
        copies = edited(lambda e: e.delete_part("C2"), move)
        rid = cases.Edit("x").part(PCB, "C2").id
        family = lambda project: {i for i, r in board(project).items() if i == rid or r.fields.get("parentId") == rid or f'"{rid}"' in i}
        self.assertEqual(family(decide(copies, "theirs").project), family(copies[0]))
        self.assertEqual(board(decide(copies, "theirs").project)[rid].fields["x"], 1100)
        self.assertEqual(family(decide(copies, "ours").project), set())
        self.assertEqual(decide(copies, "ours").conflicts, [])

    def test_contradicting_decisions_about_one_part(self):
        def move(e):
            e.set(PCB, e.part(PCB, "C2"), x=1100)
            e.set(PCB, e.attr(PCB, "C2", "Designator"), x=1100)
        copies = edited(lambda e: e.delete_part("C2"), move)
        first, second = ids(copies)
        with self.assertRaisesRegex(BadDecision, "互相矛盾"):
            settle(*copies, {first: "ours", second: "theirs"})
        self.assertEqual(settle(*copies, {first: "theirs"})[0].conflicts, [])

    def test_contradicting_decisions_about_one_track(self):
        """ours 的一段走线碰到 theirs 的两段。一条裁决要留下它、另一条要放弃它时拒绝，不能看处理的先后。"""
        def two(e):
            e.track("VIN", 300, 800, 300, 900)
            e.track("MID", 400, 800, 400, 900)
        copies = edited(lambda e: e.track("GND", 250, 850, 450, 850), two)
        first, second = ids(copies)
        for takes in (("ours", "theirs"), ("theirs", "ours"), ("ours", "base")):
            with self.subTest(takes), self.assertRaisesRegex(BadDecision, "互相矛盾"):
                settle(*copies, {first: takes[0], second: takes[1]})
        tracks = lambda take: sorted(r.fields["netName"] for i, r in board(decide(copies, take).project).items() if i not in board(copies[0]) and r.type == "LINE")
        self.assertEqual((tracks("ours"), tracks("theirs"), tracks("base")), (["GND"], ["MID", "VIN"], []))
        mixed = settle(*copies, {first: "theirs", second: "base"})[0]      # 两条都放弃 GND，不矛盾
        self.assertEqual((mixed.conflicts, len(mixed.resolved)), ([], 2))

    def test_same_identifier_added_twice(self):
        for take, y in (("ours", 850), ("theirs", 900), ("base", None)):
            with self.subTest(take):
                rec = board(decide(built("same-id"), take).project).get("0123456789abcdef")
                self.assertEqual(rec and rec.fields["startY"], y)

    def test_track_on_a_deleted_pad_is_dropped(self):
        result = decide(built("deleted-pad"), "ours")
        self.assertEqual(result.conflicts, [])
        self.assertEqual(board(result.project).keys(), board(built("deleted-pad")[1]).keys())
        self.assertIn("走线 MID", result.resolved[0]["dropped"][0])

    def test_new_connection_to_a_renamed_net_is_dropped(self):
        for name in ("renamed-net", "renamed-label"):
            with self.subTest(name):
                copies = built(name)
                result = decide(copies, "ours")
                self.assertEqual(result.conflicts, [])
                for rel in (PCB, P1, P2):
                    self.assertEqual(result.project.sources[rel].dump(), copies[1].sources[rel].dump())

    def test_crossing_tracks(self):
        copies = built("crossing")
        for take, side in (("ours", 1), ("theirs", 2), ("base", 0)):
            with self.subTest(take):
                result = decide(copies, take)
                self.assertEqual(result.conflicts, [])
                ends = lambda p: {i: r.fields["endY"] for i, r in board(p).items() if r.type == "LINE" and r.fields["netName"] == "GND"}
                self.assertEqual(ends(result.project), ends(copies[0 if take == "theirs" else side]))

    def test_designator_keeps_ours_and_renumbers_theirs(self):
        result = decide(built("same-designator"), "ours")
        self.assertEqual(result.conflicts, [])
        self.assertIn("R6", tags(result.project, P2))

    def test_whole_files(self):
        def note(text):
            return lambda e: e.project.others.__setitem__("说明.txt", text)
        copies = edited(note(b"a"), note(b"b"))
        copies[0].others["说明.txt"] = b"0"
        for take, data in (("ours", b"a"), ("theirs", b"b"), ("base", b"0")):
            self.assertEqual(decide(copies, take).project.others["说明.txt"], data)

    def test_deleted_page_comes_back_with_its_index_entry(self):
        def drop(e):
            uuid = e.doc(P2).uuid
            del e.project.sources[P2]
            data = json.loads(e.project.index.raw)
            del data["profile"]["sheets"][uuid]
            e.project.index = e.project.index.with_data(data)
        copies = edited(drop, lambda e: e.value(P2, "R3", "4.7k"))
        kept = decide(copies, "theirs").project
        self.assertEqual(tags(kept, P2)["R3"]["Name"].fields["value"], "4.7k")
        self.assertEqual(kept.index.data["profile"]["sheets"], copies[0].index.data["profile"]["sheets"])
        gone = decide(copies, "ours").project
        self.assertNotIn(P2, gone.sources)
        self.assertEqual(gone.index.data, copies[1].index.data)

    def test_index_field(self):
        def title(text):
            def change(e):
                data = json.loads(e.project.index.raw)
                data["content"] = text
                e.project.index = e.project.index.with_data(data)
            return change
        self.assertEqual(decide(edited(title("甲"), title("乙")), "theirs").project.index.data["content"], "乙")

    def test_same_new_net(self):
        copies = built("same-new-net")
        item, = settle(*copies)[0].confirm
        for strict in (False, True):
            result = settle(*copies, {item.id: "accept"}, lambda merged: {"strict": strict})[0]
            self.assertEqual((result.conflicts, result.confirm, len(result.resolved)), ([], [], 1))
        self.assertEqual(ids(copies, strict=True), [item.id])       # 默认和 strict 用同一个标识

    def test_net_split_on_one_page(self):
        """只在一张图页上改名：stay 放行；follow 说的和文件里接的不一样，仍然是冲突。"""
        def rename(e):
            for tag in e.find(P1, "ATTR", key="NET", value="VIN"):
                e.set(P1, tag, value="VIN_SW")
        copies = edited(rename, lambda e: e.set(P1, e.wire_of(P1, "R2", 1), value="VIN"))
        self.assertEqual(decide(copies, "stay").conflicts, [])
        c, = decide(copies, "follow").conflicts
        self.assertIn("文件里接的还是 VIN", c.detail)

    def test_choice_that_does_not_apply(self):
        for name, take in (("same-field", "accept"), ("same-designator", "theirs"), ("deleted-pad", "theirs"), ("crossing", "stay")):
            with self.subTest(name), self.assertRaisesRegex(BadDecision, "不适用"):
                decide(built(name), take)

    def test_decisions_can_be_given_in_one_go(self):
        """同一张图页上两处冲突：net-split 的标识不受另一处裁决的影响。"""
        def ours(e):
            for tag in e.find(P1, "ATTR", key="NET", value="VIN"):
                e.set(P1, tag, value="VIN_SW")
            e.value(P1, "C1", "1uF")
        def theirs(e):
            e.set(P1, e.wire_of(P1, "R2", 1), value="VIN")
            e.value(P1, "C1", "2.2uF")
        copies = edited(ours, theirs)
        found = {c.kind: c.id for c in settle(*copies)[0].conflicts}
        self.assertEqual(set(found), {"field", "net-split"})
        result = settle(*copies, {found["field"]: "ours", found["net-split"]: "stay"})[0]
        self.assertEqual((result.conflicts, len(result.resolved)), ([], 2))

    def test_result_does_not_depend_on_which_input_objects_were_reused(self):
        """裁决不改动传进来的三份输入。"""
        copies = built("same-field")
        before = [p.files() for p in copies]
        decide(copies, "base")
        self.assertEqual([p.files() for p in copies], before)


class CommandLine(CommandCase):
    def resolve(self, name, decisions, *options):
        file = self.root / "裁决.json"
        file.write_text(decisions if isinstance(decisions, str) else json.dumps(decisions), encoding="utf-8")
        return self.run_case(name, "--resolve", str(file), *options)

    def first_id(self, name, section="conflicts", *options):
        self.run_case(name, "--no-verify", *options, out=self.root / "first")
        return json.loads(self.report.read_text(encoding="utf-8"))[section][0]["id"]

    def test_from_report_to_result(self):
        code, text = self.run_case("same-field", "--no-verify")
        item, = json.loads(self.report.read_text(encoding="utf-8"))["conflicts"]
        self.assertEqual((code, item["choices"]), (1, ["ours", "theirs", "base"]))
        self.assertIn(item["id"], text)
        code, text = self.resolve("same-field", {item["id"]: "theirs"}, "--no-verify")
        self.assertEqual(code, 0)
        self.assertIn("按裁决文件处理 1 处", text)
        self.assertIn("base 1k；ours 10k；theirs 4.7k", text)
        self.assertEqual(tags(Project.load(self.root / "out"), P2)["R3"]["Name"].fields["value"], "4.7k")
        self.assertEqual(json.loads(self.report.read_text(encoding="utf-8"))["resolved"][0]["take"], "theirs")

    def test_confirmed_new_net_is_no_longer_listed(self):
        code, text = self.resolve("same-new-net", {self.first_id("same-new-net", "confirm"): "accept"}, "--no-verify", "--strict")
        self.assertEqual(code, 0)
        self.assertNotIn("需要确认", text)

    def test_wrong_decisions_exit_2_without_output(self):
        good = self.first_id("same-field")
        for bad in ({"field-0000000000": "ours"}, {good: "ours", "field-0000000000": "ours"}, {good: "accept"}, {good: "左边"},
                    {good: 1}, [], "{", f'{{"{good}": "ours", "{good}": "theirs"}}', {good: "ours", "net-split-0000000000": "stay"}):
            with self.subTest(bad):
                self.assertEqual(self.resolve("same-field", bad, "--no-verify")[0], 2)
                self.assertFalse((self.root / "out").exists())

    def test_missing_file_exits_2(self):
        self.assertEqual(self.run_case("same-field", "--resolve", str(self.root / "没有"), "--no-verify")[0], 2)

    def test_undecided_conflicts_still_stop_the_merge(self):
        code, text = self.resolve("same-field", {}, "--no-verify")
        self.assertEqual(code, 1)

    def test_decisions_waiting_for_verification_are_mentioned(self):
        code, text = self.resolve("same-field", {"net-split-0000000000": "stay"})
        self.assertEqual(code, 1)
        self.assertIn("还没有核对", text)


if __name__ == "__main__":
    unittest.main()
