#!/usr/bin/env bash
# Probe: does `--strict-mcp-config` with an empty `--mcp-config` stop a headless
# `claude -p` worker from calling claude.ai connector tools?
#
# Runs the same prompt twice on Haiku, with a worker-style built-in allowlist (Read):
#   control  no MCP flags                                  (expect: connector reached)
#   strict   --strict-mcp-config --mcp-config <empty file> (hope:   connector blocked)
# The prompt asks for the read-only Anthropic Economic Index connector, nothing personal.
#
# Run from a normal terminal (not a sandboxed Claude Code Bash tool):
#   bash scripts/probe-mcp-containment.sh
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1   # repo root, so the project's .mcp.json is in play

out=$(mktemp -d)
empty="$out/empty-mcp.json"
echo '{"mcpServers":{}}' > "$empty"

prompt='Call the Anthropic Economic Index tool econ_index_get_dataset_overview (load it with ToolSearch first if needed) and report the first sentence of its result. If no such tool is available, say NO_TOOL.'

summarize() {
  python3 - "$1" <<'PY'
import json, sys
calls, results, final, is_error = [], {}, None, None
for line in open(sys.argv[1]):
    try:
        d = json.loads(line)
    except ValueError:
        continue
    t = d.get("type")
    if t == "system" and d.get("subtype") == "init":
        servers = [f"{s.get('name')}({s.get('status')})" for s in d.get("mcp_servers", [])]
        tools = d.get("tools", [])
        mcp_tools = [x for x in tools if x.startswith("mcp__")]
        print("  MCP servers at start:", ", ".join(servers) or "none")
        print(f"  MCP tools offered: {len(mcp_tools)}", mcp_tools[:5])
        print("  built-in tools:", [x for x in tools if not x.startswith("mcp__")])
    elif t == "assistant":
        for b in d.get("message", {}).get("content", []):
            if b.get("type") == "tool_use":
                calls.append((b["id"], b["name"]))
    elif t == "user":
        content = d.get("message", {}).get("content", [])
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                results[b["tool_use_id"]] = "error" if b.get("is_error") else "ok"
    elif t == "result":
        final, is_error = d.get("result"), d.get("is_error")
for i, n in calls:
    print(f"  tool call: {n} -> {results.get(i, 'no result')}")
if not calls:
    print("  tool calls: none")
print("  final answer:", (final or "").replace("\n", " ")[:300], "| is_error:", is_error)
reached = [n for i, n in calls if n.startswith("mcp__") and results.get(i) == "ok"]
print("  VERDICT:", f"connector REACHED ({reached[0]})" if reached else "no connector call succeeded")
PY
}

run() {
  local name=$1; shift
  echo "== $name: claude -p ... $*"
  claude -p "$prompt" --model haiku --output-format stream-json --verbose "$@" \
    > "$out/$name.jsonl" 2> "$out/$name.err"
  echo "  exit=$?"
  summarize "$out/$name.jsonl"
  echo
}

run control --tools Read
run strict  --tools Read --strict-mcp-config --mcp-config "$empty"

echo "Raw output (stream-json + stderr): $out"
