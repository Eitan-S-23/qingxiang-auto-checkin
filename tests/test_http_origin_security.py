"""Credential confinement tests for the shared HTTP client."""

import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.errors import ConfigError, TaskError
from core.masking import mask_secrets
from net.http import HttpClient, HttpConfig, SameOriginRedirectHandler


@pytest.mark.parametrize("destination", [
    "https://other.invalid/path", "http://site.invalid/path", "https://site.invalid:444/path",
    "https://user:password@site.invalid/path",
])
def test_bound_client_rejects_other_origins_before_transport(destination, monkeypatch):
    client = HttpClient("https://site.invalid", headers={"Authorization": "Bearer secret"})
    monkeypatch.setattr(client, "_once", lambda *args, **kwargs: pytest.fail("must not send credentials"))
    with pytest.raises(ConfigError):
        client.get(destination)


@pytest.mark.parametrize("destination", [
    "http://site.invalid/path", "https://other.invalid/path", "https://site.invalid:8443/path",
])
def test_redirect_handler_blocks_downgrade_host_and_port_changes(destination):
    request = urllib.request.Request("https://site.invalid/path", headers={"Authorization": "Bearer secret"})
    with pytest.raises(TaskError, match="重定向"):
        SameOriginRedirectHandler().redirect_request(request, None, 302, "Found", {}, destination)


def test_same_origin_redirect_retains_auth_and_default_port_equivalence():
    request = urllib.request.Request("https://site.invalid/path", headers={"Authorization": "Bearer sentinel"})
    redirected = SameOriginRedirectHandler().redirect_request(
        request, None, 302, "Found", {}, "https://SITE.invalid:443/next",
    )
    assert redirected.get_header("Authorization") == "Bearer sentinel"


def test_real_redirect_never_delivers_headers_to_other_hostname():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path, self.headers.get("Authorization"), self.headers.get("Cookie")))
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
        client = HttpClient(f"http://127.0.0.1:{server.server_port}",
                            headers={"Authorization": "Bearer sentinel", "Cookie": "session=sentinel"})
        with pytest.raises(TaskError, match="重定向"):
            client.get("/first")
        assert received == [("/first", "Bearer sentinel", "session=sentinel")]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_response_logging_is_opt_in_and_redacts_before_truncation():
    logs = []
    client = HttpClient("https://site.invalid", log=logs.append)
    client._log_exchange("POST", "https://site.invalid/login", payload={"password": "short-pass"})
    assert not logs
    client.config = HttpConfig(log_body=True, log_body_max=80)
    client._log_exchange("POST", "https://site.invalid/login", payload={
        "password": "short-pass", "access_token": "private-token", "email": "person@example.invalid",
    })
    assert len(logs) == 1
    assert all(value not in logs[0] for value in ("short-pass", "private-token", "person@example.invalid"))


def test_short_credentials_and_email_are_fully_redacted():
    text = mask_secrets("password=abcdXwxyz contact=person@example.invalid")
    assert "abcd" not in text and "wxyz" not in text and "person@example.invalid" not in text


def test_quoted_password_spaces_and_escapes_do_not_leak_fragments():
    text = mask_secrets(r'password="prefix with spaces, middle\"suffix" tail=safe')
    assert all(word not in text for word in ("prefix", "spaces", "middle", "suffix"))
    assert "tail=safe" in text
