# AgyRelay

A lightweight macOS menu-bar app + built-in stdio MCP server for handing off an **Antigravity** conversation (transcript, workspace, artifacts, rules & custom memory) directly to **Gemini.app** when Antigravity quota runs out — completely offline, with zero external dependencies.

## Features

- **Offline Antigravity Reader**: Reads `~/.gemini/antigravity/conversation_summaries.db`, `brain/<id>/.system_generated/logs/transcript.jsonl`, Artifacts, and workspace/plugin `AGENTS.md` / `GEMINI.md` rules without consuming Antigravity quota.
- **Native macOS Menu Bar App (`AgyRelay.app`)**: Filters top-level conversations (excluding child subagents), lets you search & pick a conversation, packs a token-budgeted handoff Markdown (`~/.gemini/handoff/latest.md`), copies a concise launch prompt, and activates `/Applications/Gemini.app`.
- **Built-in Read-Only MCP Server (`agy-relay --mcp`)**: Optional stdio JSON-RPC 2.0 MCP server for `Gemini.app` custom local MCP configuration, exposing 5 tools:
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
- Antigravity & `/Applications/Gemini.app`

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
3. Click **一键接力到 Gemini.app** — it writes `~/.gemini/handoff/handoff_<id>.md`, copies the handoff prompt, and opens `Gemini.app`.
4. Press `⌘V` + `Enter` in `Gemini.app`.

### 2. Optional: Register as a Custom Local MCP Server in Gemini.app
Add a custom local MCP server pointing to:
```text
~/.local/bin/agy-relay --mcp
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
