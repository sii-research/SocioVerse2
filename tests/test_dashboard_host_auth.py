"""Optional access token: with SV_DASH_AUTH_TOKEN set, a request from a non-loopback peer must carry a matching
X-SV-Host-Auth header. Unset (the default) means no authentication, as before."""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard" / "server"))
import app  # noqa: E402


@pytest.fixture()
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "STUDIES_ROOT", tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _req(url, method="GET", headers=None, body=None):
    r = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_local_default_no_auth(server, monkeypatch):
    monkeypatch.setattr(app, "_DASH_AUTH_TOKEN", "")
    monkeypatch.setattr(app, "_DASH_LOOPBACK", ())          # no token configured: even a remote peer is let through
    assert _req(server + "/api/state")[0] == 200


def test_hosted_requires_token(server, monkeypatch):
    monkeypatch.setattr(app, "_DASH_AUTH_TOKEN", "t0ken")
    monkeypatch.setattr(app, "_DASH_LOOPBACK", ())          # treat the test client as a non-loopback peer
    for method, path in (("GET", "/api/state"), ("GET", "/"), ("POST", "/api/study/x/launch"), ("OPTIONS", "/api/state")):
        code, body = _req(server + path, method, body=b"{}" if method == "POST" else None)
        assert code == 401, (method, path)
        assert json.loads(body) == {"error": "unauthorized"}
    assert _req(server + "/api/state", headers={"X-SV-Host-Auth": "wrong"})[0] == 401
    assert _req(server + "/api/state", headers={"X-SV-Host-Auth": "t0ken"})[0] == 200


def test_hosted_loopback_exempt(server, monkeypatch):
    monkeypatch.setattr(app, "_DASH_AUTH_TOKEN", "t0ken")    # loopback callers (the sv_emit hooks) are not affected
    assert _req(server + "/api/state")[0] == 200
