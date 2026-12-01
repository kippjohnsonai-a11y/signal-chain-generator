"""The pedal's IR store, against a fake pedal that speaks the request/reply layer."""

from __future__ import annotations

import hashlib
import math
import struct

import msgpack
import pytest

from stompxl.helixgen.device import irs
from stompxl.helixgen.device.frames import (
    CMD_CHUNK,
    CMD_DATA,
    PRIMARY,
    Frame,
    decode_command,
    encode_command,
)
from stompxl.helixgen.device.usb import DeviceError, Reply


def _samples(count: int, seed: float = 0.1) -> bytes:
    return struct.pack(f"<{count}f", *[math.sin(seed * (i + 1)) / (i + 1) for i in range(count)])


class FakePedal:
    """A Session stand-in holding 128 IR slots.

    A load only shows up in the list after ``write_delay`` more list reads, the
    way the real pedal is still writing flash after it says "accepted".
    """

    def __init__(self, held: dict[int, tuple[str, bytes]] | None = None, *, write_delay: int = 1,
                 corrupt: bool = False, busy_lists: int = 0):
        self.busy_lists = busy_lists
        self.slots: dict[int, tuple[str, bytes]] = dict(held or {})
        self.write_delay = write_delay
        self.corrupt = corrupt
        self.ops: list[int] = []
        self.frames_sent = 0
        self.closed = False
        self._presets_open = True
        self._txn = 1000
        self._incoming = bytearray()
        self._queue: list[Frame] = []
        self._pending: tuple[int, str, bytes] | None = None
        self._pending_reads = 0
        self.out_packet_size = 512
        self.peer_arg = None
        self.sent_since_peer = 0

        class _State:
            channel = PRIMARY

        self._state = _State()

    # -- what IrStore calls ----------------------------------------------------

    def next_txn(self) -> int:
        self._txn += 1
        return self._txn

    def close(self) -> None:
        self.closed = True

    def settle(self) -> int:
        return 0

    def list_presets(self, *, bank: int = 0) -> bytes:
        self.ops += [0, 1]
        return b""

    def command(self, *, op: int, target):
        self.ops.append(op)
        self.frames_sent += 1
        if op == irs.OP_CLEAR_IR:
            self.slots.pop(target[irs.K_SLOT], None)
        elif op == irs.OP_RENAME_IR:
            _name, data = self.slots[target[irs.K_SLOT]]
            self.slots[target[irs.K_SLOT]] = (target[irs.K_NAME].rstrip("\0"), data)
        elif op == irs.OP_IR_DESCRIPTOR:
            held = self.slots.get(target[irs.K_SLOT])
            return Reply(txn=0, status=0, payload={109: held[0] + "\0"} if held else None, raw=b"")
        return Reply(txn=0, status=0, payload=None, raw=b"")

    def _stream_command(self, *, op: int, target):
        self.ops.append(op)
        self.frames_sent += 1
        if op == irs.OP_LIST_IRS:
            if self._pending and self.busy_lists:
                self.busy_lists -= 1
                raise DeviceError("Bulk read failed: read timed out after 2000 ms")
            if self._pending:
                self._pending_reads += 1
                if self._pending_reads > self.write_delay:
                    slot, name, data = self._pending
                    self.slots[slot] = (name, data)
                    self._pending = None
            entries = [{112: slot, 109: name + "\0", 104: self._md5(data)}
                       for slot, (name, data) in sorted(self.slots.items())]
            return Reply(txn=0, status=0, payload=entries or None, raw=b""), b""
        if op == irs.OP_IR_SAMPLES:
            return Reply(txn=0, status=0, payload=self.slots[target[irs.K_SLOT]][1], raw=b""), b""
        raise AssertionError(op)

    def _md5(self, data: bytes) -> str:
        if self.corrupt:
            return "0" * 32
        return irs.stored_md5(data)

    # -- what DocumentWriter calls --------------------------------------------

    def _send(self, *, cmd: int, body: bytes, **_: object) -> None:
        assert cmd == CMD_DATA
        self.frames_sent += 1
        self._incoming += body
        if len(self._incoming) >= 8:
            _flag, _op, inner = struct.unpack_from("<HHI", self._incoming)
            if len(self._incoming) >= 8 + inner:
                _f, _o, payload = decode_command(bytes(self._incoming))
                self._incoming.clear()
                self._take_upload(payload)

    def _take_upload(self, payload: bytes) -> None:
        envelope = msgpack.unpackb(payload, raw=True, strict_map_key=False)
        assert envelope[100] == irs.OP_UPLOAD_IR
        self.ops.append(irs.OP_UPLOAD_IR)
        args = envelope[101]
        self.last_upload = args
        data = args[110]
        assert args[113] == irs.checksum(data)
        assert len(data) // 4 <= 256 * 2 ** args[115]
        self._pending = (args[112], args[109].decode().rstrip("\0"), data)
        self._pending_reads = 0
        reply = msgpack.packb({102: envelope[102], 103: 1, 104: None})
        self._queue.append(self._frame(encode_command(0, reply)))

    def _receive(self, **_: object) -> Frame:
        if self._queue:
            return self._queue.pop(0)
        return self._frame(b"", cmd=CMD_CHUNK)

    def _receive_matching(self, predicate, **_: object) -> Frame:
        while True:
            frame = self._receive()
            if predicate(frame):
                return frame

    @staticmethod
    def _frame(body: bytes, cmd: int = CMD_DATA) -> Frame:
        return Frame(src=PRIMARY.device, dst=PRIMARY.host, cmd=cmd, seq=0, arg=0, body=body,
                     declared_body_len=len(body))


def _store(pedal: FakePedal, opened: list | None = None) -> irs.IrStore:
    def open_session():
        if opened is not None:
            opened.append(1)
        return pedal

    return irs.IrStore(open_session, sleep=lambda _s: None)


def test_the_list_bootstraps_like_hx_edit_and_numbers_slots_from_zero():
    pedal = FakePedal({0: ("Cab One", _samples(1024)), 100: ("101 Tweed", _samples(2048))})
    with _store(pedal) as store:
        found = store.list()
    assert [(ir.slot, ir.name) for ir in found] == [(0, "Cab One"), (100, "101 Tweed")]
    assert pedal.ops[:6] == [254, 0, 1, 112, 13, 255]
    assert pedal.closed


def test_a_load_waits_for_the_list_and_checks_the_stored_bytes():
    pedal = FakePedal(write_delay=3)
    samples = _samples(2048)
    with _store(pedal) as store:
        stored = store.load(100, "101 Tweed Deluxe x", samples)
    assert stored.name == "101 Tweed Deluxe"  # 16 characters, as HX Edit keeps
    assert pedal.slots[100][1] == samples
    assert pedal.last_upload[114] == 1 and pedal.last_upload[115] == 3
    assert pedal.ops.index(irs.OP_UPLOAD_IR) < pedal.ops.index(254, pedal.ops.index(irs.OP_UPLOAD_IR))


def test_a_short_ir_declares_1024_samples():
    pedal = FakePedal()
    with _store(pedal) as store:
        store.load(3, "Short", _samples(500))
    assert pedal.last_upload[115] == 2


def test_reloading_the_same_name_empties_the_slot_first():
    pedal = FakePedal({5: ("Same", _samples(1024, 0.2))})
    with _store(pedal) as store:
        store.load(5, "Same", _samples(1024, 0.3))
    upload = pedal.ops.index(irs.OP_UPLOAD_IR)
    assert irs.OP_CLEAR_IR in pedal.ops[:upload]
    assert pedal.slots[5][1] == _samples(1024, 0.3)


def test_a_load_whose_bytes_dont_match_is_reported():
    pedal = FakePedal(corrupt=True)
    with _store(pedal) as store, pytest.raises(irs.IrError, match="not the samples"):
        store.load(1, "Cab", _samples(256))


def test_a_load_that_never_lands_says_so(monkeypatch):
    pedal = FakePedal(write_delay=10_000)
    ticks = iter(range(0, 1000, 5))
    store = irs.IrStore(lambda: pedal, sleep=lambda _s: None, clock=lambda: next(ticks))
    with store, pytest.raises(irs.IrError, match="still doesn't show"):
        store.load(1, "Cab", _samples(256))


def test_too_many_samples_are_refused_before_anything_is_sent():
    pedal = FakePedal()
    with _store(pedal) as store, pytest.raises(irs.IrError, match="at most 2048"):
        store.load(1, "Long", _samples(2049))
    assert irs.OP_UPLOAD_IR not in pedal.ops and not pedal.ops


def test_clear_rename_and_read_back():
    data = _samples(1024)
    pedal = FakePedal({7: ("Old", data)})
    with _store(pedal) as store:
        assert store.read(7) == ("Old", data)
        assert store.read(8) is None
        assert store.rename(7, "New name").name == "New name"
        store.clear(7)
        assert store.list() == []


def test_the_session_is_recycled_before_the_sequence_wraps():
    pedal = FakePedal()
    opened: list = []
    with _store(pedal, opened) as store:
        pedal.frames_sent = 190
        store.list()
    assert len(opened) == 2


def test_a_list_that_times_out_while_the_pedal_writes_is_retried_in_a_fresh_session():
    pedal = FakePedal(busy_lists=2)
    opened: list = []
    with _store(pedal, opened) as store:
        stored = store.load(4, "Cab", _samples(512))
    assert stored.name == "Cab"
    assert len(opened) == 3


def test_a_load_after_a_read_starts_from_a_fresh_session():
    pedal = FakePedal({0: ("Allure", _samples(1024))})
    opened: list = []
    with _store(pedal, opened) as store:
        store.list()
        store.read(0)
        store.load(0, "Inch off Edge", _samples(1024, 0.4))
    assert len(opened) == 2
    assert pedal.slots[0][0] == "Inch off Edge"


def test_checksum_and_md5_match_the_measured_rules():
    words = b"".join(w.to_bytes(4, "little") for w in (0x1000_0000, 0x2000_0000, 0xF000_0000, 1))
    assert irs.checksum(words) == 0x2000_0001
    samples = _samples(1024)
    assert irs.stored_md5(samples) == hashlib.md5(samples).hexdigest()
    assert irs.stored_md5(_samples(1000)) == hashlib.md5(_samples(1000) + b"\0" * 96).hexdigest()


def test_the_upload_envelope_carries_samples_as_str16():
    body = irs.encode_upload(1005, 4, "Cab", _samples(1024))
    envelope = msgpack.unpackb(body, raw=True, strict_map_key=False)
    assert envelope[102] == 1005 and envelope[100] == 9
    args = envelope[101]
    assert list(args) == [112, 113, 109, 114, 115, 123, 124, 125, 110]
    assert args[109] == b"Cab\0" and len(args[110]) == 4096
    assert b"\xda\x10\x00" in body  # str16, 4096 bytes


def _wav(samples: list[float], *, rate: int = 48_000, bits: int = 32, tag: int = 3, channels: int = 1) -> bytes:
    if tag == 3:
        frames = struct.pack(f"<{len(samples) * channels}f", *[s for s in samples for _ in range(channels)])
    else:
        frames = b"".join(int(s * 32767).to_bytes(2, "little", signed=True) * channels for s in samples)
    fmt = struct.pack("<HHIIHH", tag, channels, rate, rate * channels * bits // 8, channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(frames)) + frames
    return b"RIFF" + struct.pack("<I", len(body)) + body


def test_a_nam_lite_wav_goes_through_byte_for_byte():
    # The NAM converter's files hold weights, not audio: any change breaks the capture.
    words = list(range(2048))
    frames = struct.pack("<2048I", *words)
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 3, 1, 48000, 48000 * 4, 4, 32)
    body = b"WAVE" + fmt + struct.pack("<4sI", b"data", len(frames)) + frames
    wav = struct.pack("<4sI", b"RIFF", len(body)) + body
    assert irs.wav_samples(wav) == (frames, "")


def test_a_cab_ir_is_converted_like_hx_edit_does():
    impulse = [1.0] + [0.0] * 4409
    samples, note = irs.wav_samples(_wav(impulse, rate=44_100, bits=16, tag=1, channels=2))
    assert "left channel" in note and "44100 Hz" in note and "2048" in note
    values = struct.unpack(f"<{len(samples) // 4}f", samples)
    assert len(values) == 2048 and values[0] > 0.8
    assert values[-1] == 0.0


def test_a_short_48k_pcm_wav_keeps_its_length():
    samples, note = irs.wav_samples(_wav([0.5, -0.5, 0.25], bits=16, tag=1))
    assert note == "" and len(samples) == 12


def test_write_wav_reads_back():
    data = _samples(2048)
    assert irs.wav_samples(irs.write_wav(data)) == (data, "")


def test_not_a_wav_is_refused():
    with pytest.raises(irs.IrError):
        irs.wav_samples(b"hello")
