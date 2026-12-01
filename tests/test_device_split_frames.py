"""One USB transfer can carry several frames, and none of them may be lost (#148)."""

from __future__ import annotations

from types import SimpleNamespace

from stompxl.helixgen.device.frames import CMD_CHUNK, CMD_DATA, split_frames
from stompxl.helixgen.device.usb import Session

# Read at +18.125 s in #148: a credit, then the 17-byte reply to END, padded to 36.
CREDIT_THEN_REPLY = bytes.fromhex(
    "08000018ef03011000a400085c230000"
    "19000018ef03011000a50004" "6e230000" + "01000000" "09000000" "83" + "00" * 15)


def test_a_credit_and_a_reply_in_one_read_are_both_kept():
    frames = split_frames(CREDIT_THEN_REPLY)
    assert [f.cmd for f in frames] == [CMD_CHUNK, CMD_DATA]
    assert len(frames[1].body) == 17


def test_two_credits_in_one_read():
    raw = bytes.fromhex("08000018ef0301100096000833190000" "08000018ef03011000970008331b0000")
    assert [f.arg for f in split_frames(raw)] == [0x1933, 0x1B33]


def test_padding_after_the_last_frame_is_not_a_frame():
    assert len(split_frames(bytes.fromhex("08000018ef0301100096000833190000") + b"\0" * 20)) == 1


class _USBError(Exception):
    pass


class _Device:
    def __init__(self, reads: list[bytes]):
        self.reads = list(reads)

    def read(self, _endpoint, _size, _timeout):
        if not self.reads:
            raise _USBError("timed out")
        return self.reads.pop(0)


def test_the_session_hands_out_every_frame_of_a_transfer():
    usb = SimpleNamespace(core=SimpleNamespace(USBError=_USBError))
    session = Session(_Device([CREDIT_THEN_REPLY]), SimpleNamespace(), usb_module=usb)
    reply = session._receive_matching(lambda f: bool(f.body))
    assert len(reply.body) == 17
    assert session.peer_arg == 0x236E
