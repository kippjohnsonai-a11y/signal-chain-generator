"""IRs on the pedal from the app: the pedal layer and the endpoints."""

from __future__ import annotations

import base64

import pytest

from stompxl import config, namlib, pedal
from stompxl.helixgen.device import irs

from tests.test_device_irs import FakePedal, _samples, _wav
from .test_server import _wait, client  # noqa: F401 - fixture


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.setenv(config.DATA_DIR_ENV, str(tmp_path))
    device = FakePedal({4: ("Old cab", _samples(1024, 0.7))})
    monkeypatch.setattr(pedal, "_ir_store", lambda: irs.IrStore(lambda: device, sleep=lambda _s: None))
    return device


def test_loading_over_a_slot_saves_what_it_held_first(fake):
    result = pedal.ir_load([(5, "New cab", _samples(1024, 0.2))])
    assert [ir["name"] for ir in result["loaded"]] == ["New cab"]
    assert result["backups"][0].startswith("ir-slot-005-Old cab-")
    saved = (config.backups_dir() / result["backups"][0]).read_bytes()
    assert irs.wav_samples(saved)[0] == _samples(1024, 0.7)
    assert [(ir["slot"], ir["name"]) for ir in result["irs"]] == [(5, "New cab")]


def test_the_same_ir_again_is_skipped(fake):
    pedal.ir_load([(9, "Cab", _samples(512))])
    uploads = fake.ops.count(irs.OP_UPLOAD_IR)
    again = pedal.ir_load([(9, "Cab", _samples(512))])
    assert again["skipped"] == [{"slot": 9, "name": "Cab"}] and not again["loaded"]
    assert fake.ops.count(irs.OP_UPLOAD_IR) == uploads


def test_clear_keeps_a_copy(fake):
    result = pedal.ir_clear(5)
    assert result["irs"] == [] and len(result["backups"]) == 1


def test_endpoints(client, fake, monkeypatch, tmp_path):  # noqa: F811 - fixture
    listed = _wait(client, client.post("/api/irs/list").json()["job_id"])
    assert listed["irs"][0]["slot"] == 5

    wav = base64.b64encode(_wav([1.0] + [0.0] * 99, rate=44_100, bits=16, tag=1)).decode()
    done = _wait(client, client.post("/api/irs/load", json={"slot": 12, "name": "My cab", "wav": wav}).json()["job_id"])
    assert done["loaded"][0] == {"slot": 12, "name": "My cab", "md5": done["loaded"][0]["md5"]}
    assert client.post("/api/irs/load", json={"slot": 129, "wav": wav}).status_code == 400
    assert client.post("/api/irs/load", json={"slot": 3, "wav": base64.b64encode(b"nope").decode()}).status_code == 400

    renamed = _wait(client, client.post("/api/irs/12/rename", json={"name": "Better"}).json()["job_id"])
    assert any(ir["name"] == "Better" for ir in renamed["irs"])
    cleared = _wait(client, client.post("/api/irs/12/clear").json()["job_id"])
    assert all(ir["slot"] != 12 for ir in cleared["irs"])

    monkeypatch.setattr(namlib, "ir_dir", lambda: tmp_path / "HX IRs")
    assert client.post("/api/irs/load-nam").status_code == 409
    (tmp_path / "HX IRs").mkdir()
    (tmp_path / "HX IRs" / "101 Tweed Deluxe.wav").write_bytes(irs.write_wav(_samples(2048)))
    (tmp_path / "HX IRs" / "notes.wav").write_bytes(b"ignored: no slot")
    loaded = _wait(client, client.post("/api/irs/load-nam").json()["job_id"])
    assert loaded["loaded"][0]["slot"] == 101 and loaded["loaded"][0]["name"] == "101 Tweed Deluxe"
    assert fake.slots[100][1] == _samples(2048)
