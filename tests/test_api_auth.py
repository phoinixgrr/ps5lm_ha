"""Exercise PS5LM API authentication over HTTP, including the credential boundary."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from custom_components.ps5_launcher.ps5client import PS5Client, PS5Error
from .conftest import MORNING, REGIST_KEY, PROPS


@pytest.fixture
def api():
    seen = []
    behavior = {"key": "correct", "public_health": True, "redirect": None, "refuse_host": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if behavior["refuse_host"]:
                self.send_response(403)
            elif behavior["redirect"] and self.path == "/props":
                self.send_response(302)
                self.send_header("Location", behavior["redirect"])
            elif self.path == "/health" and behavior["public_health"]:
                self.send_response(200)
            elif not behavior["key"] or self.headers.get("Authorization") == "Bearer " + behavior["key"]:
                self.send_response(200)
            else:
                self.send_response(401)
            self.end_headers()
            if self.path == "/props":
                self.wfile.write(PROPS.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", seen, behavior
    server.shutdown()
    server.server_close()
    thread.join()


def make_client(base, key="", **kwargs):
    return PS5Client("127.0.0.1", REGIST_KEY, MORNING, "PPSA99575", ready_url=base + "/health", api_key=key, **kwargs)


@pytest.mark.parametrize(("server_key", "key", "authorized"), [
    ("correct", "correct", True), ("correct", "wrong", False), ("correct", "", False), ("", "", True),
])
def test_model_api_with_public_health(api, monkeypatch, server_key, key, authorized):
    base, seen, behavior = api
    behavior["key"] = server_key
    client = make_client(base, key)
    monkeypatch.setattr(client, "fleet_worker", lambda *a, **k: None)
    assert client.is_ready()
    metrics = client.fetch_metrics(True, True, False)
    assert ("model" in metrics) is authorized
    assert client.auth_denied is not authorized
    for path in ("/health", "/props", "/metrics"):
        assert (path, f"Bearer {key}" if key else None) in seen


def test_auth_failure_visible_when_metrics_disabled_and_recovers(api, monkeypatch):
    base, _, behavior = api
    client = make_client(base, "wrong", llm_metrics=False)
    monkeypatch.setattr(client, "fleet_worker", lambda *a, **k: None)
    assert client.is_ready()
    client.fetch_metrics(True, True, False)
    assert client.auth_denied
    behavior["key"] = "wrong"
    client.fetch_metrics(True, True, False)
    assert not client.auth_denied


def test_protected_health_denial_stops_resume_and_start_wait(api, monkeypatch):
    base, seen, behavior = api
    behavior["public_health"] = False
    client = make_client(base, "wrong")
    monkeypatch.setattr(client, "fleet_worker", lambda *a, **k: None)
    assert not client.is_ready() and client.auth_denied
    with pytest.raises(PS5Error, match="authentication failed"):
        client._wait_until_ready(client.ready_url, client.title_id)
    signed_in = Event()
    signed_in.set()
    with pytest.raises(PS5Error, match="authentication failed"):
        client._resume(client.title_id, client.ready_url, signed_in, [], None, lambda _: None)
    assert len(seen) == 3


@pytest.mark.parametrize("key", ["", "some-key"])
def test_a_refused_host_name_is_not_called_a_key_problem(monkeypatch, api, key):
    base, _, behavior = api
    behavior["refuse_host"] = True
    client = make_client(base, key)
    monkeypatch.setattr(client, "fleet_worker", lambda *a, **k: None)
    assert not client.is_ready() and client.auth_denied
    with pytest.raises(PS5Error, match="403.*local name"):
        client._wait_until_ready(client.ready_url, client.title_id)
    behavior["refuse_host"] = False
    assert client.is_ready() and client.denied_reason is None


def test_key_not_forwarded_to_redirect_or_other_services(api, monkeypatch):
    base, seen, behavior = api
    behavior["redirect"] = base + "/leaked"
    port = int(base.rsplit(":", 1)[1])
    client = make_client(base, "correct", exporter_port=port, web_port=port)
    client.fetch_metrics(True, True, True)
    client.websrv_up()
    client.list_models()
    client._ready_status(base + "/custom")
    assert not any(path == "/leaked" for path, _ in seen)
    assert ("/custom", None) in seen
    assert ("/version", None) in seen
    assert any(path.startswith("/fs/") and auth is None for path, auth in seen)
    assert [auth for path, auth in seen if path == "/metrics"] == [None, "Bearer correct"]


def test_fleet_readiness_never_uses_model_api(api, monkeypatch):
    base, seen, _ = api
    client = make_client(base, "correct")
    monkeypatch.setattr(client, "fleet_worker", lambda *a, **k: "127.0.0.1:50052\nyes")
    monkeypatch.setattr(client, "_tcp_open", lambda *a: True)
    assert client.is_ready()
    client._wait_until_ready(client.ready_url, client.title_id)
    assert seen == []
