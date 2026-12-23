"""逐网络引脚比较的判据。网表都是为测试构造的。"""
import unittest

from eprj3_merge.netcompare import compare, compare_props, desync


def net(**nets):
    """net(GND="R1.1 C1.2") -> {"R1": {"1": "GND"}, "C1": {"2": "GND"}}；NC 表示未连接。"""
    out = {}
    for name, pins in nets.items():
        for pin in pins.split():
            comp, number = pin.split(".")
            out.setdefault(comp, {})[number] = "" if name == "NC" else name.replace("AUTO", "$1N")
    return out


BASE = net(X="A.1 B.1 C.1", Y="D.1 E.1", NC="Q.1 S.1")


def kinds(ours, theirs, merged, base=BASE, fatal=True):
    return sorted({f.kind for f in compare(base, ours, theirs, merged) if f.fatal or not fatal})


class Passes(unittest.TestCase):
    def test_unchanged(self):
        self.assertEqual(kinds(BASE, BASE, BASE, fatal=False), [])

    def test_independent_changes(self):
        ours = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        theirs = net(X="A.1 B.1 C.1", Y="D.1 E.1 S.1", NC="Q.1")
        self.assertEqual(kinds(ours, theirs, net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1 S.1")), [])

    def test_both_attach_to_same_net_are_connected_through_it(self):
        ours = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        theirs = net(X="A.1 B.1 C.1 S.1", Y="D.1 E.1", NC="Q.1")
        self.assertEqual(kinds(ours, theirs, net(X="A.1 B.1 C.1 Q.1 S.1", Y="D.1 E.1"), fatal=False), [])

    def test_new_parts_from_each_side(self):
        ours = {**BASE, **net(X="N.1", Y="N.2")}
        theirs = {**BASE, **net(X="M.1", NC="M.2")}
        self.assertEqual(kinds(ours, theirs, {**ours, **theirs}, fatal=False), [])

    def test_rename_alone(self):
        renamed = net(X2="A.1 B.1 C.1", Y="D.1 E.1", NC="Q.1 S.1")
        self.assertEqual(kinds(renamed, BASE, renamed), [])

    def test_auto_names_may_shift(self):
        base, ours = net(AUTO1="A.1 B.1", NC="Q.1"), net(AUTO7="A.1 B.1", NC="Q.1")
        self.assertEqual(kinds(ours, base, net(AUTO9="A.1 B.1", NC="Q.1"), base), [])

    def test_detached_pin_does_not_follow_new_pin(self):
        # ours 把 C.1 从 X 挪到已有的 Y；theirs 往 X 接了 Q.1
        ours = net(X="A.1 B.1", Y="D.1 E.1 C.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        self.assertEqual(kinds(ours, theirs, net(X="A.1 B.1 Q.1", Y="D.1 E.1 C.1", NC="S.1")), [])

    def test_pin_leaving_alone_for_a_new_net_with_new_pins(self):
        """真实历史里的例子：C 离开 X，和新放的 T 组成新网络；X 上的老引脚都还在，另一边接上来的 Q 跟着它们。"""
        ours = net(X="A.1 B.1", NEW="C.1 T.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        self.assertEqual(kinds(ours, theirs, net(X="A.1 B.1 Q.1", NEW="C.1 T.1", Y="D.1 E.1", NC="S.1")), [])

    def test_whole_net_renamed_while_two_pins_join_it(self):
        """X 上只有一个引脚，整个改名；另一边往 X 上接了两个引脚。它们互相连着，但都没接到该接的地方。"""
        base = net(X="A.1", Y="K.1 L.1", NC="Q.1")
        ours = net(X2="A.1", Y="K.1 L.1", NC="Q.1")
        theirs = net(X="A.1 K.1 Q.1", Y="L.1")
        f, = compare(base, ours, theirs, net(X2="A.1", X="K.1 Q.1", Y="L.1"))
        self.assertEqual((f.kind, f.fatal, f.net, f.new_net, f.pins, f.attached), ("net-split", True, "X", "X2", [("A", "1")], [("K", "1"), ("Q", "1")]))

    def test_last_pin_leaves_while_others_join(self):
        """真实历史里的例子：X 上原来的引脚各被一边挪走，两边又都往 X 上接新引脚。X 上没有留下老引脚，新接的该跟谁要人来定。"""
        base = net(X="A.1 B.1", Y="K.1 L.1", NC="Q.1 S.1")
        ours, theirs = net(X="A.1 Q.1", V="B.1", Y="K.1 L.1", NC="S.1"), net(X="B.1 S.1", R="A.1", Y="K.1 L.1", NC="Q.1")
        found = [f for f in compare(base, ours, theirs, net(X="Q.1 S.1", V="B.1", R="A.1", Y="K.1 L.1")) if f.kind == "net-split"]
        self.assertEqual([(f.new_net, f.side, f.attached) for f in found], [("R", "theirs", [("Q", "1")]), ("V", "ours", [("S", "1")])])

    def test_last_pin_cut_off_while_others_join_is_broken(self):
        """A 只是断开、没有接到别处：Q 接过来就悬空了，不给裁决放行的机会。"""
        base, ours, theirs = net(X="A.1", NC="Q.1"), net(NC="A.1 Q.1"), net(X="A.1 Q.1")
        self.assertEqual([f.kind for f in compare(base, ours, theirs, net(X="Q.1", NC="A.1"))], ["broken"])

    def test_pin_moved_alone_to_a_new_net_counts_as_detached(self):
        """真实历史里的例子：C 单独挪到一个还没有别的引脚的新网络，另一边往原网络上接了 Q。"""
        ours = net(X="A.1 B.1", NEW="C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        self.assertEqual(kinds(ours, theirs, net(X="A.1 B.1 Q.1", NEW="C.1", Y="D.1 E.1", NC="S.1")), [])

    def test_same_new_net_name_is_only_a_notice(self):
        ours = net(X="A.1 B.1 C.1", Y="D.1 E.1", SDA="Q.1", NC="S.1")
        theirs = net(X="A.1 B.1 C.1", Y="D.1 E.1", SDA="S.1", NC="Q.1")
        merged = net(X="A.1 B.1 C.1", Y="D.1 E.1", SDA="Q.1 S.1")
        new = lambda n, *gone: {k: v for k, v in n.items() if k not in gone}
        base, ours, theirs = new(BASE, "Q", "S"), new(ours, "S"), new(theirs, "Q")
        self.assertEqual(kinds(ours, theirs, merged, base), [])
        self.assertEqual(kinds(ours, theirs, merged, base, fatal=False), ["joined"])


    def test_pins_moved_from_old_nets_to_the_same_new_net(self):
        ours = net(X="A.1 B.1", Y="D.1 E.1", SCL="C.1", NC="Q.1 S.1")
        theirs = net(X="A.1 C.1", Y="D.1 E.1", SCL="B.1", NC="Q.1 S.1")
        merged = net(X="A.1", Y="D.1 E.1", SCL="B.1 C.1", NC="Q.1 S.1")
        self.assertEqual(kinds(ours, theirs, merged), [])
        self.assertEqual(kinds(ours, theirs, merged, fatal=False), ["joined"])


    def test_one_side_joined_the_nets_itself(self):
        ours = net(NEW="A.1 B.1 C.1 D.1 E.1", NC="Q.1 S.1")
        theirs = net(NEW="A.1 B.1 C.1", Y="D.1 E.1", NC="Q.1 S.1")
        self.assertEqual(kinds(ours, theirs, ours, fatal=False), [])

    def test_wires_that_led_nowhere_are_not_existing_nets(self):
        """只连着一个引脚的自动命名网络等于没有接，两边各起同一个名字时仍然只提示。"""
        base = net(AUTO1="Q.1", AUTO2="S.1")
        merged = net(SDA="Q.1 S.1")
        self.assertEqual(kinds(net(SDA="Q.1", AUTO2="S.1"), net(AUTO1="Q.1", SDA="S.1"), merged, base, fatal=False), ["joined"])


class Failures(unittest.TestCase):
    def joined(self, base, ours, theirs, merged):
        found, = [f for f in compare(base, ours, theirs, merged) if f.fatal]
        self.assertEqual(found.kind, "net-join")
        return found.net, found.old

    def test_two_existing_nets_renamed_alike(self):
        ours = net(NEW="A.1 B.1 C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1", NEW="D.1 E.1", NC="Q.1 S.1")
        merged = net(NEW="A.1 B.1 C.1 D.1 E.1", NC="Q.1 S.1")
        self.assertEqual(self.joined(BASE, ours, theirs, merged), ("NEW", {"ours": {"X": True}, "theirs": {"Y": True}}))

    def test_existing_nets_meet_through_a_pin_both_sides_attached(self):
        """两边都把 Q 接到 NEW。Q 和 X、Q 和 Y 都是有人要的，X 和 Y 却没有人要连。"""
        ours = net(NEW="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        theirs = net(X="A.1 B.1 C.1", NEW="D.1 E.1 Q.1", NC="S.1")
        merged = net(NEW="A.1 B.1 C.1 D.1 E.1 Q.1", NC="S.1")
        self.assertEqual(self.joined(BASE, ours, theirs, merged)[0], "NEW")

    def test_unnamed_nets_count_when_they_connect_something(self):
        base = net(AUTO1="A.1 B.1", AUTO2="D.1 E.1")
        ours, theirs = net(SDA="A.1 B.1", AUTO2="D.1 E.1"), net(AUTO1="A.1 B.1", SDA="D.1 E.1")
        name, old = self.joined(base, ours, theirs, net(SDA="A.1 B.1 D.1 E.1"))
        self.assertEqual((name, old), ("SDA", {"ours": {"$自动:A.1": True}, "theirs": {"$自动:D.1": True}}))

    def test_a_few_pins_of_each_net(self):
        ours = net(X="A.1 B.1", NEW="C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1", Y="D.1", NEW="E.1", NC="Q.1 S.1")
        merged = net(X="A.1 B.1", NEW="C.1 E.1", Y="D.1", NC="Q.1 S.1")
        self.assertEqual(self.joined(BASE, ours, theirs, merged)[1], {"ours": {"X": False}, "theirs": {"Y": False}})

    def test_rename_versus_new_connection(self):
        """一边改网络名、另一边往旧名字上接引脚：文本不冲突，电路断开。"""
        ours = net(X2="A.1 B.1 C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        merged = net(X2="A.1 B.1 C.1", X="Q.1", Y="D.1 E.1", NC="S.1")
        self.assertEqual(kinds(ours, theirs, merged), ["net-split"])

    def test_partial_rename_versus_new_connection(self):
        ours = net(X2="A.1 B.1", X="C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        merged = net(X2="A.1 B.1", X="C.1 Q.1", Y="D.1 E.1", NC="S.1")
        self.assertEqual(kinds(ours, theirs, merged), ["net-split"])
        f, = compare(BASE, ours, theirs, merged)
        self.assertEqual((f.net, f.new_net, f.side, f.pins, f.attached), ("X", "X2", "ours", [("A", "1"), ("B", "1")], [("Q", "1")]))
        g, = compare(BASE, theirs, ours, merged)
        self.assertEqual((g.side, g.pins, g.attached), ("theirs", f.pins, f.attached))

    def test_split_net_with_the_new_pin_in_neither_place(self):
        """新接的引脚没有和留下的老引脚连着：不是「该跟谁」的问题，是断开了。"""
        ours = net(X2="A.1 B.1", X="C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        for merged in (net(X2="A.1 B.1", X="C.1", Y="D.1 E.1", NC="S.1 Q.1"), net(X2="A.1 B.1 Q.1", X="C.1", Y="D.1 E.1", NC="S.1")):
            self.assertIn("broken", kinds(ours, theirs, merged))

    def test_moved_pin_left_on_an_auto_named_net(self):
        """ours 把 C 从自动命名的网络上断开，合并结果却没断；theirs 同时接了 Q，不能让它掩盖过去。"""
        base = net(AUTO1="A.1 B.1 C.1", NC="Q.1")
        ours, theirs = net(AUTO1="A.1 B.1", NC="C.1 Q.1"), net(AUTO1="A.1 B.1 C.1 Q.1")
        self.assertEqual(kinds(ours, theirs, net(AUTO1="A.1 B.1 Q.1", NC="C.1"), base), [])
        self.assertIn("reconnected", kinds(ours, theirs, theirs, base))

    def test_whole_net_merged_into_existing_one(self):
        ours = net(Y="D.1 E.1 A.1 B.1 C.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        merged = net(Y="D.1 E.1 A.1 B.1 C.1", X="Q.1", NC="S.1")
        self.assertEqual(kinds(ours, theirs, merged), ["net-split"])

    def test_short(self):
        merged = net(X="A.1 B.1 C.1 D.1 E.1", NC="Q.1 S.1")
        self.assertIn("shorted", kinds(BASE, BASE, merged))

    def test_accidental_auto_net_short(self):
        base = {k: v for k, v in BASE.items() if k not in "QS"}
        ours, theirs = {**base, "Q": {"1": "$1N9"}}, {**base, "S": {"1": "$1N9"}}
        self.assertEqual(kinds(ours, theirs, {**ours, **theirs}, base), ["shorted"])

    def test_lost_connection_and_lost_disconnection(self):
        self.assertIn("broken", kinds(BASE, BASE, net(X="A.1 B.1", Y="D.1 E.1", NC="Q.1 S.1 C.1")))
        cut = net(X="A.1 B.1", Y="D.1 E.1", NC="Q.1 S.1 C.1")
        self.assertIn("reconnected", kinds(cut, BASE, BASE))

    def test_pins_missing_or_revived(self):
        gone = {k: v for k, v in BASE.items() if k != "E"}
        self.assertEqual(kinds(BASE, BASE, gone), ["missing-pin"])
        self.assertEqual(kinds(gone, BASE, BASE), ["extra-pin"])

    def test_same_pin_to_different_nets(self):
        ours = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        theirs = net(X="A.1 B.1 C.1", Y="D.1 E.1 Q.1", NC="S.1")
        self.assertIn("both-changed", kinds(ours, theirs, ours))

    def test_wrong_name(self):
        merged = net(Z="A.1 B.1 C.1", Y="D.1 E.1", NC="Q.1 S.1")
        self.assertEqual(kinds(BASE, BASE, merged), ["net-name"])


class Properties(unittest.TestCase):
    def test_a_property_dropped_by_one_side_is_not_a_clash(self):
        base, gone = {"U": {"Noise": "42uV", "Name": "A"}}, {"U": {"Noise": None, "Name": "A"}}
        self.assertEqual(compare_props(base, base, gone, gone), [])
        self.assertEqual([f.kind for f in compare_props(base, base, gone, base)], ["property"])

    def test_two_different_values_clash(self):
        make = lambda name: {"R": {"Name": name}}
        self.assertEqual([f.kind for f in compare_props(make("1k"), make("2k"), make("3k"), make("2k"))], ["both-changed"])
        self.assertEqual(compare_props(make("1k"), make("2k"), make("1k"), make("2k")), [])


class Desync(unittest.TestCase):
    def test_lists_pins_and_parts(self):
        sch, pcb = net(X="A.1", Y="B.1", NC="C.1"), net(X="A.1", Z="B.1")
        self.assertEqual(set(desync(sch, pcb)), {("B", "1"), ("C", "*")})


if __name__ == "__main__":
    unittest.main()
