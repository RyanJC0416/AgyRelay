#!/usr/bin/env python3
"""Self-check for AgyRelay CLI and stdio MCP server."""
import json
import subprocess
import sys
from pathlib import Path

BIN = str(Path.home() / ".local" / "bin" / "agy-relay")


def run_cli(*args):
    r = subprocess.run([BIN, *args], capture_output=True, text=True, check=True)
    return r.stdout


def test_cli():
    items = json.loads(run_cli("list", "--limit", "5", "--json"))
    assert len(items) > 0, "Expected at least 1 top-level conversation"
    # Pick a conversation that has a transcript and workspace if available
    target = next((i for i in items if i["has_transcript"] and i["workspaces"]), items[0])
    cid = target["conversation_id"]

    pack = json.loads(run_cli("pack", cid, "--turns", "10", "--json"))
    assert Path(pack["handoff_path"]).exists(), "Handoff file not written"
    md = Path(pack["handoff_path"]).read_text(encoding="utf-8")
    assert "## 5. 最近对话脉络" in md
    assert "<ADDITIONAL_METADATA>" not in md, "Metadata tags should be stripped"
    assert pack["chars"] <= 30000, f"Unexpected oversized handoff: {pack['chars']}"
    assert "connect_folders" in pack["prompt"]

    ret = run_cli("return-prompt", cid)
    assert "return_" in ret

    print(f"[PASS] CLI list/pack/return ok (target={cid[:8]}, title={target['title']!r}, chars={pack['chars']})")


def test_mcp():
    proc = subprocess.Popen(
        [BIN, "--mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin and proc.stdout

    def rpc(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        return json.loads(line)

    init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
    assert init["result"]["serverInfo"]["name"] == "agy-relay"

    tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in tools["result"]["tools"]}
    assert {"list_agy_conversations", "get_agy_handoff", "search_agy_history", "read_agy_artifact", "read_agy_transcript_slice"} <= names

    call_list = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_agy_conversations", "arguments": {"limit": 3}}})
    assert call_list["result"]["isError"] is False
    convs = json.loads(call_list["result"]["content"][0]["text"])
    assert len(convs) > 0

    call_handoff = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_agy_handoff", "arguments": {"conversation_id": convs[0]["conversation_id"], "max_turns": 5}}})
    assert call_handoff["result"]["isError"] is False
    assert "Antigravity → Gemini.app" in call_handoff["result"]["content"][0]["text"]

    proc.stdin.close()
    proc.wait(timeout=5)
    print(f"[PASS] MCP stdio round-trip ok ({len(names)} tools verified)")


def test_gui_env_and_wal_without_shm():
    # Simulate macOS GUI LaunchServices env (cwd=/, minimal env, LC_ALL=C)
    r = subprocess.run(
        ["/usr/bin/python3", BIN, "pack", "latest", "--mode", "mcp", "--json"],
        cwd="/",
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C"},
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(r.stdout)
    assert data["conversation_id"] and data["chars"] > 100
    print(f"[PASS] GUI-env WAL read-only regression ok (target={data['conversation_id'][:8]})")


if __name__ == "__main__":
    test_cli()
    test_mcp()
    test_gui_env_and_wal_without_shm()
    print("ALL CHECKS PASSED")
