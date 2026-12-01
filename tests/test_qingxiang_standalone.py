"""Offline protocol and disclosure tests; runnable with the standard library alone."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import qingxiang_checkin as app


FAKE_TOKEN = "TEST-ONLY-ACCESS-TOKEN-NOT-A-CREDENTIAL"
FAKE_PASSWORD = "TEST-ONLY-PRIVATE-PASSWORD"
FAKE_EMAIL = "private-person@example.invalid"
FAKE_WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST-ONLY-WEBHOOK-1234567890"


class FakeClient:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []
        self.token = ""

    def request(self, method, path, body=None):
        self.calls.append((method, path, body, self.token))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


def status(checked=False, **extra):
    return {"enabled": True, "checked_in_today": checked, **extra}


def login():
    return {"access_token": FAKE_TOKEN, "refresh_token": "TEST-ONLY-REFRESH-TOKEN"}


class ProtocolTests(unittest.TestCase):
    def execute(self, replies):
        client = FakeClient(replies)
        result = app.check_in(client, FAKE_EMAIL, FAKE_PASSWORD)
        self.assertEqual(client.token, "")
        return client, result

    def test_success_requires_status_readback(self):
        client, result = self.execute([
            login(), status(), {"reward_amount": "1.23"}, status(True, balance="8.9"),
        ])
        self.assertTrue(result.ok)
        self.assertEqual(result.reward, Decimal("1.23"))
        self.assertEqual([c[:2] for c in client.calls], [
            ("POST", app.LOGIN_PATH), ("GET", app.STATUS_PATH),
            ("POST", app.CHECKIN_PATH), ("GET", app.STATUS_PATH),
        ])
        self.assertIsNone(client.calls[2][2])

    def test_already_checked_in_never_posts_again(self):
        client, result = self.execute([login(), status(True, today_reward="0.5")])
        self.assertEqual(result.status, "already_done")
        self.assertEqual(len(client.calls), 2)

    def test_success_response_without_signed_status_is_failure(self):
        _, result = self.execute([login(), status(), {"reward_amount": 9}, status()])
        self.assertFalse(result.ok)

    def test_ambiguous_post_is_not_retried(self):
        for after, expected in [(status(True), True), (status(), False)]:
            with self.subTest(after=after):
                client, result = self.execute([login(), status(), app.RequestError("网络请求失败"), after])
                self.assertEqual(result.ok, expected)
                self.assertEqual(sum(path == app.CHECKIN_PATH for _, path, _, _ in client.calls), 1)

    def test_duplicate_receipt_still_needs_readback(self):
        _, result = self.execute([login(), status(), {"already_checked_in": True}, status(True)])
        self.assertEqual(result.status, "already_done")

    def test_disabled_or_captcha_blocks_submission(self):
        for before in [status(enabled=False), status(turnstile_required=True)]:
            client, result = self.execute([login(), before])
            self.assertFalse(result.ok)
            self.assertEqual(len(client.calls), 2)

    def test_missing_or_string_status_is_not_treated_as_boolean(self):
        for before in [{}, status(checked="false"), status(turnstile_required="false")]:
            client = FakeClient([login(), before])
            with self.assertRaises(app.RequestError):
                app.check_in(client, FAKE_EMAIL, FAKE_PASSWORD)
            self.assertEqual(len(client.calls), 2)
            self.assertEqual(client.token, "")

    def test_two_factor_login_is_not_bypassed(self):
        client = FakeClient([{"requires_2fa": True, "access_token": FAKE_TOKEN}])
        with self.assertRaisesRegex(app.SafeError, "二次验证"):
            app.check_in(client, FAKE_EMAIL, FAKE_PASSWORD)
        self.assertEqual(len(client.calls), 1)

    def test_missing_or_header_injection_token_rejected(self):
        for token in [None, "", "fake\r\nInjected: value", "令牌"]:
            with self.subTest(token=token), self.assertRaises(app.SafeError):
                app.check_in(FakeClient([{"access_token": token}]), FAKE_EMAIL, FAKE_PASSWORD)

    def test_only_known_site_endpoints_can_receive_credentials(self):
        client = app.SiteClient()
        client.token = FAKE_TOKEN
        with patch.object(app, "request_json") as request:
            for path in ["https://other.invalid", "/api/v1/admin/users", "//other.invalid/check-in"]:
                with self.assertRaises(app.SafeError):
                    client.request("POST", path)
            request.assert_not_called()

    def test_site_rejects_nonzero_or_missing_application_code(self):
        for payload in [{"code": 1, "data": {}}, {"data": {}}, {"code": False, "data": {}}]:
            with patch.object(app, "request_json", return_value=payload), self.assertRaises(app.RequestError):
                app.SiteClient().request("POST", app.LOGIN_PATH, {})

    def test_post_transport_failures_are_never_replayed(self):
        with patch.object(app, "request_json", side_effect=app.RequestError("网络失败")) as request:
            with self.assertRaises(app.RequestError):
                app.SiteClient().request("POST", app.CHECKIN_PATH)
            self.assertEqual(request.call_count, 1)

    def test_safe_numeric_projection_rejects_untrusted_text(self):
        for value in [FAKE_TOKEN, "NaN", "Infinity", "1e9999999", True, -1, {}, "9" * 100]:
            self.assertIsNone(app.amount(value))
        self.assertEqual(app.amount("0.0001"), Decimal("0.0001"))


class NotificationTests(unittest.TestCase):
    def test_webhook_is_limited_to_official_https_robot_endpoint(self):
        self.assertEqual(app.validate_webhook(FAKE_WEBHOOK), FAKE_WEBHOOK)
        invalid = [
            FAKE_WEBHOOK.replace("https:", "http:"),
            FAKE_WEBHOOK.replace("qyapi.weixin.qq.com", "qyapi.weixin.qq.com.evil.invalid"),
            FAKE_WEBHOOK.replace("qyapi.weixin.qq.com", "user@qyapi.weixin.qq.com"),
            FAKE_WEBHOOK.replace("qyapi.weixin.qq.com", "qyapi.weixin.qq.com:8443"),
            FAKE_WEBHOOK + "&key=another-key", FAKE_WEBHOOK + "#fragment", "", "https://evil.invalid",
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(app.SafeError):
                app.validate_webhook(value)

    def test_wecom_requires_application_acknowledgement(self):
        for payload in [{"errcode": 40058}, {}, {"errcode": False}]:
            with patch.object(app, "request_json", return_value=payload), self.assertRaises(app.SafeError):
                app.send_wecom(FAKE_WEBHOOK, "safe status")

    def test_notification_has_no_site_authentication(self):
        with patch.object(app, "request_json", return_value={"errcode": 0}) as request:
            app.send_wecom(FAKE_WEBHOOK, "safe status")
            args, kwargs = request.call_args
            self.assertEqual(args[1], FAKE_WEBHOOK)
            self.assertNotIn("headers", kwargs)
            self.assertEqual(kwargs["body"], {"msgtype": "text", "text": {"content": "safe status"}})

    def test_main_outputs_and_notification_exclude_credentials(self):
        client = FakeClient([
            login(), status(), {"reward_amount": "0.12", "debug": FAKE_PASSWORD},
            status(True, balance="3", email=FAKE_EMAIL, access_token=FAKE_TOKEN),
        ])
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary.md"
            env = {"QINGXIANG_EMAIL": FAKE_EMAIL, "QINGXIANG_PASSWORD": FAKE_PASSWORD,
                   "WECOM_WEBHOOK_URL": FAKE_WEBHOOK, "GITHUB_STEP_SUMMARY": str(summary),
                   "GITHUB_REPOSITORY": "example/checkin", "GITHUB_RUN_ID": "123"}
            with patch.object(app, "SiteClient", return_value=client), patch.object(app, "send_wecom") as send:
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    code = app.main(env)
            self.assertEqual(code, 0)
            texts = [output.getvalue(), summary.read_text(), send.call_args.args[1]]
            for text in texts:
                for private in [FAKE_EMAIL, FAKE_PASSWORD, FAKE_TOKEN, FAKE_WEBHOOK, "TEST-ONLY-REFRESH-TOKEN"]:
                    self.assertNotIn(private, text)
            for public_text in texts[:2]:
                for private_amount in ("今日奖励", "账户余额", "$0.12", "$3"):
                    self.assertNotIn(private_amount, public_text)
                self.assertIn("签到成功", public_text)
            self.assertIn("今日奖励：$0.12", texts[2])
            self.assertIn("账户余额：$3", texts[2])
            self.assertIn("https://github.com/example/checkin/actions/runs/123", texts[0])

    def test_notification_failure_fails_job_without_repeating_checkin(self):
        env = {"QINGXIANG_EMAIL": FAKE_EMAIL, "QINGXIANG_PASSWORD": FAKE_PASSWORD,
               "WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
        result = app.Result("success", "签到成功", Decimal("0.12"), Decimal("987.65"))
        with patch.object(app, "check_in", return_value=result) as check:
            with patch.object(app, "send_wecom", side_effect=RuntimeError(FAKE_WEBHOOK + " $987.65")):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(app.main(env), 1)
            check.assert_called_once()
        self.assertNotIn(FAKE_WEBHOOK, output.getvalue())
        for private_amount in ("今日奖励", "账户余额", "$0.12", "$987.65"):
            self.assertNotIn(private_amount, output.getvalue())

    def test_missing_credentials_notify_without_logging_in(self):
        with patch.object(app, "SiteClient") as client, patch.object(app, "send_wecom") as send:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.main({"WECOM_WEBHOOK_URL": FAKE_WEBHOOK}), 1)
            client.assert_not_called()
            send.assert_called_once()

    def test_unexpected_exception_cannot_disclose_secrets(self):
        env = {"QINGXIANG_EMAIL": FAKE_EMAIL, "QINGXIANG_PASSWORD": FAKE_PASSWORD,
               "WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
        with patch.object(app, "check_in", side_effect=RuntimeError(FAKE_PASSWORD)), patch.object(app, "send_wecom") as send:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(app.main(env), 1)
        self.assertNotIn(FAKE_PASSWORD, output.getvalue() + send.call_args.args[1])


class TransportTests(unittest.TestCase):
    def test_end_to_end_login_submit_and_readback_over_local_http(self):
        requests = []
        signed = [False]

        class Handler(BaseHTTPRequestHandler):
            def reply(self, data):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"code": 0, "data": data}).encode())

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                requests.append((self.path, self.headers.get("Authorization"), raw))
                if self.path == app.LOGIN_PATH:
                    self.reply(login())
                else:
                    signed[0] = True
                    self.reply({"reward_amount": "0.7"})

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization"), b""))
                self.reply(status(signed[0], today_reward="0.7"))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with patch.object(app, "BASE_URL", f"http://127.0.0.1:{server.server_port}"):
                result = app.check_in(app.SiteClient(), FAKE_EMAIL, FAKE_PASSWORD)
            self.assertTrue(result.ok)
            self.assertEqual(result.reward, Decimal("0.7"))
            self.assertIsNone(requests[0][1])
            self.assertEqual(json.loads(requests[0][2]), {"email": FAKE_EMAIL, "password": FAKE_PASSWORD})
            self.assertEqual([r[1] for r in requests[1:]], ["Bearer " + FAKE_TOKEN] * 3)
            self.assertEqual(requests[2][2], b"")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_redirect_receiver_never_gets_token_or_webhook(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.path)
                if self.path == "/first":
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{self.server.server_port}/capture")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{}')

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with self.assertRaises(app.RequestError):
                app.request_json(app.new_opener(), f"http://127.0.0.1:{server.server_port}/first",
                                 headers={"Authorization": "Bearer " + FAKE_TOKEN})
            self.assertEqual(received, ["/first"])
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_raw_invalid_response_never_appears_in_error(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = ("<html>" + FAKE_PASSWORD).encode()
        opener = Mock()
        opener.open.return_value = response
        with self.assertRaises(app.RequestError) as caught:
            app.request_json(opener, app.BASE_URL)
        self.assertNotIn(FAKE_PASSWORD, str(caught.exception))

    def test_large_response_is_bounded(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b"x" * (app.MAX_RESPONSE_BYTES + 1)
        opener = Mock()
        opener.open.return_value = response
        with self.assertRaises(app.RequestError):
            app.request_json(opener, app.BASE_URL)
        response.read.assert_called_once_with(app.MAX_RESPONSE_BYTES + 1)


if __name__ == "__main__":
    unittest.main()
