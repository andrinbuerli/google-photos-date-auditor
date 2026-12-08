"""Minimal RFC 6455 WebSocket framing, shared by the DevTools client and the sign-in viewer.

Only what those two need: single text or binary messages (fragments are reassembled by the
caller), close, ping and pong. Frames sent by a client are masked, frames sent by a server are
not, as the RFC requires.
"""

from __future__ import annotations

import base64
import hashlib
import os
import struct
from collections.abc import Callable

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA
#: Largest payload accepted by default (bytes); a DevTools cookie list fits easily.
MAX_PAYLOAD = 64 * 1024 * 1024
_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FrameError(ValueError):
    """A frame is malformed or larger than allowed."""


def accept_key(key: str) -> str:
    """The ``Sec-WebSocket-Accept`` value a server answers to ``Sec-WebSocket-Key``."""
    digest = hashlib.sha1(key.encode("ascii") + _GUID).digest()  # noqa: S324 - fixed by RFC 6455
    return base64.b64encode(digest).decode("ascii")


def new_key() -> str:
    """A random ``Sec-WebSocket-Key`` for a client handshake."""
    return base64.b64encode(os.urandom(16)).decode("ascii")


def _xor(data: bytes, mask: bytes) -> bytes:
    if not data:
        return data
    repeated = (mask * (len(data) // 4 + 1))[: len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(repeated, "big")).to_bytes(
        len(data), "big"
    )


def encode_frame(payload: bytes, opcode: int, *, mask: bool) -> bytes:
    """One final frame carrying ``payload``.

    Args:
        payload: Message bytes.
        opcode: ``OP_TEXT``, ``OP_BINARY``, ``OP_CLOSE``, ``OP_PING`` or ``OP_PONG``.
        mask: True for frames sent by a client (required), False for a server.
    """
    size = len(payload)
    flag = 0x80 if mask else 0
    if size < 126:
        header = struct.pack("!BB", 0x80 | opcode, flag | size)
    elif size < 1 << 16:
        header = struct.pack("!BBH", 0x80 | opcode, flag | 126, size)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, flag | 127, size)
    if not mask:
        return header + payload
    key = os.urandom(4)
    return header + key + _xor(payload, key)


def read_frame(
    read_exact: Callable[[int], bytes], max_size: int = MAX_PAYLOAD
) -> tuple[bool, int, bytes]:
    """Read one frame.

    Args:
        read_exact: Returns exactly the number of bytes asked for, or raises (e.g.
            :class:`EOFError`) when the connection ends.
        max_size: Largest payload accepted, in bytes.

    Returns:
        ``(final, opcode, payload)`` with the payload unmasked.

    Raises:
        FrameError: If the payload is larger than ``max_size``.
    """
    first, second = read_exact(2)
    size = second & 0x7F
    if size == 126:
        size = struct.unpack("!H", read_exact(2))[0]
    elif size == 127:
        size = struct.unpack("!Q", read_exact(8))[0]
    if size > max_size:
        raise FrameError(f"frame of {size} bytes is too large")
    key = read_exact(4) if second & 0x80 else b""
    payload = read_exact(size) if size else b""
    return bool(first & 0x80), first & 0x0F, _xor(payload, key) if key else payload
