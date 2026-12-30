"""Removes what a camera or editor wrote inside an H.264 or AV1 picture stream (position, time, device, notes) from a
finished MP4, in place, keeping its closed captions. ffmpeg can only drop such units whole, captions included.

`app.shared.ffmpeg.strip_metadata` makes the MP4 and says where its packets are. What is removed is overwritten with
padding of the same length, so the file's index stays right and the picture is untouched. The bytes are an uploader's:
anything that does not parse is overwritten too, and a packet whose units do not fit it raises ValueError.
"""
import mmap
import re

_SEI, _FILLER_DATA = 6, 12   # H.264 NAL unit types
_FILLER_PAYLOAD, _REGISTERED = 3, 4   # H.264 SEI message types
# Beside captions, only messages of fixed numbers that players use: recovery point (seeking), mastering display and
# content light level (HDR).
_KEPT_SEI = {6, 137, 144}
_AV1_METADATA, _AV1_PADDING = 5, 15   # OBU types
_KEPT_AV1_METADATA = {1, 2, 3}   # content light level, mastering display, scalability
_AV1_REGISTERED = 4
_ESCAPE = re.compile(rb'\0\0(?=[\0-\3])')


def is_caption(registered: bytes) -> bool:
    """Whether a registered (ITU-T T.35) user data payload, which H.264 and AV1 share, holds closed captions: ATSC's
    (CEA-608/708) or DirecTV's."""
    return registered[:8] == b'\xb5\x00\x31GA94\x03' or registered[:4] == b'\xb5\x00\x2f\x03'


def _sei_messages(body: bytes) -> list:
    """The messages of a SEI unit's unescaped body, as (type, payload, whole message). ValueError when they do not fit."""
    end = len(body.rstrip(b'\0')) - 1   # the last byte that is not zero ends the unit
    messages, at = [], 0
    while at < end:
        start, header = at, []
        for _ in range(2):   # the type, then the size: each a run of 0xff and one lower byte
            value = 0
            while body[at] == 0xff and at < end:
                value, at = value + 0xff, at + 1
            header.append(value + body[at])
            at += 1
        kind, size = header
        if at + size > end:
            raise ValueError('a message runs past its unit')
        messages.append((kind, body[at:at + size], body[start:at + size]))
        at += size
    return messages


def _filler(length: int) -> bytes:
    """Filler payload messages of `length` bytes in all; ValueError for 1, which none can have."""
    for longer in range(length // 255 + 1):
        size = length - 2 - longer
        if size >= 0 and size // 255 == longer:
            return bytes([_FILLER_PAYLOAD]) + b'\xff' * longer + bytes([size % 255]) + b'\xff' * size
    if length < 2:
        raise ValueError('too short for a message')
    return bytes([_FILLER_PAYLOAD, 0]) + _filler(length - 2)


def clean_sei(unit: bytes) -> bytes:
    """A SEI unit of the same length with only its captions and the messages in _KEPT_SEI."""
    empty = bytes([_FILLER_DATA]) + b'\xff' * (len(unit) - 2) + b'\x80'
    try:
        messages = _sei_messages(unit[1:].replace(b'\0\0\3', b'\0\0'))
    except (ValueError, IndexError):
        return empty[:len(unit)]
    kept = [whole for kind, payload, whole in messages
            if kind in _KEPT_SEI or (kind == _REGISTERED and is_caption(payload))]
    if len(kept) == len(messages):
        return unit
    if not kept:
        return empty[:len(unit)]
    # Escaping depends on the neighbouring bytes, so the filler's length and place are found by trying the few near the
    # room that is left
    captions = b''.join(kept)
    room = len(unit) - 2 - len(_ESCAPE.sub(b'\0\0\3', captions))
    for length in range(room, max(room - 4, 1), -1):
        filler = _filler(length)
        for body in (captions + filler, filler + captions):
            cleaned = unit[:1] + _ESCAPE.sub(b'\0\0\3', body + b'\x80')
            if len(cleaned) == len(unit):
                return cleaned
    return empty


def _clean_h264(data, at: int, end: int, length_size: int) -> None:
    """Clean the SEI units of one packet: units one after another, each after its length."""
    while at < end:
        start = at + length_size
        at = start + int.from_bytes(data[at:start], 'big')
        if at > end:
            raise ValueError('a unit runs past its packet')
        if at > start and data[start] & 0x1f == _SEI:
            data[start:at] = clean_sei(data[start:at])


def _leb128(data, at: int, end: int) -> tuple[int, int]:
    """The variable-length number at `at` and where the next byte is."""
    value = 0
    for n in range(8):
        if at + n >= end:
            break
        value |= (data[at + n] & 0x7f) << (7 * n)
        if not data[at + n] & 0x80:
            return value, at + n + 1
    raise ValueError('a number does not end')


def _keeps_av1_metadata(data, at: int, end: int) -> bool:
    """Whether the metadata unit whose payload is at `at` is a caption or in _KEPT_AV1_METADATA."""
    try:
        kind, at = _leb128(data, at, end)
    except ValueError:
        return False
    return kind in _KEPT_AV1_METADATA or (kind == _AV1_REGISTERED and is_caption(data[at:min(end, at + 8)]))


def _clean_av1(data, at: int, end: int) -> None:
    """Turn the metadata units of one packet, or of the file's AV1 configuration, into padding units."""
    while at < end:
        first, header = data[at], at
        at += 2 if first & 4 else 1   # an extension byte
        size = end - at
        if first & 2:
            size, at = _leb128(data, at, end)
        if size < 0 or at + size > end:
            raise ValueError('a unit runs past its packet')
        if first >> 3 & 0xf == _AV1_METADATA and not _keeps_av1_metadata(data, at, at + size):
            data[header] = first & 0x87 | _AV1_PADDING << 3
            data[at:at + size] = b'\0' * (size - 1) + b'\x80' if size else b''
        at += size


def _av1_configurations(data):
    """Where the MP4's AV1 configurations keep units of their own: the start and end in each `av1C` box of its index."""
    at = 0
    while at + 8 <= len(data):
        size, start = int.from_bytes(data[at:at + 4], 'big'), at
        if size == 1:
            size = int.from_bytes(data[at + 8:at + 16], 'big')
        at = at + size if size >= 8 else len(data)
        if data[start + 4:start + 8] == b'moov':
            box = data.find(b'av1C', start, at)
            while box != -1:
                yield box + 8, box - 4 + int.from_bytes(data[box - 4:box], 'big')   # after the name and four fixed bytes
                box = data.find(b'av1C', box + 4, at)


def clean_picture(path: str, codec: str, packets: list, length_size: int) -> None:
    """Clean the MP4 at `path`, in place. `packets` are its picture stream's (position, size); `length_size` is how many
    bytes an H.264 unit's length takes there (unused for AV1)."""
    with open(path, 'r+b') as file, mmap.mmap(file.fileno(), 0) as data:
        if any(at + size > len(data) for at, size in packets):
            raise ValueError('a packet runs past the file')
        for at, size in packets:
            if codec == 'h264':
                _clean_h264(data, at, at + size, length_size)
            else:
                _clean_av1(data, at, at + size)
        if codec == 'av1':
            for start, end in _av1_configurations(data):
                _clean_av1(data, start, end)
