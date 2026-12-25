# 验收表

立项文字里的九个目标，每一个怎样算达到、用什么命令查、证据在哪里。表里的每一行都由脚本当场跑出来：

```bash
python3 scripts/fetch_projects.py --history     # 先拉取公开工程和提交历史，约 100 MB
python3 scripts/acceptance.py                   # 离线档，不需要客户端，约 10 分钟
python3 scripts/acceptance.py --full            # 完整档，再加上要客户端的，第一次约 3 小时
python3 scripts/acceptance.py --only G3         # 只查一个目标，也可以写到某一行，例如 G3.1
```

| 退出码 | 含义 |
|---|---|
| 0 | 这一档全部通过 |
| 1 | 有没过的 |
| 2 | 参数有误 |
| 4 | 没有没过的，但有没跑成的：没有客户端，或者没有拉取公开工程 |

跳过的测试算「没跑成」，不算通过。离线档里，要客户端的行写「要客户端」，不影响退出码。

**跑过的记录：**离线档见 [offline.md](acceptance/offline.md)，逐项明细在 [offline.json](acceptance/offline.json)；完整档见 [full.md](acceptance/full.md)，明细在 [full.json](acceptance/full.json)，客户端没有响应或崩溃、重做过的步写在用例的 `retries` 里。记录里写明日期、提交、版本和环境，去掉了本机路径和用户名。

工程要分清：`examples/` 里的用例都是**构造的**；G1、G7 用的是公开的真实工程，其中 G7 的两边是从一次真实提交拆出来的，不是真实的分叉。

## 逐条对应

### G1 解析并逐字节写回，不少于 3 个公开真实工程（10%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G1.1 | 不少于 3 个公开工程读入再写出，每个文件逐字节相同 | 离线档 | `python3 -m eprj3_merge roundtrip 工程目录`，工程见 [tests/projects.json](../tests/projects.json) |
| G1.2 | 解析和写回的测试通过，含换行、转义、坏行、重复记录 | 离线档 | `test_records`、`test_project` |

### G2 记录级三方合并，原理图与 PCB（20%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G2.1 | 三方合并的规则测试通过，同样的输入得到逐字节相同的输出 | 离线档 | `test_merge`、`test_cases.Offline`、`test_cases.NewPages`、`test_history.Reproducible` |
| G2.2 | 49 次真实提交，只有一边改、两边改得一样时，合并结果逐字节等于那次提交 | 离线档 | `test_history.History`，3 种情形共 147 次合并 |
| G2.3 | 应当合并的用例全部写出 | 离线档 | 对每个用例运行 `merge --no-verify` |
| G2.4 | 应当合并的用例全部通过编辑器复验并写出 | 完整档 | 对每个用例运行 `merge` |

规则见 [merge-rules.md](merge-rules.md)。

### G3 冲突识别不少于 8 类，其中语义冲突不少于 5 类，每类有最小用例，含 JSON 报告与裁决文件（15%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G3.1 | 合并阶段能发现的冲突：退出码 1，报告列出冲突，不写出，不少于 8 类 | 离线档 | 对每个用例运行 `merge --no-verify --json` |
| G3.2 | 要靠复验发现的冲突：退出码 3，不写出 | 完整档 | 对每个用例运行 `merge --no-verify --json`，能合并；再运行 `merge --json`，拦下 |
| G3.3 | 同样的改动交给 git merge，五类语义冲突都有用例合并成功、没有提示 | 离线档 | `test_cases.PlainGit` |
| G3.4 | JSON 报告、冲突标识和裁决文件的测试通过 | 离线档 | `test_resolve`、`test_cases.CommandLine`、`test_cases.SemanticConflicts` |

九类冲突各有哪些用例，见 [semantic-conflicts.md](semantic-conflicts.md)。离线档能拦下其中 8 类；「网络拆分与新增连接相撞」要由编辑器给出网表才看得出来，所以五类语义冲突全部拦下要看完整档。裁决文件的写法见 [resolving.md](resolving.md)。

完整档第一次跑时（`aff171f`）G3.2 记成了没过：`split-net` 的退出码和写出情况都对，但复验拦下它时会同时给出一条可以裁决的 `net-split`，而脚本当时要求这类用例的冲突列表是空的。这个要求写错了，工具没有改；现在改成核对「不复验能合并，复验才拦下」，然后整套重跑，就是现在入库的这份记录。没过的那次记录在提交 `5b74da5` 里，没有删。重跑时 G7 用的是第一次在同一台机器上测出来的编辑器观测（按工程内容缓存），重铺铜和其余各行都重新开了客户端。

### G4 经官方 CLI 复验，不通过不落盘（20%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G4.1 | 没有客户端、客户端中断时退出码 4，不写出；比较器自己的测试通过 | 离线档 | `test_cases.CommandLine`、`test_cases.CrashedSession`、`test_netcompare` |
| G4.2 | 编辑器测试：案例工程本身没有格式、改写和 DRC 问题；跳过合并阶段的检查，复验单独也拦得住；合起来才有的封装不一致拦得住 | 完整档 | `tests/editor` 里的 6 项 |

「不通过不写出」的直接证据是 G3.2：复验不通过的用例，输出目录都没有出现。六项检查的判据见 [verification.md](verification.md)。

### G5 PCB 空间冲突定位到坐标和来源（10%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G5.1 | 走线相交、器件叠放：报告写明坐标和两边的来源 | 离线档 | 用例 `crossing`、`stacked-parts` |
| G5.2 | 几何计算和器件叠放的测试通过 | 离线档 | `test_space`、`test_placement` |
| G5.3 | 交点和形状与编辑器一致；间距不足的由 DRC 发现，写明来源 | 完整档 | `tests/editor` 里的 3 项 |
| G5.4 | 公开工程的板子上随机造出的碰撞，离线检查和原生 DRC 逐对相同 | 完整档 | `python3 scripts/compare_drc.py` |

### G6 Git 集成，一条命令合并两个分支上的工程（5%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G6.1 | 一条命令合并两个分支并生成合并提交；有冲突时仓库不动 | 离线档 | `test_git` |
| G6.2 | 同上，带编辑器复验 | 完整档 | `tests/editor` 的 `InGit` |

用法和限制见 [git.md](git.md)。

### G7 真实提交历史重放评测，不少于 3 个公开工程，附复现脚本（10%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G7.1 | 3 个公开工程的 49 次提交拆成两半再合并，没有剩下的冲突，不同之处都有原因 | 离线档 | `python3 scripts/replay.py` |
| G7.2 | 同上，合并结果用编辑器复验，不通过的每一步都归得出原因 | 完整档 | `python3 scripts/replay.py --verify` |

复验通过几步是测出来的数字，不是门槛。不通过的多数是真实提交自己带着问题，或者拆分把同一处连接分到了两边，逐步的原因见 [replay.md](replay.md)。编辑器看过的工程会缓存在 `out/replay-cache`，再跑一次直接用；要从头测，先删掉这个目录。

### G8 MCP 与 Skill，Claude Code 与 Codex 用同一版本、同一组用例实测（5%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G8.1 | MCP 服务和 Skill 的测试通过 | 离线档 | `test_mcp`、`test_skill` |
| G8.2 | 两个宿主用同一工具版本各跑同一组 7 个用例，日志和判定在仓库里，没过的照实列出 | 离线档 | 核对 [trials/results](../trials/results/README.md) 里的记录 |
| G8.3 | Skill 里的脚本照抄出来能在编辑器里改动、保存、合并；取消调用会关掉会话 | 完整档 | `tests/editor` 里的 2 项 |

G8.2 核对的是已有的记录，不重跑宿主：重跑要用掉两个账号的额度。两个宿主各过了 6 个用例，没过的都是用例 6「自查越界」，原因和后来的修改见 [trials/results](../trials/results/README.md)。实测用的是 0.6.0，之后的版本没有重跑这一组。

### G9 并行工作流命令（5%）

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| G9.1 | 认领范围和越界检查的测试通过 | 离线档 | `test_claims` |
| G9.2 | 真实提交按位置拆成两半，报出的越界都归得出原因 | 离线档 | `python3 scripts/replay.py --claims` |
| G9.3 | 编辑器里改了又改回原值，不报越界 | 完整档 | `tests/editor` 里的 1 项 |

写法和判断规则见 [claims.md](claims.md)。两个 Agent 同时改一块板的实测见 [trials/results](../trials/results/README.md#两个-agent-同时改一块板)。

## 测试案例

立项文字里列的六个。前五个用 [examples/cases.py](../examples/cases.py) 写出三份工程再合并，用例名依次是 `separate`、`both-add`、`same-field`、`renamed-label`、`crossing`。第六个「真实工程」就是 G7。

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| T1.1 | 正常：甲改两个阻值，乙调三段走线，自动合并 | 离线档 | `separate` |
| T1.2 | 同上，复验通过 | 完整档 | `separate` |
| T2.1 | 条件变化：两边各加一组走线和过孔，自动合并 | 离线档 | `both-add`，`git merge` 在这里报冲突，由 G3.3 核对 |
| T2.2 | 同上，复验通过 | 完整档 | `both-add` |
| T3 | 异常一：同一电阻改成两个阻值，报冲突，不写出 | 离线档 | `same-field` |
| T4 | 异常二：网络改名，另一边接到旧名字，报冲突并指出新名字 | 离线档 | `renamed-label` |
| T5 | 异常三：两段不同网络的走线交叉，报冲突并指出交点和来源 | 离线档 | `crossing` |

## 全部测试

| 编号 | 怎样算达到 | 档 | 命令或测试 |
|---|---|---|---|
| S1 | 全部离线测试 | 离线档 | `python3 -m unittest discover -s tests` |
| S2 | 全部编辑器测试 | 完整档 | `python3 -m unittest discover -s tests/editor` |

## 验收通过说明不了什么

- 用例是照着已知的冲突种类构造的，通过说明这些情况拦得住，不说明没有别的漏报。
- 重放的两半来自同一次提交，不会改到同一个字段，零冲突不能证明冲突检测可靠。
- 复验只说明连接关系符合预期、没有新增规则违例，不判断电路设计是否合理。
- 完整档只在 macOS arm64、客户端 4.1.128 上跑，Windows 和 Linux 只自动测试了离线部分。
