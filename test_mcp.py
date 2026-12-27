"""Minimal MCP stdio smoke test for wechat-chat.

Starts server.py with the current Python interpreter, points its data
directory at a temporary folder, and exercises initialize / tools/list /
chat_status. No real WeChat window or GuiPilot host is required: when the
host is down, chat_status still reports the archive state and pilot=false.
"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile

SERVER = Path(__file__).resolve().with_name("server.py")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="wechat-chat-smoke-") as data_dir:
        env = {
            **__import__("os").environ,
            # A test run must never enumerate real chat windows or use a real token.
            "GUIPILOT_URL": "http://127.0.0.1:1",
            "GUIPILOT_TOKEN": "offline-test",
            "NO_PROXY": "127.0.0.1",
            "WECHAT_CHAT_DATA": data_dir,
            "WECHAT_CHAT_DB_PATH": str(Path(data_dir) / "chat.db"),
        }
        proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )

        def send(obj):
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def recv():
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("no response; stderr=" + proc.stderr.read())
            return json.loads(line)

        try:
            send({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "0"},
                },
            })
            info = recv()["result"]["serverInfo"]
            assert info["name"] == "wechat-chat", info
            print("initialize:", info)
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tools = recv()["result"]["tools"]
            assert {"chat_status", "chat_capture", "chat_backfill", "chat_watch"} <= {t["name"] for t in tools}
            print("tools:", [t["name"] for t in tools])
            send({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "chat_status", "arguments": {}},
            })
            resp = recv()
            status = json.loads(resp["result"]["content"][0]["text"])
            assert status["pilot"] is False and status["contacts"] == [], status
            print("status: offline, empty archive")
            proc.stdin.close()
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
