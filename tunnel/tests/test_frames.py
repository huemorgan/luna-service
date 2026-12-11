import pytest

from tunnel import frames


def test_round_trip():
    raw = frames.encode(frames.BODY, 7, b"hello")
    assert frames.decode(raw) == (frames.BODY, 7, b"hello")
    assert frames.decode(frames.encode(frames.END, 0xFFFFFFFF)) == (frames.END, 0xFFFFFFFF, b"")


@pytest.mark.parametrize("raw", [b"", b"\x01\x00\x00", b"\x09\x00\x00\x00\x01", b"\x01\x00\x00\x00\x00"])
def test_decode_refuses(raw):
    with pytest.raises(frames.FrameError):
        frames.decode(raw)


def test_encode_refuses():
    with pytest.raises(frames.FrameError):
        frames.encode(9, 1)
    with pytest.raises(frames.FrameError):
        frames.encode(frames.BODY, 0)


def test_chunks():
    parts = list(frames.chunks(b"x" * (frames.MAX_CHUNK * 2 + 5)))
    assert [len(p) for p in parts] == [frames.MAX_CHUNK, frames.MAX_CHUNK, 5]
    assert list(frames.chunks(b"")) == []
