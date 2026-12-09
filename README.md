# AgyRelay

A lightweight macOS menu-bar app + built-in stdio MCP server for handing off an **Antigravity** conversation (transcript, workspace, artifacts, rules & custom memory) to **any external Agent** (`Gemini.app`, `OpenCode`, `Claude Code`, `Codex`, etc.) when Antigravity quota runs out — completely offline, with zero external dependencies.

## Features

- **Offline Antigravity Reader**: Reads `~/.gemini/antigravity/conversation_summaries.db`, `brain/<id>/.system_generated/logs/transcript.jsonl`, Artifacts, and workspace/plugin `AGENTS.md` / `GEMINI.md` rules without consuming Antigravity quota.
- **Native macOS Menu Bar App (`AgyRelay.app`)**: Filters top-level conversations (excluding child subagents), lets you search & pick a conversation, packs a token-budgeted handoff Markdown (`~/.gemini/handoff/latest.md`), and copies a universal handoff prompt to paste into any Agent (with a one-click shortcut to open `/Applications/Gemini.app`).
- **Built-in Read-Only MCP Server (`agy-relay --mcp`)**: Standard stdio JSON-RPC 2.0 MCP server compatible with `Gemini.app`, `OpenCode`, `Claude Code`, etc., exposing 5 tools:
  - `list_agy_conversations`
  - `get_agy_handoff`
  - `search_agy_history` (SQLite FTS5)
  - `read_agy_artifact`
  - `read_agy_transcript_slice`
- **Custom Memory Sources**: Attach extra local files or folders (e.g., Obsidian notes / `MEMORY.md`) via Settings (`~/.gemini/handoff/config.json`).
- **Round-Trip Return**: Generates a one-click return prompt so Antigravity can resume from `~/.gemini/handoff/return_<id>.md` once quota recovers.

## Requirements

- macOS 13+ with Xcode Command Line Tools (`swiftc`)
- Python 3 (macOS built-in `/usr/bin/python3`, stdlib only)
- Antigravity

## Build & Install

```bash
chmod +x build.sh
./build.sh
open /Applications/AgyRelay.app
```

This builds `/Applications/AgyRelay.app` and links the CLI / MCP entry point to `~/.local/bin/agy-relay`.

## Usage

### 1. Menu Bar Quick Handoff (Zero Config)
1. Click the **AgyRelay** icon in the macOS menu bar.
2. Select the Antigravity conversation you want to continue.
3. Click **复制至其他 Agent** (or click the ✨ button to also launch `Gemini.app`).
4. Paste (`⌘V` + `Enter`) into `OpenCode`, `Gemini.app`, `Claude Code`, or any other Agent.

### 2. Optional: Register as a Local MCP Server

**Gemini.app**: Add a custom local MCP server with command:
```text
~/.local/bin/agy-relay --mcp
```

**OpenCode** (`~/.config/opencode/opencode.json`):
```json
{
  "mcp": {
    "agy-relay": {
      "type": "local",
      "command": ["/Users/<you>/.local/bin/agy-relay", "--mcp"],
      "enabled": true
    }
  }
}
```

Then toggle **MCP 接力** in AgyRelay.

### 3. CLI
```bash
agy-relay list
agy-relay pack latest
agy-relay search "keyword"
agy-relay return-prompt latest
```

### 4. Optional Local Config (`~/.gemini/handoff/config.json`)
You can restrict specific plugin `AGENTS.md` files to matching workspace keywords without touching code:
```json
{
  "extra_memory_paths": [],
  "plugin_rule_scopes": {
    "my-work-plugin": ["my-project-folder"]
  }
}
```

## Self-Check

```bash
python3 test_agy_relay.py
```
