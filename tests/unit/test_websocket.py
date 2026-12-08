import io

import pytest

from google_photos_date_auditor.providers.websocket import (
    OP_BINARY,
    OP_TEXT,
    FrameError,
    accept_key,
    encode_frame,
    read_frame,
)


def reader(data: bytes):
    stream = io.BytesIO(data)

    def read_exact(size: int) -> bytes:
        chunk = stream.read(size)
        if len(chunk) < size:
            raise EOFError
        return chunk

    return read_exact


def test_accept_key_matches_rfc_6455_example() -> None:
    assert accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


@pytest.mark.parametrize("size", [0, 1, 125, 126, 65535, 65536, 200_000])
@pytest.mark.parametrize("mask", [True, False])
def test_frames_round_trip(size: int, mask: bool) -> None:
    payload = bytes(i % 251 for i in range(size))
    frame = encode_frame(payload, OP_BINARY, mask=mask)
    assert bool(frame[1] & 0x80) is mask
    assert read_frame(reader(frame)) == (True, OP_BINARY, payload)


def test_masked_payload_is_not_sent_in_clear() -> None:
    frame = encode_frame(b"secret-text", OP_TEXT, mask=True)
    assert b"secret-text" not in frame


def test_oversized_frames_are_refused() -> None:
    frame = encode_frame(b"x" * 1000, OP_BINARY, mask=True)
    with pytest.raises(FrameError, match="too large"):
        read_frame(reader(frame), max_size=999)
