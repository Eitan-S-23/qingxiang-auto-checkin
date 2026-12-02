"""Offline protocol and disclosure tests; runnable with the standard library alone."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from dataclasses import replace
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import qingxiang_checkin as app


FAKE_TOKEN = "TEST-ONLY-ACCESS-TOKEN-NOT-A-CREDENTIAL"
FAKE_PASSWORD = "TEST-ONLY-PRIVATE-PASSWORD"
FAKE_EMAIL = "private-person@example.invalid"
FAKE_WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST-ONLY-WEBHOOK-1234567890"


class FakeClient:
    def __init__(self, replies, site=app.QINGXIANG):
        self.replies = iter(replies)
        self.calls = []
        self.site = site
        self.token = ""
        self.account = ""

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


def chatflows_status(can_checkin=True, **extra):
    return {"can_checkin": can_checkin, "period_key": "2026-12-02", "balance": 100, **extra}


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
            ("POST", app.LOGIN_PATH), ("GET", app.QINGXIANG.status_path),
            ("POST", app.QINGXIANG.checkin_path), ("GET", app.QINGXIANG.status_path),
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
                self.assertEqual(sum(path == app.QINGXIANG.checkin_path for _, path, _, _ in client.calls), 1)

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
        for site, other in [(app.QINGXIANG, app.CHATFLOWS), (app.CHATFLOWS, app.QINGXIANG)]:
            client = app.SiteClient(site)
            client.token = FAKE_TOKEN
            with self.subTest(site=site.key), patch.object(app, "request_json") as request:
                for path in ["https://other.invalid", "/api/v1/admin/users", "//other.invalid/check-in",
                             other.base_url + other.checkin_path, other.checkin_path]:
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
                app.SiteClient().request("POST", app.QINGXIANG.checkin_path)
            self.assertEqual(request.call_count, 1)

    def test_safe_numeric_projection_rejects_untrusted_text(self):
        for value in [FAKE_TOKEN, "NaN", "Infinity", "1e9999999", True, -1, {}, "9" * 100]:
            self.assertIsNone(app.amount(value))
        self.assertEqual(app.amount("0.0001"), Decimal("0.0001"))


class ChatflowsProtocolTests(unittest.TestCase):
    def execute(self, replies):
        client = FakeClient(replies, app.CHATFLOWS)
        result = app.check_in(client, FAKE_EMAIL, FAKE_PASSWORD)
        self.assertEqual(client.token, "")
        return client, result

    def test_success_uses_chatflows_routes_amount_and_status_readback(self):
        client, result = self.execute([
            login(), chatflows_status(), {"amount": 50}, chatflows_status(False, balance=150),
        ])
        self.assertEqual(result.status, "success")
        self.assertEqual(result.reward, Decimal(50))
        self.assertEqual(result.balance, Decimal(150))
        self.assertEqual([c[:2] for c in client.calls], [
            ("POST", "/api/v1/auth/login"), ("GET", "/api/checkin/status"),
            ("POST", "/api/checkin"), ("GET", "/api/checkin/status"),
        ])
        self.assertEqual(client.calls[0][2], {"email": FAKE_EMAIL, "password": FAKE_PASSWORD})
        self.assertIsNone(client.calls[2][2])

    def test_already_completed_period_never_submits_again(self):
        client, result = self.execute([login(), chatflows_status(False)])
        self.assertEqual(result.status, "already_done")
        self.assertEqual(result.balance, Decimal(100))
        self.assertIsNone(result.reward)
        self.assertEqual(len(client.calls), 2)

    def test_receipt_without_confirmed_readback_is_failure(self):
        _, result = self.execute([login(), chatflows_status(), {"amount": 50}, chatflows_status()])
        self.assertFalse(result.ok)

    def test_timeout_and_conflict_are_read_back_without_repeating_post(self):
        for error in ("网络请求失败", "接口请求失败（HTTP 409）"):
            for after, expected in [(chatflows_status(False), True), (chatflows_status(), False)]:
                with self.subTest(error=error, after=after):
                    client, result = self.execute([
                        login(), chatflows_status(), app.RequestError(error), after,
                    ])
                    self.assertEqual(result.ok, expected)
                    self.assertIsNone(result.reward)
                    self.assertEqual(sum(path == "/api/checkin" for _, path, _, _ in client.calls), 1)

    def test_period_change_during_submission_is_not_reported_as_success(self):
        _, result = self.execute([
            login(), chatflows_status(), {"amount": 50}, chatflows_status(False, period_key="2026-12-03"),
        ])
        self.assertFalse(result.ok)
        self.assertIn("周期已变化", result.message)

    def test_missing_or_ambiguous_status_never_triggers_a_submission(self):
        for before in [{}, chatflows_status("false"), chatflows_status(0), chatflows_status(None),
                       chatflows_status(period_key=""), chatflows_status(period_key=None)]:
            with self.subTest(before=before):
                client = FakeClient([login(), before], app.CHATFLOWS)
                with self.assertRaises(app.RequestError):
                    app.check_in(client, FAKE_EMAIL, FAKE_PASSWORD)
                self.assertEqual(len(client.calls), 2)
                self.assertEqual(client.token, "")

    def test_malformed_readback_clears_token_without_repeating_submission(self):
        client = FakeClient([login(), chatflows_status(), {"amount": 50}, {}], app.CHATFLOWS)
        with self.assertRaises(app.RequestError):
            app.check_in(client, FAKE_EMAIL, FAKE_PASSWORD)
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(client.token, "")

    def test_two_factor_login_is_not_bypassed(self):
        client = FakeClient([{"requires_2fa": True, "access_token": FAKE_TOKEN}], app.CHATFLOWS)
        with self.assertRaisesRegex(app.SafeError, "二次验证"):
            app.check_in(client, FAKE_EMAIL, FAKE_PASSWORD)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.token, "")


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

    def test_account_email_and_amounts_only_appear_in_private_notification(self):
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
                for private in [FAKE_PASSWORD, FAKE_TOKEN, FAKE_WEBHOOK, "TEST-ONLY-REFRESH-TOKEN"]:
                    self.assertNotIn(private, text)
            for public_text in texts[:2]:
                self.assertNotIn(FAKE_EMAIL, public_text)
                for private_amount in ("今日奖励", "账户余额", "$0.12", "$3"):
                    self.assertNotIn(private_amount, public_text)
                self.assertIn("签到成功", public_text)
            self.assertIn("今日奖励：$0.12", texts[2])
            self.assertIn("账户余额：$3", texts[2])
            self.assertIn("账户：" + FAKE_EMAIL, texts[2])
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

    def test_missing_credentials_skip_without_login_or_notification(self):
        with patch.object(app, "SiteClient") as client, patch.object(app, "send_wecom") as send:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.main({}), 0)
            client.assert_not_called()
            send.assert_not_called()

    def test_identity_prefers_email_then_username_and_sanitizes_newlines(self):
        cases = [
            ({"user": {"email": "server@example.invalid", "username": "server-user"}},
             FAKE_EMAIL, "server@example.invalid"),
            ({"user": {"username": "server-user"}}, FAKE_EMAIL, FAKE_EMAIL),
            ({"user": {"email": "", "username": "server-user"}}, "configured-user", "server-user"),
            ({"user": {"name": "Display\r\nName"}}, "configured-user", "Display Name"),
            ({"user": None}, "configured-user", "configured-user"),
        ]
        for payload, configured, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(app.account_label(payload, configured), expected)

    def test_username_is_not_lost_when_status_request_fails_after_login(self):
        username = "private-account-name"
        client = FakeClient([
            {**login(), "user": {"username": username}}, app.RequestError("网络请求失败"),
        ], app.CHATFLOWS)
        env = {"CHATFLOWS_EMAIL": "configured-user", "CHATFLOWS_PASSWORD": FAKE_PASSWORD,
               "WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
        with patch.object(app, "SiteClient", return_value=client), patch.object(app, "send_wecom") as send:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(app.main(env), 1)
        self.assertIn("账户：" + username, send.call_args.args[1])
        self.assertNotIn(username, output.getvalue())
        self.assertNotIn("configured-user", output.getvalue())

    def test_login_failure_notification_uses_configured_email(self):
        env = {"CHATFLOWS_EMAIL": FAKE_EMAIL, "CHATFLOWS_PASSWORD": FAKE_PASSWORD,
               "WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
        client = FakeClient([app.RequestError("接口拒绝访问（HTTP 401）")], app.CHATFLOWS)
        with patch.object(app, "SiteClient", return_value=client), patch.object(app, "send_wecom") as send:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(app.main(env), 1)
        self.assertIn("账户：" + FAKE_EMAIL, send.call_args.args[1])
        self.assertNotIn(FAKE_EMAIL, output.getvalue())

    def test_notification_distinguishes_chatflows_credits_from_qingxiang_dollars(self):
        results = [
            app.SiteResult(app.QINGXIANG, app.Result("success", "签到成功", Decimal("0.5"), Decimal("3")), FAKE_EMAIL),
            app.SiteResult(app.CHATFLOWS, app.Result("success", "签到成功", Decimal("50"), Decimal("150")), "user-name"),
        ]
        text = app.render(results, include_private=True)
        self.assertIn("今日奖励：$0.5", text)
        self.assertIn("本轮奖励：50 额度", text)
        self.assertIn("账户余额：150 额度", text)
        self.assertIn("账户：user-name", text)
        public = app.render(results)
        for private in (FAKE_EMAIL, "user-name", "$0.5", "50 额度", "150 额度"):
            self.assertNotIn(private, public)

    def test_unexpected_exception_cannot_disclose_secrets(self):
        env = {"QINGXIANG_EMAIL": FAKE_EMAIL, "QINGXIANG_PASSWORD": FAKE_PASSWORD,
               "WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
        with patch.object(app, "check_in", side_effect=RuntimeError(FAKE_PASSWORD)), patch.object(app, "send_wecom") as send:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(app.main(env), 1)
        self.assertNotIn(FAKE_PASSWORD, output.getvalue() + send.call_args.args[1])


class MultiSiteTests(unittest.TestCase):
    def test_every_combination_of_complete_and_incomplete_credentials(self):
        # Each site independently has no config, only email, only password, or both.
        for q_mask in range(4):
            for c_mask in range(4):
                env = {"WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
                expected = []
                for site, mask in [(app.QINGXIANG, q_mask), (app.CHATFLOWS, c_mask)]:
                    if mask & 1:
                        env[site.email_env] = FAKE_EMAIL
                    if mask & 2:
                        env[site.password_env] = FAKE_PASSWORD
                    if mask == 3:
                        expected.append(site)
                with self.subTest(qingxiang=q_mask, chatflows=c_mask):
                    with patch.object(app, "SiteClient", side_effect=lambda site: FakeClient([], site)) as clients:
                        with patch.object(app, "check_in", return_value=app.Result("success", "签到成功")) as check:
                            with patch.object(app, "send_wecom") as send, contextlib.redirect_stdout(io.StringIO()):
                                self.assertEqual(app.main(env), 0)
                    self.assertEqual([c.args[0] for c in clients.call_args_list], expected)
                    self.assertEqual([c.args[0].site for c in check.call_args_list], expected)
                    self.assertEqual(send.call_count, int(bool(expected)))
                    if expected:
                        text = send.call_args.args[1]
                        for site in app.SITES:
                            self.assertIn("站点：" + site.name, text)
                        self.assertEqual(text.count("已跳过"), 2 - len(expected))

    def test_blank_email_is_skipped_without_requiring_webhook(self):
        with patch.object(app, "SiteClient") as client, patch.object(app, "send_wecom") as send:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(app.main({"CHATFLOWS_EMAIL": "  ", "CHATFLOWS_PASSWORD": FAKE_PASSWORD}), 0)
        client.assert_not_called()
        send.assert_not_called()
        self.assertIn("已跳过", output.getvalue())

    def test_site_failure_does_not_stop_the_other_site_and_fails_final_result(self):
        env = {"WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
        for site in app.SITES:
            env[site.email_env], env[site.password_env] = FAKE_EMAIL, FAKE_PASSWORD
        success = app.Result("success", "签到成功")
        for failure in [app.RequestError("网络请求失败"), RuntimeError(FAKE_PASSWORD), app.Result("failed", "未确认签到")]:
            for outcomes in ([failure, success], [success, failure]):
                with self.subTest(outcomes=outcomes):
                    with patch.object(app, "SiteClient", side_effect=lambda site: FakeClient([], site)):
                        with patch.object(app, "check_in", side_effect=outcomes) as check:
                            with patch.object(app, "send_wecom") as send, contextlib.redirect_stdout(io.StringIO()) as output:
                                self.assertEqual(app.main(env), 1)
                    self.assertEqual([c.args[0].site for c in check.call_args_list], list(app.SITES))
                    send.assert_called_once()
                    self.assertIn("签到成功", send.call_args.args[1])
                    self.assertNotIn(FAKE_PASSWORD, output.getvalue() + send.call_args.args[1])

    def test_invalid_webhook_does_not_prevent_configured_sites_from_running(self):
        env = {"CHATFLOWS_EMAIL": FAKE_EMAIL, "CHATFLOWS_PASSWORD": FAKE_PASSWORD}
        with patch.object(app, "check_in", return_value=app.Result("success", "签到成功")) as check:
            with patch.object(app, "request_json") as request, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.main(env), 1)
        check.assert_called_once()
        request.assert_not_called()

    def test_summary_failure_marks_job_failed_after_notifying(self):
        env = {"CHATFLOWS_EMAIL": FAKE_EMAIL, "CHATFLOWS_PASSWORD": FAKE_PASSWORD,
               "WECOM_WEBHOOK_URL": FAKE_WEBHOOK}
        with tempfile.TemporaryDirectory() as directory:
            env["GITHUB_STEP_SUMMARY"] = directory
            with patch.object(app, "check_in", return_value=app.Result("success", "签到成功")):
                with patch.object(app, "send_wecom") as send, contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(app.main(env), 1)
            send.assert_called_once()


class TransportTests(unittest.TestCase):
    def test_end_to_end_login_submit_and_readback_over_local_http(self):
        for site in app.SITES:
            with self.subTest(site=site.key):
                self.exercise_site_transport(site)

    def exercise_site_transport(self, site):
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
                if site.key == "chatflows" and self.headers.get("Content-Type") != "application/json":
                    self.send_error(415)
                    return
                if self.path == app.LOGIN_PATH:
                    self.reply(login())
                elif self.path == site.checkin_path:
                    signed[0] = True
                    self.reply({"amount": 50} if site.key == "chatflows" else {"reward_amount": "0.7"})
                else:
                    self.send_error(404)

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization"), b""))
                if self.path == site.status_path:
                    self.reply(chatflows_status(not signed[0]) if site.key == "chatflows"
                               else status(signed[0], today_reward="0.7"))
                else:
                    self.send_error(404)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            local_site = replace(site, base_url=f"http://127.0.0.1:{server.server_port}")
            result = app.check_in(app.SiteClient(local_site), FAKE_EMAIL, FAKE_PASSWORD)
            self.assertTrue(result.ok)
            self.assertEqual(result.reward, Decimal(50) if site.key == "chatflows" else Decimal("0.7"))
            self.assertIsNone(requests[0][1])
            self.assertEqual(json.loads(requests[0][2]), {"email": FAKE_EMAIL, "password": FAKE_PASSWORD})
            self.assertEqual([r[1] for r in requests[1:]], ["Bearer " + FAKE_TOKEN] * 3)
            self.assertEqual(requests[2][2], b"")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_site_clients_never_share_authentication(self):
        clients = [app.SiteClient(site) for site in app.SITES]
        for client in clients:
            client.token = FAKE_TOKEN + "-" + client.site.key
        with patch.object(app, "request_json", return_value={"code": 0, "data": {}}) as request:
            for client in clients:
                client.request("GET", client.site.status_path)
                client.request("POST", app.LOGIN_PATH, {"email": FAKE_EMAIL, "password": FAKE_PASSWORD})
        self.assertIsNot(request.call_args_list[0].args[0], request.call_args_list[2].args[0])
        for i, client in enumerate(clients):
            signed, login_call = request.call_args_list[2 * i:2 * i + 2]
            self.assertEqual(signed.args[1], client.site.base_url + client.site.status_path)
            self.assertEqual(signed.kwargs["headers"]["Authorization"], "Bearer " + client.token)
            self.assertEqual(signed.kwargs["headers"]["Origin"], client.site.base_url)
            self.assertEqual(signed.kwargs["headers"]["Referer"], client.site.base_url + client.site.page_path)
            self.assertNotIn("Authorization", login_call.kwargs["headers"])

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
            app.request_json(opener, app.QINGXIANG.base_url)
        self.assertNotIn(FAKE_PASSWORD, str(caught.exception))

    def test_large_response_is_bounded(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b"x" * (app.MAX_RESPONSE_BYTES + 1)
        opener = Mock()
        opener.open.return_value = response
        with self.assertRaises(app.RequestError):
            app.request_json(opener, app.QINGXIANG.base_url)
        response.read.assert_called_once_with(app.MAX_RESPONSE_BYTES + 1)


if __name__ == "__main__":
    unittest.main()
