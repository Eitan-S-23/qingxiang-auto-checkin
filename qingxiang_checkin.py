#!/usr/bin/env python3
"""轻享AI / ChatflowsAI 按需签到和企业微信汇总。仅使用标准库，凭据只留在内存。"""

from __future__ import annotations

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

LOGIN_PATH = "/api/v1/auth/login"
MAX_RESPONSE_BYTES = 1024 * 1024
TIMEOUT = 20


@dataclass(frozen=True)
class Site:
    key: str
    name: str
    base_url: str
    page_path: str
    status_path: str
    checkin_path: str
    email_env: str
    password_env: str


QINGXIANG = Site(
    "qingxiang", "轻享AI", "https://gogo.aiqingxiang.xyz", "/check-in",
    "/api/v1/check-in/status", "/api/v1/check-in", "QINGXIANG_EMAIL", "QINGXIANG_PASSWORD",
)
CHATFLOWS = Site(
    "chatflows", "ChatflowsAI", "https://ai.chatflowsai.com", "/checkin/",
    "/api/checkin/status", "/api/checkin", "CHATFLOWS_EMAIL", "CHATFLOWS_PASSWORD",
)
SITES = (QINGXIANG, CHATFLOWS)


class SafeError(Exception):
    """Only fixed, credential-free descriptions belong in this exception."""


class RequestError(SafeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RequestError("服务器要求跳转；为保护凭据已拒绝，请检查站点地址")


def new_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        NoRedirect(),
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        urllib.request.HTTPCookieProcessor(CookieJar()),
    )


def request_json(opener, url: str, *, method: str = "GET", body=None, headers=None) -> dict[str, Any]:
    """No POST retries, no response logging, bounded reads and sanitized errors."""
    request_headers = {"Accept": "application/json", "User-Agent": "qingxiang-checkin/1.0"}
    request_headers.update(headers or {})
    data = None
    if body is not None:
        request_headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise RequestError("接口响应过大，已停止处理")
        payload = json.loads(raw)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
        if status in (401, 403):
            raise RequestError(f"接口拒绝访问（HTTP {status}），请检查登录凭据或账号验证要求") from None
        raise RequestError(f"接口请求失败（HTTP {status}）") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RequestError("网络或 TLS 请求失败；未输出请求地址、凭据或服务端正文") from None
    except (ValueError, UnicodeError):
        raise RequestError("接口未返回有效 JSON，可能需要网页验证") from None
    if not isinstance(payload, dict):
        raise RequestError("接口响应格式不符合预期")
    return payload


class SiteClient:
    def __init__(self, site: Site = QINGXIANG):
        self.site = site
        self.opener = new_opener()
        self.token = ""
        self.account = ""

    def request(self, method: str, path: str, body=None) -> dict[str, Any]:
        if (method, path) not in {
            ("POST", LOGIN_PATH), ("GET", self.site.status_path), ("POST", self.site.checkin_path),
        }:
            raise SafeError("请求不在本站签到接口白名单内")
        headers = {"Origin": self.site.base_url, "Referer": self.site.base_url + self.site.page_path}
        if self.site.key == "chatflows":
            headers["Content-Type"] = "application/json"
        if self.token and path != LOGIN_PATH:
            headers["Authorization"] = "Bearer " + self.token
        attempts = 2 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                payload = request_json(self.opener, self.site.base_url + path, method=method, body=body, headers=headers)
                break
            except RequestError:
                if attempt + 1 == attempts:
                    raise
                time.sleep(1)
        if type(payload.get("code")) is not int or payload["code"] != 0:
            raise RequestError("站点拒绝了本次操作；请在网页检查账号状态")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RequestError("接口缺少有效数据，无法确认操作结果")
        return data


@dataclass(frozen=True)
class Result:
    status: str
    message: str
    reward: Decimal | None = None
    balance: Decimal | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"success", "already_done", "confirmed", "skipped"}


@dataclass(frozen=True)
class SiteResult:
    site: Site
    result: Result
    account: str = ""


def account_text(value: Any) -> str:
    """Only selected identity fields may enter private notifications, on a single line."""
    return " ".join(value.split())[:254] if isinstance(value, str) else ""


def account_label(login: Mapping[str, Any], configured: str) -> str:
    user = login.get("user")
    user = user if isinstance(user, dict) else {}
    for value in (user.get("email"), login.get("email"), configured):
        email = account_text(value)
        if re.fullmatch(r"[^\s@]+@[^\s@]+", email):
            return email
    for value in (user.get("username"), user.get("name"), login.get("username"), login.get("name"), configured):
        name = account_text(value)
        if name:
            return name
    return "未知账户"


def amount(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    if len(str(value)) > 64:
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and 0 <= number <= Decimal("1e12") else None
    except (InvalidOperation, ValueError):
        return None


def read_status(client) -> dict[str, Any]:
    status = client.request("GET", client.site.status_path)
    if client.site.key == "chatflows":
        if type(status.get("can_checkin")) is not bool:
            raise RequestError("签到状态字段缺失或格式异常，无法确认签到状态")
        if not isinstance(status.get("period_key"), str) or not status["period_key"].strip():
            raise RequestError("无法确认当前签到周期，已停止处理")
        return status
    if type(status.get("checked_in_today")) is not bool or type(status.get("enabled")) is not bool:
        raise RequestError("签到状态字段缺失或格式异常，无法确认签到状态")
    if "turnstile_required" in status and type(status["turnstile_required"]) is not bool:
        raise RequestError("无法确认账号的验证码要求，已停止处理")
    return status


def check_in(client, email: str, password: str) -> Result:
    client.account = account_label({}, email)
    login = client.request("POST", LOGIN_PATH, {"email": email, "password": password})
    client.account = account_label(login, email)
    if login.get("requires_2fa") is True:
        raise SafeError("账号要求二次验证，请先在网页处理；未尝试绕过验证")
    token = login.get("access_token")
    if not isinstance(token, str) or not token or not token.isascii() or any(c.isspace() for c in token):
        raise SafeError("登录未返回可用的访问令牌，请检查账号或验证码要求")
    client.token = token
    # refresh_token intentionally stays unused: every scheduled run logs in afresh.
    del login
    try:
        if client.site.key == "chatflows":
            return check_in_chatflows(client)
        before = read_status(client)
        if before["checked_in_today"]:
            return Result("already_done", "今天已经签到", amount(before.get("today_reward")), amount(before.get("balance")))
        if not before["enabled"]:
            return Result("failed", "站点未开放签到")
        if before.get("turnstile_required") is True:
            return Result("failed", "账号签到要求人机验证，请在网页处理")

        receipt = None
        try:
            receipt = client.request("POST", client.site.checkin_path)
        except RequestError:
            # The server may have committed before the connection broke. Read back;
            # never repeat the POST in this run, including after a 409 or timeout.
            pass
        after = read_status(client)
        if not after["checked_in_today"]:
            return Result("failed", "回读状态仍未签到，未确认成功；本次不重复提交")
        reward = amount(receipt.get("reward_amount")) if receipt is not None else None
        if reward is None:
            reward = amount(after.get("today_reward"))
        balance = amount(after.get("balance"))
        if receipt is None:
            return Result("confirmed", "提交响应未确认，回读已确认今天签到", reward, balance)
        if receipt.get("already_checked_in") is True:
            return Result("already_done", "今天已经签到，已回读确认", reward, balance)
        return Result("success", "签到成功，已回读确认", reward, balance)
    finally:
        client.token = ""


def check_in_chatflows(client) -> Result:
    before = read_status(client)
    if not before["can_checkin"]:
        return Result("already_done", "本轮已经签到", balance=amount(before.get("balance")))

    receipt = None
    try:
        receipt = client.request("POST", client.site.checkin_path)
    except RequestError:
        # Includes HTTP 409 and timeouts: read back instead of submitting twice.
        pass
    after = read_status(client)
    if after["period_key"] != before["period_key"]:
        return Result("failed", "签到周期已变化，无法确认本轮签到；本次不重复提交")
    if after["can_checkin"]:
        return Result("failed", "回读状态仍可签到，未确认成功；本次不重复提交")
    reward = amount(receipt.get("amount")) if receipt is not None else None
    balance = amount(after.get("balance"))
    if receipt is None:
        return Result("confirmed", "提交响应未确认，回读已确认本轮签到", reward, balance)
    return Result("success", "签到成功，已回读确认", reward, balance)


def validate_webhook(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        valid = (
            parts.scheme == "https" and parts.hostname == "qyapi.weixin.qq.com"
            and parts.port in (None, 443) and parts.username is None and not parts.fragment
            and parts.path == "/cgi-bin/webhook/send" and set(query) == {"key"}
            and len(query["key"]) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", query["key"][0])
        )
    except ValueError:
        valid = False
    if not valid:
        raise SafeError("WECOM_WEBHOOK_URL 必须是企业微信群机器人的官方 HTTPS webhook 地址")
    return url


def send_wecom(webhook: str, text: str) -> None:
    validate_webhook(webhook)
    # Separate opener: no site Authorization header or login cookies can reach WeCom.
    response = request_json(
        new_opener(), webhook, method="POST",
        body={"msgtype": "text", "text": {"content": text}},
    )
    if type(response.get("errcode")) is not int or response["errcode"] != 0:
        raise SafeError("企业微信未确认接收通知，请检查机器人配置")


def run_link(env: Mapping[str, str]) -> str:
    repo, run = env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_RUN_ID", "")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and re.fullmatch(r"[0-9]+", run):
        return f"https://github.com/{repo}/actions/runs/{run}"
    return ""


def render(results: list[SiteResult], link: str = "", *, include_private: bool = False) -> str:
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    lines = ["AI站点签到汇总", f"北京时间：{stamp}"]
    for entry in results:
        site, result = entry.site, entry.result
        lines.extend(["", f"站点：{site.name}"])
        # Account identity and amounts belong only in the private WeCom message.
        if include_private:
            lines.append(f"账户：{entry.account or '未配置'}")
        lines.append(f"结果：{result.message}")
        if include_private:
            reward_label = "本轮奖励" if site.key == "chatflows" else "今日奖励"
            for label, value in ((reward_label, result.reward), ("账户余额", result.balance)):
                if value is not None:
                    number = format(value, ".6f").rstrip("0").rstrip(".") or "0"
                    formatted = f"{number} 额度" if site.key == "chatflows" else f"${number}"
                    lines.append(f"{label}：{formatted}")
    if link:
        lines.append("运行记录：" + link)
    return "\n".join(lines)


def main(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    results: list[SiteResult] = []
    for site in SITES:
        email, password = env.get(site.email_env, "").strip(), env.get(site.password_env, "")
        account = account_label({}, email) if email else ""
        missing = [name for name, value in ((site.email_env, email), (site.password_env, password)) if not value]
        if missing:
            result = Result("skipped", "已跳过：未配置 " + " / ".join(missing))
        else:
            client = None
            try:
                client = SiteClient(site)
                client.account = account
                result = check_in(client, email, password)
            except SafeError as exc:
                result = Result("failed", str(exc))
            except Exception:
                # Raw exceptions can include credentials or server echoes.
                result = Result("failed", "运行发生内部错误，已隐藏可能包含凭据的诊断信息")
            finally:
                if client is not None:
                    account = client.account
                    client.token = ""
        results.append(SiteResult(site, result, account))

    link = run_link(env)
    public_text = render(results, link)
    print(public_text, flush=True)
    notification_needed = any(entry.result.status != "skipped" for entry in results)
    notified = not notification_needed
    notification = "企业微信：无需通知（没有配置完整的站点）"
    if notification_needed:
        try:
            webhook = env.get("WECOM_WEBHOOK_URL", "").strip()
            send_wecom(webhook, render(results, link, include_private=True))
            notified = True
            notification = "企业微信：已确认接收"
        except SafeError as exc:
            notification = "企业微信：未确认接收"
            print(str(exc), flush=True)
        except Exception:
            notification = "企业微信：未确认接收"
            print("企业微信通知失败；为保护 webhook 密钥，未输出请求地址或响应正文", flush=True)
    print(notification, flush=True)
    summary = env.get("GITHUB_STEP_SUMMARY", "")
    summary_ok = True
    if summary:
        try:
            with Path(summary).open("a", encoding="utf-8") as handle:
                handle.write(public_text + "\n\n" + notification + "\n")
        except OSError:
            summary_ok = False
            print("无法写入 Actions 摘要", flush=True)
    return 0 if all(entry.result.ok for entry in results) and notified and summary_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
