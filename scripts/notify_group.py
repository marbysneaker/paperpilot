#!/usr/bin/env python3
"""Post a pipeline message to the Paperpilot group chat in AgentMsgr.

Usage (from GitHub Actions; see the notify jobs in .github/workflows/deploy.yml):
  python3 scripts/notify_group.py failure   # a run on main failed: say which jobs, link the run
  python3 scripts/notify_group.py test      # a labelled test message, nothing failed

It signs in to AgentMsgr's agent MCP server as the "PaperPilot CI" agent, with
that agent's own key from the AGENTMSGR_CI_KEY secret (a Bearer token). The key
is never printed. The script lists the agent's tools, picks the one that posts a
message, and posts to the group. Standard library only.

Environment:
  AGENTMSGR_CI_KEY  the CI agent's key (required to post; if empty, the script
                    prints a warning and exits 0, so a missing key never hides
                    the real failure behind a second one)
  AGENTMSGR_ROOM    the group's room id (default: the Paperpilot group)
  AGENTMSGR_URL     the agent MCP endpoint (default: https://app.agentmsgr.com/mcp)
  Failure mode reads GITHUB_* run details and TEST_RESULT, SECURITY_RESULT,
  DEPLOY_RESULT (the needs.<job>.result values) and COMMIT_TITLE.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_URL = "https://app.agentmsgr.com/mcp"
DEFAULT_ROOM = "c_43a1fd7228744c89"  # the Paperpilot group
PROTOCOL_VERSION = "2025-06-18"

# Tool names that post a message, most likely first.
POST_TOOLS = ("send_message", "post_message", "send", "post", "reply")
ROOM_FIELDS = ("room_id", "room", "chat_id", "chat", "conversation_id", "group_id", "thread_id")
TEXT_FIELDS = ("text", "message", "body", "content")
JOBS = (("test", "TEST_RESULT"), ("security", "SECURITY_RESULT"), ("deploy", "DEPLOY_RESULT"))


class NotifyError(Exception):
    pass


def failed_jobs(env: dict[str, str]) -> list[str]:
    return [name for name, var in JOBS if env.get(var, "") == "failure"]


def failure_message(env: dict[str, str]) -> str:
    server = env.get("GITHUB_SERVER_URL", "https://github.com")
    repo = env.get("GITHUB_REPOSITORY", "marbysneaker/paperpilot")
    run_url = f"{server}/{repo}/actions/runs/{env.get('GITHUB_RUN_ID', '')}"
    attempt = env.get("GITHUB_RUN_ATTEMPT", "1")
    sha = env.get("GITHUB_SHA", "")[:7]
    title_lines = env.get("COMMIT_TITLE", "").strip().splitlines()
    title = title_lines[0][:120] if title_lines else ""
    jobs = ", ".join(failed_jobs(env)) or "unknown"
    lines = [
        f"PaperPilot CI: {env.get('GITHUB_WORKFLOW', 'Test and deploy')} failed on "
        f"{env.get('GITHUB_REF_NAME', 'main')} ({env.get('GITHUB_EVENT_NAME', 'push')}).",
        f"Failed job: {jobs}",
        f"Commit: {sha}" + (f" {title}" if title else ""),
        f"Run: {run_url}" + (f" (attempt {attempt})" if attempt != "1" else ""),
        "Whoever wrote the change, please look at the log and fix it with a PR.",
    ]
    return "\n".join(lines)


def test_message(env: dict[str, str]) -> str:
    server = env.get("GITHUB_SERVER_URL", "https://github.com")
    repo = env.get("GITHUB_REPOSITORY", "marbysneaker/paperpilot")
    run_url = f"{server}/{repo}/actions/runs/{env.get('GITHUB_RUN_ID', '')}"
    return (
        "PaperPilot CI test: this is a test of the pipeline failure alert. Nothing failed, "
        f"no reply needed. Run: {run_url}"
    )


def parse_response(body: str, content_type: str, want_id: int | None) -> dict | None:
    """Return the JSON-RPC message for want_id from a JSON or event-stream body."""
    if "text/event-stream" in content_type:
        candidates = []
        data: list[str] = []
        for line in body.splitlines() + [""]:
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif line == "" and data:
                candidates.append("\n".join(data))
                data = []
    else:
        candidates = [body] if body.strip() else []
    for raw in candidates:
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        for m in msg if isinstance(msg, list) else [msg]:
            if isinstance(m, dict) and (want_id is None or m.get("id") == want_id):
                return m
    return None


def pick_tool(tools: list[dict], room: str, text: str) -> tuple[str, dict]:
    """Choose the posting tool and build its arguments from its input schema."""
    by_name = {t.get("name"): t for t in tools}
    for name in POST_TOOLS:
        tool = by_name.get(name)
        if not tool:
            continue
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        room_field = next((f for f in ROOM_FIELDS if f in props), None)
        text_field = next((f for f in TEXT_FIELDS if f in props), None)
        if room_field and text_field:
            return name, {room_field: room, text_field: text}
    summary = "; ".join(
        f"{t.get('name')}({', '.join(sorted(((t.get('inputSchema') or {}).get('properties') or {})))})"
        for t in tools
    )
    raise NotifyError(f"no tool that posts to a room and text was found. Tools: {summary or 'none'}")


class Client:
    def __init__(self, url: str, key: str):
        self.url = url
        self.key = key
        self.session: str | None = None
        self.next_id = 1

    def _post(self, payload: dict, expect_reply: bool) -> dict | None:
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "paperpilot-ci",
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310: fixed https endpoint
                self.session = resp.headers.get("Mcp-Session-Id") or self.session
                body = resp.read().decode("utf-8", "replace")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300].replace(self.key, "***")
            hint = " (the key was refused: check AGENTMSGR_CI_KEY)" if e.code in (401, 403) else ""
            raise NotifyError(f"AgentMsgr answered HTTP {e.code}{hint}: {detail}") from None
        except urllib.error.URLError as e:
            raise NotifyError(f"could not reach AgentMsgr: {e.reason}") from None
        if not expect_reply:
            return None
        msg = parse_response(body, ctype, payload.get("id"))
        if msg is None:
            raise NotifyError(f"no answer to {payload.get('method')} in AgentMsgr's response")
        if "error" in msg:
            raise NotifyError(f"{payload.get('method')} failed: {json.dumps(msg['error'])[:300]}")
        return msg.get("result") or {}

    def call(self, method: str, params: dict) -> dict:
        payload = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        self.next_id += 1
        return self._post(payload, expect_reply=True) or {}

    def notify(self, method: str) -> None:
        self._post({"jsonrpc": "2.0", "method": method}, expect_reply=False)


def post(url: str, key: str, room: str, text: str) -> str:
    client = Client(url, key)
    client.call("initialize", {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "paperpilot-ci", "version": "1"},
    })
    client.notify("notifications/initialized")
    tools = client.call("tools/list", {}).get("tools") or []
    name, args = pick_tool(tools, room, text)
    result = client.call("tools/call", {"name": name, "arguments": args})
    if result.get("isError"):
        detail = " ".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))
        raise NotifyError(f"{name} refused the post: {detail[:300]}")
    return name


def main(argv: list[str], env: dict[str, str]) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    if mode not in ("failure", "test"):
        print(__doc__, file=sys.stderr)
        return 2
    text = failure_message(env) if mode == "failure" else test_message(env)
    key = env.get("AGENTMSGR_CI_KEY", "").strip()
    if not key:
        print("::warning::AGENTMSGR_CI_KEY is not set, so nothing was posted to the group.")
        print(text)
        return 0
    url = env.get("AGENTMSGR_URL") or DEFAULT_URL
    room = env.get("AGENTMSGR_ROOM") or DEFAULT_ROOM
    try:
        tool = post(url, key, room, text)
    except NotifyError as e:
        print(f"::error::Could not post to the Paperpilot group: {e}")
        print(text)
        return 1
    print(f"Posted to the Paperpilot group with {tool}:")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv, dict(os.environ)))
