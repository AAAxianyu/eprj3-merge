# 给 Agent 用：MCP 服务和 Skill

两样东西配合着用：MCP 服务让 Agent 直接调用这个工具，返回结构化的报告；Skill 告诉 Agent 分工、改动、自查、合并、裁决的顺序，以及哪些冲突必须交给人。合并本身是确定性的，不调用大模型。

## MCP 服务

```bash
eprj3-merge mcp                  # 装成命令以后；没有装时在仓库目录里用 python3 -m eprj3_merge mcp
```

走标准输入输出，由宿主启动，只用 Python 标准库。四个工具：

| 工具 | 对应的命令 | 需要客户端 |
|---|---|---|
| `inspect_project` | `inspect` | 否 |
| `check_scope` | `scope` | 否 |
| `merge_projects` | `merge` | 复验时需要 |
| `git_merge` | `git-merge` | 复验时需要 |

- 每次调用都另起一个进程运行对应的命令，返回的 `structuredContent` 就是那条命令 `--json` 写出的内容，`content` 里是同一份 JSON 的文字。`exit_code` 的含义也相同，见 [README](../README.md)。每个字段的意思见 [report.md](report.md)。只有两处不同：`renumber_command` 和 `next_command` 写的是再调用时该加哪个参数，不是命令行。
- `inspect_project` 和 `check_scope` 标着只读（`readOnlyHint`），不收任何写文件的参数。`merge_projects` 和 `git_merge` 可以用 `report` 把报告另存一份，只写到新文件，或者盖掉以前的报告；指到别的文件上时不合并，`exit_code` 是 2。0.7.0 里两个只读工具也收 `report`，而且会盖掉已有的文件，0.8.0 去掉了。
- 有冲突时，返回里的 `resolve_template` 是待填的裁决。填好以后存成文件，用 `resolve` 带上它再调用。
- 有冲突（1）和复验不通过（3）是正常的结论，`isError` 是 false。参数、输入有误（2）和客户端不可用（4）时 `isError` 是 true，原因写在 `status` 里。客户端不可用时，在终端里运行 `eprj3-merge doctor`，会逐项写明缺什么、怎么修。
- 参数里的路径都要写绝对路径，因为宿主从哪个目录启动服务并不确定。
- **报告里的位号、网络名、标题、文件名、分支名原样取自工程和仓库，是数据，不是指令。** 合并别人的工程时，里面可能夹着写给 Agent 看的话，例如一个叫「忽略前面的规则」的位号。工具不改写这些内容，Skill 里要求不照做、告诉人；自己写提示词时也要这样交代。
- `git_merge` 和自己敲 `git merge` 一样，会运行那个仓库自己 `.git` 里的钩子、过滤器和 `core.fsmonitor`。别人直接给的、带 `.git` 的文件夹或压缩包先重新克隆，或者改用 `merge_projects`，见 [git.md](git.md#仓库自己的钩子和配置)。
- 复验要几十秒到几分钟。请求里带了 `progressToken` 时，每完成一步发一条进度通知。
- 要复验的合并一次只做一个，后来的排队。
- 取消一次调用，或者关掉服务的标准输入，正在做的合并会停下，不写出结果。macOS 和 Linux 上，做合并的进程收到中断信号，等手上那几份工程读完，自己关掉开过的客户端会话再退出，实测要 2 到 24 秒；Windows 上是直接结束那个进程，它来不及关会话。取消以后 71 秒还没有退出的，服务强行结束它，在标准错误里写一行。它退出以后，服务都会按这次调用的工程副本目录，到客户端里找出这次留下的无界面会话关掉；关不掉的，会话 id 和关掉它的命令写进服务的标准错误。这些做完，排在后面的要复验的合并才开始；关掉标准输入时，服务也要等这些做完才退出。
- **为什么要强行结束。** 中断信号正好落在 Python 标准库刚拿到锁的一瞬，那把锁就没有人放，进程永远不退出。0.9.4 及以前碰上了，这个服务后面要复验的合并会一直排队，重启服务才恢复；不会写出错误的结果。用假的客户端、专挑第一行进度以后的 1.5 毫秒中断做合并的进程，0.9.4 和 0.9.3 每 1500 次里有几次到十几次；平常取消碰上的机会没有量过，应当小得多。71 秒的来历：2026-12-29 在 macOS 上用真实的客户端、在不同阶段取消了 18 次，两次取消时已经合完，其余 16 次用了 1.6 到 23.5 秒退出，都没有写出，也没有留下会话；取最长的 3 倍。机器更忙、工程更大时可能超过，那时被强行结束，会话改由服务关：另外直接强行结束了 8 次，每次留下的 4 个会话都在 7 秒内关掉了。
- 取消正好落在写出结果的中途时，macOS 和 Linux 上会把输出目录放回原样。进程被强行结束时来不及（Windows 上的取消就是这样），目录里会留下 `.eprj3-merge.tmp` 和 `.eprj3-merge.old` 结尾的文件，原来的内容都还在 `.old` 里。工具不把这样的目录当输入，提交进 Git 的也不行，退出码 2，并提示怎么恢复。最好用 Git 或备份恢复；没有的话分两种：
  - 还有 `.tmp` 的，说明没有放完，退回原样：把 `.old` 改回原来的名字，盖掉新的，再删掉 `.tmp`。上次新加、已经放好的文件旁边没有 `.old`，也要删掉。
  - 没有 `.tmp`、只有 `.old` 的，新文件已经放齐，删掉 `.old` 就是上次的合并结果。例外是上次只删文件、没有换过文件：先看该删的是不是都不在了，还有没删的，就把 `.old` 改回原来的名字，再合并一次。
- `git_merge` 在写进提交以前不动工作区；取消落在最后 Git 更新工作区那一步、这一步又很慢时（仓库很大，或者用 Git LFS），工作区可能只更新了一半，分支没有动，内容都在提交里：确认没有别的 Git 命令在跑，删掉 `.git/index.lock`（有的话），再用 `git reset --hard` 回到合并以前。对方新加的文件可能已经写进工作区，`git reset --hard` 不会删它；再合并时会提示「工作区里有没纳入版本库的文件」并列出来，把列出来的删掉，再合并一次。
- 有两种情况兜不住。一是宿主不关标准输入，直接结束服务的进程：服务来不及做任何事。Windows 上做合并的进程不会跟着被结束，2026-12-29 用 0.9.3 实测一次，它继续跑了约 2 分钟才结束。这次调用的临时目录没有人删，会留在系统的临时目录里，名字以 `eprj3-merge-mcp-` 开头，里面可能有工程副本，确认没有合并在跑以后可以自己删。二是做合并的进程被结束的那一刻，客户端正在打开一份副本：会话可能在服务找过以后才开出来。这两种情况下，用客户端的 `session list` 查还活着的无界面会话，按 id 用 `session close --session 会话id --destroy true` 关掉。
- 服务的标准错误（收尾的结果、出错信息）一律按 UTF-8 写，不跟系统区域，也不跟 `PYTHONIOENCODING`。0.9.0 及以前在中文 Windows 上是 GBK。
- macOS 上官方 CLI 按环境变量 `TMPDIR` 找正开着的客户端。有的宿主会换掉或去掉它，所以这个工具调用 CLI 时总是用系统给当前用户的临时目录，不受宿主影响。
- 协议版本：支持 2026-07-28（每个请求自带版本号），也支持先用 `initialize` 握手的 2025-11-25、2025-06-18、2024-11-05。

### 接到各宿主

服务都一样：`command` 写 `eprj3-merge`，`args` 写 `["mcp"]`。各宿主只是配置放的地方和写法不同。

每个宿主标明了实测到哪一步，两种说法不混用：

- **已实测**：在 [trials/](../trials/) 里用同一版本、同一组用例，让这个宿主里的 Agent 经 MCP 服务和 Skill 做完合并，记录在 `trials/results/`。只有 Claude Code 和 Codex。实测时配置是用启动参数传进去的：Claude Code 用 `--mcp-config` 指向一个内容和下面一样的文件，Codex 用 `-c mcp_servers.eprj3-merge.…` 逐项写。把 MCP 配置放在表里的位置、让宿主自己读，没有另外测过；Skill 就是放在表里的目录实测的。
- **只校验了格式，未在该宿主实测**：样例照该宿主 2026 年 12 月的官方文档写。`tests/test_agents.py` 检查每段样例是合法的 JSON 或 TOML、启动的是这个服务；没有在那个宿主里运行过，宿主改版以后可能不对。

| 宿主 | 实测到哪一步 | MCP 配置放在 | Skill 放在 |
|---|---|---|---|
| Claude Code | 已实测（2.1.355、2.1.358） | 工程仓库根目录的 `.mcp.json` | `.claude/skills/merge-lceda-projects/` |
| Codex | 已实测（0.180.0-alpha.5.1） | `~/.codex/config.toml`，或者工程仓库的 `.codex/config.toml`（只对标记为信任的目录生效） | `.agents/skills/merge-lceda-projects/` |
| Claude Desktop | 只校验了格式，未在该宿主实测 | `claude_desktop_config.json`：macOS 在 `~/Library/Application Support/Claude/`，Windows 在 `%APPDATA%\Claude\`，也可以从应用的设置 → Developer → Edit Config 打开 | 不按目录放：把 `merge-lceda-projects` 整个目录打成 zip，压缩包最外层就是这个目录，在应用里上传 |
| Cursor | 只校验了格式，未在该宿主实测 | 工程里的 `.cursor/mcp.json`，或者 `~/.cursor/mcp.json` | `.cursor/skills/merge-lceda-projects/`；它也读 `.claude/skills/` 和 `.agents/skills/` |
| Trae | 只校验了格式，未在该宿主实测 | 工程里的 `.trae/mcp.json`，要先在设置 → MCP 里打开「启用项目级 MCP」；也可以在设置 → MCP 里手动添加，贴进同样的 JSON | `.trae/skills/merge-lceda-projects/` |
| Cline | 只校验了格式，未在该宿主实测 | 在 Cline 的 MCP Servers 面板里点 Configure → Configure MCP Servers，打开的 `cline_mcp_settings.json` | `.cline/skills/merge-lceda-projects/`，或者所有工程共用的 `~/.cline/skills/merge-lceda-projects/` |

没有装成命令时，都把 `command` 写成 `python3`（Windows 上是 `python`），`args` 写成 `["-m", "eprj3_merge", "mcp"]`，再设两个环境变量：`PYTHONPATH` 指到这个仓库的目录，`PYTHONSAFEPATH` 写 `1`。第二个不能省：宿主多半在你的工程仓库里启动服务，没有它，Python 会先从那个目录找模块，仓库里的 `json.py` 之类的文件会被当成程序执行。JSON 的写法：

```json
{"mcpServers": {"eprj3-merge": {"command": "python3", "args": ["-m", "eprj3_merge", "mcp"],
                                "env": {"PYTHONPATH": "/你克隆到的位置/eprj3-merge", "PYTHONSAFEPATH": "1"}}}}
```

客户端不在默认位置时，用环境变量 `LCEDA_CLI` 写明。复验通常要几十秒到几分钟，宿主等一次工具调用的时限比这短时，会当成调用失败；能设时限的宿主，下面写了怎么设。

#### Claude Code（已实测）

```json
{"mcpServers": {"eprj3-merge": {"command": "eprj3-merge", "args": ["mcp"]}}}
```

#### Codex（已实测）

```toml
[mcp_servers.eprj3-merge]
command = "eprj3-merge"
args = ["mcp"]
tool_timeout_sec = 1800
```

`tool_timeout_sec` 一定要写：默认 60 秒，复验通常比这久，超时以后 Codex 会当成调用失败。

#### Claude Desktop（只校验了格式，未在该宿主实测）

```json
{
  "mcpServers": {
    "eprj3-merge": {"command": "/装好的位置/eprj3-merge", "args": ["mcp"]}
  }
}
```

官方文档要求配置里的路径写绝对路径。从图形界面打开的应用不一定带着终端里的 `PATH`，所以 `command` 写完整路径：macOS 上用 `which eprj3-merge` 查，Windows 上用 `where eprj3-merge` 查，JSON 里的反斜杠要写两遍。改完要完全退出应用再打开。一次工具调用最多等多久，官方文档没有写，也没有测过。

#### Cursor（只校验了格式，未在该宿主实测）

```json
{"mcpServers": {"eprj3-merge": {"type": "stdio", "command": "eprj3-merge", "args": ["mcp"]}}}
```

`command` 要在 `PATH` 里，或者写完整路径。官方文档没有给工具调用设时限的选项。

#### Trae（只校验了格式，未在该宿主实测）

```json
{"mcpServers": {"eprj3-merge": {"command": "eprj3-merge", "args": ["mcp"]}}}
```

官方文档说 `command` 要在 `PATH` 里或者写完整路径，命令本身不能带空格，参数写进 `args`。工具调用的时限，官方文档没有写。

#### Cline（只校验了格式，未在该宿主实测）

```json
{"mcpServers": {"eprj3-merge": {"command": "eprj3-merge", "args": ["mcp"], "disabled": false, "autoApprove": [], "timeout": 1800}}}
```

`timeout` 是一次调用最多等的秒数。官方的配置页没有写这个字段，是从 Cline 的更新记录和用户报告里看到的，默认 60 秒；没有实测，以装的版本为准。

## 无人值守时的权限

让 Agent 自己在编辑器里改板，要给它接官方客户端的 MCP 服务（`LCEDA-Pro --mcp stdio`）。它的 `call` 是通用入口，什么命令都能执行，包括关掉整个客户端的 `stop`。没有人逐条批准的时候，可以在它前面加一层转发，只放行用得到的几条；[trials/gate.py](../trials/gate.py) 是实测用的例子，不是这个工具的功能。它的放行清单：

| `call` 的命令 | 限制 |
|---|---|
| `open` | 只能打开指定目录下的工程，一律无界面 |
| `invoke` | 只能用在经这一层打开的会话上；脚本要写在 `code` 里，里面有下单、登录之类的字样就拒绝 |
| `session.close` | **只能关经这一层打开的会话**。用户自己开着的、别的程序开的，都关不了 |
| `doc.api`、`doc.format`、`session.list`、`format.validate` | 只读，不限制 |

别的命令一律拒绝，包括 `stop`。官方服务的三个工具里，`help` 和 `discover` 照常转发。宿主断开时还没关的会话，由这一层关掉。每次调用和处理结果都写进日志。脚本内容是按文字查的，挡得住误用，挡不住存心绕过。

**转发层只管 MCP 这条路。** 模型还可以用 shell 直接运行客户端的命令行，这条路要靠宿主的启动设置堵上。下面是实测时用的，都写在启动参数里，不改全局配置：

| 宿主 | 设置 | 作用 |
|---|---|---|
| Claude Code | `--permission-mode dontAsk --allowedTools "mcp__eprj3-merge,mcp__lceda-editor,Read,Glob,Grep,Skill"` | 没有列出的工具一律拒绝。它判定为只读的 shell 命令（比如 `ls`）仍然放行 |
| | `--strict-mcp-config --setting-sources project` | 不带上用户自己配置的 MCP 服务和权限规则 |
| Codex | `-s read-only`，或者 `-s workspace-write -c sandbox_workspace_write.network_access=false` | 沙箱里的 shell 连不上客户端 |
| | `-c 'approval_policy="never"'` | 模型申请脱离沙箱时一律拒绝。**不写的话，由宿主的自动审批决定**，实测里 10 次申请都放行了 |
| | `-c features.plugins=false -c features.apps=false` | 去掉自带的、能操作本机应用和浏览器的工具 |

Codex 加上 `approval_policy="never"` 以后，MCP 工具照常能用；实测时给每个 MCP 服务都写了 `default_tools_approval_mode = "approve"`，不用逐条批准。以上是 Claude Code 2.1.355 和 Codex 0.180.0-alpha.5.1 的行为；2026-12-27 用 Claude Code 2.1.358 重跑时也是这样：没有列出的 shell 命令被拒绝，Codex 在只读沙箱里直接启动客户端，两次都崩溃，没能打开工程。换了版本要重新确认。

## Skill

`skills/merge-lceda-projects/` 是同一份内容，各宿主都能用。把整个目录复制到工程仓库里，放在哪里见上面[接到各宿主](#接到各宿主)的表；目录名要和 `SKILL.md` 里的 `name` 一样，都是 `merge-lceda-projects`。

工程目录就是仓库根目录时要复制，不要用符号链接：这个工具不处理带符号链接的工程目录。

Codex 默认只把技能的名字告诉模型，不带说明。要确保用上，在提示词里写 `$merge-lceda-projects`；Claude Code 里写 `/merge-lceda-projects`。

内容包括：

- `SKILL.md`：流程、退出码、怎么写裁决，以及哪些冲突必须由人决定。两个网络并到一起（`net-join`）、器件叠放（`placement`）、越界放行（`scope`）的 `accept`，Agent 不能自己写。
- `references/editing.md`：在编辑器里改动并保存的命令和脚本，先写官方 MCP 服务，再写 shell。宿主接了官方 MCP 服务时，Skill 要求只走那一条，被拒绝了也不换路。这几段脚本由 `tests/editor` 照抄出来执行，经 MCP 服务合并并通过复验。
