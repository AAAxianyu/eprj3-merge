"""逐网络引脚比较的判据。网表都是为测试构造的。"""
import unittest

from eprj3_merge.netcompare import compare, desync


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

    def test_same_new_net_name_is_only_a_notice(self):
        ours = net(X="A.1 B.1 C.1", Y="D.1 E.1", SDA="Q.1", NC="S.1")
        theirs = net(X="A.1 B.1 C.1", Y="D.1 E.1", SDA="S.1", NC="Q.1")
        merged = net(X="A.1 B.1 C.1", Y="D.1 E.1", SDA="Q.1 S.1")
        new = lambda n, *gone: {k: v for k, v in n.items() if k not in gone}
        base, ours, theirs = new(BASE, "Q", "S"), new(ours, "S"), new(theirs, "Q")
        self.assertEqual(kinds(ours, theirs, merged, base), [])
        self.assertEqual(kinds(ours, theirs, merged, base, fatal=False), ["joined"])


class Failures(unittest.TestCase):
    def test_rename_versus_new_connection(self):
        """一边改网络名、另一边往旧名字上接引脚：文本不冲突，电路断开。"""
        ours = net(X2="A.1 B.1 C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        merged = net(X2="A.1 B.1 C.1", X="Q.1", Y="D.1 E.1", NC="S.1")
        self.assertIn("broken", kinds(ours, theirs, merged))

    def test_partial_rename_versus_new_connection(self):
        ours = net(X2="A.1 B.1", X="C.1", Y="D.1 E.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        merged = net(X2="A.1 B.1", X="C.1 Q.1", Y="D.1 E.1", NC="S.1")
        self.assertIn("broken", kinds(ours, theirs, merged))

    def test_whole_net_merged_into_existing_one(self):
        ours = net(Y="D.1 E.1 A.1 B.1 C.1", NC="Q.1 S.1")
        theirs = net(X="A.1 B.1 C.1 Q.1", Y="D.1 E.1", NC="S.1")
        merged = net(Y="D.1 E.1 A.1 B.1 C.1", X="Q.1", NC="S.1")
        self.assertIn("broken", kinds(ours, theirs, merged))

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


class Desync(unittest.TestCase):
    def test_lists_pins_and_parts(self):
        sch, pcb = net(X="A.1", Y="B.1", NC="C.1"), net(X="A.1", Z="B.1")
        self.assertEqual(set(desync(sch, pcb)), {("B", "1"), ("C", "*")})


if __name__ == "__main__":
    unittest.main()
