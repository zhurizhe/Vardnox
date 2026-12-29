"""Drive the restricted read_page MCP server over stdio and report observed JSON."""

import json
import subprocess
import sys


def main() -> int:
    script, socket_path = sys.argv[1:3]
    process = subprocess.Popen(
        [sys.executable, "-I", script, "serve", socket_path],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1,
    )

    def call(request_id, method, params=None):
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    init = call(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "probe", "version": "1"}})
    process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    process.stdin.flush()
    tools = call(2, "tools/list")["result"]["tools"]
    read = call(3, "tools/call", {"name": "read_page", "arguments": {}})["result"]
    unknown = call(4, "tools/call", {"name": "browser_navigate",
                                     "arguments": {"url": "https://example.com/"}})["result"]
    arguments = call(5, "tools/call", {"name": "read_page",
                                       "arguments": {"url": "https://evil.test/"}})["result"]
    process.stdin.close()
    process.wait(timeout=5)
    report = {
        "server": init["result"]["serverInfo"],
        "tools": [tool["name"] for tool in tools],
        "schema": tools[0]["inputSchema"],
        "text": "\n".join(item.get("text", "") for item in read.get("content", [])),
        "tool_is_error": bool(read.get("isError")),
        "unknown_rejected": bool(unknown.get("isError")),
        "arguments_rejected": bool(arguments.get("isError")),
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
