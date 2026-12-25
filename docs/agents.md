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
- 复验要几十秒到几分钟。请求里带了 `progressToken` 时，每完成一步发一条进度通知。
- 要复验的合并一次只做一个，后来的排队。
- 取消一次调用，或者关掉服务的标准输入，正在做的合并会停下，关掉自己打开的客户端会话，不写出结果。Windows 上是直接结束那个进程，来不及关掉的无界面会话会留在客户端里。
- macOS 上官方 CLI 按环境变量 `TMPDIR` 找正开着的客户端。有的宿主会换掉或去掉它，所以这个工具调用 CLI 时总是用系统给当前用户的临时目录，不受宿主影响。
- 协议版本：支持 2026-07-28（每个请求自带版本号），也支持先用 `initialize` 握手的 2025-11-25、2025-06-18、2024-11-05。

### 接到 Claude Code

在工程仓库根目录放一个 `.mcp.json`：

```json
{"mcpServers": {"eprj3-merge": {"command": "eprj3-merge", "args": ["mcp"]}}}
```

### 接到 Codex

写进 `~/.codex/config.toml`，或者工程仓库的 `.codex/config.toml`（只对标记为信任的目录生效）：

```toml
[mcp_servers.eprj3-merge]
command = "eprj3-merge"
args = ["mcp"]
tool_timeout_sec = 1800
```

`tool_timeout_sec` 一定要写：默认 60 秒，复验通常比这久，超时以后 Codex 会当成调用失败。

没有装成命令时，两边都把 `command` 写成 `python3`，`args` 写成 `["-m", "eprj3_merge", "mcp"]`，再用环境变量 `PYTHONPATH` 指到这个仓库的目录。客户端不在默认位置时，用环境变量 `LCEDA_CLI` 写明。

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

Codex 加上 `approval_policy="never"` 以后，MCP 工具照常能用；实测时给每个 MCP 服务都写了 `default_tools_approval_mode = "approve"`，不用逐条批准。以上是 Claude Code 2.1.355 和 Codex 0.180.0-alpha.5.1 的行为，换了版本要重新确认。

## Skill

`skills/merge-lceda-projects/` 是同一份内容，两个宿主都能用。把整个目录复制到工程仓库里：

| 宿主 | 放在 |
|---|---|
| Claude Code | `.claude/skills/merge-lceda-projects/` |
| Codex | `.agents/skills/merge-lceda-projects/` |

工程目录就是仓库根目录时要复制，不要用符号链接：这个工具不处理带符号链接的工程目录。

Codex 默认只把技能的名字告诉模型，不带说明。要确保用上，在提示词里写 `$merge-lceda-projects`；Claude Code 里写 `/merge-lceda-projects`。

内容包括：

- `SKILL.md`：流程、退出码、怎么写裁决，以及哪些冲突必须由人决定。两个网络并到一起（`net-join`）、器件叠放（`placement`）、越界放行（`scope`）的 `accept`，Agent 不能自己写。
- `references/editing.md`：在编辑器里改动并保存的命令和脚本，先写官方 MCP 服务，再写 shell。宿主接了官方 MCP 服务时，Skill 要求只走那一条，被拒绝了也不换路。这几段脚本由 `tests/editor` 照抄出来执行，经 MCP 服务合并并通过复验。
