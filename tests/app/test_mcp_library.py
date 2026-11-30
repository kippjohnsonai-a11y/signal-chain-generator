"""The MCP tools that add to the library: chains, edits, set lists, stars, levels."""

import json

import pytest
from fastapi.testclient import TestClient

from stompxl import config, mcp_server
from stompxl.db import Library
from stompxl.server import create_app

from .test_engine import FakeClaude
from .test_server import BLOCKS

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json",
           "mcp-protocol-version": "2025-06-18"}


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv(config.DATA_DIR_ENV, str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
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


def _blank(client, title):
    made = _call(client, "new_blank_song", title=title, artist="AC/DC")["made"]
    return made["id"], made["version"]["id"]


def test_generate_waits_for_the_job_and_shows_the_chain(local):
    made = _call(local, "generate_chain", song="Thunderstruck by AC/DC")
    assert made["status"] == "done", made
    song = made["made"]
    assert song["version"]["chain"]["blocks"]
    assert [s["id"] for s in _call(local, "get_library")["songs"]] == [song["id"]]

    again = _call(local, "refine_version", version_id=song["version"]["id"],
                  feedback="less gain")
    assert again["status"] == "done"
    assert again["made"]["version"]["id"] != song["version"]["id"]
    assert len(again["made"]["versions"]) == 2  # the old version stays


def test_a_slow_job_hands_back_its_id(local, monkeypatch):
    monkeypatch.setattr(mcp_server, "JOB_WAIT_SECONDS", 0.0)
    started = _call(local, "generate_chain", song="Highway to Hell")
    assert started["status"] == "running" and "get_job" in started["next"]
    monkeypatch.setattr(mcp_server, "JOB_WAIT_SECONDS", 30.0)
    done = _call(local, "get_job", job_id=started["job_id"])
    assert done["status"] == "done" and done["made"]["title"]


def test_without_an_ai_key_it_says_to_build_by_hand(local, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert "new_blank_song" in _error(local, "generate_chain", song="Thunderstruck")


def test_build_by_hand_then_pick_the_version(local):
    song_id, first = _blank(local, "Back in Black")
    models = _call(local, "list_models", search="Minotaur")
    assert models["count"] >= 1 and "parameters" in models["models"][0]

    preview = _call(local, "edit_version", version_id=first, dry_run=True, edits=[
        {"io": "output", "parameter": "gain", "value": -3}, {"tempo": 94}])
    assert preview["saved"] is False and len(preview["changes"]) == 2
    assert len(_call(local, "get_song", song_id=song_id)["versions"]) == 1

    saved = _call(local, "edit_version", version_id=first, edits=[
        {"insert": 0, "model": "Minotaur"}, {"tempo": 94}])
    song = _call(local, "get_song", song_id=song_id)
    assert len(song["versions"]) == 2
    assert song["version"]["id"] == saved["version_id"]  # no favorite yet: the newest plays
    edited = next(v for v in song["versions"] if v["id"] == saved["version_id"])
    assert edited["label"] == "AI assistant edit"

    assert song["version"]["chain"]["blocks"][0]["model"].startswith("Minotaur")
    _call(local, "set_open_version", song_id=song_id, version_id=first)
    assert _call(local, "get_song", song_id=song_id)["version"]["id"] == first
    _call(local, "edit_version", version_id=first, edits=[{"tempo": 100}])
    assert _call(local, "get_song", song_id=song_id)["version"]["id"] == first  # favorite wins

    assert _error(local, "edit_version", version_id=first, edits=[{"remove": 40}])
    other_id, _ = _blank(local, "Hells Bells")
    assert "another song" in _error(local, "set_open_version", song_id=other_id,
                                    version_id=first)


def test_set_lists_and_stars(local):
    a, _ = _blank(local, "Back in Black")
    b, _ = _blank(local, "Thunderstruck")
    made = _call(local, "create_set", name="Friday", song_ids=[b, a])
    assert [s["title"] for s in made["songs"]] == ["Thunderstruck", "Back in Black"]

    reordered = _call(local, "set_set_songs", set_id=made["id"], song_ids=[a])
    assert [s["song_id"] for s in reordered["songs"]] == [a]
    assert len(_call(local, "get_library")["songs"]) == 2  # dropped from the set, not deleted
    assert _call(local, "rename_set", set_id=made["id"], name="Saturday")["name"] == "Saturday"
    assert "999" in _error(local, "set_set_songs", set_id=made["id"], song_ids=[999])
    assert "No such set" in _error(local, "rename_set", set_id=999, name="x")

    _call(local, "star_song", song_id=b)
    starred = {s["id"]: s["starred"] for s in _call(local, "get_library")["songs"]}
    assert starred == {a: False, b: True}


def test_even_out_a_set(local):
    a, _ = _blank(local, "Back in Black")
    b, vb = _blank(local, "Thunderstruck")
    hot = _call(local, "edit_version", version_id=vb,
                edits=[{"io": "output", "parameter": "gain", "value": 6}])
    _call(local, "set_open_version", song_id=b, version_id=hot["version_id"])
    friday = _call(local, "create_set", name="Friday", song_ids=[a, b])["id"]

    plan = _call(local, "estimate_set_levels", set_id=friday)
    changes = {s["song_id"]: s["output_change_db"] for s in plan["songs"]}
    assert changes[b] < 0 or changes[a] > 0

    applied = _call(local, "apply_set_levels", set_id=friday)
    assert applied["versions"] and applied["label"].startswith("Levelled ")
    after = _call(local, "estimate_set_levels", set_id=friday)
    assert all(s["output_change_db"] == 0.0 for s in after["songs"])
    assert _call(local, "apply_set_levels", set_id=friday)["versions"] == []


def test_explain_a_block(local):
    _, version = _blank(local, "Back in Black")
    explained = _call(local, "explain_block", version_id=version, block=0)
    assert explained["status"] == "done" and explained["explanation"]["summary"]
    # Asked once, then remembered: the second time needs no job.
    assert "job_id" not in _call(local, "explain_block", version_id=version, block=0)


def test_gig_prompt(local):
    response = local.post("/mcp", headers=HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "prompts/get",
        "params": {"name": "gig_set", "arguments": {"gig": "Friday at the Elks"}}})
    text = response.json()["result"]["messages"][0]["content"]["text"]
    assert "Friday at the Elks" in text and "create_set" in text
