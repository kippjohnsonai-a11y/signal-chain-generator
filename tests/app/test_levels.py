"""Even out levels across a set: the settings estimate, the plan, and Apply."""

from stompxl import edit, engine, levels

from .test_server import _wait, client  # noqa: F401 - pytest fixture


def _song(client, title):  # noqa: F811
    state = client.get("/api/state").json()
    guitars = state.get("guitars") or []
    gid = guitars[0]["id"] if guitars else client.post(
        "/api/guitars", json={"name": "Strat", "pickups": "SSS"}).json()["id"]
    job = client.post("/api/generate", json={"song": title, "guitar_id": gid,
                                             "rig_id": state["rigs"][0]["id"]}).json()
    return _wait(client, job["job_id"])


def _set(client, name, song_ids):  # noqa: F811
    folder = client.post("/api/folders", json={"name": name}).json()["id"]
    client.put(f"/api/sets/{folder}/songs", json={"song_ids": song_ids})
    return folder


def _record(client, version_id):  # noqa: F811
    record = client.get(f"/api/versions/{version_id}").json()
    record["preset"], _ = engine.build_preset(record["chain"])
    return record


def _edited(record, edits):
    chain, _ = edit.apply_edits(record["chain"], record["preset"], edits)
    preset, _ = engine.build_preset(chain)
    return chain, preset


def test_output_and_boost_move_the_estimate(client):  # noqa: F811
    first = _song(client, "Enter Sandman by Metallica")
    record = _record(client, first["version_id"])
    base = levels.estimate(record["chain"], record["preset"])
    assert base["notes"] == [] or all("boost" not in n for n in base["notes"])

    chain, preset = _edited(record, [{"io": "output", "parameter": "gain", "value": 4}])
    assert levels.estimate(chain, preset)["db"] == round(base["db"] + 4, 1)

    gain = next(b["index"] for b in record["view"]["blocks"] if b["model"] == "Gain")
    names = [s["name"] for s in record["view"]["snapshots"]]
    # The app's solo boost has no snapshot on/off; switching it on for good
    # (as an imported preset can) makes every snapshot hot.
    chain, preset = _edited(record, [{"block": gain, "enabled": True}])
    hot = levels.estimate(chain, preset)
    assert hot["db"] > base["db"] + 3
    assert any("volume boost" in n for n in hot["notes"]), hot["notes"]
    assert any(n in hot["notes"][0] for n in names)


def test_a_doubled_cut_is_named():  # the "420 Hz cut twice" case
    cat = engine.catalog()
    chain = {"blocks": [
        {"model": "Parametric", "parameters": {"LowFreq": 420.0, "LowGain": -5.0,
                                               "MidFreq": 420.0, "MidGain": -5.0}},
    ], "snapshots": []}
    preset, _ = engine.build_preset(chain, cat)
    est = levels.estimate(chain, preset, cat)
    assert est["db"] < -2
    assert any("420 Hz is cut twice" in n for n in est["notes"]), est["notes"]


def test_a_hard_gate_is_flagged():
    chain = {"blocks": [{"model": "Simple EQ", "parameters": {}}], "snapshots": [],
             "input": {"noiseGate": True, "threshold": -30.0, "decay": 0.5}}
    preset, _ = engine.build_preset(chain)
    assert any("chops sustain" in n for n in levels.estimate(chain, preset)["notes"])


def _row(song_id, db, output=0.0):
    return {"song_id": song_id, "title": str(song_id), "version_id": song_id,
            "estimate": {"db": db, "output_db": output}}


def test_plan_matches_the_middle_or_a_reference():
    rows = [_row(1, 0.0), _row(2, 6.0), _row(3, -3.0)]
    plan = levels.plan(rows)
    assert plan["target"] == 0.0
    assert [r["change"] for r in plan["rows"]] == [0.0, -6.0, 3.0]
    plan = levels.plan(rows, reference=2)
    assert [r["change"] for r in plan["rows"]] == [6.0, 0.0, 6.0]
    # The Output block stops at +6 dB: say so instead of pretending.
    assert "short" not in plan["rows"][0]
    assert "short" in levels.plan([_row(1, -10.0, output=2.0), _row(2, 0.0)], reference=2)["rows"][0]


def test_measurements_replace_estimates_once_two_are_in():
    rows = [_row(1, 0.0), _row(2, 6.0), _row(3, -3.0)]
    one = levels.plan(rows, measured={1: -20.0})
    assert one["source"] == "estimate"
    two = levels.plan(rows, measured={1: -20.0, 3: -14.0})
    assert two["source"] == "measured"
    by_id = {r["song_id"]: r for r in two["rows"]}
    assert by_id[2]["source"] == "not measured" and by_id[2]["change"] == 0.0
    assert by_id[1]["change"] == 3.0 and by_id[3]["change"] == -3.0
    # Small differences are left alone.
    assert levels.plan([_row(1, 0.0), _row(2, 0.8)])["rows"][1]["change"] == 0.0


def test_level_a_set_end_to_end(client):  # noqa: F811
    a = _song(client, "Enter Sandman by Metallica")
    b = _song(client, "Back in Black by AC/DC")
    hot = client.post(f"/api/versions/{b['version_id']}/edit", json={
        "edits": [{"io": "output", "parameter": "gain", "value": 5}], "rehearsal": True}).json()
    folder = _set(client, "Friday", [a["song_id"], b["song_id"]])

    plan = client.post(f"/api/sets/{folder}/levels", json={"reference": a["song_id"]}).json()
    assert plan["source"] == "estimate"
    rows = {r["song_id"]: r for r in plan["rows"]}
    assert rows[b["song_id"]]["version_id"] == hot["version_id"]
    assert rows[b["song_id"]]["change"] == -5.0 and rows[a["song_id"]]["change"] == 0.0

    res = client.post(f"/api/sets/{folder}/levels/apply", json={"changes": [
        {"version_id": rows[b["song_id"]]["version_id"], "change_db": -5.0}]}).json()
    [made] = res["versions"]
    assert made["from"] == 5.0 and made["to"] == 0.0 and res["label"].startswith("Levelled ")
    song = client.get(f"/api/songs/{b['song_id']}").json()
    assert song["favorite_version_id"] == made["version_id"]
    after = client.post(f"/api/sets/{folder}/levels", json={}).json()
    assert all(r["change"] == 0.0 for r in after["rows"])

    other = _set(client, "Other", [a["song_id"]])
    refused = client.post(f"/api/sets/{other}/levels/apply", json={"changes": [
        {"version_id": made["version_id"], "change_db": 1.0}]})
    assert refused.status_code == 400
