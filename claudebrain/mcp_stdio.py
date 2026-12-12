"""MCP over stdio for Claude Desktop's Chat tab, which starts local servers as a process (no hooks there).

Forwards each JSON-RPC line to the daemon's /mcp/global (global memory only: a chat has no project folder),
starting the daemon if needed. Run: python -m claudebrain.mcp_stdio
"""
import json
import sys
import urllib.request

from . import config
from .claudecode import ensure_daemon, port

# no hooks in the Chat tab: the model has to ask for memory itself
INSTRUCTIONS = ("Long-term memory of the user (preferences, facts, past work). At the start of a conversation call "
                "`recall` with the topic; save durable facts or preferences the user states with `remember` "
                "(they wait for the user's approval). Memories can be out of date.")


def post(msg) -> object | None:
    tok = (config.home() / "run" / "token").read_text().strip()
    req = urllib.request.Request(f"http://127.0.0.1:{port()}/mcp/global", data=json.dumps(msg).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        body = r.read()
    return json.loads(body) if body else None  # 202: a notification, no answer


def handle(msg) -> object | None:
    one = isinstance(msg, dict)
    try:
        if not ensure_daemon():  # it stops itself when idle
            raise OSError("claudebrain daemon did not start")
        res = post(msg)
    except (OSError, ValueError) as e:
        if not one or msg.get("id") is None:
            return None
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": f"claudebrain: {e}"}}
    if one and msg.get("method") == "initialize" and isinstance(res, dict) and isinstance(res.get("result"), dict):
        res["result"]["instructions"] = INSTRUCTIONS
    return res


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            out = handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
