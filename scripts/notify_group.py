#!/usr/bin/env python3
"""Post a pipeline message to the Paperpilot group chat in AgentMsgr.

Usage (from GitHub Actions; see the notify jobs in .github/workflows/deploy.yml):
  python3 scripts/notify_group.py failure   # a run on main failed: say which jobs, link the run
  python3 scripts/notify_group.py test      # a labelled test message, nothing failed

It signs in to AgentMsgr's agent MCP server as the "PaperPilot CI" agent, with
that agent's own key from the AGENTMSGR_CI_KEY secret (a Bearer token). The key
is never printed. The script uses only the chat reply tool, verifies the posting receipt, and
fails closed if the result is ambiguous. Standard library only.

Environment:
  AGENTMSGR_CI_KEY  the CI agent's key (required to post; if empty, the script
                    prints a warning and exits 0, so a missing key never hides
                    the real failure behind a second one)
  The destination and HTTPS endpoint are fixed below, not environment overrides.
  Failure mode reads GITHUB_* run details and TEST_RESULT, SECURITY_RESULT,
  DEPLOY_RESULT (the needs.<job>.result values) and COMMIT_TITLE.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_URL = "https://app.agentmsgr.com/mcp"
DEFAULT_ROOM = "c_43a1fd7228744c89"  # the Paperpilot group
PROTOCOL_VERSION = "2025-06-18"

POST_TOOL = "reply"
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


def confirm_reply_tool(tools: object) -> None:
    """Fail closed if the known AgentMsgr chat API isn't advertised."""
    if not isinstance(tools, list):
        raise NotifyError("AgentMsgr tool list is invalid")
    matches = [t for t in tools if isinstance(t, dict) and t.get("name") == POST_TOOL]
    if len(matches) != 1:
        raise NotifyError("AgentMsgr reply tool is unavailable")
    schema = matches[0].get("inputSchema")
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict) or not {"chat_id", "text"} <= props.keys():
        raise NotifyError("AgentMsgr reply schema is incompatible")


def reply_receipt(result: object) -> dict:
    """Require an unambiguous application-level receipt, never just MCP success."""
    if not isinstance(result, dict) or result.get("isError"):
        raise NotifyError("AgentMsgr refused the reply tool call")
    values = []
    structured = result.get("structuredContent")
    if structured is not None:
        if not isinstance(structured, dict):
            raise NotifyError("AgentMsgr reply receipt is invalid")
        values.append(structured)
    content = result.get("content", [])
    if not isinstance(content, list):
        raise NotifyError("AgentMsgr reply receipt is invalid")
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "text":
            raise NotifyError("AgentMsgr reply receipt is invalid")
        try:
            receipt = json.loads(item.get("text", ""))
        except (TypeError, ValueError):
            raise NotifyError("AgentMsgr reply receipt is not JSON") from None
        if not isinstance(receipt, dict):
            raise NotifyError("AgentMsgr reply receipt is invalid")
        values.append(receipt)
    if not values or any(value != values[0] for value in values[1:]):
        raise NotifyError("AgentMsgr reply receipt is missing or ambiguous")
    return values[0]


def confirmed_post(receipt: dict) -> bool:
    message_id = receipt.get("message_id")
    return (receipt.get("ok") is True and receipt.get("posted", True) is True
            and isinstance(message_id, str) and bool(message_id.strip())
            and receipt.get("chat_id", DEFAULT_ROOM) == DEFAULT_ROOM)


def is_distinct_recent_reply(refusal: dict, text: str) -> bool:
    """Only retry an explicit, unposted recent-answer refusal for a new message."""
    reason = refusal.get("reason")
    earlier = refusal.get("your_earlier_answer")
    earlier_text = earlier.get("text") if isinstance(earlier, dict) else None
    return (refusal.get("ok") is False and refusal.get("posted") is False
            and refusal.get("chat_id") == DEFAULT_ROOM
            and isinstance(reason, str) and reason.startswith("Not posted. You already answered")
            and isinstance(earlier_text, str) and bool(earlier_text.strip()) and earlier_text != text)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never send the bearer token to a redirected destination."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, key: str):
        self.key = key
        self.opener = urllib.request.build_opener(NoRedirect())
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
        req = urllib.request.Request(DEFAULT_URL, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with self.opener.open(req, timeout=30) as resp:  # nosec B310: fixed HTTPS endpoint, redirects refused
                self.session = resp.headers.get("Mcp-Session-Id") or self.session
                if not expect_reply:
                    return None
                ctype = resp.headers.get("Content-Type", "")
                # SSE may stay open. Stop once the matching JSON-RPC response arrives.
                if "text/event-stream" in ctype:
                    parts, size = [], 0
                    while True:
                        line = resp.readline(65537)
                        if not line:
                            break
                        size += len(line)
                        if len(line) > 65536 or size > 1048576:
                            raise NotifyError("AgentMsgr response exceeded the size limit")
                        parts.append(line.decode("utf-8", "replace"))
                        if not line.strip():
                            if parse_response("".join(parts), ctype, payload.get("id")) is not None:
                                break
                            parts.clear()
                    body = "".join(parts)
                else:
                    raw = resp.read(1048577)
                    if len(raw) > 1048576:
                        raise NotifyError("AgentMsgr response exceeded the size limit")
                    body = raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            hint = " (check AGENTMSGR_CI_KEY)" if e.code in (401, 403) else ""
            raise NotifyError(f"AgentMsgr HTTP {e.code}{hint}") from None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            raise NotifyError("Could not complete the AgentMsgr HTTPS request") from None
        if not expect_reply:
            return None
        msg = parse_response(body, ctype, payload.get("id"))
        if msg is None:
            raise NotifyError(f"no answer to {payload.get('method')} in AgentMsgr's response")
        if "error" in msg:
            raise NotifyError("AgentMsgr returned a JSON-RPC error")
        result = msg.get("result")
        if not isinstance(result, dict):
            raise NotifyError("AgentMsgr returned an invalid JSON-RPC result")
        return result

    def call(self, method: str, params: dict) -> dict:
        payload = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        self.next_id += 1
        return self._post(payload, expect_reply=True) or {}

    def notify(self, method: str) -> None:
        self._post({"jsonrpc": "2.0", "method": method}, expect_reply=False)


def post(key: str, text: str) -> None:
    client = Client(key)
    client.call("initialize", {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "paperpilot-ci", "version": "1"},
    })
    client.notify("notifications/initialized")
    confirm_reply_tool(client.call("tools/list", {}).get("tools"))
    args = {"chat_id": DEFAULT_ROOM, "text": text}
    receipt = reply_receipt(client.call("tools/call", {"name": POST_TOOL, "arguments": args}))
    if confirmed_post(receipt):
        return
    if is_distinct_recent_reply(receipt, text):
        # The remote service explicitly says the first call did NOT post.
        # A different failure may legitimately follow another alert closely.
        receipt = reply_receipt(client.call("tools/call", {
            "name": POST_TOOL, "arguments": {**args, "send_anyway": True},
        }))
        if confirmed_post(receipt):
            return
    raise NotifyError("AgentMsgr did not confirm posting to the Paperpilot group")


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
    try:
        text = text.replace(key, "[redacted]")
        post(key, text)
    except NotifyError as e:
        print(f"::error::Could not post to the Paperpilot group: {e}")
        print(text)
        return 1
    print("Posted to the Paperpilot group:")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv, dict(os.environ)))
