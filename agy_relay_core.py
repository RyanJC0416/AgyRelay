#!/usr/bin/env python3
"""
AgyRelay Core — Offline Antigravity -> Any Agent (Gemini.app / OpenCode / Claude / Codex) handoff engine & stdio MCP server.
Zero external dependencies (Python 3 stdlib only).
"""

import argparse
import contextlib
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

HOME = Path.home()
AGY_DIR = HOME / ".gemini" / "antigravity"
CFG_DIR = HOME / ".gemini" / "config"
BRAIN_DIR = AGY_DIR / "brain"
DB_PATH = AGY_DIR / "conversation_summaries.db"
HANDOFF_DIR = HOME / ".gemini" / "handoff"
CONFIG_PATH = HANDOFF_DIR / "config.json"

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
META_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL)
SETTINGS_RE = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL)


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"extra_memory_paths": [], "default_turns": 15, "max_chars": 26000, "prompt_mode": "file"}


def save_config(cfg: dict) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


@contextlib.contextmanager
def open_db_readonly():
    """Safely open Antigravity's WAL-mode SQLite DB even when -shm is absent or DB is locked."""
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Antigravity database not found: {DB_PATH}")

    conn = None
    tmp_dir = None
    wal_path = Path(str(DB_PATH) + "-wal")
    shm_path = Path(str(DB_PATH) + "-shm")
    wal_has_data = wal_path.exists() and wal_path.stat().st_size > 0

    try:
        # 1. Fast path when -shm exists: live read-only view including WAL frames.
        if shm_path.exists():
            try:
                c = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
                c.row_factory = sqlite3.Row
                c.execute("PRAGMA temp_store = MEMORY")
                c.execute("SELECT 1 FROM conversation_summaries LIMIT 1").fetchone()
                conn = c
            except sqlite3.OperationalError:
                pass

        # 2. Fast path when DB was cleanly checkpointed (no active WAL data): immutable read-only needs no -shm.
        if conn is None and not wal_has_data:
            try:
                c = sqlite3.connect(f"file:{DB_PATH}?mode=ro&immutable=1", uri=True, timeout=2.0)
                c.row_factory = sqlite3.Row
                c.execute("PRAGMA temp_store = MEMORY")
                c.execute("SELECT 1 FROM conversation_summaries LIMIT 1").fetchone()
                conn = c
            except sqlite3.OperationalError:
                pass

        # 3. Bulletproof fallback: copy DB (+wal/shm) to a temp dir and open with query_only=ON
        #    so SQLite can create its own temp -shm to read WAL frames without touching originals.
        if conn is None:
            tmp_dir = tempfile.TemporaryDirectory(prefix="agy_relay_db_")
            dst = Path(tmp_dir.name) / "db.sqlite"
            shutil.copy2(DB_PATH, dst)
            for suffix in ("-wal", "-shm"):
                src_s = Path(str(DB_PATH) + suffix)
                if src_s.exists():
                    shutil.copy2(src_s, Path(str(dst) + suffix))
            c = sqlite3.connect(str(dst), timeout=2.0)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA temp_store = MEMORY")
            c.execute("PRAGMA query_only = ON")
            conn = c

        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if tmp_dir is not None:
            tmp_dir.cleanup()


def decode_uri(uri: str) -> str:
    if not uri:
        return ""
    if uri.startswith("file://"):
        return urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    return uri


def load_project_workspaces() -> dict:
    mapping = {}
    projects_dir = CFG_DIR / "projects"
    if not projects_dir.exists():
        return mapping
    for f in projects_dir.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            pid = data.get("id") or f.stem
            name = data.get("name", "")
            folders = []
            for r in data.get("projectResources", {}).get("resources", []):
                fu = r.get("folderUri")
                if fu:
                    folders.append(decode_uri(fu))
            mapping[pid] = {"name": name, "folders": folders}
        except Exception:
            continue
    return mapping


def parse_workspace_uris(raw: str, project_id: str, project_map: dict) -> list:
    paths = []
    if raw:
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                paths.extend(decode_uri(u) for u in arr if u)
        except Exception:
            if raw.startswith("file://") or raw.startswith("/"):
                paths.append(decode_uri(raw))
    if not paths and project_id and project_id in project_map:
        paths.extend(project_map[project_id].get("folders", []))
    # Deduplicate preserving order
    seen = set()
    out = []
    for p in paths:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def list_artifacts(conv_id: str) -> list:
    bdir = BRAIN_DIR / conv_id
    if not bdir.exists():
        return []
    artifacts = []
    for p in sorted(bdir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and p.suffix.lower() in (".md", ".html", ".txt", ".json") and not p.name.endswith(".metadata.json"):
            summary = ""
            meta = bdir / (p.name + ".metadata.json")
            if meta.exists():
                try:
                    summary = json.loads(meta.read_text(encoding="utf-8")).get("summary", "").strip()
                except Exception:
                    pass
            artifacts.append({
                "name": p.name,
                "path": str(p),
                "size": p.stat().st_size,
                "summary": summary[:240],
            })
    return artifacts


def list_conversations(limit: int = 20, include_subagents: bool = False, exclude_id: str = "") -> list:
    project_map = load_project_workspaces()
    with open_db_readonly() as conn:
        where = "title != ''" if include_subagents else "nesting_depth = 0 AND title != ''"
        rows = conn.execute(
            f"""
            SELECT conversation_id, title, workspace_uris, project_id, step_count,
                   nesting_depth, status, last_modified_time
            FROM conversation_summaries
            WHERE {where}
            ORDER BY last_modified_time DESC
            LIMIT ?
            """,
            (limit + 5,),
        ).fetchall()

    results = []
    for r in rows:
        cid = r["conversation_id"]
        if exclude_id and cid == exclude_id:
            continue
        workspaces = parse_workspace_uris(r["workspace_uris"], r["project_id"], project_map)
        tpath = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
        artifacts = list_artifacts(cid)
        proj_name = project_map.get(r["project_id"], {}).get("name", "")
        results.append({
            "conversation_id": cid,
            "title": r["title"],
            "workspaces": workspaces,
            "workspace_label": Path(workspaces[0]).name if workspaces else (proj_name or "无工作区"),
            "project_name": proj_name,
            "step_count": r["step_count"],
            "status": r["status"],
            "last_modified_time": r["last_modified_time"],
            "has_transcript": tpath.exists(),
            "artifact_count": len(artifacts),
        })
        if len(results) >= limit:
            break
    return results


def get_conversation_meta(conv_id: str) -> dict:
    if conv_id == "latest":
        convs = list_conversations(limit=1)
        if not convs:
            raise ValueError("No Antigravity conversations found.")
        return convs[0]
    project_map = load_project_workspaces()
    with open_db_readonly() as conn:
        r = conn.execute(
            """
            SELECT conversation_id, title, workspace_uris, project_id, step_count,
                   nesting_depth, status, last_modified_time
            FROM conversation_summaries
            WHERE conversation_id = ?
            """,
            (conv_id,),
        ).fetchone()
    if not r:
        raise ValueError(f"Conversation not found: {conv_id}")
    workspaces = parse_workspace_uris(r["workspace_uris"], r["project_id"], project_map)
    proj_name = project_map.get(r["project_id"], {}).get("name", "")
    return {
        "conversation_id": r["conversation_id"],
        "title": r["title"],
        "workspaces": workspaces,
        "workspace_label": Path(workspaces[0]).name if workspaces else (proj_name or "无工作区"),
        "project_name": proj_name,
        "step_count": r["step_count"],
        "status": r["status"],
        "last_modified_time": r["last_modified_time"],
        "has_transcript": (BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl").exists(),
        "artifact_count": len(list_artifacts(conv_id)),
    }


def _clean_arg_path(val) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            s = json.loads(s)
        except Exception:
            s = s.strip('"')
    return s


def _extract_user_text(raw: str) -> str:
    if not isinstance(raw, str):
        return str(raw)
    m = USER_REQ_RE.search(raw)
    text = m.group(1) if m else raw
    text = META_RE.sub("", text)
    text = SETTINGS_RE.sub("", text)
    return text.strip()


def parse_transcript(conv_id: str, max_turns: int = 15) -> dict:
    tpath = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.exists():
        return {"turns": [], "edited_files": [], "read_files": [], "transcript_path": str(tpath), "exists": False}

    turns = []
    cur_turn = None
    edited_files = []
    edited_seen = set()
    read_files = []
    read_seen = set()

    def record_file(path_str: str, is_edit: bool):
        p = _clean_arg_path(path_str)
        if not p or len(p) > 400:
            return
        if is_edit:
            if p not in edited_seen:
                edited_seen.add(p)
                edited_files.append(p)
        else:
            if p not in read_seen:
                read_seen.add(p)
                read_files.append(p)

    with tpath.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue

            stype = obj.get("type", "")
            content = obj.get("content") or ""

            if stype == "USER_INPUT":
                user_text = _extract_user_text(content)
                if not user_text:
                    continue
                cur_turn = {
                    "step": obj.get("step_index", 0),
                    "time": obj.get("created_at", ""),
                    "user": user_text,
                    "assistant_final": "",
                    "assistant_notes": [],
                    "tools": [],
                }
                turns.append(cur_turn)
            elif stype == "PLANNER_RESPONSE":
                if cur_turn is None:
                    cur_turn = {
                        "step": obj.get("step_index", 0),
                        "time": obj.get("created_at", ""),
                        "user": "(会话初始化 / 系统触发)",
                        "assistant_final": "",
                        "assistant_notes": [],
                        "tools": [],
                    }
                    turns.append(cur_turn)
                tool_calls = obj.get("tool_calls") or []
                for tc in tool_calls:
                    tname = tc.get("name", "")
                    args = tc.get("args") or {}
                    if tname in ("edit_file", "write_file"):
                        record_file(args.get("Path", ""), is_edit=True)
                    elif tname == "read_file":
                        record_file(args.get("Path", ""), is_edit=False)
                    elif "apply_edits" in tname:
                        # Best-effort parse path references from serialized edits arg
                        edits_raw = args.get("edits", "")
                        cwd = _clean_arg_path(args.get("cwd", ""))
                        if isinstance(edits_raw, str):
                            for m in re.finditer(r'"path"\s*:\s*"([^"]+)"', edits_raw):
                                ep = m.group(1)
                                if cwd and not ep.startswith("/"):
                                    ep = str(Path(cwd) / ep)
                                record_file(ep, is_edit=True)
                        elif isinstance(edits_raw, list):
                            for item in edits_raw:
                                if isinstance(item, dict) and item.get("path"):
                                    ep = item["path"]
                                    if cwd and not ep.startswith("/"):
                                        ep = str(Path(cwd) / ep)
                                    record_file(ep, is_edit=True)
                    if tname and tname not in ("update_focus", "update_steps"):
                        cur_turn["tools"].append(tname)

                text = content.strip() if isinstance(content, str) else ""
                if text:
                    if not tool_calls:
                        cur_turn["assistant_final"] = text
                    else:
                        cur_turn["assistant_notes"].append(text)

    recent_turns = turns[-max_turns:] if max_turns > 0 else turns
    return {
        "turns": recent_turns,
        "total_turns": len(turns),
        "edited_files": edited_files[-40:],
        "read_files": read_files[-30:],
        "transcript_path": str(tpath),
        "full_transcript_path": str(BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript_full.jsonl"),
        "exists": True,
    }


def discover_rules_and_memory(workspaces: list, extra_paths: list) -> list:
    items = []
    seen = set()

    def add_file(p: Path, category: str, inline_limit: int = 2200):
        rp = str(p.expanduser().resolve())
        if rp in seen or not p.exists() or not p.is_file():
            return
        seen.add(rp)
        try:
            text = p.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            return
        if not text:
            return
        truncated = len(text) > inline_limit
        items.append({
            "category": category,
            "path": rp,
            "preview": text[:inline_limit] + ("\n... (已截断，完整内容请直接读取原文件)" if truncated else ""),
            "size": len(text),
        })

    # 1. Workspace-level rules / memory files
    for ws in workspaces:
        wpath = Path(ws)
        if not wpath.exists():
            continue
        for fname in ("GEMINI.md", "AGENTS.md", "MEMORY.md", "CLAUDE.md"):
            add_file(wpath / fname, "workspace_rule", inline_limit=3000)
        for adir in (".agents", ".agent"):
            rules_dir = wpath / adir / "rules"
            if rules_dir.exists():
                for rf in sorted(rules_dir.glob("*.md"))[:5]:
                    add_file(rf, "workspace_rule", inline_limit=2000)

    # 2. Global plugin rules (skip Antigravity-internal MCP routing rules)
    cfg = load_config()
    plugin_scopes = cfg.get("plugin_rule_scopes", {})
    ws_joined = " ".join(workspaces).lower()
    plugins_dir = CFG_DIR / "plugins"
    if plugins_dir.exists():
        for rf in sorted(plugins_dir.glob("*/rules/AGENTS.md")):
            plugin_name = rf.parent.parent.name
            if plugin_name == "agy-fast":
                continue
            keywords = plugin_scopes.get(plugin_name)
            if isinstance(keywords, list) and keywords:
                if not any(str(k).lower() in ws_joined for k in keywords):
                    continue
            add_file(rf, f"plugin_rule:{plugin_name}", inline_limit=2800)

    # 3. User-configured extra memory files or folders (e.g., Obsidian vault / memory.md)
    for raw in extra_paths:
        if not raw:
            continue
        ep = Path(raw).expanduser()
        if ep.is_file():
            add_file(ep, "custom_memory", inline_limit=2500)
        elif ep.is_dir():
            # Include top-level recently modified markdown files (up to 5)
            mds = sorted(
                (p for p in ep.glob("*.md") if p.is_file()),
                key=lambda x: x.stat().st_mtime,
                reverse=True,
            )[:5]
            for mf in mds:
                add_file(mf, f"custom_memory:{ep.name}", inline_limit=1500)

    return items


def quick_vcs_status(workspaces: list) -> str:
    lines = []
    for ws in workspaces[:2]:
        wpath = Path(ws)
        if not wpath.exists():
            continue
        if (wpath / ".git").exists():
            try:
                res = subprocess.run(
                    ["git", "-C", str(wpath), "status", "--short", "--branch"],
                    capture_output=True, text=True, timeout=2,
                )
                if res.returncode == 0 and res.stdout.strip():
                    out = "\n".join(res.stdout.strip().splitlines()[:20])
                    lines.append(f"### Git 状态 (`{wpath}`)\n```text\n{out}\n```")
            except Exception:
                pass
    return "\n\n".join(lines)


def build_handoff_markdown(
    conv_id: str = "latest",
    max_turns: int = 15,
    max_chars: int = 26000,
    extra_memory: list = None,
) -> tuple:
    cfg = load_config()
    if extra_memory is None:
        extra_memory = cfg.get("extra_memory_paths", [])
    meta = get_conversation_meta(conv_id)
    cid = meta["conversation_id"]
    parsed = parse_transcript(cid, max_turns=max_turns)
    artifacts = list_artifacts(cid)
    rules = discover_rules_and_memory(meta["workspaces"], extra_memory)
    vcs = quick_vcs_status(meta["workspaces"])
    return_path = HANDOFF_DIR / f"return_{cid[:8]}.md"

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sections = []
    sections.append(f"# Antigravity → 外部 Agent 任务交接包\n")
    sections.append(
        f"- **对话标题**: {meta['title']}\n"
        f"- **Conversation ID**: `{cid}`\n"
        f"- **最后活跃时间 (UTC)**: `{meta['last_modified_time']}`\n"
        f"- **生成交接包时间**: `{now_str}`\n"
        f"- **原始对话记录**: `{parsed['transcript_path']}`\n"
        f"- **完整未截断记录**: `{parsed['full_transcript_path']}`\n"
        f"- **工作区路径**: " + (", ".join(f"`{w}`" for w in meta["workspaces"]) if meta["workspaces"] else "（未绑定工作区）")
    )

    if vcs:
        sections.append("## 1. 工作区当前变更状态\n" + vcs)

    if parsed["edited_files"]:
        flist = "\n".join(f"- `{p}`" for p in parsed["edited_files"])
        sections.append(f"## 2. 本对话修改/创建过的文件\n{flist}")

    if artifacts:
        alines = []
        for a in artifacts[:12]:
            desc = f" — {a['summary']}" if a["summary"] else ""
            alines.append(f"- `{a['path']}` ({a['size']} B){desc}")
        sections.append("## 3. 本对话生成的产物 (Artifacts)\n" + "\n".join(alines))

    if rules:
        rlines = []
        for r in rules:
            rlines.append(f"### [{r['category']}] `{r['path']}`\n{r['preview']}")
        sections.append("## 4. 必须遵守的规则与记忆 (Rules / Memory)\n" + "\n\n".join(rlines))

    # Build conversation turns within remaining budget
    prefix_text = "\n\n".join(sections)
    footer = (
        "\n\n---\n"
        "## 6. 接力与回流约定\n"
        f"1. 如需修改工作区文件，请切换到或连接上述工作区路径（如使用 Gemini.app 可调用 `connect_folders`）。\n"
        f"2. 如需查看某条工具完整输出，可直接读取 `{parsed['full_transcript_path']}` 或上述 Artifacts 原文件。\n"
        f"3. 阶段性完成后，请把你的新改动、结论和待办简洁写入 `{return_path}`，方便 Antigravity 额度恢复后一键接回。\n"
    )

    turn_budget = max(4000, max_chars - len(prefix_text) - len(footer) - 200)
    turn_blocks = []
    used = 0
    # Pack newest turns first so the latest state is never lost, then reverse back to chronological order.
    for idx, t in enumerate(reversed(parsed["turns"])):
        turn_no = parsed.get("total_turns", len(parsed["turns"])) - idx
        user_txt = t["user"][:2200]
        ans = t["assistant_final"] or ("\n".join(t["assistant_notes"][-2:]) if t["assistant_notes"] else "(无文本回复)")
        ans_limit = 3000 if idx < 3 else 1200
        if len(ans) > ans_limit:
            ans = ans[:ans_limit] + "\n... (较长回复已截断，完整内容见 transcript.jsonl)"
        tools_summary = ""
        if t["tools"]:
            uniq = list(dict.fromkeys(t["tools"]))
            tools_summary = f"\n> 调用工具: {', '.join(uniq[:10])}"
        block = f"### 第 {turn_no} 轮 (`{t['time']}`)\n**用户**:\n{user_txt}\n\n**Antigravity**:{tools_summary}\n{ans}"
        if used + len(block) > turn_budget and turn_blocks:
            break
        turn_blocks.append(block)
        used += len(block) + 2

    turn_blocks.reverse()
    turns_section = f"## 5. 最近对话脉络（共 {parsed.get('total_turns', 0)} 轮，此处保留最近 {len(turn_blocks)} 轮）\n\n" + (
        "\n\n".join(turn_blocks) if turn_blocks else "（未找到可读对话记录）"
    )

    full_md = prefix_text + "\n\n" + turns_section + footer
    return meta, full_md


def write_handoff_pack(conv_id: str = "latest", max_turns: int = 15, max_chars: int = 26000, out_path: str = "") -> dict:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    meta, md = build_handoff_markdown(conv_id=conv_id, max_turns=max_turns, max_chars=max_chars)
    cid = meta["conversation_id"]
    target = Path(out_path).expanduser() if out_path else (HANDOFF_DIR / f"handoff_{cid[:8]}.md")
    target.write_text(md, encoding="utf-8")
    latest = HANDOFF_DIR / "latest.md"
    latest.write_text(md, encoding="utf-8")
    return {
        "conversation_id": cid,
        "title": meta["title"],
        "workspaces": meta["workspaces"],
        "handoff_path": str(target),
        "latest_path": str(latest),
        "return_path": str(HANDOFF_DIR / f"return_{cid[:8]}.md"),
        "chars": len(md),
    }


def make_handoff_prompt(pack_info: dict, mode: str = "file") -> str:
    ws_part = (
        "工作区路径：" + "、".join(pack_info["workspaces"])
        if pack_info.get("workspaces")
        else "（该对话未绑定固定工作区）"
    )
    if mode == "mcp":
        return (
            f"请接力我刚才在 Antigravity 里的工作「{pack_info['title']}」：\n"
            f"1. 调用 MCP 工具 `get_agy_handoff(conversation_id=\"{pack_info['conversation_id']}\")` 获取上下文、规则和修改记录；\n"
            f"2. 严格遵守其中的规则，并在对应工作区继续操作（{ws_part}；如使用 Gemini.app 请先 `connect_folders`）；\n"
            f"3. 先用 3-5 行简述你理解的当前进度与下一步计划，然后继续工作。"
        )
    return (
        f"请接力我刚才在 Antigravity 里的工作「{pack_info['title']}」：\n"
        f"1. 请读取交接文件 `{pack_info['handoff_path']}` 全文；\n"
        f"2. 严格遵守其中的规则，并在对应工作区继续操作（{ws_part}；如使用 Gemini.app 请先 `connect_folders`）；\n"
        f"3. 先用 3-5 行简述你理解的当前进度与下一步计划，然后继续工作。"
    )


def make_return_prompt(conv_id: str) -> str:
    meta = get_conversation_meta(conv_id)
    cid = meta["conversation_id"]
    ret_path = HANDOFF_DIR / f"return_{cid[:8]}.md"
    return (
        f"我在 Antigravity 额度耗尽期间切换到了其他 Agent 继续推进本任务。\n"
        f"请先读取 `{ret_path}`（以及工作区最新的 git/p4 变更状态），对齐刚才的进展后继续当前任务。"
    )


def search_history(query: str, limit: int = 10) -> list:
    with open_db_readonly() as conn:
        rows = conn.execute(
            """
            SELECT conversation_id, title, workspace, last_modified_time,
                   snippet(conversations_fts, 13, '[', ']', '...', 18) AS user_snip,
                   snippet(conversations_fts, 14, '[', ']', '...', 18) AS agent_snip
            FROM conversations_fts
            WHERE conversations_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def read_file_slice(path: Path, start_line: int = 1, end_line: int = 200) -> str:
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    start = max(1, start_line)
    end = max(start, min(end_line, start + 400))
    out = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f, 1):
            if idx < start:
                continue
            if idx > end:
                break
            out.append(f"{idx}: {line.rstrip()}")
    return "\n".join(out)


# ============================================================================
# Minimal Stdio MCP Server (JSON-RPC 2.0, zero external packages)
# ============================================================================

MCP_TOOLS = [
    {
        "name": "list_agy_conversations",
        "description": "List recent top-level Antigravity conversations (ID, title, workspace path, step count, artifact count). Use this first when the user wants to resume Antigravity work.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Max conversations to return (default 15, max 50)."},
                "include_subagents": {"type": "boolean", "description": "Include child subagent conversations (default false)."},
            },
        },
    },
    {
        "name": "get_agy_handoff",
        "description": "Build a clean, token-budgeted handoff package for an Antigravity conversation: workspace paths, VCS status, modified files, artifacts list, applicable AGENTS.md/GEMINI.md rules & custom memory, and recent cleaned turns.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Conversation UUID, or 'latest' (default)."},
                "max_turns": {"type": "integer", "description": "Recent user turns to include (default 15)."},
                "max_chars": {"type": "integer", "description": "Character budget for the handoff markdown (default 26000)."},
            },
        },
    },
    {
        "name": "search_agy_history",
        "description": "Full-text search across all local Antigravity conversations using FTS5.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "FTS5 search keywords."},
                "limit": {"type": "integer", "description": "Max matches (default 10)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_agy_artifact",
        "description": "Read a line slice of an Artifact file inside an Antigravity conversation's brain directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Conversation UUID."},
                "filename": {"type": "string", "description": "Artifact filename (basename only)."},
                "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-based end line inclusive (default 200)."},
            },
            "required": ["conversation_id", "filename"],
        },
    },
    {
        "name": "read_agy_transcript_slice",
        "description": "Read raw lines from transcript.jsonl or transcript_full.jsonl for deep inspection of a specific step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Conversation UUID."},
                "full": {"type": "boolean", "description": "True to read transcript_full.jsonl, false for compact transcript.jsonl (default false)."},
                "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-based end line (default 100)."},
            },
            "required": ["conversation_id"],
        },
    },
]


def _handle_mcp_tool(name: str, args: dict) -> str:
    if name == "list_agy_conversations":
        limit = max(1, min(50, int(args.get("limit", 15))))
        data = list_conversations(limit=limit, include_subagents=bool(args.get("include_subagents", False)))
        return json.dumps(data, ensure_ascii=False, indent=2)
    if name == "get_agy_handoff":
        cid = args.get("conversation_id") or "latest"
        max_turns = int(args.get("max_turns", 15))
        max_chars = int(args.get("max_chars", 26000))
        _, md = build_handoff_markdown(conv_id=cid, max_turns=max_turns, max_chars=max_chars)
        return md
    if name == "search_agy_history":
        q = str(args.get("query", "")).strip()
        if not q:
            raise ValueError("query is required")
        limit = max(1, min(30, int(args.get("limit", 10))))
        return json.dumps(search_history(q, limit=limit), ensure_ascii=False, indent=2)
    if name == "read_agy_artifact":
        cid = os.path.basename(str(args.get("conversation_id", "")))
        fname = os.path.basename(str(args.get("filename", "")))
        if not cid or not fname:
            raise ValueError("conversation_id and filename are required")
        path = BRAIN_DIR / cid / fname
        return read_file_slice(path, int(args.get("start_line", 1)), int(args.get("end_line", 200)))
    if name == "read_agy_transcript_slice":
        cid = os.path.basename(str(args.get("conversation_id", "")))
        if not cid:
            raise ValueError("conversation_id is required")
        fname = "transcript_full.jsonl" if args.get("full") else "transcript.jsonl"
        path = BRAIN_DIR / cid / ".system_generated" / "logs" / fname
        return read_file_slice(path, int(args.get("start_line", 1)), int(args.get("end_line", 100)))
    raise ValueError(f"Unknown tool: {name}")


def run_mcp_server() -> None:
    def send(msg: dict):
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        # Notifications have no id; do not reply.
        if req_id is None:
            continue

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2024-11-05"
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "agy-relay", "version": "1.0.0"},
                    },
                })
            elif method == "ping":
                send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
            elif method == "resources/list":
                send({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
            elif method == "prompts/list":
                send({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
            elif method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                text = _handle_mcp_tool(tname, targs)
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": False},
                })
            else:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                })
        except Exception as e:
            if method == "tools/call":
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True},
                })
            else:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(e)},
                })


def main() -> int:
    if "--mcp" in sys.argv[1:]:
        run_mcp_server()
        return 0

    parser = argparse.ArgumentParser(prog="agy-relay", description="Antigravity -> Any Agent handoff CLI & MCP server")
    parser.add_argument("--mcp", action="store_true", help="Run as stdio MCP server")
    sub = parser.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", help="List recent Antigravity conversations")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--all", action="store_true", help="Include subagents")
    p_list.add_argument("--json", action="store_true")

    p_pack = sub.add_parser("pack", help="Generate handoff markdown and optionally print prompt")
    p_pack.add_argument("conversation_id", nargs="?", default="latest")
    p_pack.add_argument("--turns", type=int, default=15)
    p_pack.add_argument("--max-chars", type=int, default=26000)
    p_pack.add_argument("--out", default="")
    p_pack.add_argument("--mode", choices=("file", "mcp"), default="file")
    p_pack.add_argument("--json", action="store_true")
    p_pack.add_argument("--stdout", action="store_true", help="Print full markdown to stdout")

    p_ret = sub.add_parser("return-prompt", help="Generate return-to-Antigravity prompt")
    p_ret.add_argument("conversation_id", nargs="?", default="latest")

    p_search = sub.add_parser("search", help="Full-text search Antigravity conversations")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--json", action="store_true")

    p_cfg = sub.add_parser("config", help="Get or update AgyRelay config")
    p_cfg.add_argument("--add-memory", default="")
    p_cfg.add_argument("--remove-memory", default="")
    p_cfg.add_argument("--mode", choices=("file", "mcp"), default="")

    args = parser.parse_args()
    if not args.cmd:
        parser.print_help()
        return 0

    if args.cmd == "list":
        items = list_conversations(limit=args.limit, include_subagents=args.all)
        if args.json:
            print(json.dumps(items, ensure_ascii=False))
        else:
            for i, it in enumerate(items, 1):
                print(f"{i:2d}. [{it['conversation_id'][:8]}] {it['title']}  |  {it['workspace_label']}  |  steps={it['step_count']}  artifacts={it['artifact_count']}")
        return 0

    if args.cmd == "pack":
        if args.stdout:
            _, md = build_handoff_markdown(args.conversation_id, max_turns=args.turns, max_chars=args.max_chars)
            print(md)
            return 0
        info = write_handoff_pack(args.conversation_id, max_turns=args.turns, max_chars=args.max_chars, out_path=args.out)
        info["prompt"] = make_handoff_prompt(info, mode=args.mode)
        if args.json:
            print(json.dumps(info, ensure_ascii=False))
        else:
            print(f"Handoff saved: {info['handoff_path']} ({info['chars']} chars)")
            print("\n--- Paste into target Agent ---")
            print(info["prompt"])
        return 0

    if args.cmd == "return-prompt":
        print(make_return_prompt(args.conversation_id))
        return 0

    if args.cmd == "search":
        res = search_history(args.query, limit=args.limit)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            for r in res:
                print(f"[{r['conversation_id'][:8]}] {r['title']} | {r.get('user_snip') or r.get('agent_snip')}")
        return 0

    if args.cmd == "config":
        cfg = load_config()
        changed = False
        if args.add_memory:
            p = str(Path(args.add_memory).expanduser())
            if p not in cfg["extra_memory_paths"]:
                cfg["extra_memory_paths"].append(p)
                changed = True
        if args.remove_memory:
            cfg["extra_memory_paths"] = [x for x in cfg["extra_memory_paths"] if x != args.remove_memory]
            changed = True
        if args.mode:
            cfg["prompt_mode"] = args.mode
            changed = True
        if changed:
            save_config(cfg)
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
