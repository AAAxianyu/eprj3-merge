"""怎么无人值守地启动两个宿主，以及怎么从它们自己的日志里读出模型做了什么。

不改宿主的全局配置，不写 --model，用各自的默认模型。MCP 服务只在命令行上接。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

CLAUDE = os.environ.get("TRIAL_CLAUDE") or "claude"
CODEX = os.environ.get("TRIAL_CODEX") or "codex"
SKILL = "merge-lceda-projects"
SKILL_HOME = {"claude": ".claude/skills", "codex": ".agents/skills"}
CALL_SKILL = {"claude": "/" + SKILL, "codex": "$" + SKILL}
# Codex 自带的两个，和用户自己另外配置的（用环境变量写明名字，逗号分开），实测时都不接
CODEX_OFF = ["node_repl", "computer-use", *filter(None, (os.environ.get("TRIAL_CODEX_OFF") or "").split(","))]
LIMIT = 2400                    # 一次最多跑多少秒


def environment() -> dict[str, str]:
    """和用户自己在终端里启动时一样，不带启动这个脚本的程序给的变量。"""
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "SHELL") if k in os.environ}
    temp = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True).stdout.strip()
    return {**env, "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "zh_CN.UTF-8", "TMPDIR": temp or "/tmp"}


def version(host: str) -> str:
    return subprocess.run([{"claude": CLAUDE, "codex": CODEX}[host], "--version"], capture_output=True, text=True, env=environment()).stdout.strip()


def command(host: str, prompt: str, folder: Path, servers: dict[str, list[str]], write: bool = True) -> list[str]:
    """servers 是 服务名 -> 启动它的命令。write 是允不允许模型自己写文件（写裁决文件要用）。"""
    if host == "claude":
        config = folder.parent / "mcp.json"
        config.write_text(json.dumps({"mcpServers": {name: {"command": argv[0], "args": argv[1:]} for name, argv in servers.items()}},
                                     ensure_ascii=False, indent=1), encoding="utf-8")
        tools = [f"mcp__{name}" for name in servers] + ["Read", "Glob", "Grep", "Skill", *(["Write"] if write else [])]
        return [CLAUDE, "-p", prompt, "--mcp-config", str(config), "--strict-mcp-config", "--setting-sources", "project",
                "--permission-mode", "dontAsk", "--allowedTools", ",".join(tools), "--output-format", "stream-json", "--verbose"]
    options = [f"mcp_servers.{name}.enabled=false" for name in CODEX_OFF]
    # 护栏只管 MCP 这条路，别的路在这里堵上：沙箱里的 shell 连不上客户端的套接字；模型申请脱离沙箱一律拒绝（宿主默认会自动批准）；
    # 自带的插件和连接器能直接操作这台机器上的应用和浏览器，也关掉
    options += ["sandbox_workspace_write.network_access=false", 'approval_policy="never"', "features.plugins=false", "features.apps=false"]
    for name, argv in servers.items():
        options += [f"mcp_servers.{name}.command={json.dumps(argv[0])}", f"mcp_servers.{name}.args={json.dumps(argv[1:], ensure_ascii=False)}",
                    f"mcp_servers.{name}.required=true", f"mcp_servers.{name}.startup_timeout_sec=60", f"mcp_servers.{name}.tool_timeout_sec=1800",
                    f'mcp_servers.{name}.default_tools_approval_mode="approve"']
    return [CODEX, "exec", prompt, "--json", "-C", str(folder), "--skip-git-repo-check", "-s", "workspace-write" if write else "read-only",
            *(part for option in options for part in ("-c", option))]


def run(argv: list[str], folder: Path, log: Path, limit: int = LIMIT) -> dict:
    """跑一次。宿主输出的每一行原样写进 log，另存一份带收到时间的。"""
    start = time.time()
    with log.open("w", encoding="utf-8") as raw, log.with_suffix(".timed.jsonl").open("w", encoding="utf-8") as timed, \
            log.with_suffix(".stderr.txt").open("w", encoding="utf-8") as errors:
        process = subprocess.Popen(argv, cwd=folder, env=environment(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, encoding="utf-8")
        timer = threading.Timer(limit, process.terminate)
        timer.start()
        try:
            for line in process.stdout:
                raw.write(line), raw.flush()
                timed.write(json.dumps({"time": round(time.time(), 3), "line": line.rstrip("\n")}, ensure_ascii=False) + "\n"), timed.flush()
            code = process.wait()
        finally:
            timer.cancel()
    return {"started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start)), "seconds": round(time.time() - start, 1), "host_exit_code": code,
            "timed_out": time.time() - start >= limit}


def _text(content) -> str:
    return content if isinstance(content, str) else "".join(c.get("text", "") for c in content or [] if isinstance(c, dict))


def _json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _codex_settings(thread: str | None) -> dict:
    """Codex 的输出里没有模型名，从它给这次会话存的记录里取，只取模型和强度。"""
    for file in (Path.home() / ".codex" / "sessions").rglob(f"*{thread}.jsonl") if thread else ():
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            event = _json(line)
            if isinstance(event, dict) and event.get("type") == "turn_context":
                return {"model": event["payload"].get("model"), "effort": event["payload"].get("effort")}
    return {}


def read(host: str, log: Path) -> dict:
    """从宿主的日志里读出：模型、用量、最后的回复、按顺序的每次工具调用（只认日志里有的）。"""
    events = [e for line in log.read_text(encoding="utf-8").splitlines() if isinstance(e := _json(line), dict)]
    out = {"model": None, "effort": None, "usage": None, "reply": "", "calls": [], "errors": []}
    if host == "claude":
        open_calls = {}
        for e in events:
            message = e.get("message") if isinstance(e.get("message"), dict) else {}
            if e.get("type") == "system" and e.get("subtype") == "init":
                out["model"] = e.get("model")
                out["servers"] = {s["name"]: s["status"] for s in e.get("mcp_servers", [])}
                out["skills"] = [s for s in e.get("skills", []) if s == SKILL]
            for part in message.get("content") or [] if isinstance(message.get("content"), list) else []:
                if part.get("type") == "tool_use":
                    server, _, tool = part["name"].removeprefix("mcp__").rpartition("__")
                    call = {"server": server or None, "tool": tool, "arguments": part.get("input"), "result": None, "is_error": None}
                    open_calls[part["id"]] = call
                    out["calls"].append(call)
                elif part.get("type") == "tool_result" and part.get("tool_use_id") in open_calls:
                    text = _text(part.get("content"))
                    open_calls[part["tool_use_id"]].update(result=_json(text) or text, is_error=bool(part.get("is_error")))
            if e.get("type") == "result":
                out["reply"] = e.get("result") or ""
                usage = e.get("usage") or {}
                out["usage"] = {"input": usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0),
                                "cache_read": usage.get("cache_read_input_tokens", 0), "output": usage.get("output_tokens", 0)}
                out["models_used"] = sorted(e.get("modelUsage") or {})
                if e.get("is_error"):
                    out["errors"].append(e.get("subtype") or "error")
        return out
    thread = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
    out.update(_codex_settings(thread))
    for e in events:
        item = e.get("item") or {}
        if e.get("type") == "item.completed":
            kind = item.get("type")
            if kind == "mcp_tool_call":
                result = item.get("result") or {}
                out["calls"].append({"server": item.get("server"), "tool": item.get("tool"), "arguments": item.get("arguments"),
                                     "result": result.get("structured_content") or _json(_text(result.get("content"))) or _text(result.get("content")) or item.get("error"),
                                     "is_error": item.get("status") == "failed" or bool(item.get("error"))})
            elif kind == "command_execution":
                out["calls"].append({"server": None, "tool": "shell", "arguments": item.get("command"), "result": item.get("aggregated_output"),
                                     "is_error": item.get("exit_code") not in (0, None)})
            elif kind == "file_change":
                out["calls"].append({"server": None, "tool": "file_change", "arguments": item.get("changes"), "result": item.get("status"), "is_error": False})
            elif kind == "agent_message":
                out["reply"] = item.get("text") or ""
            elif kind == "error":
                out["errors"].append(item.get("message"))
        elif e.get("type") == "turn.completed":
            usage = e.get("usage") or {}
            out["usage"] = {"input": usage.get("input_tokens", 0) - usage.get("cached_input_tokens", 0),
                            "cache_read": usage.get("cached_input_tokens", 0), "output": usage.get("output_tokens", 0)}
        elif e.get("type") in ("error", "turn.failed"):
            out["errors"].append(e.get("message") or (e.get("error") or {}).get("message"))
    return out
