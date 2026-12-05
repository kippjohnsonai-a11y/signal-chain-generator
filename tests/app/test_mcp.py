import io
import json

import pytest
from fastapi.testclient import TestClient

from stompxl import config, mcp_server, pedal
from stompxl.db import Library
from stompxl.server import create_app

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json",
           "mcp-protocol-version": "2025-06-18"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv(config.DATA_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return create_app(Library(tmp_path / "lib.sqlite3"))


@pytest.fixture
def local(app):
    """A program on this computer, talking to the loopback port."""
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        yield client


def _rpc(client, method, params=None, **headers):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", headers={**HEADERS, **headers}, json=body)


def _call(client, tool, **arguments):
    response = _rpc(client, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result.get("isError"), result
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


def _song_in_a_set(client):
    rigs = client.get("/api/state").json()["rigs"]
    strat = client.post("/api/guitars", json={"name": "Strat", "pickups": "SSS"}).json()["id"]
    ids = [client.post("/api/songs/blank", json={
        "title": title, "artist": "AC/DC", "guitar_id": strat, "rig_id": rigs[0]["id"]}).json()
        for title in ("Back in Black", "Thunderstruck")]
    friday = client.post("/api/folders", json={"name": "Friday"}).json()["id"]
    client.put(f"/api/sets/{friday}/songs",
               json={"song_ids": [ids[1]["song_id"], ids[0]["song_id"]]})
    return ids, friday


READ_TOOLS = ["estimate_set_levels", "get_job", "get_library", "get_song", "list_models",
              "list_pedal_slots", "list_sets", "pedal_status"]
WRITE_TOOLS = ["apply_set_levels", "create_set", "edit_version", "explain_block",
               "generate_chain", "import_from_pedal", "new_blank_song", "refine_version",
               "rename_set", "set_open_version", "set_set_songs", "star_song"]
#: The only tools that overwrite something: a pedal slot, after a confirm code.
PEDAL_WRITES = ["restore_slot", "send_set_to_pedal", "send_to_pedal"]


def test_initialize_and_lists_tools(local):
    init = _rpc(local, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "1"}})
    assert init.status_code == 200
    assert "Nothing here deletes anything" in init.json()["result"]["instructions"]
    assert "confirm code" in init.json()["result"]["instructions"]
    tools = {t["name"]: t for t in _rpc(local, "tools/list").json()["result"]["tools"]}
    assert sorted(tools) == sorted(READ_TOOLS + WRITE_TOOLS + PEDAL_WRITES)
    assert all(tools[n]["annotations"]["readOnlyHint"] for n in READ_TOOLS)
    # Only the pedal sends overwrite anything, and nothing touches the outside world.
    assert sorted(n for n, t in tools.items() if t["annotations"]["destructiveHint"]) == PEDAL_WRITES
    assert not any(t["annotations"]["openWorldHint"] for t in tools.values())
    prompts = _rpc(local, "prompts/list").json()["result"]["prompts"]
    assert [p["name"] for p in prompts] == ["gig_set"]


def test_without_actions_the_server_is_read_only(tmp_path):
    import asyncio

    server = mcp_server.build(Library(tmp_path / "lib.sqlite3"))
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == {"get_library", "get_song", "list_sets", "pedal_status"}


def test_library_song_and_sets(local):
    ids, friday = _song_in_a_set(local)
    library = _call(local, "get_library")
    titles = {s["title"]: s for s in library["songs"]}
    assert set(titles) == {"Back in Black", "Thunderstruck"}
    assert titles["Thunderstruck"]["sets"] == ["Friday"]
    assert titles["Thunderstruck"]["guitar"] == "Strat"
    assert library["sets"] == [{"id": friday, "name": "Friday"}]

    song = _call(local, "get_song", song_id=ids[0]["song_id"])
    assert song["title"] == "Back in Black" and len(song["versions"]) == 1
    chain = song["version"]["chain"]
    assert chain["blocks"] and all("model" in b and "settings" in b for b in chain["blocks"])
    assert song["version"]["id"] == ids[0]["version_id"]

    sets = _call(local, "list_sets")["sets"]
    assert [s["title"] for s in sets[0]["songs"]] == ["Thunderstruck", "Back in Black"]
    assert [s["position"] for s in sets[0]["songs"]] == [1, 2]


def test_unknown_song_is_a_tool_error(local):
    response = _rpc(local, "tools/call", {"name": "get_song", "arguments": {"song_id": 999}})
    result = response.json()["result"]
    assert result["isError"] and "No song with id 999" in result["content"][0]["text"]


def test_pedal_status_says_how_to_connect(local, monkeypatch):
    monkeypatch.setattr(pedal, "status", lambda: pedal.DeviceStatus(connected=False))
    monkeypatch.setattr(pedal, "known_slots", lambda: None)
    status = _call(local, "pedal_status")
    assert status["connected"] is False and "Chrome" in status["hint"]

    monkeypatch.setattr(pedal, "status", lambda: pedal.DeviceStatus(
        connected=True, description="HX Stomp XL", where="Pixel 9"))
    monkeypatch.setattr(pedal, "known_slots", lambda: {0: "Back in Black"})
    status = _call(local, "pedal_status")
    assert status["connected"] and "Pixel 9" in status["where"]
    assert status["presets_last_seen"] == {pedal.slot_label(0): "Back in Black"}


@pytest.mark.parametrize("client_host, base_url, headers", [
    ("192.168.1.20", "http://127.0.0.1:8765", {}),            # another machine
    ("127.0.0.1", "http://stomp.example.com", {}),             # a tunnel (Cloudflare)
    ("127.0.0.1", "http://127.0.0.1:8765", {"x-forwarded-for": "100.64.0.2"}),  # Tailscale Serve
    ("127.0.0.1", "http://127.0.0.1:8765", {"origin": "https://evil.example"}),  # a web page
])
def test_only_this_computer_may_connect(app, client_host, base_url, headers):
    with TestClient(app, base_url=base_url, client=(client_host, 50000)) as client:
        response = _rpc(client, "tools/list", **headers)
    assert response.status_code == 403


def test_bridge_relays_lines_and_explains_a_stopped_hub(local):
    lines = [json.dumps({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "Claude", "version": "1"}}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})]
    out = io.StringIO()
    mcp_server.run_bridge(io.StringIO("\n".join(lines) + "\n"), out,
                          lambda body, headers: local.post("/mcp", content=body, headers=headers),
                          "http://127.0.0.1:8765/mcp")
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [a["id"] for a in answers] == [7, 8]
    assert len(answers[1]["result"]["tools"]) == len(READ_TOOLS + WRITE_TOOLS + PEDAL_WRITES)

    def down(body, headers):
        raise ConnectionError("connection refused")

    out = io.StringIO()
    mcp_server.run_bridge(io.StringIO(lines[2] + "\n"), out, down, "http://127.0.0.1:8765/mcp")
    error = json.loads(out.getvalue())
    assert error["id"] == 8 and "isn't running" in error["error"]["message"]
