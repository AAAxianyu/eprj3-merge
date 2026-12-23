"""逐网络、逐引脚核对合并结果的连接关系。

输入是编辑器给出的四份网表（基线、ours、theirs、合并结果），形如
``{器件唯一 ID: {引脚号: 网络名}}``。本模块不引用合并代码，也不读工程文件：
合并器算错时，这里不会跟着错。判据的完整说明见 docs/verification.md。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations

Netlist = dict[str, dict[str, str]]
Pin = tuple[str, str]
BASE, OURS, THEIRS, MERGED = range(4)
SIDE = {OURS: "ours", THEIRS: "theirs"}


@dataclass
class Finding:
    kind: str           # missing-pin / extra-pin / broken / shorted / reconnected / net-name / both-changed / property / joined / net-join / net-split
    text: str
    pins: list[Pin] = field(default_factory=list)
    fatal: bool = True  # False 为提示，不影响是否通过
    net: str | None = None      # joined、net-join：相连的网络名；net-split：原网络
    # net-split 才有：新网络、谁挪走的、另一边新接到原网络上的引脚；pins 是被挪走的
    new_net: str | None = None
    side: str | None = None
    attached: list[Pin] = field(default_factory=list)
    old: dict[str, dict[str, bool]] = field(default_factory=dict)   # net-join 才有：两边各接过来基线里的哪些网络，是不是整个改名


def is_auto(net: str | None) -> bool:
    """编辑器自动起的网络名。编号会随页面内容变化，不能跨副本比较。"""
    return bool(net) and net.startswith("$")


def _pins(netlist: Netlist) -> dict[Pin, str]:
    """引脚 -> 网络标记。空网络给每个引脚一个独有标记；自动网名换成网内最小引脚。"""
    flat = {(comp, pin): net or "" for comp, pins in netlist.items() for pin, net in pins.items()}
    first: dict[str, Pin] = {}
    for pin in sorted(flat):
        first.setdefault(flat[pin], pin)
    out = {}
    for pin, net in flat.items():
        if not net:
            out[pin] = f"未连接:{pin[0]}.{pin[1]}"
        elif is_auto(net):
            out[pin] = "$自动:{}.{}".format(*first[net])
        else:
            out[pin] = net
    return out


def _three_way(base, ours, theirs):
    """两边只有一边变就取变的那边；都变且不同时返回 None。"""
    if ours == theirs or theirs == base:
        return ours
    return theirs if ours == base else None


def _named(token: str | None) -> bool:
    return token is not None and not token.startswith(("$", "未连接:"))


def compare(base: Netlist, ours: Netlist, theirs: Netlist, merged: Netlist,
            names: dict[str, str] | None = None) -> list[Finding]:
    """返回全部不符合预期的地方；fatal 的一条都没有才算通过。"""
    names = names or {}
    sides = [_pins(n) for n in (base, ours, theirs, merged)]
    show = lambda pin: f"{names.get(pin[0], pin[0])}.{pin[1]}"
    listing = lambda pins: "、".join(map(show, sorted(pins)[:8])) + (f" 等 {len(pins)} 个引脚" if len(pins) > 8 else "")
    out: list[Finding] = []

    # 1. 引脚该有的有、该没的没
    present: dict[Pin, tuple] = {}
    missing, extra = [], []
    for pin in sorted(set().union(*sides)):
        state = tuple(side.get(pin) for side in sides)
        b, o, t, m = (s is not None for s in state)
        expected = _three_way(b, o, t)
        if m and expected:
            present[pin] = state
        elif m:
            extra.append(pin)
        elif expected:
            missing.append(pin)
    if missing:
        out.append(Finding("missing-pin", f"合并结果少了引脚：{listing(missing)}", missing))
    if extra:
        out.append(Finding("extra-pin", f"合并结果多了已被删除的引脚：{listing(extra)}", extra))

    # 2. 四份里处境完全相同的引脚归为一组，组内必然一致，只比较组与组
    groups: dict[tuple, list[Pin]] = defaultdict(list)
    for pin, state in present.items():
        groups[state].append(pin)
    states = list(groups)
    pairs = set()
    for side in range(4):
        by_net = defaultdict(list)
        for index, state in enumerate(states):
            if state[side] is not None:
                by_net[state[side]].append(index)
        for members in by_net.values():
            pairs.update(combinations(members, 2))

    def joined(side, i, j):
        a, b = states[i][side], states[j][side]
        return None if a is None or b is None else a == b

    parent = list(range(len(states)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    expected = {}
    for i, j in pairs:
        b, o, t = (joined(s, i, j) for s in (BASE, OURS, THEIRS))
        if o is None or t is None:
            want = t if o is None else o        # 引脚只在一边存在，听那一边的；分属两边时无从判断
        elif b is None:
            want = o or t
        else:
            want = _three_way(b, o, t)
        expected[i, j] = want
    # 一边挪走 p、另一边把 q 接到原网络：单看另一边 p、q 相连，但它们不必相连，不能当作连通的依据
    apart = {pair: found for pair, want in expected.items() if want and (found := _left_behind(states, expected, *pair))}
    for (i, j), want in expected.items():
        if want and (i, j) not in apart:
            parent[root(i)] = root(j)

    left = [Counter((state[BASE], state[side]) for state in present.values()) for side in range(4)]    # 从哪个网络去了哪个网络，各几个引脚
    old_nets = {state[BASE] for state in states if state[BASE] is not None}
    broken, shorted, reconnected, met = defaultdict(set), defaultdict(set), defaultdict(set), defaultdict(set)
    split = defaultdict(set)
    for (i, j), want in sorted(expected.items()):
        got = joined(MERGED, i, j)
        both = groups[states[i]] + groups[states[j]]
        if want and not got:
            side, p, q, stay = apart.get((i, j)) or (None, None, None, None)
            if stay == []:
                split[states[p][BASE], states[p][side], side].update(groups[states[q]])
                continue
            if not any(states[k][MERGED] == states[q][MERGED] for k in stay or ()):
                broken[_pair(states[i][MERGED], states[j][MERGED])].update(both)
                continue
            # q 和留在原网络上的老引脚还连着。p 断开了、去了已有的网络、或者独自去了新网络，都只是把 p 挪走；
            # 几个引脚一起去了同一个新网络，可能是把网络拆开，也可能是改名改了一半，分不清 q 该跟谁
            old, new = states[p][BASE], states[p][side]
            if not new.startswith("未连接:") and new not in old_nets and left[side][old, new] > 1:
                split[old, new, side].update(groups[states[q]])
        elif got and not want and root(i) != root(j):
            net = states[i][MERGED]
            meant = want is None or all(_expected_net(states[k]) == net for k in (i, j))
            if meant and _named(net) and net not in old_nets:
                met[net].update(both)           # 两边各自接到新网络、用户起了同一个名字：按名字相连是 EDA 的本意，只提示
            elif want is False and joined(BASE, i, j):
                reconnected[net].update(both)
            else:
                shorted[net].update(both)
    joins = _joined_nets(states, groups, old_nets)
    for net, (old, pins) in joins.items():
        named = lambda tokens: " 和 ".join(map(_net, tokens))
        out.append(Finding("net-join", f"基线里分属 {named(sorted({*old[SIDE[OURS]], *old[SIDE[THEIRS]]}))} 的引脚合并后连到了同一个新网络 {net}：{listing(pins)}",
                           pins, net=net, old=old))
        met.pop(net, None)
    for (a, b), pins in broken.items():
        here = [listing([p for p in pins if present[p][MERGED] == net]) for net in (a, b)]
        out.append(Finding("broken", f"本应连通的引脚被分到两个网络：{_net(a)} 上的 {here[0]}；{_net(b)} 上的 {here[1]}",
                           sorted(pins)))
    for net, pins in shorted.items():
        out.append(Finding("shorted", f"{_net(net)} 把本不相连的引脚连到了一起：{listing(pins)}", sorted(pins)))
    for net, pins in reconnected.items():
        out.append(Finding("reconnected", f"有一边断开的连接在 {_net(net)} 上又连上了：{listing(pins)}", sorted(pins)))
    for (old, new, side), pins in sorted(split.items()):
        moved = sorted(pin for pin, state in present.items() if (state[BASE], state[side]) == (old, new))
        who, other = SIDE[side], SIDE[OURS + THEIRS - side]
        out.append(Finding("net-split", f"{who} 把{_net(old)} 上的 {listing(moved)} 挪到了{_net(new)}，{other} 同时把 {listing(pins)} "
                           f"接到{_net(old)}，分不清新接的该跟谁", moved, net=old, new_net=new, side=who, attached=sorted(pins)))
    for net, pins in met.items():
        out.append(Finding("joined", f"两边各自新建了同名网络 {net}，合并后相连：{listing(pins)}", sorted(pins), fatal=False, net=net))

    # 3. 网络名
    renamed, clash = defaultdict(list), defaultdict(list)
    for pin, state in present.items():
        _, o, t, m = state
        want = _expected_net(state)
        if want is None:
            clash[o, t].append(pin)
        elif want != m and (_named(want) or _named(m)):
            renamed[want, m].append(pin)
    for (o, t), pins in clash.items():
        if _named(o) or _named(t):
            out.append(Finding("both-changed", f"两边把同一个引脚接到了不同网络：ours 接 {_net(o)}，theirs 接 {_net(t)}：{listing(pins)}", pins))
    for (want, m), pins in renamed.items():
        out.append(Finding("net-name", f"网络应为 {_net(want)}，合并结果是 {_net(m)}：{listing(pins)}", pins))
    return out


def _joined_nets(states: list[tuple], groups: dict, old_nets: set) -> dict[str, tuple[dict, list[Pin]]]:
    """两边各把已有的网络改成同一个新名字，基线里分开的网络因此连到了一起；一边自己就连上的不算。
    返回 {新名字: ({哪一边: {它接过来的旧网络: 是不是整个改名}}, 相连的引脚)}。只看引脚在四份里各属于哪个网络，不看两两之间该不该连：
    两边都把同一个引脚接到这个名字上时，经过它绕一圈，每一段连接都像是有人要的。"""
    size = Counter(state[BASE] for state in states for _ in groups[state])
    known = lambda token: _named(token) or bool(token) and token.startswith("$") and size[token] > 1      # 只连着一个引脚的自动网络等于没接
    out = {}
    for net in sorted({s[MERGED] for s in states if _named(s[MERGED])} - old_nets):
        here = [s for s in states if s[MERGED] == net]
        old = {side: {s[BASE] for s in here if s[side] == net and known(s[BASE])} for side in (OURS, THEIRS)}
        met = {n for a in old[OURS] for b in old[THEIRS] if a != b and not {a, b} <= old[OURS] and not {a, b} <= old[THEIRS] for n in (a, b)}
        if met:
            left = {side: {s[BASE] for s in states if s[side] is not None and s[side] != net} for side in old}
            out[net] = ({SIDE[side]: {t: t not in left[side] for t in sorted(tokens & met)} for side, tokens in old.items()},
                        sorted(p for s in here for p in groups[s]))
    return out


def _expected_net(state: tuple) -> str | None:
    """按三方规则，这个引脚应当在哪个网络上；两边改得不同时为 None。"""
    b, o, t, _ = state
    return _three_way(b, o, t) if None not in (o, t) else (o if t is None else t)


def _left_behind(states, expected, i, j) -> tuple | None:
    """一边把引脚 p 从网络 X 上挪走，另一边同时往 X 上接了 q。返回 (挪走 p 的那一边, p, q, X 上留下并且应与 q 相连的老引脚)。

    X 上的老引脚全挪走了、只剩新接的，也算，这时最后一项是空的：看起来和给 X 改名没有区别，去的是已有的网络也一样，
    所以总要人来确认。要求 p、q 在合并结果里都还在各自那一边给它的网络上；p 只是断开、没有接到别处的不算。
    """
    for p, q in ((i, j), (j, i)):
        old = states[p][BASE]
        for side, other in ((OURS, THEIRS), (THEIRS, OURS)):
            if (old is None or states[p][side] in (None, old) or states[q][side] not in (None, states[q][BASE])
                    or states[p][other] != states[q][other]):
                continue
            stay = [k for k in range(len(states)) if k not in (p, q) and states[k][BASE] == old
                    and states[k][other] == states[q][other] and expected.get((min(k, q), max(k, q)))]
            if stay:
                return side, p, q, stay
            gone = not any(k not in (p, q) and states[k][BASE] == old and _expected_net(states[k]) == old for k in range(len(states)))
            if (gone and _named(states[p][side]) and states[p][MERGED] == states[p][side]
                    and _named(old) and states[q][MERGED] == states[q][other] == old):
                return side, p, q, []
    return None


def _pair(a, b):
    return (a, b) if a <= b else (b, a)


def _net(token: str) -> str:
    if token.startswith("未连接:"):
        return "未连接"
    return "自动命名的网络" if token.startswith("$") else f"网络 {token}"


def compare_props(base: dict, ours: dict, theirs: dict, merged: dict, names: dict[str, str] | None = None) -> list[Finding]:
    """器件属性（位号、阻值、封装等）按同样的三方规则核对。输入为 {唯一 ID: {属性名: 值}}。"""
    names = names or {}
    out = []
    for comp, now in sorted(merged.items()):
        b, o, t = (side.get(comp) for side in (base, ours, theirs))
        if o is None and t is None:
            continue        # 多出来的器件由引脚比较报告
        for key in sorted({*now, *(o or {}), *(t or {})}):
            x, y, z, m = ((side or {}).get(key) or "" for side in (b, o, t, now))      # 没有这个属性和值为空一样看待
            if any(str(v).startswith("$") for v in (x, y, z, m)):
                continue        # Channel ID 一类由编辑器按页内顺序自动编号，会随改动漂移
            want = z if o is None else y if t is None else _three_way(x, y, z)
            if want is None:
                out.append(Finding("both-changed", f"两边把 {names.get(comp, comp)} 的 {key} 改成了不同的值：{y}、{z}", [(comp, "*")]))
            elif want != m:
                out.append(Finding("property", f"{names.get(comp, comp)} 的 {key} 应为 {want or '空'}，合并结果是 {m or '空'}", [(comp, "*")]))
    return out


def desync(schematic: Netlist, pcb: Netlist) -> dict[Pin, str]:
    """原理图与 PCB 对不上的引脚（引脚号 * 表示整个器件只在一边）。"""
    out = {}
    for comp in sorted({*schematic, *pcb}):
        if comp not in pcb or comp not in schematic:
            out[comp, "*"] = "只在原理图上" if comp in schematic else "只在 PCB 上"
            continue
        a, b = schematic[comp], pcb[comp]
        for pin in sorted({*a, *b}):
            x, y = a.get(pin) or "", b.get(pin) or ""
            if x != y:
                out[comp, pin] = f"原理图 {x or '未连接'}，PCB {y or '未连接'}"
    return out
