#!/usr/bin/env python3
"""Verify the hosted smoke check without a key or a network request."""
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import anthropic_live
from indiecode.state import STATE


KEY = "test-key-do-not-print"
MODEL = "claude-test"


class HostedCheckTests(unittest.TestCase):
    def setUp(self):
        https = patch.object(anthropic_live.http.client, "HTTPSConnection", autospec=True)
        self.https = https.start()
        self.addCleanup(https.stop)
        self.connection = self.https.return_value
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        for scope in (redirect_stdout(self.stdout), redirect_stderr(self.stderr),
                      patch.dict(os.environ, {"ANTHROPIC_API_KEY": KEY}, clear=True)):
            scope.__enter__()
            self.addCleanup(scope.__exit__, None, None, None)

    def respond(self, status, data):
        response = io.BytesIO(json.dumps(data).encode())
        response.status = status
        self.connection.getresponse.return_value = response
        return response

    def test_uses_native_adapter_with_one_small_request_and_local_usage(self):
        response = self.respond(200, {"content": [{"type": "text", "text": "OK"}],
                                      "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 12, "output_tokens": 4}})
        global_state = vars(STATE).copy()
        global_usage = STATE.GLOBAL_USAGE.snapshot()
        with patch.dict(os.environ, {"INDIECODE_BASE_URL": "http://localhost:1",
                                     "ANTHROPIC_BASE_URL": "http://localhost:2",
                                     "https_proxy": "http://localhost:3"}):
            self.assertEqual(anthropic_live.main(["--model", MODEL]), 0)

        self.https.assert_called_once_with("api.anthropic.com", timeout=30)
        self.connection.request.assert_called_once()
        args, kwargs = self.connection.request.call_args
        self.assertEqual(args, ("POST", "/v1/messages"))
        self.assertEqual(kwargs["headers"], {"Content-Type": "application/json", "x-api-key": KEY,
                                             "anthropic-version": "2023-06-01"})
        self.assertEqual(json.loads(kwargs["body"]), {
            "model": MODEL, "max_tokens": 32, "stream": False, "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Reply with OK."}]}],
        })
        self.assertTrue(response.closed)
        self.connection.close.assert_called_once_with()
        self.assertIn("12 input tokens and 4 output tokens", self.stdout.getvalue())
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual(vars(STATE), global_state)
        self.assertEqual(STATE.GLOBAL_USAGE.snapshot(), global_usage)

    def test_requires_explicit_model_and_environment_key(self):
        for argv in ([], ["--model", " "]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as failure:
                anthropic_live.main(argv)
            self.assertEqual(failure.exception.code, 2)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as failure:
            anthropic_live.main(["--model", MODEL])
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("set ANTHROPIC_API_KEY", self.stderr.getvalue())
        self.https.assert_not_called()

    def test_redirect_is_an_error_and_never_sends_another_request(self):
        response = self.respond(307, {"error": KEY})
        response.headers = {"Location": "https://other.example/v1/messages"}
        self.assertEqual(anthropic_live.main(["--model", MODEL]), 1)
        self.https.assert_called_once()
        self.connection.request.assert_called_once()
        self.assertTrue(response.closed)
        self.assertIn("HTTP 307", self.stderr.getvalue())
        self.assertNotIn(KEY, self.stdout.getvalue() + self.stderr.getvalue())

    def test_transport_errors_do_not_print_exception_details_or_retry(self):
        self.connection.getresponse.side_effect = OSError(KEY)
        self.assertEqual(anthropic_live.main(["--model", MODEL]), 1)
        self.assertIn("HTTPS request", self.stderr.getvalue())
        self.assertNotIn(KEY, self.stdout.getvalue() + self.stderr.getvalue())
        self.connection.request.assert_called_once()
        self.connection.close.assert_called_once_with()

    def test_requires_valid_usage_and_does_not_print_the_reply(self):
        self.respond(200, {"content": [{"type": "text", "text": KEY}], "stop_reason": "end_turn"})
        self.assertEqual(anthropic_live.main(["--model", MODEL]), 1)
        self.assertIn("missing token usage", self.stderr.getvalue())
        self.assertNotIn(KEY, self.stdout.getvalue() + self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
