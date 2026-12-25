# JSON 报告

`--json 文件` 写出的报告，和 MCP 工具返回的 `structuredContent` 是同一份。下面写每个字段是什么意思。

报告只写到新文件、空文件，或者盖掉本工具以前写的报告。指到别的文件上时退出码是 2，那个文件不变。是不是本工具以前写的报告，只看最外层有没有 `tool_version`、`status`、`exit_code` 这三个键：别的程序写的 JSON 碰巧也有这三个键，会被当成以前的报告盖掉。

合并已经做完、报告却没有写成时（例如中途有人在那个位置建了一个目录），结论和退出码照旧：命令行在标准错误里说一句「报告没有写成」，MCP 工具在返回的 `notes` 里加这一行。

## 合并报告

`merge`、`git-merge`，以及 MCP 的 `merge_projects`、`git_merge`。

| 字段 | 意思 |
|---|---|
| `tool_version` | 工具版本 |
| `status` | 一句话结论 |
| `exit_code` | 退出码：0 已写出，1 有冲突，2 输入有误，3 复验不通过，4 客户端不可用或中断 |
| `inputs` | 这次的输入。`merge` 是三份目录和输出目录，`git-merge` 是三个提交、工程目录和生成的提交；另有 `resolve`（用的裁决文件）、`resolve_template`（待填的裁决文件写到了哪里，没有写是 `null`）、`ours_as` 和 `theirs_as`（两边各是谁） |
| `conflicts` | 没有解决的冲突，每条的内容见 [resolving.md](resolving.md#冲突的种类) |
| `resolve_template` | 待填的裁决：`{"冲突标识": ""}`，已经用裁决文件决定过的带着原来的值。没有能裁决的冲突时是 `null` |
| `renumber_command` | 有位号重复时，自动改号的命令。从 MCP 调用时写的是该加哪个参数 |
| `next_command` | 有冲突时接下来运行的命令。从 MCP 调用时写的是该怎么再调用一次 |
| `drawings` | 写了 `--draw` 时画出来的图，每张有 `file`、所在的 PCB 文件 `where`、坐标 `x` 和 `y`；`id` 是冲突标识，复验里新增的 DRC 违例没有标识，是 `null` |
| `verification` | 复验的结果。`null` 有两种情况：**没有复验**（加了 `--no-verify`、有冲突、或者只有一边改过），这时 `repoured` 一定是空的；**复验中断**（客户端不可用或重试后仍然失败，退出码 4），这时 `status` 是「无法完成复验」和原因，`repoured` 不空就说明重铺已经做完、复验没有做完。`ok` 是不是全部通过，`seconds` 用时，`retries` 是客户端没有响应或崩溃、重做过的步，`checks` 是六项检查，每项有 `name`、`ok`、`summary`、`problems`（不通过的原因）和 `notes`（提示，不影响通过）；DRC 那一项另有 `violations`，封装那一项另有 `footprints`，同步那一项另有 `mismatches`（某一边带来的不一致，每组有 `what`、`pins`、`from`） |
| `resolved` | 按裁决文件处理了哪几处，`take` 是取了什么，`dropped` 是放弃了哪些改动 |
| `renames` | 自动改过的位号和唯一 ID |
| `confirm` | 没有拦下、但需要人确认的事 |
| `notes` | 其余的提示 |
| `part_changes` | 哪些器件换了封装、器件或符号，来自哪一边 |
| `repoured` | 这次**已经用编辑器重铺过铜**的 PCB 文件。没有复验时一定是空的 |
| `stale_pours` | 两边都动过铜、填充**已经过期、还没有重铺**的 PCB 文件；打开以后要重铺。重铺过的不列在这里 |
| `sessions_left_open` | 复验时本工具在客户端里开的无界面会话，用完没能关掉的会话 id。一般是空的；不空时 `notes` 里写着逐个关掉的命令（`session close --session 会话id --destroy true`），不关会一直占着客户端的内存 |
| `changes` | 每个文件改动的记录数：`ours` 只有 ours 改，`theirs` 只有 theirs 改，`both` 两边都改，`字段级合并` 是两边改了同一条记录的不同字段、合成一条 |
| `normalized` | 编辑器保存时顺手做的改写有几处，不是人的改动 |
| `swept` | 合并后没有人再用、已经清理掉的网络和库文档 |

0.7.0 和更早的版本里，`repoured` 列的其实是填充过期的文件，没有重铺也列。0.8.0 起分成上面两个字段。

## 其余命令的报告

都有 `tool_version`、`status`、`exit_code`。

| 命令 | 另外有 |
|---|---|
| `scope`，MCP 的 `check_scope` | `base`、`copy`、`person`；`findings` 是逐处越界，带对象、位置（`at`，挪动过的器件是挪动前的位置，另有 `moved_to`）、属于谁（`owners`）；`notes` |
| `inspect`，MCP 的 `inspect_project` | `documents` 是图页和 PCB，带标题、文件和器件；`notes` |
| `doctor` | `checks` 逐项写 `name`、`state`、`found`、`fix`；`notes`；`sessions_left_open`，意思同上 |

MCP 的 `inspect_project` 和 `check_scope` 是只读的，不收写文件的参数，要存就由调用的一方自己存。
