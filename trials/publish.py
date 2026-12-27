"""把记录整理成可以公开的样子：去掉本机路径、账号信息和会话标识，模型的思考过程只留有没有。

    python3 trials/publish.py 工作区/records trials/results
    python3 trials/publish.py --again trials/results        # 已经公开的记录，按现在的规则补删账号一类的字段
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

# 只从宿主事件的外层和 message 里去掉；工具的参数和结果原样留着
DROP = {"signature", "session_id", "uuid", "thread_id", "apiKeySource", "memory_paths", "request_id", "parent_tool_use_id", "cwd", "plugins",
        "slash_commands", "agents", "output_style", "total_cost_usd", "rate_limit_info", "email", "organization", "account"}
SERVERS = ("eprj3-merge", "lceda-editor", "node_repl", "computer-use")     # 实测接的两个和 Codex 自带的两个；本机另外装的不写名字
KEEP_INIT = {"type", "subtype", "model", "claude_code_version", "tools", "mcp_servers", "permissionMode"}
PRIVATE = re.compile(r"credential|account|email|auth|tokens?", re.IGNORECASE)     # 名字里带这些词的字段，不论在哪一层都去掉


def private(key: str, value) -> bool:
    """账号一类的字段。只有用量的计数留着：名字里只带复数的 tokens，值又全是数。"""
    counts = lambda v: all(map(counts, v.values())) if isinstance(v, dict) else type(v) in (int, float)
    found = {w.lower() for w in PRIVATE.findall(key)}
    return bool(found) and not (found == {"tokens"} and counts(value))


def without_private(value):
    if isinstance(value, dict):
        return {k: without_private(v) for k, v in value.items() if not private(k, v)}
    return [without_private(v) for v in value] if isinstance(value, list) else value


def owners(runs: Path) -> set[str]:
    """运行目录里各份工程索引的 profile.owner.uuid。编辑器保存旧工程时会把空的补成本机客户端的一个值，它是什么意思不清楚，按本机信息处理。"""
    found = set()
    for index in sorted(runs.rglob("*.eprj3")) if runs.is_dir() else ():
        try:
            owner = (json.loads(index.read_text(encoding="utf-8")).get("profile") or {}).get("owner")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(owner, dict) and isinstance(owner.get("uuid"), str) and len(owner["uuid"]) >= 16:
            found.add(owner["uuid"])
    return found


def cleaner(work: Path):
    """长的先换：运行目录、工作区、主目录、用户名。"""
    pairs = [(str(p), name) for p, name in ((work, "<工作区>"), (Path(__file__).resolve().parents[1], "<仓库>"), (Path.home(), "~"))]
    pairs += [("/private" + a, b) for a, b in pairs if not a.startswith("/private")] + [(a.removeprefix("/private"), b) for a, b in pairs if a.startswith("/private/")]
    if who := subprocess.run(["git", "config", "--global", "user.name"], capture_output=True, encoding="utf-8").stdout.strip():
        pairs.append((who, "<提交人>"))
    pairs += [(owner, "<编辑器写进工程的 owner>") for owner in owners(work / "runs")]
    pairs.sort(key=lambda p: -len(p[0]))

    def text(value: str) -> str:
        for old, new in pairs:
            value = value.replace(old, new)
        value = re.sub(r"(\.claude/projects)/-[^/\s\"]+", r"\1/<工作区>", value)
        value = re.sub(r"Upgrade to .*? or (?=try again)", "（账号套餐信息略）", value)
        value = re.sub(r"(/private)?/var/folders/[\w+-]+/[\w+-]+/T/?", "<临时目录>/", value)
        value = re.sub(r"(/private)?/tmp/(?=lceda-)", "<临时目录>/", value)
        value = re.sub(rf"\bmcp_servers\.(?!(?:{'|'.join(SERVERS)})\.)[\w-]+\.", "mcp_servers.<别的服务>.", value)
        # 域名的最后一段要是字母：Homebrew 的路径里有 python@3.14 这样的写法，不是邮箱
        value = re.sub(r"[\w.+-]+@(?!example\.invalid)(?:[\w-]+\.)+[A-Za-z]{2,}\b", "<邮箱>", value)
        return re.sub(rf"\b{re.escape(os.environ.get('USER') or '无此用户')}\b", "<用户>", value)

    def clean(value):
        if isinstance(value, dict):
            if value.get("type") == "system" and value.get("subtype") == "init":
                value = {k: v for k, v in value.items() if k in KEEP_INIT}
            if value.get("type") in ("thinking", "redacted_thinking", "reasoning"):
                return {"type": value["type"], "note": "思考过程，未收录"}
            return {k: clean(v) for k, v in value.items() if not private(k, v)}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return text(value) if isinstance(value, str) else value

    def event(value):
        value = {k: v for k, v in value.items() if k not in DROP}
        if isinstance(value.get("message"), dict):
            value["message"] = {k: v for k, v in value["message"].items() if k not in DROP | {"id"}}
        return clean(value)
    return text, clean, event


def main(source: Path, target: Path) -> None:
    text, clean, event = cleaner(source.resolve().parent)
    for file in sorted(p for p in source.rglob("*") if p.is_file()):
        name = file.relative_to(source)
        if file.name == "host.jsonl" or not file.stat().st_size:     # 带时间的那份已经包含全部内容
            continue
        raw = file.read_text(encoding="utf-8", errors="replace")
        if file.name == "host.timed.jsonl":
            lines = []
            for line in map(json.loads, raw.splitlines()):
                try:
                    lines.append({"time": line["time"], "event": event(json.loads(line["line"]))})
                except (ValueError, AttributeError):
                    lines.append({"time": line["time"], "text": text(line["line"])})
            raw = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in lines)
        elif file.suffix == ".jsonl":
            raw = "".join(json.dumps(clean(json.loads(line)), ensure_ascii=False) + "\n" for line in raw.splitlines())
        elif file.suffix == ".json":
            raw = json.dumps(clean(json.loads(raw)), ensure_ascii=False, indent=1) + "\n"
        else:
            raw = text(raw)
        out = target / name.with_name(name.name.replace("host.timed.jsonl", "host.jsonl"))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(raw, encoding="utf-8")


def again(folder: Path) -> list[Path]:
    """已经公开的记录只删账号一类的字段，没有这类字段的行一个字节也不动。返回改过的文件。"""
    changed = []
    for file in sorted(p for p in folder.rglob("*") if p.suffix in (".json", ".jsonl")):
        raw = file.read_bytes().decode("utf-8")
        parts, indent = (raw.splitlines(keepends=True), None) if file.suffix == ".jsonl" else ([raw], 1)
        for n, part in enumerate(parts):
            if part.strip() and (kept := without_private(data := json.loads(part))) != data:
                parts[n] = json.dumps(kept, ensure_ascii=False, indent=indent) + "\n"
        if (new := "".join(parts)) != raw:
            file.write_bytes(new.encode("utf-8"))
            changed.append(file)
    return changed


if __name__ == "__main__":
    if sys.argv[1] == "--again":
        print(*again(Path(sys.argv[2])), sep="\n")
    else:
        main(Path(sys.argv[1]), Path(sys.argv[2]))
