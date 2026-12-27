"""合并规则。用几条手写记录构成的最小工程，每个测试只看一条规则；不需要客户端。"""
import json
import unittest

from eprj3_merge.merge import merge_projects
from eprj3_merge.project import Index, Project
from eprj3_merge.records import FormatError, SourceFile
from eprj3_merge.resolve import settle

REL = "pcb/PCB1.epcb2"


def line(kind, rid, body, ticket=2):
    rid = rid if isinstance(rid, str) else json.dumps(rid, separators=(",", ":"))
    head = json.dumps({"type": kind, "ticket": ticket, "id": rid}, separators=(",", ":"))
    return head + "||" + ("" if body is None else json.dumps(body, ensure_ascii=False, separators=(",", ":")))


def doc(kind, uuid, *lines, time=1):
    head = {"docType": kind, "client": "c", "uuid": uuid, "updateTime": time, "version": str(time)}
    return ['{"type":"DOCHEAD","ticket":1}||' + json.dumps(head, separators=(",", ":")), *lines]


def project(*docs, index=None, others=None, rel=REL):
    data = {"name": "t", "profile": {}} if index is None else index
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode()
    text = "|\n".join(row for d in docs for row in d)
    return Project("t.eprj3", Index(raw, data), {rel: SourceFile.parse(text.encode())}, others or {})


def pcb(*lines, **kw):
    return project(doc("PCB", "p1", *lines), **kw)


TRACK = {"netName": "A", "layerId": 1, "startX": 0, "startY": 0, "endX": 10, "endY": 0, "width": 6}


def track(rid="t1", **changes):
    return line("LINE", rid, {**TRACK, **changes})


def live(result, rel=REL):
    return result.project.sources[rel].documents[-1].live()


def rule(kind, context, state="DEFAULT"):
    return pcb(line("RULE", ["RULE", kind, "r"], {"ruleState": state, "ruleContext": context}))


class Rules(unittest.TestCase):
    """设计规则的内容逐层合并：按键、按层、按间距表的格子。"""

    def merge(self, kind, base, ours, theirs):
        r = merge_projects(*(rule(kind, c) for c in (base, ours, theirs)))
        body, = (x.body for x in live(r).values())
        return body["ruleContext"], r.conflicts

    @staticmethod
    def width(low=5, usual=10, high=100, layers=(1,), **more):
        return {"unit": "mm", "track": {"isOpen": True, "content": [{"layerId": n, "stroMin": low, "stroDef": usual, "stroMax": high} for n in layers], **more}}

    @staticmethod
    def gaps(*cells, mode="ALL"):
        table = [[6], [6, 6], [6, 6, 6]]
        for row, column, value in cells:
            table[row][column] = value
        return {"unit": "mm", "isForAll": mode, "safeSpacing": [{"layerId": 1, "isOpen": True, "content": table, "columnNames": []}]}

    def test_two_keys_of_one_rule(self):
        merged, conflicts = self.merge("TRACK", self.width(), self.width(low=6), self.width(high=60))
        self.assertEqual((merged, conflicts), (self.width(low=6, high=60), []))

    def test_same_key_conflicts_and_can_be_decided(self):
        copies = [rule("TRACK", c) for c in (self.width(), self.width(low=6, high=60), self.width(low=7))]
        c, = merge_projects(*copies).conflicts
        self.assertEqual((c.what, c.field, c.base, c.ours, c.theirs), ("设计规则 TRACK r", "ruleContext.track.content[0].stroMin", 5, 6, 7))
        for take, low in (("ours", 6), ("theirs", 7), ("base", 5)):
            result, _ = settle(*copies, {c.id: take})
            self.assertEqual(result.conflicts, [])
            self.assertEqual(next(iter(live(result).values())).body["ruleContext"], self.width(low=low, high=60))

    def test_cells_of_the_spacing_table(self):
        merged, conflicts = self.merge("SAFE", self.gaps(), self.gaps((0, 0, 8)), self.gaps((2, 1, 9)))
        self.assertEqual((merged, conflicts), (self.gaps((0, 0, 8), (2, 1, 9)), []))
        copies = [rule("SAFE", c) for c in (self.gaps(), self.gaps((2, 1, 8)), self.gaps((2, 1, 9)))]
        c, = merge_projects(*copies).conflicts
        self.assertEqual((c.field, c.ours, c.theirs), ("ruleContext.safeSpacing[0].content[2][1]", 8, 9))
        result, _ = settle(*copies, {c.id: "theirs"})
        self.assertEqual(next(iter(live(result).values())).body["ruleContext"], self.gaps((2, 1, 9)))

    def test_limits_that_cross_only_after_merging(self):
        copies = [rule("TRACK", c) for c in (self.width(), self.width(20, 20), self.width(high=15))]
        c, = merge_projects(*copies).conflicts
        self.assertEqual((c.field, c.ours, c.theirs), ("ruleContext.track.content[0].stroMin,stroDef,stroMax", [20, 20, 100], [5, 10, 15]))
        self.assertIn("下限会超过上限", c.detail)
        result, _ = settle(*copies, {c.id: "theirs"})
        self.assertEqual(result.conflicts, [])
        self.assertEqual(next(iter(live(result).values())).body["ruleContext"], self.width(high=15))

    def test_unlimited_length_is_not_a_crossing(self):
        length = lambda low, high, unit="mm": {"unit": unit, "netLenMin": low, "netLenMax": high}
        _, conflicts = self.merge("NET_LENGTH", length(5, 50), length(9, 50), length(5, 0))
        self.assertEqual(conflicts, [])
        c, = self.merge("NET_LENGTH", length(5, 50), length(9, 50), length(5, 50, "ps"))[1]     # 单位从长度换成时间，数值的意思变了
        self.assertEqual(c.field, "ruleContext")

    def test_settings_that_cannot_be_paired_are_taken_whole(self):
        for name, kind, base, ours, theirs in (
                ("一边改成分层", "SAFE", self.gaps(), self.gaps((0, 0, 8)), self.gaps(mode="LAYERED")),
                ("层数不同", "TRACK", self.width(), self.width(low=6), self.width(high=60, layers=(1, 2))),
                ("层的清单", "AUTO_ROUTER", {"layers": [1, 2]}, {"layers": [1, 3]}, {"layers": [4, 2]})):
            with self.subTest(name):
                self.assertEqual(len(self.merge(kind, base, ours, theirs)[1]), 1)

    def test_both_sides_add_the_same_rule(self):
        c, = merge_projects(pcb(track()), *(project(doc("PCB", "p1", track(), line("RULE", ["RULE", "TRACK", "r"], {"ruleContext": self.width(low=n)}))) for n in (6, 7))).conflicts
        self.assertEqual(c.kind, "both-added")

    def test_rules_chosen_for_a_net(self):
        pick = lambda **chosen: pcb(line("RULE_SELECTOR", ["RULE_SELECTOR", ["NET", "A"]], {"ruleOrder": 4, "ruleKeyValue": chosen}))
        r = merge_projects(pick(), pick(TRACK="宽"), pick(SAFE="远"))
        self.assertEqual(r.conflicts, [])
        self.assertEqual(next(iter(live(r).values())).body["ruleKeyValue"], {"TRACK": "宽", "SAFE": "远"})


class Records(unittest.TestCase):
    def test_each_side_changes_its_own_record(self):
        base = pcb(track("t1"), track("t2"))
        r = merge_projects(base, pcb(track("t1", width=8), track("t2")), pcb(track("t1"), track("t2", width=9)))
        self.assertEqual(r.conflicts, [])
        self.assertEqual([live(r)[i].body["width"] for i in ("t1", "t2")], [8, 9])

    def test_different_fields_of_one_record(self):
        r = merge_projects(pcb(track()), pcb(track(width=8)), pcb(track(layerId=2)))
        self.assertEqual(r.conflicts, [])
        self.assertEqual((live(r)["t1"].body["width"], live(r)["t1"].body["layerId"]), (8, 2))

    def test_same_field_conflicts_with_all_three_values(self):
        c, = merge_projects(pcb(track()), pcb(track(width=8)), pcb(track(width=9))).conflicts
        self.assertEqual((c.kind, c.field, c.base, c.ours, c.theirs), ("field", "width", 6, 8, 9))

    def test_same_change_on_both_sides(self):
        r = merge_projects(pcb(track()), pcb(track(width=8)), pcb(track(width=8)))
        self.assertEqual((r.conflicts, live(r)["t1"].body["width"]), ([], 8))

    def test_x_and_y_are_taken_together(self):
        c, = merge_projects(pcb(track()), pcb(track(endX=20)), pcb(track(endY=20))).conflicts
        self.assertEqual(c.field, "endX,endY")

    def test_attrs_merge_key_by_key(self):
        part = lambda **a: line("COMPONENT", "c1", {"x": 0, "y": 0, "attrs": {"Name": "10k", "Unique ID": "gge1", **a}})
        r = merge_projects(pcb(part()), pcb(part(Name="12k")), pcb(part(Note="n")))
        self.assertEqual(r.conflicts, [])
        self.assertEqual(live(r)["c1"].body["attrs"], {"Name": "12k", "Unique ID": "gge1", "Note": "n"})

    def test_delete_against_untouched_and_against_modified(self):
        base, gone = pcb(track("t1"), track("t2")), pcb(track("t2"))
        self.assertNotIn("t1", live(merge_projects(base, gone, base)))
        self.assertNotIn("t1", live(merge_projects(base, pcb(track("t1"), track("t2", width=9)), gone)))
        c, = merge_projects(base, gone, pcb(track("t1", width=9), track("t2"))).conflicts
        self.assertEqual(c.kind, "delete-modify")

    def test_deletion_marker_counts_as_deletion(self):
        base = pcb(track("t1"), track("t2"))
        gone = pcb(track("t1"), track("t2"), line("LINE", "t1", None, ticket=9))
        self.assertNotIn("t1", live(merge_projects(base, base, gone)))

    def test_additions_go_to_the_end_and_untouched_lines_stay(self):
        base = pcb(track("t1"), track("t2"))
        r = merge_projects(base, pcb(track("t1"), track("t2"), track("a")), pcb(track("t1"), track("t2"), track("b")))
        self.assertEqual(r.conflicts, [])
        raw = r.project.sources[REL].dump()
        self.assertTrue(raw.startswith(base.sources[REL].dump()))
        self.assertEqual([x.id for x in r.project.sources[REL].documents[0].records], ["t1", "t2", "a", "b"])

    def test_display_only_fields_never_conflict(self):
        r = merge_projects(pcb(track(zIndex=1)), pcb(track(zIndex=2)), pcb(track(zIndex=3)))
        self.assertEqual((r.conflicts, live(r)["t1"].body["zIndex"]), ([], 2))

    def test_output_does_not_depend_on_run(self):
        args = pcb(track("t1"), track("t2")), pcb(track("t1", width=8), track("t2"), track("a")), pcb(track("t2"), track("b"))
        self.assertEqual(merge_projects(*args).project.files(), merge_projects(*args).project.files())


class ClientNormalization(unittest.TestCase):
    """客户端保存时的改写不是用户改动：不产生冲突，单独计数。"""

    def test_rounding_against_a_real_change(self):
        base = pcb(track(endX=10.12345678))
        r = merge_projects(base, pcb(track(endX=10.1235)), pcb(track(endX=30)))
        self.assertEqual((r.conflicts, live(r)["t1"].body["endX"]), ([], 30))
        self.assertEqual(r.normalized, {REL: {"ours": 1}})

    def test_rounding_against_deletion(self):
        base = pcb(track("t1", endX=10.12345678), track("t2"))
        r = merge_projects(base, pcb(track("t1", endX=10.1235), track("t2")), pcb(track("t2")))
        self.assertEqual(r.conflicts, [])
        self.assertNotIn("t1", live(r))

    def test_system_records_added_by_one_side(self):
        extra = line("PRIMITIVE", ["PRIMITIVE", "VIA"], {"display": True})
        r = merge_projects(pcb(track()), pcb(track(), extra), pcb(track(width=9)))
        self.assertEqual(r.conflicts, [])
        self.assertEqual(len(live(r)), 2)
        self.assertEqual((r.normalized, r.stats[REL]["ours"]), ({REL: {"ours": 1}}, 0))

    def test_empty_fields_come_and_go(self):
        """编辑器会去掉或补上空字段：不算改动，遇上另一边真的改了同一个字段也不冲突。"""
        for kind, field, blank, real in (("ATTR", "groupId", "", "g1"), ("ATTR", "strikeout", False, True), ("WIRE", "groupId", "", "g1"),
                                         ("VIA", "propagationDelay", 0, 3), ("STRING", "specialColor", None, "#FF0000")):
            at = {"centerX": 0, "centerY": 0, "x": 1}
            bare, full = ({**at, **more} for more in ({}, {field: blank}))
            for old, new in ((bare, full), (full, bare)):
                with self.subTest(kind=kind, field=field, old=old):
                    copy = lambda body: pcb(line(kind, "a", body))
                    r = merge_projects(copy(old), copy(new), copy(old))
                    self.assertEqual((r.conflicts, r.stats[REL]["ours"], r.normalized), ([], 0, {REL: {"ours": 1}}))
                    r = merge_projects(copy(old), copy(new), copy({**at, field: real}))
                    self.assertEqual((r.conflicts, live(r)["a"].body[field]), ([], real))
                    r = merge_projects(copy(old), copy({**new, "x": 2}), copy({**at, field: real}))     # 还改了别的，两边都留下
                    self.assertEqual((r.conflicts, live(r)["a"].body), ([], {**at, "x": 2, field: real}))

    def test_only_the_listed_empty_fields(self):
        """没有列出来的字段、不是空的值、别的记录类型，照旧算改动。"""
        for kind, old, new in (("ATTR", {"x": 1, "value": ""}, {"x": 1}), ("ATTR", {"x": 1, "groupId": "g"}, {"x": 1}), ("LINE", {"x": 1, "groupId": ""}, {"x": 1}),
                               ("ATTR", {"x": 1}, {"x": 1, "strikeout": True}), ("COMPONENT", {"x": 1, "attrs": {"isSwitchClose": True}}, {"x": 1, "attrs": {}})):
            with self.subTest(kind=kind, old=old, new=new):
                r = merge_projects(*(pcb(line(kind, "a", b)) for b in (old, new, old)))
                self.assertEqual((r.stats[REL]["ours"], r.normalized), (1, {}))
        r = merge_projects(*(pcb(line("ATTR", "a", {"x": 1, "groupId": g})) for g in ("", "g1", "g2")))
        self.assertEqual(len(r.conflicts), 1)

    def test_empty_fields_inside_a_nested_object(self):
        copy = lambda **attrs: pcb(line("COMPONENT", "a", {"x": 1, "attrs": attrs}))
        r = merge_projects(copy(Name="1k"), copy(Name="1k", isSwitchClose=False), copy(Name="2k"))
        self.assertEqual((r.conflicts, r.stats[REL]["ours"], live(r)["a"].body["attrs"]["Name"]), ([], 0, "2k"))

    def test_escaping_is_not_a_change(self):
        base = project(doc("PCB", "p1", '{"type":"STRING","ticket":2,"id":"s"}||{"text":"\\u4e2d"}'))
        side = project(doc("PCB", "p1", '{"type":"STRING","ticket":2,"id":"s"}||{"text":"中"}'))
        other = project(doc("PCB", "p1", '{"type":"STRING","ticket":2,"id":"s"}||{"text":"改"}'))
        r = merge_projects(base, side, other)
        self.assertEqual((r.conflicts, live(r)["s"].body["text"]), ([], "改"))


class Libraries(unittest.TestCase):
    def lib(self, uuid, title="x"):
        return doc("FOOTPRINT", uuid, line("META", "META", {"title": title}))

    def main(self, *uuids):
        return doc("PCB", "p1", track(), *(line("ATTR", f"a{u}", {"parentId": "", "key": "Footprint", "value": u}) for u in uuids))

    def test_union_without_duplicates_before_the_main_document(self):
        base = project(self.lib("f1"), self.main("f1"))
        ours = project(self.lib("f1"), self.lib("f2"), self.main("f1", "f2"))
        theirs = project(self.lib("f1"), self.lib("f2"), self.lib("f3"), self.main("f1", "f2", "f3"))
        r = merge_projects(base, ours, theirs)
        self.assertEqual(r.conflicts, [])
        self.assertEqual([d.uuid for d in r.project.sources[REL].documents], ["f1", "f2", "f3", "p1"])

    def test_removed_library_survives_while_still_referenced(self):
        base = project(self.lib("f1"), self.lib("f2"), self.main("f1"))
        ours = project(self.lib("f1"), self.main("f1"))
        used = project(self.lib("f1"), self.lib("f2"), self.main("f1", "f2"))
        unused = project(self.lib("f1"), self.lib("f2"), doc("PCB", "p1", track(width=9), self.main("f1")[2]))
        uuids = lambda r: [d.uuid for d in r.project.sources[REL].documents]
        self.assertIn("f2", uuids(merge_projects(base, ours, used)))
        self.assertNotIn("f2", uuids(merge_projects(base, ours, unused)))

    def test_different_edits_of_one_library_conflict(self):
        make = lambda t: project(self.lib("f1", t), self.main("f1"))
        c, = merge_projects(make("a"), make("b"), make("c")).conflicts
        self.assertEqual((c.kind, c.record), ("library", "f1"))


class Deletions(unittest.TestCase):
    """删除照删的那一边写。自己补一条删除标记会让后面器件的自动编号错位（真实历史重放里发现的）。"""

    def test_a_line_removed_without_a_marker_stays_removed(self):
        base = pcb(track("t1"), track("t2"), track("t3"))
        r = merge_projects(base, pcb(track("t1", width=8), track("t2"), track("t3")), pcb(track("t1"), track("t3")))
        self.assertEqual(r.conflicts, [])
        self.assertEqual([x.id for x in r.project.sources[REL].documents[-1].records], ["t1", "t3"])

    def test_a_marker_is_copied_as_it_is(self):
        base = pcb(track("t1"), track("t2"))
        r = merge_projects(base, pcb(track("t1", width=8), track("t2")), pcb(track("t1"), line("LINE", "t2", None, ticket=9)))
        self.assertEqual(r.conflicts, [])
        mark = r.project.sources[REL].documents[-1].records[1]
        self.assertEqual((mark.id, mark.ticket, mark.deleted), ("t2", 9, True))


class Sweeping(unittest.TestCase):
    """两边各删掉一部分使用者，合起来没人用了：谁都不是最后一个，要由合并来清理。"""

    def net(self, name):
        return [line("NET", ["NET", name], {"netType": None}), line("RULE_SELECTOR", ["RULE_SELECTOR", ["NET", name]], {"ruleOrder": 4})]

    def test_net_left_without_users(self):
        make = lambda *tracks: pcb(*self.net("A"), *self.net("B"), track("b1", netName="B"), *tracks)
        a1, a2 = track("a1"), track("a2", startY=5)
        r = merge_projects(make(a1, a2), make(a1), make(a2))
        self.assertEqual((r.conflicts, r.swept), ([], {REL: ["网络 A"]}))
        self.assertEqual(sorted(live(r)), sorted(['["NET","B"]', '["RULE_SELECTOR",["NET","B"]]', "b1"]))

    def test_idle_net_already_in_an_input_is_not_touched(self):
        make = lambda *tracks: pcb(*self.net("A"), track("b1", netName="B"), *tracks)
        r = merge_projects(make(track("a1")), make(), make(track("a1"), track("b2", netName="B", startY=5)))
        self.assertEqual(r.swept, {})
        self.assertIn('["NET","A"]', live(r))

    def test_library_with_a_two_part_uuid_is_kept_while_used(self):
        """有的库文档 uuid 是两段用下划线连起来的，不能当成没人引用。"""
        uuid = "6c5a30410389ff37_97ea715c9f759166"
        lib = doc("FOOTPRINT", uuid, line("META", "META", {"title": "0402"}))
        use = lambda rid: line("COMPONENT", rid, {"attrs": {"Footprint": uuid}})
        make = lambda *rids: project(lib, doc("PCB", "p1", *map(use, rids)))
        r = merge_projects(make("c1", "c2", "c3"), make("c1", "c3"), make("c2", "c3"))
        self.assertEqual((r.conflicts, r.swept), ([], {}))
        self.assertEqual([d.doc_type for d in r.project.sources[REL].documents], ["FOOTPRINT", "PCB"])

    def test_library_left_without_users(self):
        lib = doc("FOOTPRINT", "f" * 16, line("META", "META", {"title": "0402"}))
        use = lambda rid: line("COMPONENT", rid, {"attrs": {"Footprint": "f" * 16}})
        make = lambda *rids: project(lib, doc("PCB", "p1", *map(use, rids)))
        r = merge_projects(make("c1", "c2"), make("c1"), make("c2"))
        self.assertEqual((r.conflicts, r.swept), ([], {REL: ["FOOTPRINT 0402"]}))
        self.assertEqual([d.doc_type for d in r.project.sources[REL].documents], ["PCB"])


class IndexAndFiles(unittest.TestCase):
    def index(self, **kw):
        page = {"uuid": "s1", "title": kw.pop("title", "P1"), "version": str(kw.get("time", 1)), "updateTime": kw.pop("time", 1)}
        return {"name": "t", "content": "", "profile": {"sheets": {"s1": page}}, **kw}

    def test_time_stamps_take_the_newer_side(self):
        make = lambda **kw: pcb(track(), index=self.index(**kw))
        r = merge_projects(make(), make(time=5), make(time=7, content="说明"))
        self.assertEqual(r.conflicts, [])
        data = r.project.index.data
        self.assertEqual((data["profile"]["sheets"]["s1"]["updateTime"], data["content"]), (7, "说明"))

    def test_a_single_sided_older_time_stamp_is_kept(self):
        """真实历史里有时间戳变旧的提交：只有一边改过，就照那一边写，合并才等于那一边。"""
        make = lambda **kw: pcb(track(), index=self.index(**kw))
        base, older = make(time=5), make(time=3)
        for ours, theirs in ((older, base), (base, older), (older, older)):
            self.assertEqual(merge_projects(base, ours, theirs).project.files(), older.files())

    def test_other_index_fields_merge_one_by_one(self):
        make = lambda **kw: pcb(track(), index=self.index(**kw))
        r = merge_projects(make(), make(title="电源"), make(content="说明"))
        self.assertEqual(r.conflicts, [])
        self.assertEqual((r.project.index.data["profile"]["sheets"]["s1"]["title"], r.project.index.data["content"]), ("电源", "说明"))
        c, = merge_projects(make(), make(title="电源"), make(title="MCU")).conflicts
        self.assertEqual((c.kind, c.ours, c.theirs), ("field", "电源", "MCU"))

    def test_owners_filled_in_by_two_editors(self):
        """起点的 owner 没有或者是空的，两边的编辑器各补了一个：不是设计改动，不报冲突，取我方。起点有值时两边改得不一样仍然报。"""
        def make(uuid):
            data = self.index()
            if uuid is not None:
                data["profile"]["owner"] = {"uuid": uuid}
            return pcb(track(), index=data)
        for base in (None, ""):
            r = merge_projects(make(base), make("A"), make("B"))
            self.assertEqual((r.conflicts, r.project.index.data["profile"]["owner"]), ([], {"uuid": "A"}))
        c, = merge_projects(make("X"), make("A"), make("B")).conflicts
        self.assertEqual((c.kind, c.ours, c.theirs), ("field", "A", "B"))

    def test_other_files_are_taken_whole(self):
        make = lambda data: pcb(track(), others={"logo.png": data})
        r = merge_projects(make(b"1"), make(b"1"), make(b"2"))
        self.assertEqual((r.conflicts, r.project.others["logo.png"]), ([], b"2"))
        c, = merge_projects(make(b"1"), make(b"3"), make(b"2")).conflicts
        self.assertEqual((c.kind, c.where), ("file", "logo.png"))

    def test_unrelated_projects_are_refused(self):
        with self.assertRaises(FormatError):
            merge_projects(pcb(track()), pcb(track()), project(doc("PCB", "other", track())))


if __name__ == "__main__":
    unittest.main()
