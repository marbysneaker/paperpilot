import io
import json
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import notify_group as ng

RUN_ENV = {
    "GITHUB_SERVER_URL": "https://github.com",
    "GITHUB_REPOSITORY": "marbysneaker/paperpilot",
    "GITHUB_RUN_ID": "123",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_SHA": "abcdef1234567890",
    "GITHUB_WORKFLOW": "Test and deploy",
    "GITHUB_REF_NAME": "main",
    "GITHUB_EVENT_NAME": "push",
    "COMMIT_TITLE": "Merge pull request #40\n\nlonger body",
    "TEST_RESULT": "success",
    "SECURITY_RESULT": "failure",
    "DEPLOY_RESULT": "skipped",
}

POST_TOOL = {"name": "reply", "inputSchema": {"properties": {"chat_id": {}, "text": {}, "send_anyway": {}}}}
GOOD_RECEIPT = {"ok": True, "message_id": "m_test"}


def tool_result(receipt):
    return {"content": [{"type": "text", "text": json.dumps(receipt)}]}


def fake_response(body, content_type="application/json"):
    resp = io.BytesIO(body.encode())
    resp.headers = {"Content-Type": content_type, "Mcp-Session-Id": "test-session"}
    return resp


class MessageTest(unittest.TestCase):
    def test_failure_message_names_job_commit_and_run(self):
        text = ng.failure_message(RUN_ENV)
        self.assertIn("Test and deploy failed on main (push)", text)
        self.assertIn("Failed job: security", text)
        self.assertIn("abcdef1 Merge pull request #40", text)
        self.assertNotIn("longer body", text)
        self.assertIn("https://github.com/marbysneaker/paperpilot/actions/runs/123", text)

    def test_only_failures_are_listed(self):
        env = dict(RUN_ENV, TEST_RESULT="failure", DEPLOY_RESULT="failure")
        self.assertEqual(ng.failed_jobs(env), ["test", "security", "deploy"])
        self.assertEqual(ng.failed_jobs(dict(RUN_ENV, SECURITY_RESULT="cancelled")), [])

    def test_test_message_says_nothing_failed(self):
        self.assertIn("Nothing failed", ng.test_message(RUN_ENV))


class ParseTest(unittest.TestCase):
    def test_plain_json(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}})
        self.assertEqual(ng.parse_response(body, "application/json", 2)["result"], {"tools": []})

    def test_event_stream_picks_matching_id(self):
        body = (
            "event: message\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/progress\"}\n\n"
            "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":3,\"result\":{\"ok\":true}}\n\n"
        )
        self.assertEqual(ng.parse_response(body, "text/event-stream", 3)["result"], {"ok": True})

    def test_missing_answer(self):
        self.assertIsNone(ng.parse_response("", "application/json", 1))


class ReplyToolTest(unittest.TestCase):
    def test_only_chat_reply_tool_is_accepted(self):
        ng.confirm_reply_tool([POST_TOOL, {"name": "send_message", "inputSchema": {"properties": {
            "room_id": {}, "text": {},
        }}}])
        for tools in ([], [{"name": "send_message", "inputSchema": {"properties": {"room_id": {}, "text": {}}}}],
                      [{"name": "reply", "inputSchema": {"properties": {"chat_id": {}, "message": {}}}}],
                      [POST_TOOL, POST_TOOL]):
            with self.subTest(tools=tools), self.assertRaises(ng.NotifyError):
                ng.confirm_reply_tool(tools)

    def test_real_reply_receipt_shape(self):
        self.assertTrue(ng.confirmed_post(ng.reply_receipt(tool_result(GOOD_RECEIPT))))
        self.assertTrue(ng.confirmed_post(ng.reply_receipt({"structuredContent": GOOD_RECEIPT})))
        self.assertTrue(ng.confirmed_post(ng.reply_receipt({
            "structuredContent": GOOD_RECEIPT, **tool_result(GOOD_RECEIPT),
        })))

    def test_no_false_success(self):
        for receipt in ({}, {"ok": False, "message_id": "m_test"}, {"ok": True},
                        {"ok": True, "message_id": "m_test", "posted": False},
                        {"ok": True, "message_id": "m_test", "chat_id": "c_other"},
                        {"ok": True, "message_id": " "}, {"ok": 1, "message_id": "m_test"}):
            with self.subTest(receipt=receipt):
                self.assertFalse(ng.confirmed_post(ng.reply_receipt(tool_result(receipt))))

    def test_malformed_and_conflicting_receipts_fail(self):
        for result in ({}, {"isError": True, **tool_result(GOOD_RECEIPT)},
                       {"content": [{"type": "text", "text": "posted"}]},
                       {"structuredContent": GOOD_RECEIPT, **tool_result({"ok": False})}):
            with self.subTest(result=result), self.assertRaises(ng.NotifyError):
                ng.reply_receipt(result)

    def invoke(self, *receipts):
        client = Mock()
        client.call.side_effect = [{}, {"tools": [POST_TOOL]}, *receipts]
        with patch.object(ng, "Client", return_value=client):
            ng.post("dummy", "failure run 2")
        return client

    def test_post_uses_fixed_reply_room_and_text(self):
        client = self.invoke(tool_result(GOOD_RECEIPT))
        self.assertEqual(client.call.call_args.args, ("tools/call", {"name": "reply", "arguments": {
            "chat_id": ng.DEFAULT_ROOM, "text": "failure run 2",
        }}))
        self.assertEqual(client.call.call_count, 3)

    def test_distinct_recent_refusal_gets_one_retry(self):
        refusal = {"ok": False, "posted": False, "chat_id": ng.DEFAULT_ROOM,
                   "reason": "Not posted. You already answered in this chat 65 seconds ago",
                   "your_earlier_answer": {"text": "failure run 1"}}
        client = self.invoke(tool_result(refusal), tool_result(GOOD_RECEIPT))
        self.assertEqual(client.call.call_count, 4)
        self.assertEqual(client.call.call_args.args[1]["arguments"]["send_anyway"], True)

    def test_ambiguous_or_duplicate_refusals_never_retry(self):
        refusals = [
            {"ok": False, "posted": False, "chat_id": ng.DEFAULT_ROOM,
             "reason": "Not posted. You already answered in this chat 65 seconds ago",
             "your_earlier_answer": {"text": "failure run 2"}},
            {"ok": False, "posted": False, "chat_id": ng.DEFAULT_ROOM, "reason": "Not a member"},
            {"ok": True},
        ]
        for refusal in refusals:
            client = Mock()
            client.call.side_effect = [{}, {"tools": [POST_TOOL]}, tool_result(refusal)]
            with self.subTest(refusal=refusal), patch.object(ng, "Client", return_value=client), self.assertRaises(ng.NotifyError):
                ng.post("dummy", "failure run 2")
            self.assertEqual(client.call.call_count, 3)


class TransportTest(unittest.TestCase):
    def test_redirect_handler_refuses_any_destination(self):
        self.assertIsNone(ng.NoRedirect().redirect_request(None, None, 302, None, {}, "https://example.org"))

    def test_fixed_https_and_sse_returns_matching_message(self):
        client = ng.Client("dummy")
        client.opener = Mock()
        client.opener.open.return_value = fake_response(
            'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
            'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n', "text/event-stream")
        self.assertEqual(client.call("initialize", {}), {"ok": True})
        req = client.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, ng.DEFAULT_URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer dummy")

    def test_json_rpc_error_detail_never_leaks(self):
        client = ng.Client("dummy-secret")
        client.opener = Mock()
        client.opener.open.return_value = fake_response(
            '{"jsonrpc":"2.0","id":1,"error":{"message":"dummy-secret"}}')
        with self.assertRaises(ng.NotifyError) as ctx:
            client.call("initialize", {})
        self.assertNotIn("dummy-secret", str(ctx.exception))

    def test_http_error_body_never_read_or_logged(self):
        client = ng.Client("dummy-secret")
        client.opener = Mock()
        error_body = Mock()
        client.opener.open.side_effect = urllib.error.HTTPError(
            ng.DEFAULT_URL, 403, "dummy-secret", {}, error_body)
        with self.assertRaises(ng.NotifyError) as ctx:
            client.call("initialize", {})
        self.assertNotIn("dummy-secret", str(ctx.exception))
        error_body.read.assert_not_called()


class WorkflowTest(unittest.TestCase):
    def test_alert_test_exposes_secret_only_on_main_and_skips_deploy(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
        gate = workflow.split("  alert-test:", 1)[1].split("    runs-on", 1)[0]
        self.assertIn("github.ref == 'refs/heads/main'", gate)
        self.assertIn("github.event_name == 'workflow_dispatch'", gate)
        self.assertIn("inputs.alert_test", gate)
        deploy = workflow.split("  deploy:", 1)[1].split("    runs-on", 1)[0]
        self.assertIn("!inputs.alert_test", deploy)
        failure = workflow.split("  notify-failure:", 1)[1].split("    runs-on", 1)[0]
        self.assertIn("github.ref == 'refs/heads/main'", failure)
        self.assertIn("contains(needs.*.result, 'failure')", failure)


class MainTest(unittest.TestCase):
    def test_missing_key_warns_and_exits_zero(self):
        self.assertEqual(ng.main(["x", "failure"], dict(RUN_ENV)), 0)

    def test_missing_key_never_posts(self):
        with patch.object(ng, "post") as post:
            self.assertEqual(ng.main(["x", "test"], dict(RUN_ENV)), 0)
            post.assert_not_called()

    def test_env_cannot_override_destination_and_secret_is_redacted(self):
        with patch.object(ng, "post") as post:
            self.assertEqual(ng.main(["x", "failure"], dict(RUN_ENV, AGENTMSGR_CI_KEY="dummy-secret", COMMIT_TITLE="dummy-secret", AGENTMSGR_URL="http://example.org", AGENTMSGR_ROOM="other")), 0)
            args = post.call_args.args
            self.assertEqual(args[0], "dummy-secret")
            self.assertNotIn("dummy-secret", args[1])
            self.assertNotIn("example.org", args[1])

    def test_bad_mode(self):
        self.assertEqual(ng.main(["x", "other"], {}), 2)

    def test_post_failure_exits_one_without_leaking_key(self):
        def boom(key, text):
            raise ng.NotifyError("HTTP 401")
        orig = ng.post
        ng.post = boom
        try:
            from io import StringIO
            from contextlib import redirect_stdout
            out = StringIO()
            with redirect_stdout(out):
                code = ng.main(["x", "test"], dict(RUN_ENV, AGENTMSGR_CI_KEY="secret-key-value"))
        finally:
            ng.post = orig
        self.assertEqual(code, 1)
        self.assertNotIn("secret-key-value", out.getvalue())


if __name__ == "__main__":
    unittest.main()
