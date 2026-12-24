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

- 每次调用都另起一个进程运行对应的命令，返回的 `structuredContent` 就是那条命令 `--json` 写出的内容，`content` 里是同一份 JSON 的文字。`exit_code` 的含义也相同，见 [README](../README.md)。只有一处不同：有位号冲突时，`renumber_command` 给的是「加上 `renumber: true` 再调用」，不是命令行。
- 有冲突（1）和复验不通过（3）是正常的结论，`isError` 是 false。参数、输入有误（2）和客户端不可用（4）时 `isError` 是 true，原因写在 `status` 里。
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
- `references/editing.md`：经官方 CLI 在编辑器里改动并保存的命令和脚本。这几段脚本由 `tests/editor` 照抄出来执行，经 MCP 服务合并并通过复验。
