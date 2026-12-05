"""The MCP pedal tools: reading slots, and sending (off until allowed, two steps, undoable)."""

import json

import pytest
from fastapi.testclient import TestClient

from stompxl import config, engine, mcp_activity, mcp_bundle, mcp_server, pedal, xl
from stompxl.db import Library
from stompxl.server import create_app

from .test_engine import FakeClaude
from .test_server import BLOCKS

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json",
           "mcp-protocol-version": "2025-06-18"}


@pytest.fixture
def sent(monkeypatch):
    """A pedal that remembers what it was sent, with names in its first four slots."""
    names = {0: "Clean", 1: "Crunch", 2: "Lead", 3: "Ambient"}
    pushes: list[tuple[int, str]] = []

    def push(preset, slot, *, bank=0, device_settings=None):
        pushes.append((slot, preset["data"]["meta"]["name"]))
        return "Previous preset archived."

    monkeypatch.setattr(pedal, "list_slots", lambda bank=0: dict(names))
    monkeypatch.setattr(pedal, "push", push)
    return pushes


@pytest.fixture
def local(tmp_path, monkeypatch, sent):
    monkeypatch.setenv(config.DATA_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app = create_app(Library(tmp_path / "lib.sqlite3"), caller_factory=lambda: FakeClaude(BLOCKS))
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        client.post("/api/guitars", json={"name": "Strat", "pickups": "SSS"})
        yield client


def _result(client, tool, **arguments):
    response = client.post("/mcp", headers=HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments}})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _call(client, tool, **arguments):
    result = _result(client, tool, **arguments)
    assert not result.get("isError"), result
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


def _error(client, tool, **arguments):
    result = _result(client, tool, **arguments)
    assert result.get("isError"), result
    return result["content"][0]["text"]


def _song(client, title):
    made = _call(client, "new_blank_song", title=title)["made"]
    return made["id"], made["version"]["id"]


def _allow(client, on=True):
    response = client.put("/api/mcp/pedal", json={"enabled": on})
    assert response.status_code == 200 and response.json()["pedal_writes"] is on


def test_reading_the_pedal_needs_no_permission(local):
    slots = _call(local, "list_pedal_slots")["slots"]
    assert slots[:2] == [{"slot": "1A", "name": "Clean"}, {"slot": "1B", "name": "Crunch"}]


def test_sending_is_off_until_the_owner_turns_it_on(local, sent):
    _, version = _song(local, "Thunderstruck")
    assert "turned off" in _error(local, "send_to_pedal", version_id=version, slot="1B")
    assert sent == []


def test_a_send_asks_first_then_goes_with_the_code(local, sent):
    _allow(local)
    _, version = _song(local, "Thunderstruck")
    asked = _call(local, "send_to_pedal", version_id=version, slot="1b")
    assert asked["needs_confirmation"] and sent == []
    assert "1B" in asked["will_do"] and "Crunch" in asked["will_do"]

    # A code is for that send only, and works once.
    assert "doesn't match" in _error(local, "send_to_pedal", version_id=version, slot="1C",
                                     confirm=asked["confirm"])
    asked = _call(local, "send_to_pedal", version_id=version, slot="1B")
    done = _call(local, "send_to_pedal", version_id=version, slot="1B",
                 confirm=asked["confirm"].lower())
    assert done["status"] == "done" and sent == [(1, "Thunderstruck")]
    assert "doesn't match" in _error(local, "send_to_pedal", version_id=version, slot="1B",
                                     confirm=asked["confirm"])
    assert _call(local, "get_library")["songs"][0]["pedal_slot"] == "1B"

    activity = local.get("/api/mcp").json()["activity"]
    assert activity[0]["detail"] == "Sent Thunderstruck to pedal slot 1B"
    assert activity[0]["assistant"] == "Assistant on this computer"


def test_a_set_goes_in_play_order(local, sent):
    _allow(local)
    a, _ = _song(local, "Back in Black")
    b, _ = _song(local, "Hells Bells")
    friday = _call(local, "create_set", name="Friday", song_ids=[b, a])["id"]
    asked = _call(local, "send_set_to_pedal", set_id=friday, start_slot="1C")
    assert "1C: \"Hells Bells\" replaces \"Lead\"" in asked["will_do"]
    assert "1D: \"Back in Black\" replaces \"Ambient\"" in asked["will_do"]
    done = _call(local, "send_set_to_pedal", set_id=friday, start_slot="1C",
                 confirm=asked["confirm"])
    assert done["status"] == "done" and sent == [(2, "Hells Bells"), (3, "Back in Black")]
    last = pedal.slot_label(xl.SLOT_COUNT - 1)
    assert "run past" in _error(local, "send_set_to_pedal", set_id=friday, start_slot=last)
    assert "no slot 99Z" in _error(local, "send_set_to_pedal", set_id=friday, start_slot="99Z")


def test_restore_lists_backups_then_puts_one_back(local, sent, monkeypatch):
    _, version = _song(local, "Thunderstruck")
    assert _call(local, "restore_slot", slot="1A")["backups"] == []

    # What two earlier sends found in slot 1A.
    backups = config.backups_dir()
    for stamp, name in (("20261128-201500", "Clean"), ("20261130-091000", "Thunderstruck")):
        (backups / f"slot-000-{stamp}.msgpack").write_bytes(b"\x80")
        (backups / f"slot-000-{stamp}.json").write_text(json.dumps({"name": name}))
    (backups / "slot-001-20261130-091000.msgpack").write_bytes(b"\x80")  # another slot
    listed = _call(local, "restore_slot", slot="1A")["backups"]
    assert [b["name"] for b in listed] == ["Thunderstruck", "Clean"]
    assert listed[1] == {"backup": "slot-000-20261128-201500.msgpack", "name": "Clean",
                         "saved": "2026-11-28 20:15"}

    assert "turned off" in _error(local, "restore_slot", slot="1A", backup=listed[1]["backup"])
    _allow(local)
    assert "isn't a backup of slot 1A" in _error(
        local, "restore_slot", slot="1A", backup="slot-001-20261130-091000.msgpack")

    record = local.get(f"/api/versions/{version}").json()
    hlx, _ = engine.build_preset(record["chain"])
    hlx["data"]["meta"]["name"] = "Clean"
    monkeypatch.setattr(pedal, "archived_hlx", lambda backup: hlx)
    asked = _call(local, "restore_slot", slot="1A", backup=listed[1]["backup"])
    assert "2026-11-28 20:15" in asked["will_do"] and sent == []
    done = _call(local, "restore_slot", slot="1A", backup=listed[1]["backup"],
                 confirm=asked["confirm"])
    assert done["status"] == "done", done
    assert sent == [(0, "Clean")]


def test_import_from_pedal(local, monkeypatch):
    _, version = _song(local, "Thunderstruck")
    record = local.get(f"/api/versions/{version}").json()
    hlx, _ = engine.build_preset(record["chain"])
    monkeypatch.setattr(pedal, "read_preset", lambda slot, bank=0: hlx)
    made = _call(local, "import_from_pedal", slot="2A", title="From the pedal")
    assert made["status"] == "done" and made["made"]["title"] == "From the pedal"


def test_only_the_owner_turns_sending_on(local, monkeypatch):
    from stompxl import users

    monkeypatch.setattr(users, "is_guest", lambda: True)
    assert local.put("/api/mcp/pedal", json={"enabled": True}).status_code == 403


def test_activity_keeps_the_newest(local, monkeypatch):
    monkeypatch.setattr(mcp_activity, "KEEP", 3)
    for n in range(5):
        mcp_activity.record("Claude", "star", f"change {n}")
    assert [a["detail"] for a in mcp_activity.recent()] == ["change 4", "change 3", "change 2"]


def test_claude_desktop_extension(local, monkeypatch):
    import io
    import zipfile

    monkeypatch.setenv("SCG_HUB_PORT", "8780")
    response = local.get("/api/mcp/extension.mcpb")
    assert response.status_code == 200
    bundle = zipfile.ZipFile(io.BytesIO(response.content))
    assert sorted(bundle.namelist()) == ["manifest.json", "server/index.js"]
    manifest = json.loads(bundle.read("manifest.json"))
    assert manifest["server"]["mcp_config"]["env"] == {"SCG_PORT": "${user_config.port}"}
    assert manifest["user_config"]["port"]["default"] == 8780
    assert all(manifest[k] for k in ("manifest_version", "name", "version", "description",
                                     "author", "server"))
    assert manifest["version"].count(".") == 2
    assert local.get("/api/mcp").json()["local_url"] == "http://127.0.0.1:8780/mcp"
    assert "127.0.0.1" in mcp_bundle.BRIDGE_JS and mcp_server.PATH in mcp_bundle.BRIDGE_JS
