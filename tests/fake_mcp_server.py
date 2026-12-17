"""Tiny stdio MCP server used by tests (echo + add tools)."""

import json
import sys


def main() -> None:
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" not in msg:
            continue
        method = msg.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"}}
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "echo",
                        "description": "Echo text back",
                        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
                    },
                    {
                        "name": "add",
                        "description": "Add two numbers",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                        },
                    },
                ]
            }
        elif method == "tools/call":
            p = msg.get("params") or {}
            args = p.get("arguments") or {}
            if p.get("name") == "echo":
                result = {"content": [{"type": "text", "text": f"echo: {args.get('text', '')}"}]}
            elif p.get("name") == "add":
                result = {"content": [{"type": "text", "text": str(args.get("a", 0) + args.get("b", 0))}]}
            else:
                result = {"content": [{"type": "text", "text": "unknown tool"}], "isError": True}
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "nope"}}) + "\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
