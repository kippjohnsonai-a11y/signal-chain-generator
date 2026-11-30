import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from stompxl import config, mcp_remote, users
from stompxl.db import Library
from stompxl.server import create_app

BASE = "https://mcp.example.com"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json",
           "mcp-protocol-version": "2025-06-18"}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv(config.DATA_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for store in (mcp_remote._codes, mcp_remote._pending, mcp_remote._auth_codes):
        store.clear()
    return create_app(Library(tmp_path / "lib.sqlite3"))


@pytest.fixture
def public(hub):
    """The public port's app, as a tunnel would reach it."""
    app = mcp_remote.build_app(hub.state.mcp_factory, BASE)
    with TestClient(app, base_url=BASE, follow_redirects=False) as client:
        yield client


def _connect(client, person=users.OWNER, client_name="Claude"):
    """Register, authorize with PKCE, type a code from the app, swap the code for tokens."""
    reg = client.post("/register", json={"redirect_uris": [REDIRECT], "client_name": client_name,
                                         "token_endpoint_auth_method": "none",
                                         "grant_types": ["authorization_code", "refresh_token"],
                                         "response_types": ["code"]})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    auth = client.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
        "resource": f"{BASE}/mcp"})
    assert auth.status_code == 302, auth.text
    page = urlparse(auth.headers["location"])
    assert page.path == "/connect"
    request_id = parse_qs(page.query)["request"][0]
    form = client.get("/connect", params={"request": request_id})
    assert form.status_code == 200 and f"Connect {client_name}" in form.text

    with users.acting_as(person):
        code = mcp_remote.new_code()
    back = client.post("/connect", data={"request": request_id, "code": code.lower(),
                                         "action": "allow"})
    assert back.status_code == 302
    query = parse_qs(urlparse(back.headers["location"]).query)
    assert query["state"] == ["xyz"]
    token = client.post("/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier})
    assert token.status_code == 200, token.text
    return client_id, token.json()


def _tools(client, access, tool="get_library"):
    return client.post("/mcp", headers={**HEADERS, "authorization": f"Bearer {access}"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": tool, "arguments": {}}})


def test_needs_sign_in_and_says_where(public):
    response = public.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1,
                                                           "method": "tools/list"})
    assert response.status_code == 401
    assert "oauth-protected-resource" in response.headers["www-authenticate"]
    meta = public.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == BASE and meta["registration_endpoint"]


def test_only_mcp_and_sign_in_are_served(public):
    for path in ("/", "/api/state", "/api/library/export", "/static/app.js"):
        assert public.get(path).status_code == 404


def test_connect_with_a_code_then_use_and_remove(public, hub):
    _client_id, tokens = _connect(public)
    response = _tools(public, tokens["access_token"])
    assert response.status_code == 200 and not response.json()["result"].get("isError")
    assert "songs" in response.json()["result"]["structuredContent"]

    listed = mcp_remote.assistants()
    assert [a["name"] for a in listed] == ["Claude"] and listed[0]["person"] == ""
    assert mcp_remote.disconnect(listed[0]["id"])
    assert _tools(public, tokens["access_token"]).status_code == 401


def test_a_wrong_code_shows_the_form_again(public):
    reg = public.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "ChatGPT",
                                         "token_endpoint_auth_method": "none"}).json()
    auth = public.get("/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s"})
    request_id = parse_qs(urlparse(auth.headers["location"]).query)["request"][0]
    wrong = public.post("/connect", data={"request": request_id, "code": "ABCD-EFGH",
                                          "action": "allow"})
    assert wrong.status_code == 200 and "Codes last 10 minutes" in wrong.text
    deny = public.post("/connect", data={"request": request_id, "action": "deny"})
    assert "error=access_denied" in deny.headers["location"]


def test_refresh_rotates_and_the_old_token_stops(public):
    client_id, tokens = _connect(public)
    fresh = public.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                        "refresh_token": tokens["refresh_token"]})
    assert fresh.status_code == 200, fresh.text
    assert _tools(public, fresh.json()["access_token"]).status_code == 200
    assert _tools(public, tokens["access_token"]).status_code == 401
    again = public.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                        "refresh_token": tokens["refresh_token"]})
    assert again.status_code == 400
    assert len(mcp_remote.assistants()) == 1


def test_a_guest_gets_their_own_library_and_loses_it_when_unlisted(public, hub, monkeypatch):
    monkeypatch.setenv("STOMPXL_GUEST_EMAILS", "friend@example.com")
    with TestClient(hub, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 5000)) as owner:
        owner.post("/api/guitars", json={"name": "Owner's Strat", "pickups": "SSS"})
    _client_id, tokens = _connect(public, person="friend@example.com")
    library = _tools(public, tokens["access_token"]).json()["result"]["structuredContent"]
    assert library["guitars"] == []  # not the owner's
    assert mcp_remote.assistants("friend@example.com")[0]["person"] == "friend@example.com"
    assert mcp_remote.assistants(users.OWNER) == []

    monkeypatch.setenv("STOMPXL_GUEST_EMAILS", "")
    assert _tools(public, tokens["access_token"]).status_code == 401


def test_settings_api(hub, monkeypatch):
    started = []
    monkeypatch.setattr(mcp_remote, "start", lambda factory: started.append(mcp_remote.enabled()))
    with TestClient(hub, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 5000)) as c:
        assert c.put("/api/mcp/remote", json={"enabled": True}).status_code == 400
        bad = c.put("/api/mcp/remote", json={"enabled": True, "url": "http://plain.example.com"})
        assert bad.status_code == 400
        on = c.put("/api/mcp/remote", json={"enabled": True, "url": "box.tail1234.ts.net/"}).json()
        assert on["remote"]["connector_url"] == "https://box.tail1234.ts.net/mcp"
        assert started == [True]
        assert c.post("/api/mcp/code").status_code == 400  # not listening in this test
        monkeypatch.setattr(mcp_remote, "_url", BASE)
        monkeypatch.setattr(mcp_remote, "_server", object())
        code = c.post("/api/mcp/code").json()
        assert len(code["code"]) == 9 and code["connector_url"].endswith("/mcp")
