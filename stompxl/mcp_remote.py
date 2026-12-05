"""AI assistants from anywhere: Claude on a phone or the web, ChatGPT, Gemini.

Those assistants don't connect from the device in your hand. Anthropic's,
OpenAI's or Google's servers connect to the MCP server, so the app needs an
address on the public internet, and a sign-in so only you (and guests you've
let in) can use it.

How it fits together
--------------------
* **A separate port, for MCP only.** Turned on (More > AI assistants), the app
  listens on ``127.0.0.1:<port>`` (8791 unless changed). That port serves the
  MCP endpoint and its sign-in pages, and nothing else: no library pages, no
  pedal, no settings. A tunnel on this computer gives it a public HTTPS
  address: Tailscale Funnel (``tailscale funnel --bg 8791``) or a Cloudflare
  Tunnel hostname. The rest of the app stays private.
* **OAuth sign-in with a one-time code.** Adding the connector in Claude or
  ChatGPT opens a page here that asks for a connection code. **Get a
  connection code** in the app makes one (10 minutes, one use) for whoever
  asked: the owner, or a guest, who then gets their own library. The
  assistant receives tokens tied to that person.
* **Tokens are kept as hashes** in ``mcp-auth.json`` in the data folder, which a
  library export never includes. Removing an assistant in the app ends its
  access at once. A guest taken off the guest list loses it too.

Nothing here changes what the tools can do: they are the same tools a local
assistant gets (read-only for now).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import APP_FULL_NAME, config, users

logger = logging.getLogger(__name__)

SETTING = "mcp_remote"
DEFAULT_PORT = 8791
CODE_SECONDS = 600
#: Wrong codes allowed before every waiting code is cancelled.
MAX_BAD_CODES = 10
PENDING_SECONDS = 900
AUTH_CODE_SECONDS = 300
ACCESS_SECONDS = 24 * 3600
#: An assistant that isn't used for this long has to be connected again.
REFRESH_SECONDS = 180 * 86400
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L

_lock = threading.RLock()
_codes: dict[str, tuple[str, float]] = {}   # code -> (person, expires)
_pending: dict[str, tuple[str, Any, float]] = {}  # request id -> (client id, params, expires)
_auth_codes: dict[str, Any] = {}           # authorization code -> AuthorizationCode
_bad = 0
_server: Any = None
_thread: threading.Thread | None = None
_port: int | None = None
_url: str = ""


# -- settings -------------------------------------------------------------------


def settings() -> dict[str, Any]:
    value = config.get_setting(SETTING)
    return value if isinstance(value, dict) else {}


def enabled() -> bool:
    return bool(settings().get("enabled")) and bool(public_url())


def port() -> int:
    value = settings().get("port")
    return int(value) if isinstance(value, int) and 1024 <= value <= 65535 else DEFAULT_PORT


def public_url() -> str:
    return normalize_url(str(settings().get("url") or ""))


def normalize_url(url: str) -> str:
    """``https://host`` (no path, no trailing slash), or ``""`` if it isn't one."""
    url = url.strip()
    if url and "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return f"https://{parsed.netloc.lower()}"


def connector_url() -> str:
    url = public_url()
    return f"{url}/mcp" if url else ""


# -- connection codes --------------------------------------------------------------


def new_code() -> str:
    """A one-time code for the person asking: owner or guest."""
    code = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    now = time.time()
    with _lock:
        for c in [c for c, (_, exp) in _codes.items() if exp < now]:
            del _codes[c]
        _codes[code] = (users.current(), now + CODE_SECONDS)
    return f"{code[:4]}-{code[4:]}"


def _redeem(code: str) -> str | None:
    """The person a code was made for, using it up; None if it's wrong or old."""
    global _bad
    cleaned = "".join(ch for ch in code.upper() if ch in _ALPHABET)
    with _lock:
        entry = _codes.pop(cleaned, None)
        if entry is None or entry[1] < time.time():
            _bad += 1
            if _bad >= MAX_BAD_CODES:
                _codes.clear()
                _bad = 0
                logger.warning("AI assistants: too many wrong connection codes; cancelled them all")
            return None
        _bad = 0
        return entry[0]


# -- the token store ----------------------------------------------------------------


def _store_path() -> Path:
    return config.base_dir() / "mcp-auth.json"


def _load() -> dict[str, Any]:
    path = _store_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        logger.warning("mcp-auth.json is damaged; AI assistants need connecting again.")
        data = {}
    data.setdefault("clients", {})
    data.setdefault("tokens", [])
    return data


def _save(data: dict[str, Any]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _allowed(person: str) -> bool:
    """Whether a token's person may still use the app: the owner, or a guest still listed."""
    if person == users.OWNER:
        return True
    from .access import GUESTS_ENV, _emails

    return person in _emails(GUESTS_ENV)


def _find(token: str, kind: str) -> dict[str, Any] | None:
    digest = _hash(token)
    with _lock:
        data = _load()
        for item in data["tokens"]:
            if item.get("kind") == kind and hmac.compare_digest(str(item.get("hash")), digest):
                if float(item.get("expires_at") or 0) < time.time():
                    return None
                return dict(item)
    return None


def _issue(client_id: str, person: str, scopes: list[str], resource: str | None,
           grant: str | None = None) -> Any:
    from mcp.shared.auth import OAuthToken

    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        data = _load()
        grant = grant or secrets.token_urlsafe(8)
        data["tokens"] = [t for t in data["tokens"] if float(t.get("expires_at") or 0) > now
                          and t.get("grant") != grant]
        base = {"grant": grant, "client_id": client_id, "person": person, "scopes": scopes,
                "resource": resource}
        connected = next((g.get("connected_at") for g in data.get("grants", [])
                          if g.get("grant") == grant), None)
        data["tokens"].append({**base, "kind": "access", "hash": _hash(access),
                               "expires_at": now + ACCESS_SECONDS})
        data["tokens"].append({**base, "kind": "refresh", "hash": _hash(refresh),
                               "expires_at": now + REFRESH_SECONDS})
        grants = [g for g in data.get("grants", []) if g.get("grant") != grant]
        grants.append({"grant": grant, "client_id": client_id, "person": person,
                       "connected_at": connected or now, "last_used": now})
        data["grants"] = grants
        _save(data)
    return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_SECONDS,
                      refresh_token=refresh, scope=" ".join(scopes) or None)


def _touch(grant: str) -> None:
    """Note an assistant's use, at most hourly."""
    with _lock:
        data = _load()
        for g in data.get("grants", []):
            if g.get("grant") == grant and time.time() - float(g.get("last_used") or 0) > 3600:
                g["last_used"] = time.time()
                _save(data)
                return


def assistants(person: str | None = None) -> list[dict[str, Any]]:
    """Connected assistants, newest first: everyone's for the owner, else the person's own."""
    with _lock:
        data = _load()
    now = time.time()
    live = {t["grant"] for t in data["tokens"]
            if t.get("kind") == "refresh" and float(t.get("expires_at") or 0) > now}
    clients = data["clients"]
    out = []
    for g in data.get("grants", []):
        if g.get("grant") not in live or (person is not None and g.get("person") != person):
            continue
        client = clients.get(g.get("client_id"), {})
        out.append({"id": g["grant"], "name": client.get("client_name") or "AI assistant",
                    "person": g.get("person") or "", "connected_at": g.get("connected_at"),
                    "last_used": g.get("last_used")})
    return sorted(out, key=lambda a: a.get("connected_at") or 0, reverse=True)


def client_name(client_id: str) -> str:
    """The name an assistant registered with ("Claude", "ChatGPT"), or ""."""
    with _lock:
        client = _load()["clients"].get(client_id) or {}
    return client.get("client_name") or ""


def disconnect(grant: str, person: str | None = None) -> bool:
    """End an assistant's access. ``person`` limits it to that person's own."""
    with _lock:
        data = _load()
        mine = [g for g in data.get("grants", []) if g.get("grant") == grant
                and (person is None or g.get("person") == person)]
        if not mine:
            return False
        data["tokens"] = [t for t in data["tokens"] if t.get("grant") != grant]
        data["grants"] = [g for g in data.get("grants", []) if g.get("grant") != grant]
        _save(data)
    return True


# -- the OAuth provider the MCP SDK calls ------------------------------------------------


class Provider:
    """OAuth 2.1 authorization server for the public MCP port (see the module docs)."""

    def __init__(self, base_url: str):
        self.base_url = base_url

    async def get_client(self, client_id: str) -> Any:
        from mcp.shared.auth import OAuthClientInformationFull

        with _lock:
            raw = _load()["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: Any) -> None:
        with _lock:
            data = _load()
            if len(data["clients"]) >= 200:  # registration is open: keep it bounded
                oldest = sorted(data["clients"].items(),
                                key=lambda kv: kv[1].get("client_id_issued_at") or 0)
                for client_id, _ in oldest[:50]:
                    if not any(g.get("client_id") == client_id for g in data.get("grants", [])):
                        del data["clients"][client_id]
            data["clients"][client_info.client_id] = client_info.model_dump(mode="json")
            _save(data)

    async def authorize(self, client: Any, params: Any) -> str:
        request_id = secrets.token_urlsafe(24)
        now = time.time()
        with _lock:
            for r in [r for r, (_, _, exp) in _pending.items() if exp < now]:
                del _pending[r]
            _pending[request_id] = (client.client_id, params, now + PENDING_SECONDS)
        return f"{self.base_url}/connect?request={request_id}"

    async def load_authorization_code(self, client: Any, authorization_code: str) -> Any:
        with _lock:
            code = _auth_codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    async def exchange_authorization_code(self, client: Any, authorization_code: Any) -> Any:
        with _lock:
            _auth_codes.pop(authorization_code.code, None)
        return _issue(client.client_id, authorization_code.subject or users.OWNER,
                      authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client: Any, refresh_token: str) -> Any:
        from mcp.server.auth.provider import RefreshToken

        item = _find(refresh_token, "refresh")
        if item is None or item["client_id"] != client.client_id or not _allowed(item["person"]):
            return None
        return RefreshToken(token=refresh_token, client_id=item["client_id"],
                            scopes=item.get("scopes") or [], expires_at=int(item["expires_at"]),
                            resource=item.get("resource"), subject=item["person"])

    async def exchange_refresh_token(self, client: Any, refresh_token: Any, scopes: list[str]) -> Any:
        item = _find(refresh_token.token, "refresh")
        if item is None:
            from mcp.server.auth.provider import TokenError

            raise TokenError("invalid_grant", "This connection was removed. Connect it again.")
        # Rotates both tokens: the grant's old ones are dropped.
        return _issue(client.client_id, item["person"], scopes or refresh_token.scopes,
                      item.get("resource"), grant=item["grant"])

    async def load_access_token(self, token: str) -> Any:
        from mcp.server.auth.provider import AccessToken

        item = _find(token, "access")
        if item is None or not _allowed(item["person"]):
            return None
        _touch(item["grant"])
        return AccessToken(token=token, client_id=item["client_id"],
                           scopes=item.get("scopes") or [], expires_at=int(item["expires_at"]),
                           resource=item.get("resource"), subject=item["person"])

    async def revoke_token(self, token: Any) -> None:
        for kind in ("access", "refresh"):
            item = _find(token.token, kind)
            if item is not None:
                disconnect(item["grant"])
                return


# -- the connect page ------------------------------------------------------------------


def _page(body: str, status: int = 200) -> Any:
    from starlette.responses import HTMLResponse

    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect an AI assistant</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:28rem;margin:2rem auto;padding:0 1rem}}
input{{font:inherit;font-size:1.4rem;letter-spacing:.1em;width:100%;padding:.4rem;box-sizing:border-box;
text-transform:uppercase}}button{{font:inherit;padding:.5rem 1rem;margin:.75rem .5rem 0 0}}
.small{{color:#666;font-size:.9rem}}.error{{color:#b00020}}</style></head><body>{body}</body></html>""",
                        status_code=status, headers={"Cache-Control": "no-store",
                                                     "X-Frame-Options": "DENY"})


def _connect_form(request_id: str, client_name: str, redirect_host: str, error: str = "") -> Any:
    name, host = html.escape(client_name), html.escape(redirect_host)
    rid = html.escape(request_id, quote=True)
    problem = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return _page(f"""<h1>Connect {name}</h1>
<p><strong>{name}</strong> wants to use {html.escape(APP_FULL_NAME)}: your songs, set lists and
pedal status.</p>
<p>In the app, open <strong>More &rsaquo; AI assistants</strong>, tap <strong>Get a connection
code</strong>, and type the code here.</p>{problem}
<form method="post"><input type="hidden" name="request" value="{rid}">
<label for="code">Connection code</label>
<input id="code" name="code" autocomplete="one-time-code" autocapitalize="characters"
 placeholder="ABCD-2345" required autofocus>
<button type="submit" name="action" value="allow">Allow</button>
<button type="submit" name="action" value="deny" formnovalidate>Cancel</button></form>
<p class="small">You'll go back to {host} afterwards. Didn't start this? Press Cancel.</p>""")


async def connect(request: Any) -> Any:
    from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri
    from starlette.responses import RedirectResponse

    if request.method == "POST":
        form = await request.form()
        request_id = str(form.get("request") or "")
    else:
        form = None
        request_id = request.query_params.get("request", "")
    with _lock:
        pending = _pending.get(request_id)
    if pending is None or pending[2] < time.time():
        return _page("<h1>This link has expired</h1><p>Go back to your AI assistant and connect "
                     "again.</p>", 400)
    client_id, params, _expires = pending
    with _lock:
        client = _load()["clients"].get(client_id, {})
    name = str(client.get("client_name") or "An AI assistant")[:60]
    redirect = str(params.redirect_uri)
    host = urlparse(redirect).netloc or redirect
    if form is None:
        return _connect_form(request_id, name, host)

    if form.get("action") == "deny":
        with _lock:
            _pending.pop(request_id, None)
        return RedirectResponse(construct_redirect_uri(redirect, error="access_denied",
                                                       state=params.state), 302)
    person = _redeem(str(form.get("code") or ""))
    if person is None:
        return _connect_form(request_id, name, host,
                             "That code didn't work. Codes last 10 minutes and work once: get a "
                             "new one in the app.")
    code = secrets.token_urlsafe(32)
    with _lock:
        _pending.pop(request_id, None)
        _auth_codes[code] = AuthorizationCode(
            code=code, scopes=params.scopes or [], expires_at=time.time() + AUTH_CODE_SECONDS,
            client_id=client_id, code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject=person)
    logger.info("AI assistants: connected %s for %s", name, person or "the owner")
    return RedirectResponse(construct_redirect_uri(redirect, code=code, state=params.state), 302)


# -- the public app and its listener ---------------------------------------------------------


def build_app(make_server: Any, base_url: str) -> Any:
    """The Starlette app the public port serves: MCP with sign-in, and nothing else."""
    from mcp.server.auth.settings import (
        AuthSettings,
        ClientRegistrationOptions,
        RevocationOptions,
    )
    from mcp.server.transport_security import TransportSecuritySettings

    auth = AuthSettings(
        issuer_url=base_url, resource_server_url=f"{base_url}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
        validate_token_resource=False)
    server = make_server(auth=auth, auth_server_provider=Provider(base_url))
    server.custom_route("/connect", methods=["GET", "POST"])(connect)
    host = urlparse(base_url).netloc
    return server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[host, f"{host}:*"],
            allowed_origins=[base_url]))


def listening() -> bool:
    server = _server
    return bool(server is not None and getattr(server, "started", False))


def running_url() -> str:
    return _url if _server is not None else ""


def start(make_server: Any) -> None:
    """Serve the public MCP port in the background, if it's turned on."""
    global _server, _thread, _port, _url
    import uvicorn

    stop()
    if not enabled():
        return
    url, chosen = public_url(), port()
    app = build_app(make_server, url)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=chosen,
                                           log_level="warning", proxy_headers=False))
    server.install_signal_handlers = lambda: None  # the main server handles Ctrl+C
    thread = threading.Thread(target=server.run, daemon=True, name="mcp-remote")
    _server, _thread, _port, _url = server, thread, chosen, url
    thread.start()
    logger.info("AI assistants: MCP for %s on 127.0.0.1:%d", url, chosen)


def stop() -> None:
    global _server, _thread, _port, _url
    server, thread = _server, _thread
    _server, _thread, _port, _url = None, None, None, ""
    if server is not None:
        server.should_exit = True
    if thread is not None:
        thread.join(timeout=5)
