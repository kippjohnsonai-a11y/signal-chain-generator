"""The pedal's impulse response (IR) store: list, load, rename, clear, read back.

HX Edit's IR Manager talks to the pedal with the same request/reply protocol as
presets (see ``docs/helixgen/usb_protocol.md``). The opcodes and their fields
come from tonepush (https://github.com/crmne/tonepush, MIT licence), whose
``PROTOCOL.md`` records them as measured against an HX Stomp on firmware 3.80:

=====  ==========================================  =================================
op     meaning                                     target
=====  ==========================================  =================================
13     list the IR slots                           ``{101: 2}`` -> ``[{112, 109, 104}]``
9      load an IR into a slot (completes later)    ``{112, 113, 109, 114, 115, ..., 110}``
10     rename an IR                                ``{112: slot, 109: name}``
15     empty a slot                                ``{112: slot}``
12     read one slot's descriptor                  ``{112: slot}``
11     read one slot's samples                     ``{112: slot, 101: 2}``
254    END: closes an IR transfer                  ``{}``
255    BEGIN                                       ``{}``
112    READY                                       ``nil``
=====  ==========================================  =================================

Slots are **zero-based on the wire**; HX Edit shows slot 0 as 1. Everything in
this module speaks wire slots; the app adds one for people.

What the pedal stores is 48 kHz mono float32, at most 2048 samples. ``114 x 256 x
2**115`` declares the stored length; shorter data is zero-padded, and data longer
than declared wedges the pedal until its power is pulled, so the length is
checked here before anything is sent. Key 113 is the samples summed as
little-endian u32 words, wrapping. The list's key 104 is the MD5 of the stored
(padded) bytes, which makes a load verifiable end to end.

A load answers "accepted" (status 1), not "done": the pedal writes flash
afterwards. HX Edit sends END and re-reads the list, and starting the next flash
write before the name shows up is what wedges the pedal, so every write here
waits for the list to show its result.
"""

from __future__ import annotations

import hashlib
import logging
import math
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

import msgpack

logger = logging.getLogger(__name__)

OP_UPLOAD_IR: Final = 9
OP_RENAME_IR: Final = 10
OP_IR_SAMPLES: Final = 11
OP_IR_DESCRIPTOR: Final = 12
OP_LIST_IRS: Final = 13
OP_CLEAR_IR: Final = 15
OP_READY: Final = 112
OP_END: Final = 254
OP_BEGIN: Final = 255

K_ARGS: Final = 101
KEY_PAYLOAD: Final = 104
K_MD5: Final = 104
K_NAME: Final = 109
K_SAMPLES: Final = 110
K_SLOT: Final = 112
K_CHECKSUM: Final = 113
K_LENGTH_MULTIPLIER: Final = 114
K_LENGTH_CODE: Final = 115

#: IR slots on an HX Stomp / Stomp XL.
SLOTS: Final = 128
SAMPLE_RATE: Final = 48_000
MAX_SAMPLES: Final = 2048
#: Samples faded out when a long IR is cut to fit (HX Edit fades 120).
FADE_SAMPLES: Final = 120
#: HX Edit keeps an IR's name to 16 characters.
NAME_CHARS: Final = 16

#: How long a flash write may take to show up in the list.
WRITE_WAIT_S: Final = 30.0
POLL_INTERVAL_S: Final = 0.4
#: Quiet time after END before the first poll: tonepush measured ~300 ms from
#: "accepted" to "done" for a deferred write.
WRITE_SETTLE_S: Final = 1.0
#: Pause before a fresh session when a poll timed out mid-write.
BUSY_RETRY_S: Final = 1.0
#: Frames one IR load can spend: its ~17 units of two frames, the bootstrap's
#: listings and a few polls. A session is recycled before a load rather than
#: letting the sequence byte wrap mid-transfer.
FRAMES_PER_LOAD: Final = 110


class IrError(RuntimeError):
    pass


@dataclass(frozen=True)
class IrSlot:
    """One occupied IR slot. ``slot`` is the wire (zero-based) slot."""

    slot: int
    name: str
    md5: str = ""


def clean_name(name: str) -> str:
    """The name as the pedal will keep it: printable ASCII, 16 characters."""
    text = "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in name).strip()
    return text[:NAME_CHARS].rstrip() or "IR"


def checksum(samples: bytes) -> int:
    """Key 113: the samples summed as little-endian u32 words, wrapping."""
    total = 0
    for (word,) in struct.iter_unpack("<I", samples[: len(samples) // 4 * 4]):
        total = (total + word) & 0xFFFFFFFF
    return total


def length_code(sample_count: int) -> int:
    """Key 115 for ``sample_count`` samples (key 114 is always 1, as HX Edit sends)."""
    if sample_count <= 0:
        raise IrError("An empty impulse response")
    if sample_count <= 1024:
        return 2
    if sample_count <= MAX_SAMPLES:
        return 3
    raise IrError(f"{sample_count} samples won't fit: the pedal stores at most {MAX_SAMPLES}")


def stored_md5(samples: bytes) -> str:
    """The MD5 the list will report once ``samples`` are stored (zero-padded)."""
    count = len(samples) // 4
    stored = 256 * 2 ** length_code(count) * 4
    return hashlib.md5(samples + b"\0" * (stored - len(samples))).hexdigest()


def _str_header(length: int) -> bytes:
    # The device's own framing: str16 across 32..65535 rather than minimised.
    if length < 32:
        return bytes([0xA0 | length])
    if length < 65536:
        return bytes([0xDA]) + length.to_bytes(2, "big")
    return bytes([0xDB]) + length.to_bytes(4, "big")


def encode_upload(txn: int, slot: int, name: str, samples: bytes) -> bytes:
    """The op 9 envelope, keys in the order HX Edit sends them.

    The samples travel as a ``str16`` holding raw little-endian float32, the
    same way op 21 carries a preset; strings are NUL-terminated.
    """
    code = length_code(len(samples) // 4)
    out = bytearray([0x83, 0x66, 0xCD, (txn >> 8) & 0xFF, txn & 0xFF,
                     0x64, OP_UPLOAD_IR, 0x65, 0x89])
    for key, value in (
        (K_SLOT, slot), (K_CHECKSUM, checksum(samples)), (K_NAME, clean_name(name) + "\0"),
        (K_LENGTH_MULTIPLIER, 1), (K_LENGTH_CODE, code),
        (123, False), (124, False), (125, 0),
    ):
        out += msgpack.packb(key) + msgpack.packb(value, use_bin_type=False)
    out += msgpack.packb(K_SAMPLES) + _str_header(len(samples)) + samples
    return bytes(out)


def check_samples(samples: bytes) -> None:
    if len(samples) % 4:
        raise IrError("The IR ends partway through a sample")
    length_code(len(samples) // 4)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return str(value or "").rstrip("\0").strip()


def decode_list(payload: Any) -> list[IrSlot]:
    """The op 13 reply as occupied slots, in slot order. ``nil`` is no IRs at all."""
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise IrError("The pedal sent an IR list that isn't a list")
    found: dict[int, IrSlot] = {}
    for entry in payload:
        if not isinstance(entry, dict) or not isinstance(entry.get(K_SLOT), int):
            continue
        name = _text(entry.get(K_NAME))
        if name:
            found[entry[K_SLOT]] = IrSlot(entry[K_SLOT], name, _text(entry.get(K_MD5)).lower())
    return [found[slot] for slot in sorted(found)]


class IrStore:
    """IR operations over pedal sessions, recycling them before the sequence wraps.

    ``open_session`` returns a fresh :class:`~stompxl.helixgen.device.usb.Session`.
    Use as a context manager so the last session is closed.
    """

    def __init__(self, open_session: Callable[[], Any], *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self._open = open_session
        self._sleep = sleep
        self._clock = clock
        self.session = open_session()
        self._fresh_at = self.session.frames_sent
        self._ready = False

    def __enter__(self) -> IrStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None

    # -- plumbing ------------------------------------------------------------

    def _room(self, frames: int) -> None:
        """Start a fresh session if ``frames`` more would run into the sequence wrap."""
        from stompxl.helixgen.device.usb import SEQUENCE_BUDGET

        if self.session.frames_sent + frames >= SEQUENCE_BUDGET:
            logger.info("IRs: recycling the pedal session (%d frames sent)", self.session.frames_sent)
            self._recycle()

    def _recycle(self) -> None:
        self.session.close()
        self.session = self._open()
        self._fresh_at = self.session.frames_sent
        self._ready = False

    def _fresh(self) -> None:
        """Start an upload from a new session, as HX Edit's capture and the
        first-time list (which works) do.

        A second END/setlists/presets/READY/list/BEGIN run in a session that
        has already read samples is the one sequence nobody has seen work: the
        first load on hardware (Nov 30) timed out right after it.
        """
        if self.session.frames_sent > self._fresh_at:
            logger.info("IRs: fresh pedal session for the upload")
            self._recycle()

    def _command(self, op: int, target: Any) -> Any:
        reply = self.session.command(op=op, target=target)
        return None if reply is None else reply.payload

    def _stream(self, op: int, target: Any) -> Any:
        """A request whose reply may span pages (the list can run to several KB)."""
        from stompxl.helixgen.device.usb import STREAM_PREFIX, _parses_whole

        session = self.session
        session.settle()
        reply, preamble = session._stream_command(op=op, target=target)
        if reply is not None:
            return reply.payload
        head = preamble[STREAM_PREFIX:]
        data = head
        if not _parses_whole(head):
            data = head + session.read_stream(complete=lambda rest: _parses_whole(head + rest))
        envelope = msgpack.unpackb(data, raw=True, strict_map_key=False)
        if not isinstance(envelope, dict):
            raise IrError("The pedal's reply wasn't a reply")
        if envelope.get(103) == 255:
            raise IrError(f"The pedal refused op {op}")
        return _decode_keys(envelope.get(KEY_PAYLOAD))

    def _end(self) -> None:
        self._command(OP_END, {})

    def bootstrap(self) -> list[IrSlot]:
        """Bring the session to the state HX Edit leaves it in; returns the IR list.

        END, setlists, presets, READY, list IRs, BEGIN: tonepush found the pedal
        won't take an IR load without this sequence.
        """
        self._end()
        self.session._presets_open = False
        self.session.list_presets(bank=0)  # op 0 then op 1, as HX Edit sends them
        self._command(OP_READY, None)
        irs = decode_list(self._stream(OP_LIST_IRS, {K_ARGS: 2}))
        self._command(OP_BEGIN, {})
        self._ready = True
        return irs

    # -- reads ---------------------------------------------------------------

    def list(self) -> list[IrSlot]:
        self._room(40)
        if not self._ready:
            return self.bootstrap()
        return decode_list(self._stream(OP_LIST_IRS, {K_ARGS: 2}))

    def read(self, slot: int) -> tuple[str, bytes] | None:
        """``(name, float32 samples)`` stored in ``slot``, or ``None`` if it's empty."""
        from stompxl.helixgen.device.usb import parse_stream_preamble

        self._room(60)
        if not self._ready:
            self.bootstrap()
        descriptor = self._command(OP_IR_DESCRIPTOR, {K_SLOT: slot})
        self._end()  # the Stomp shows "transferring data" until it hears END
        name = _text(descriptor.get(K_NAME)) if isinstance(descriptor, dict) else ""
        if not name:
            return None
        session = self.session
        session.settle()
        reply, preamble = session._stream_command(op=OP_IR_SAMPLES, target={K_SLOT: slot, K_ARGS: 2})
        if reply is not None:
            samples = reply.payload if isinstance(reply.payload, bytes) else b""
        else:
            declared, first = parse_stream_preamble(preamble)
            samples = session._reassemble(declared, first)
        self._end()
        if not samples or len(samples) % 4:
            raise IrError(f"Slot {slot + 1} came back without whole samples")
        return name, samples

    # -- writes --------------------------------------------------------------

    def _wait(self, done: Callable[[list[IrSlot]], bool], *, settle_s: float = 0.0
              ) -> list[IrSlot] | None:
        """Poll the list until ``done`` accepts it.

        The pedal may not answer while it writes flash. A read that times out
        then is not a failure of the write: the session is replaced (a fresh
        one drains whatever was half sent) and polling carries on until the
        deadline. Only a timeout on the last chance is raised.
        """
        from stompxl.helixgen.device.usb import DeviceError

        deadline = self._clock() + WRITE_WAIT_S
        if settle_s:
            self._sleep(settle_s)
        while True:
            try:
                irs = self.list()
            except DeviceError as exc:
                if self._clock() >= deadline:
                    raise
                logger.warning("IRs: the list didn't answer while the pedal writes (%s); "
                               "trying again in a fresh session", exc)
                self._sleep(BUSY_RETRY_S)
                self._recycle()
                continue
            if done(irs):
                return irs
            if self._clock() >= deadline:
                return None
            self._sleep(POLL_INTERVAL_S)

    def load(self, slot: int, name: str, samples: bytes) -> IrSlot:
        """Write ``samples`` (48 kHz mono float32 LE) into ``slot`` and confirm it landed."""
        from stompxl.helixgen.device.usb import DeviceRefusedError
        from stompxl.helixgen.device.writer import DocumentWriter

        if not 0 <= slot < SLOTS:
            raise IrError(f"IR slots run 1 to {SLOTS}")
        check_samples(samples)
        name = clean_name(name)
        want_md5 = stored_md5(samples)

        self._fresh()
        self._room(FRAMES_PER_LOAD)
        held = self.bootstrap()
        if any(ir.slot == slot and ir.name == name for ir in held):
            # The list couldn't tell this load from the one already there, and
            # returning early stacks the next flash write onto this one.
            self.clear(slot, _bootstrapped=True)
            self._fresh()
            self._room(FRAMES_PER_LOAD)
            self.bootstrap()

        session = self.session
        txn = session.next_txn()
        writer = DocumentWriter(session)
        writer.write_envelope(encode_upload(txn, slot, name, samples), txn=txn,
                              what=f"op 9: IR slot {slot + 1}, {len(samples) // 4} samples")
        # The "accepted" reply may already be among the frames the writer held
        # while it waited for credits.
        reply = next((r for f in writer.strays if (r := _reply_to(f, txn))), None)
        if reply is None:
            frame = session._receive_matching(lambda f: _reply_to(f, txn) is not None)
            reply = _reply_to(frame, txn)
        if reply.status == 255:
            raise DeviceRefusedError(f"The pedal refused IR slot {slot + 1}", status=255,
                                     op=OP_UPLOAD_IR)
        self._end()

        def landed(irs: list[IrSlot]) -> bool:
            return any(ir.slot == slot and ir.name == name for ir in irs)

        irs = self._wait(landed, settle_s=WRITE_SETTLE_S)
        if irs is None:
            raise IrError(f"The pedal took the IR but slot {slot + 1} still doesn't show "
                          f"{name!r}. It may still be writing: wait, then check the list.")
        stored = next(ir for ir in irs if ir.slot == slot and ir.name == name)
        if stored.md5 and stored.md5 != want_md5:
            raise IrError(f"Slot {slot + 1} holds {name!r}, but not the samples that were sent")
        return stored

    def clear(self, slot: int, *, _bootstrapped: bool = False) -> None:
        if not 0 <= slot < SLOTS:
            raise IrError(f"IR slots run 1 to {SLOTS}")
        self._room(60)
        if not _bootstrapped and not self._ready:
            self.bootstrap()
        self._command(OP_CLEAR_IR, {K_SLOT: slot})
        self._end()
        if self._wait(lambda irs: all(ir.slot != slot for ir in irs)) is None:
            raise IrError(f"Slot {slot + 1} didn't empty")

    def rename(self, slot: int, name: str) -> IrSlot:
        if not 0 <= slot < SLOTS:
            raise IrError(f"IR slots run 1 to {SLOTS}")
        name = clean_name(name)
        self._room(60)
        if not self._ready:
            self.bootstrap()
        self._command(OP_RENAME_IR, {K_SLOT: slot, K_NAME: name + "\0"})
        irs = self._wait(lambda found: any(ir.slot == slot and ir.name == name for ir in found))
        if irs is None:
            raise IrError(f"Slot {slot + 1} didn't take the name {name!r}")
        return next(ir for ir in irs if ir.slot == slot)


def _reply_to(frame: Any, txn: int) -> Any:
    from stompxl.helixgen.device.usb import _reply_from_frame

    if not getattr(frame, "body", b""):
        return None
    reply = _reply_from_frame(frame)
    return reply if reply is not None and reply.txn == txn else None


def _decode_keys(value: Any) -> Any:
    """Turn a ``raw=True`` unpack back into text where it is text."""
    if isinstance(value, list):
        return [_decode_keys(v) for v in value]
    if isinstance(value, dict):
        return {k: _decode_keys(v) for k, v in value.items()}
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value
    return value


# -- WAV files ---------------------------------------------------------------


def wav_samples(data: bytes) -> tuple[bytes, str]:
    """A .wav file as the bytes the pedal stores, plus a note on any conversion.

    A 48 kHz mono float32 file of at most 2048 samples (what the NAM converter
    writes) goes through **byte for byte**: a NAM A2 Lite "IR" is the model's
    weights, so it must not be touched. Anything else is converted the way HX
    Edit does it: first channel, resampled to 48 kHz, cut to 2048 samples.
    """
    fmt, frames = _wav_chunks(data)
    tag, channels, rate, bits = fmt
    if tag == 3 and bits == 32 and channels == 1 and rate == SAMPLE_RATE and len(frames) <= MAX_SAMPLES * 4:
        if not frames:
            raise IrError("The .wav has no samples")
        return frames, ""
    samples = _decode_pcm(frames, tag, channels, bits)
    if not samples:
        raise IrError("The .wav has no samples")
    notes = []
    if channels > 1:
        notes.append("used the left channel")
    long = -(-len(samples) * SAMPLE_RATE // rate) > MAX_SAMPLES
    if rate != SAMPLE_RATE:
        samples = resample(samples, rate)  # stops at 2048 samples
        notes.append(f"resampled {rate} Hz to 48 kHz")
    if long:
        # Cut with a short fade, as HX Edit does, so the IR doesn't end on a click.
        samples = samples[:MAX_SAMPLES]
        for i in range(FADE_SAMPLES):
            samples[MAX_SAMPLES - FADE_SAMPLES + i] *= (FADE_SAMPLES - 1 - i) / FADE_SAMPLES
        notes.append(f"kept the first {MAX_SAMPLES} samples")
    if any(not math.isfinite(s) for s in samples):
        raise IrError("The .wav holds samples that aren't numbers")
    return struct.pack(f"<{len(samples)}f", *samples), ", ".join(notes)


def _wav_chunks(data: bytes) -> tuple[tuple[int, int, int, int], bytes]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise IrError("That isn't a .wav file")
    position, fmt, frames = 12, None, None
    while position + 8 <= len(data):
        cid, size = data[position:position + 4], struct.unpack_from("<I", data, position + 4)[0]
        body = data[position + 8:position + 8 + size]
        if cid == b"fmt ":
            if len(body) < 16:
                raise IrError("The .wav's format chunk is cut short")
            tag, channels, rate, _rate_bytes, _align, bits = struct.unpack_from("<HHIIHH", body)
            if tag == 0xFFFE and len(body) >= 26:  # WAVE_FORMAT_EXTENSIBLE: the real tag
                tag = struct.unpack_from("<H", body, 24)[0]
            fmt = (tag, channels, rate, bits)
        elif cid == b"data":
            frames = body
        position += 8 + size + (size & 1)
    if fmt is None or frames is None:
        raise IrError("The .wav has no format or no audio")
    if fmt[1] < 1 or fmt[2] <= 0:
        raise IrError("The .wav has no channels or no sample rate")
    return fmt, frames


def _decode_pcm(frames: bytes, tag: int, channels: int, bits: int) -> list[float]:
    width = bits // 8
    step = width * channels
    count = len(frames) // step
    if tag == 3 and bits in (32, 64):
        code = "f" if bits == 32 else "d"
        return [struct.unpack_from(f"<{code}", frames, i * step)[0] for i in range(count)]
    if tag == 1 and bits in (16, 24, 32):
        out = []
        scale = float(1 << (bits - 1))
        for i in range(count):
            raw = frames[i * step:i * step + width]
            out.append(int.from_bytes(raw, "little", signed=True) / scale)
        return out
    if tag == 1 and bits == 8:
        return [(frames[i * step] - 128) / 128.0 for i in range(count)]
    raise IrError(f"Unsupported .wav format ({bits}-bit, format {tag}). Use 16-, 24- or 32-bit PCM, "
                  "or 32-bit float.")


def resample(samples: list[float], rate: int, *, radius: int = 32) -> list[float]:
    """Lanczos-windowed sinc resampling to 48 kHz, filtering above the new Nyquist."""
    wanted = min(MAX_SAMPLES, -(-len(samples) * SAMPLE_RATE // rate))
    ratio = rate / SAMPLE_RATE
    cutoff = min(1.0, SAMPLE_RATE / rate)

    def sinc(x: float) -> float:
        return 1.0 if abs(x) < 1e-12 else math.sin(math.pi * x) / (math.pi * x)

    out = []
    last_index = len(samples) - 1
    for n in range(wanted):
        source = n * ratio
        centre = int(source)
        value = 0.0
        for i in range(max(0, centre - radius + 1), min(last_index, centre + radius) + 1):
            d = i - source
            value += samples[i] * cutoff * sinc(cutoff * d) * sinc(d / radius)
        out.append(value)
    return out


def write_wav(samples: bytes) -> bytes:
    """``samples`` (48 kHz mono float32) as a .wav file HX Edit can load again."""
    fmt = struct.pack("<HHIIHH", 3, 1, SAMPLE_RATE, SAMPLE_RATE * 4, 4, 32)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack(
        "<I", len(samples)) + samples
    return b"RIFF" + struct.pack("<I", len(body)) + body
