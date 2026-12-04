#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 Google Antigravity 的对话记录导入 OpenCode。

Antigravity 把每次对话保存在 ``~/.gemini/antigravity/brain/<conversationId>/``：

    .system_generated/logs/transcript.jsonl       逐 step 的结构化转录（本脚本读取）
    .system_generated/logs/transcript_full.jsonl  未截断版本
    .system_generated/steps/<n>/output.txt        被截断的工具输出全文

会话标题 / 工作区 / 时间在 ``~/.gemini/antigravity/conversation_summaries.db``
（SQLite + WAL，Antigravity 运行时会被锁，所以先做只读快照再读）。

本脚本产出两样东西：

1. ``<slug>.opencode-session.json`` —— OpenCode 的会话导出格式，
   用 OpenCode 自带的命令写入会话列表：
       opencode session import <file> --directory <项目目录>
2. ``<slug>.md`` —— 人类可读的转录，可直接在项目里浏览、检索。

用法::

    python antigravity_to_opencode.py --list
    python antigravity_to_opencode.py --title "Adding Icons" --out-dir .
    python antigravity_to_opencode.py --id <conversation-id> --no-import
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import sqlite3
import string
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from urllib.parse import unquote

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ALPHABET = string.digits + string.ascii_letters  # OpenCode 的 ID 字符表
RNG = random.SystemRandom()


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def gemini_home() -> str:
    """Antigravity 的 gemini 根目录，可用 GEMINI_CLI_HOME 覆盖。"""
    return os.environ.get("GEMINI_CLI_HOME") or os.path.join(os.path.expanduser("~"), ".gemini")


def antigravity_dir() -> str:
    return os.path.join(gemini_home(), "antigravity")


def new_id(prefix: str) -> str:
    """生成 OpenCode 风格的 ID：<prefix>_<12 位时间戳 hex><14 位 base62>。"""
    stamp = format(int(datetime.now(timezone.utc).timestamp() * 1000), "x")[-12:].rjust(12, "0")
    return prefix + "_" + stamp + "".join(RNG.choice(ALPHABET) for _ in range(14))


def to_ms(iso: str) -> int:
    if not iso:
        return int(datetime.now(timezone.utc).timestamp() * 1000)
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def fmt_local(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def decode_workspace(uri: str) -> str:
    """Antigravity 存的是 file:///d%3A/... 形式的 URI，还原成普通路径。"""
    if uri.startswith("file:///"):
        uri = uri[len("file:///"):]
    uri = unquote(uri)
    if os.name == "nt":
        uri = uri.replace("/", "\\")
    return uri


def slugify(text: str, fallback: str = "conversation") -> str:
    text = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", text).strip()
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "", text)
    return text[:80].strip("-._").lower() or fallback


def find_opencode_cli() -> str | None:
    """定位 opencode 可执行文件（Windows 上是 npm 的 opencode.cmd）。"""
    for name in ("opencode.cmd", "opencode.exe", "opencode"):
        found = shutil.which(name)
        if found:
            return found
    for base in (os.environ.get("APPDATA", ""), os.environ.get("LOCALAPPDATA", "")):
        cand = os.path.join(base, "npm", "opencode.cmd")
        if base and os.path.exists(cand):
            return cand
    return None


def opencode_db() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "opencode", "opencode.db")


def project_id_for(directory: str) -> str | None:
    """在 OpenCode 的库里查这个目录对应的 project_id（导入时要用）。"""
    src = opencode_db()
    if not os.path.exists(src):
        return None
    tmpdir = tempfile.mkdtemp(prefix="oc-db-")
    dst = os.path.join(tmpdir, "opencode.db")
    try:
        shutil.copyfile(src, dst)
        for suffix in ("-wal", "-shm"):
            try:
                shutil.copyfile(src + suffix, dst + suffix)
            except OSError:
                pass
        con = sqlite3.connect(dst)
        want = os.path.normcase(os.path.abspath(directory).replace("\\", "/")).rstrip("/")
        for pid, worktree in con.execute("select id, worktree from project"):
            if os.path.normcase((worktree or "").replace("\\", "/")).rstrip("/") == want:
                return pid
        con.close()
    except sqlite3.Error:
        pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return None


# --------------------------------------------------------------------------- #
# 读取 Antigravity 数据
# --------------------------------------------------------------------------- #
def load_summaries() -> dict[str, dict]:
    """只读快照 conversation_summaries.db，返回 {conversation_id: 元数据}。"""
    src = os.path.join(antigravity_dir(), "conversation_summaries.db")
    if not os.path.exists(src):
        return {}
    tmpdir = tempfile.mkdtemp(prefix="ag-summaries-")
    dst = os.path.join(tmpdir, "conversation_summaries.db")
    shutil.copyfile(src, dst)
    for suffix in ("-wal", "-shm"):
        try:
            shutil.copyfile(src + suffix, dst + suffix)
        except OSError:
            pass

    out: dict[str, dict] = {}
    try:
        con = sqlite3.connect(dst)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "select conversation_id, title, step_count, workspace_uris,"
            " last_modified_time, status from conversation_summaries"
            " order by last_modified_time desc"
        ).fetchall()
        for row in rows:
            try:
                workspaces = json.loads(row["workspace_uris"] or "[]")
            except json.JSONDecodeError:
                workspaces = []
            out[row["conversation_id"]] = {
                "id": row["conversation_id"],
                "title": row["title"] or "",
                "steps": row["step_count"],
                "workspaces": workspaces,
                "updated": row["last_modified_time"] or "",
                "status": row["status"],
            }
        con.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return out


def summary_db_available() -> bool:
    return os.path.exists(os.path.join(antigravity_dir(), "conversation_summaries.db"))


def transcript_path(conversation_id: str) -> str:
    return os.path.join(
        antigravity_dir(), "brain", conversation_id, ".system_generated", "logs", "transcript.jsonl"
    )


def load_transcript(conversation_id: str) -> list[dict]:
    path = transcript_path(conversation_id)
    if not os.path.exists(path):
        raise SystemExit("找不到转录文件: " + path)
    entries = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    entries.sort(key=lambda e: e.get("step_index", 0))
    return entries


def strip_user_wrapper(content: str) -> str:
    """去掉 Antigravity 套在用户消息外的 <USER_REQUEST>/<ADDITIONAL_METADATA> 标签。"""
    m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", content or "", re.S)
    if m:
        return m.group(1).strip()
    return (content or "").strip()


def decode_arg(value):
    """Antigravity 的工具参数是“JSON 字符串再套一层”，还原成真实类型。"""
    if isinstance(value, str):
        s = value.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return value
    return value


def clean_tool_output(content: str) -> str:
    text = content or ""
    # 去掉 Antigravity 添加的 Created At / Completed At 头部
    text = re.sub(r"^(?:Created At:.*\nCompleted At:.*\n)+", "", text)
    return text


def map_tool_call(call: dict) -> tuple[str, dict]:
    """把 Antigravity 工具名/参数映射成 OpenCode 的工具名/参数。

    历史调用不会被执行，但名字和参数形状正确可以避免模型续聊时模仿旧工具名，
    从而出现 ``No tool named read_file`` 之类的错误。
    """
    name = call.get("name") or "tool"
    args = call.get("args") or {}
    if isinstance(args, dict):
        args = {k: decode_arg(v) for k, v in args.items()}

    if name == "read_file":
        mapped = {"filePath": args.get("Path", "")}
        start, end = args.get("StartLine"), args.get("EndLine")
        try:
            if start is not None:
                mapped["offset"] = int(start)
            if end is not None and start is not None:
                mapped["limit"] = max(1, int(end) - int(start) + 1)
        except (TypeError, ValueError):
            pass
        return "read", mapped

    if name == "run_command":
        return "shell", {
            "command": args.get("CommandLine", ""),
            "description": args.get("toolSummary") or "Historical Antigravity command",
        }

    if name == "write_file":
        return "write", {
            "filePath": args.get("Path", ""),
            "content": args.get("Content", ""),
        }

    if name == "update_focus":
        return "todowrite", {
            "todos": [{
                "content": args.get("focus", ""),
                "status": "in_progress",
                "priority": "medium",
            }],
        }

    return name, args


# --------------------------------------------------------------------------- #
# 转换：Antigravity transcript -> OpenCode 会话 JSON
# --------------------------------------------------------------------------- #
def convert_to_session(meta: dict, entries: list[dict], project_id: str,
                       directory: str, tool_output_limit: int = 20000) -> dict:
    """把 transcript 的 step 列表转成 OpenCode 的 {info, messages} 结构。"""
    messages: list[dict] = []
    pending_tools: list[dict] = []  # 还没有结果的工具调用 part，按顺序等待输出
    last_assistant: dict | None = None
    total_in = total_out = 0
    first_ms = None
    last_ms = None

    def ensure_assistant(created_ms: int) -> dict:
        nonlocal last_assistant
        msg = {
            "id": new_id("msg"),
            "time": {"created": created_ms},
            "type": "assistant",
            "agent": "build",
            "model": {"id": "antigravity", "providerID": "antigravity"},
            "content": [],
            "finish": "stop",
            "cost": 0,
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        }
        messages.append(msg)
        last_assistant = msg
        return msg

    for entry in entries:
        created = to_ms(entry.get("created_at", ""))
        first_ms = created if first_ms is None else min(first_ms, created)
        last_ms = created if last_ms is None else max(last_ms, created)
        etype = entry.get("type")

        if etype == "USER_INPUT":
            pending_tools = []
            text = strip_user_wrapper(entry.get("content", ""))
            if not text:
                continue
            messages.append({
                "id": new_id("msg"),
                "metadata": {
                    "displayText": text[:200],
                    "comments": [],
                    "attachments": [],
                    "agent": "build",
                    "model": {"modelID": "antigravity", "providerID": "antigravity"},
                },
                "time": {"created": created},
                "text": text,
                "files": [],
                "agents": [],
                "type": "user",
            })
            last_assistant = None
            continue

        if etype == "PLANNER_RESPONSE":
            model = entry.get("model") or "antigravity"
            msg = ensure_assistant(created)
            msg["model"] = {"id": model, "providerID": "antigravity"}
            msg["time"]["completed"] = created
            total_in += int(entry.get("input_tokens") or 0)
            total_out += int(entry.get("output_tokens") or 0)

            thinking = (entry.get("thinking") or "").strip()
            if thinking:
                msg["content"].append({
                    "type": "reasoning",
                    "text": thinking,
                    "time": {"created": created, "completed": created},
                })
            body = (entry.get("content") or "").strip()
            if body:
                msg["content"].append({"type": "text", "text": body})

            pending_tools = []
            for call in entry.get("tool_calls") or []:
                tool_name, args = map_tool_call(call)
                part = {
                    "type": "tool",
                    "id": "call_" + "".join(RNG.choice(ALPHABET) for _ in range(24)),
                    "name": tool_name,
                    # OpenCode 的 executed=true 表示“服务端/模型侧执行”。Antigravity 的
                    # read_file/run_command 都是本地工具，必须为 false；否则回放时工具结果
                    # 会被塞进 assistant 消息，OpenAI Chat 协议会拒绝 tool-result part。
                    "executed": False,
                    "state": {"status": "running", "input": args},
                    "time": {"created": created},
                }
                msg["content"].append(part)
                pending_tools.append(part)
            continue

        if etype == "GENERIC":
            output = clean_tool_output(entry.get("content", ""))
            if len(output) > tool_output_limit:
                output = output[:tool_output_limit] + "\n... [输出过长已截断]"
            if pending_tools:
                part = pending_tools.pop(0)
                # 保持 executed=False：这是本地工具，结果应作为独立的 tool message 回放。
                part["state"] = {
                    "status": "completed",
                    "input": part["state"].get("input", {}),
                    "content": [{"type": "text", "text": output}],
                }
                part["time"]["completed"] = created
            elif last_assistant is not None:
                last_assistant["content"].append({"type": "text", "text": output})
            continue

        if etype == "ERROR_MESSAGE":
            msg = last_assistant or ensure_assistant(created)
            msg["content"].append({
                "type": "text",
                "text": "> **Antigravity 错误**：" + (entry.get("error") or ""),
            })
            continue

        # SYSTEM_MESSAGE / CHECKPOINT 只在 Markdown 里保留，不写进会话消息
        continue

    for part in pending_tools:  # 没有返回结果的工具调用
        part["state"] = {"status": "error", "input": part["state"].get("input", {}),
                         "error": "Antigravity 转录中没有该调用的输出"}

    # 把每个 assistant 消息的结束时间补齐给 UI 排序
    for i, msg in enumerate(messages):
        if msg["type"] != "assistant":
            continue
        nxt = messages[i + 1]["time"]["created"] if i + 1 < len(messages) else msg["time"]["created"] + 1000
        msg["time"].setdefault("completed", nxt)
        msg["time"].setdefault("firstToken", msg["time"]["created"])
        msg["time"].setdefault("streamed", msg["time"]["completed"])

    title = meta.get("title") or (messages[0]["text"][:60] if messages else "Antigravity 导入")
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    info = {
        "id": new_id("ses"),
        "projectID": project_id,
        "agent": "build",
        "model": {"id": "antigravity", "providerID": "antigravity"},
        "cost": 0,
        "tokens": {
            "input": total_in,
            "output": total_out,
            "reasoning": 0,
            "cache": {"read": 0, "write": 0},
        },
        "outcome": "succeeded",
        "time": {"created": first_ms or now, "updated": last_ms or now},
        "title": title,
        "permissions": [],
        "location": {"directory": directory},
    }
    return {"info": info, "messages": messages}


# --------------------------------------------------------------------------- #
# 转换：Antigravity transcript -> Markdown
# --------------------------------------------------------------------------- #
def convert_to_markdown(meta: dict, entries: list[dict], out_limit: int = 3000) -> str:
    title = meta.get("title") or "Antigravity 对话"
    workspaces = ", ".join(decode_workspace(u) for u in meta.get("workspaces") or []) or "（未记录）"
    first = to_ms(entries[0].get("created_at", "")) if entries else 0
    last = to_ms(entries[-1].get("created_at", "")) if entries else 0

    lines = [
        "# " + title,
        "",
        "> 来源：Google Antigravity（antigravity 应用）",
        "> 会话 ID：`" + meta["id"] + "`",
        "> 工作区：" + workspaces,
        "> 时间：" + (fmt_local(first) + " → " + fmt_local(last) if entries else "-"),
        "> 步骤数：" + str(len(entries)),
        "",
        "---",
        "",
    ]

    def block(text: str, limit: int) -> str:
        text = text or ""
        if len(text) > limit:
            text = text[:limit] + "\n... [已截断]"
        return text

    for entry in entries:
        etype = entry.get("type")
        if etype == "USER_INPUT":
            text = strip_user_wrapper(entry.get("content", ""))
            if not text:
                continue
            lines += ["## 用户", "", text, ""]

        elif etype == "PLANNER_RESPONSE":
            model = entry.get("model") or "antigravity"
            lines += ["## 助手 · `" + model + "`", ""]
            thinking = (entry.get("thinking") or "").strip()
            if thinking:
                lines += ["<details><summary>思考</summary>", "", thinking, "", "</details>", ""]
            body = (entry.get("content") or "").strip()
            if body:
                lines += [body, ""]
            for call in entry.get("tool_calls") or []:
                args = call.get("args") or {}
                if isinstance(args, dict):
                    args = {k: decode_arg(v) for k, v in args.items()}
                lines += ["**工具** `" + (call.get("name") or "tool") + "`", "", "```json",
                          block(json.dumps(args, ensure_ascii=False, indent=2), 1500), "```", ""]

        elif etype == "GENERIC":
            out = clean_tool_output(entry.get("content", ""))
            if out.strip():
                lines += ["**输出**", "", "```text", block(out, out_limit), "```", ""]

        elif etype == "ERROR_MESSAGE":
            lines += ["> ⚠️ " + (entry.get("error") or ""), ""]

        elif etype == "SYSTEM_MESSAGE":
            body = (entry.get("content") or "").strip()
            if body:
                lines += ["<details><summary>系统消息</summary>", "", block(body, 1500), "", "</details>", ""]

        elif etype == "CHECKPOINT":
            body = (entry.get("content") or "").strip()
            if body:
                lines += ["<details><summary>上下文压缩检查点（compaction 摘要）</summary>", "",
                          block(body, 4000), "", "</details>", ""]

    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #
def pick_conversation(meta: dict[str, dict], args) -> dict:
    if args.id:
        key = next((k for k in meta if k.startswith(args.id)), None)
        if not key:
            raise SystemExit("没有找到会话 ID: " + args.id)
        return meta[key]

    candidates = list(meta.values())
    if args.title:
        needle = args.title.lower()
        matches = [m for m in candidates if needle in (m["title"] or "").lower()]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise SystemExit("没有找到标题包含 %r 的会话" % args.title)
        print("匹配到多个会话，请用 --id 指定：")
        for m in matches:
            print("  " + m["id"] + "  " + m["title"])
        raise SystemExit(1)

    if args.index is not None:
        try:
            return candidates[args.index]
        except IndexError:
            raise SystemExit("序号超出范围（共 %d 个会话）" % len(candidates))
    raise SystemExit("请用 --id / --title / --index 指定要导入的会话，或先用 --list 查看。")


def main() -> int:
    ap = argparse.ArgumentParser(description="把 Antigravity 对话记录导入 OpenCode")
    ap.add_argument("--list", action="store_true", help="列出所有 Antigravity 会话")
    ap.add_argument("--id", help="会话 ID（可只写前缀）")
    ap.add_argument("--title", help="会话标题（子串匹配）")
    ap.add_argument("--index", type=int, help="按 --list 的序号选择（0 = 最新）")
    ap.add_argument("--out-dir", default=".", help="输出目录，默认当前目录")
    ap.add_argument("--directory", help="导入到哪个 OpenCode 项目目录，默认当前目录")
    ap.add_argument("--no-import", action="store_true", help="只生成文件，不调用 opencode session import")
    ap.add_argument("--tool-output-limit", type=int, default=20000, help="会话 JSON 里单个工具输出上限")
    args = ap.parse_args()

    if not summary_db_available():
        raise SystemExit("找不到 Antigravity 数据目录: " + antigravity_dir())

    meta_all = load_summaries()

    if args.list:
        for i, m in enumerate(meta_all.values()):
            print("%2d  %s  %-58s %s" % (i, m["id"], m["title"][:58], m["updated"][:19]))
        return 0

    meta = pick_conversation(meta_all, args)
    entries = load_transcript(meta["id"])

    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)
    slug = slugify(meta["title"] or meta["id"])

    md_path = os.path.join(out_dir, slug + ".md")
    json_path = os.path.join(out_dir, slug + ".opencode-session.json")
    raw_path = os.path.join(out_dir, slug + ".transcript.jsonl")

    directory = os.path.abspath(args.directory or os.getcwd())
    project_id = project_id_for(directory)
    if not project_id:
        raise SystemExit("OpenCode 里没有目录 %s 对应的项目，请先在 OpenCode 中打开该目录。" % directory)

    session = convert_to_session(meta, entries, project_id, directory, args.tool_output_limit)

    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(convert_to_markdown(meta, entries))
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(session, fh, ensure_ascii=False, indent=1)
    shutil.copyfile(transcript_path(meta["id"]), raw_path)

    print("对话：%s (%s)" % (meta["title"], meta["id"]))
    print("消息：%d 条，步骤：%d" % (len(session["messages"]), len(entries)))
    print("Markdown : " + md_path)
    print("会话 JSON: " + json_path)
    print("原始转录 : " + raw_path)

    if args.no_import:
        return 0

    cli = find_opencode_cli()
    if not cli:
        print("未找到 opencode 命令，请手动执行：opencode session import \"%s\" --directory \"%s\""
              % (json_path, directory))
        return 0

    proc = subprocess.run([cli, "session", "import", json_path, "--directory", directory],
                          capture_output=True)
    out = proc.stdout.decode("utf-8", "replace").strip()
    err = proc.stderr.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        print("导入失败（rc=%d）：%s %s" % (proc.returncode, out, err))
        return proc.returncode
    print("已导入 OpenCode 会话：" + (out or session["info"]["id"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())