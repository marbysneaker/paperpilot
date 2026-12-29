import json
import unittest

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

POST_TOOL = {"name": "send_message", "inputSchema": {"properties": {"room_id": {}, "text": {}}}}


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


class PickToolTest(unittest.TestCase):
    def test_maps_schema_fields(self):
        tools = [{"name": "reply", "inputSchema": {"properties": {"chat_id": {}, "message": {}}}}]
        self.assertEqual(ng.pick_tool(tools, "c_1", "hi"), ("reply", {"chat_id": "c_1", "message": "hi"}))

    def test_prefers_send_message(self):
        tools = [{"name": "reply", "inputSchema": {"properties": {"chat_id": {}, "text": {}}}}, POST_TOOL]
        self.assertEqual(ng.pick_tool(tools, "c_1", "hi")[0], "send_message")

    def test_no_usable_tool_lists_what_exists(self):
        tools = [{"name": "get_new_messages", "inputSchema": {"properties": {"since": {}}}}]
        with self.assertRaises(ng.NotifyError) as ctx:
            ng.pick_tool(tools, "c_1", "hi")
        self.assertIn("get_new_messages(since)", str(ctx.exception))


class MainTest(unittest.TestCase):
    def test_missing_key_warns_and_exits_zero(self):
        self.assertEqual(ng.main(["x", "failure"], dict(RUN_ENV)), 0)

    def test_bad_mode(self):
        self.assertEqual(ng.main(["x", "other"], {}), 2)

    def test_post_failure_exits_one_without_leaking_key(self):
        def boom(url, key, room, text):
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
