"""What app/shared/picture_metadata.py keeps of the units inside a picture stream, on units made here. The whole path, with
ffmpeg, is in test_media_ffmpeg.py.
"""
import random

import pytest

from app.shared import picture_metadata
from app.shared.picture_metadata import clean_picture, clean_sei, is_caption

ATSC, DIRECTV = b'\xb5\x00\x31GA94\x03', b'\xb5\x00\x2f\x03'
SECRET = b'SECRET'


def sei(*messages):
    """A SEI unit of these (type, payload) messages, escaped."""
    def number(value):
        return b'\xff' * (value // 255) + bytes([value % 255])
    body = b''.join(number(kind) + number(len(payload)) + payload for kind, payload in messages)
    return b'\x06' + picture_metadata._ESCAPE.sub(b'\0\0\3', body + b'\x80')


def messages_of(unit):
    """A unit's messages but for filler."""
    found = picture_metadata._sei_messages(unit[1:].replace(b'\0\0\3', b'\0\0'))
    return [(kind, payload) for kind, payload, _ in found if kind != 3]


def test_captions_and_what_players_use_stay_and_the_rest_goes():
    kept = [(4, ATSC + b'one'), (6, b'\x84'), (137, b'm' * 24), (144, b'c' * 4), (4, DIRECTV + b'two')]
    unit = sei((5, SECRET), *kept, (1, SECRET), (4, b'\xb5\x00\x3c' + SECRET))
    cleaned = clean_sei(unit)
    assert len(cleaned) == len(unit) and SECRET not in cleaned and messages_of(cleaned) == kept


@pytest.mark.parametrize('unit', [sei((4, ATSC + b'\0\0\0'), (6, b'\x84')), b'\x06\x80', b'\x06'])
def test_a_unit_with_nothing_to_remove_is_left_as_it_is(unit):
    assert clean_sei(unit) == unit


@pytest.mark.parametrize('unit', [sei((5, SECRET)), b'\x06\x05\x7f' + SECRET, b'\x06\x05\xff\x80',
                                  b'\x06\x05\x80'])
def test_a_unit_with_nothing_to_keep_or_that_does_not_parse_becomes_filler(unit):
    cleaned = clean_sei(unit)
    assert len(cleaned) == len(unit) and cleaned[0] == 12 and SECRET not in cleaned


def test_captions_survive_whatever_stands_beside_them():
    """Many zeros, so that escaping shifts, and sizes about the 255 a size's bytes turn over at."""
    chance = random.Random(1)   # noqa: S311 - test data
    for _ in range(5000):
        messages = []
        for _ in range(chance.randint(1, 4)):
            body = bytes(chance.choices([0, 0, 0, 1, 3, 255, 77], k=chance.choice([0, 1, 5, 20, 300])))
            messages.append(chance.choice([(4, ATSC + body), (5, SECRET + body), (1, body)]))
        unit = sei(*messages)
        cleaned = clean_sei(unit)
        assert len(cleaned) == len(unit) and SECRET not in cleaned
        captions = [message for message in messages if message[0] == 4]
        assert (messages_of(cleaned) if cleaned[0] == 6 else []) == captions


def test_a_unit_whose_filler_cannot_be_fitted_keeps_nothing(monkeypatch):
    monkeypatch.setattr(picture_metadata, '_filler', lambda length: b'')
    assert clean_sei(sei((4, ATSC), (5, SECRET)))[0] == 12


@pytest.mark.parametrize('length', [2, 3, 256, 257, 258, 511, 512, 513, 514, 70000])
def test_filler_has_exactly_the_length_asked_for(length):
    assert len(picture_metadata._filler(length)) == length


def test_a_filler_of_one_byte_is_impossible():
    with pytest.raises(ValueError, match='too short'):
        picture_metadata._filler(1)


@pytest.mark.parametrize('payload, caption', [(ATSC, True), (DIRECTV, True), (b'\xb5\x00\x31DTG1\x03', False),
                                              (b'\xb5\x00\x31GA94\x06', False), (b'', False)])
def test_is_caption(payload, caption):
    assert is_caption(payload) is caption


def box(name, payload):
    return (8 + len(payload)).to_bytes(4, 'big') + name + payload


def index(units=b'', entry=b'av01'):
    """An MP4's index, whose AV1 configuration holds `units`."""
    entries = box(b'stsd', b'\0' * 8 + box(entry, b'\0' * 78 + box(b'av1C', b'\x81\0\0\0' + units) + b'\0' * 4))
    return box(b'moov', box(b'udta', b'av1C') + box(b'trak', box(b'mdia', box(b'minf', box(b'stbl', entries)))))


def cleaned_file(tmp_path, content, codec, packets, length_size=4, timeout_s=60):
    """`content` after cleaning; an AV1 file is given boxes around it, which are not returned."""
    path = tmp_path / 'video.mp4'
    path.write_bytes(content)
    if codec == 'av1':
        path.write_bytes(box(b'mdat', content) + index())
        packets = [(8 + at, size) for at, size in packets]
    clean_picture(str(path), codec, packets, length_size, timeout_s)
    return path.read_bytes()[8:8 + len(content)] if codec == 'av1' else path.read_bytes()


def test_only_the_sei_units_of_the_packets_change(tmp_path):
    unit, picture = sei((5, SECRET)), b'\x65' + SECRET
    packet = b''.join(len(part).to_bytes(2, 'big') + part for part in (unit, b'', picture))
    content = cleaned_file(tmp_path, SECRET + packet, 'h264', [(len(SECRET), len(packet))], 2)
    assert content == SECRET + len(unit).to_bytes(2, 'big') + clean_sei(unit) + b'\0\0' + b'\0\x07' + picture


def obu(kind, payload, sized=True, extension=False):
    """An AV1 unit; `sized` with its length, `extension` with the extension byte."""
    header = bytes([kind << 3 | (2 if sized else 0) | (4 if extension else 0)]) + (b'\x08' if extension else b'')
    return header + (bytes([len(payload)]) if sized else b'') + payload


def test_av1_metadata_becomes_padding_but_for_captions_and_hdr(tmp_path):
    kept = obu(5, b'\x04' + ATSC + b'x\x80') + obu(5, b'\x01abcd\x80') + obu(6, SECRET)
    gone = [obu(5, b'\x05' + SECRET), obu(5, b'\x04\xb5\x00\x3c' + SECRET, extension=True), obu(5, b''),
            obu(5, b'\x04' + SECRET, sized=False)]
    packet = kept + b''.join(gone)
    content = cleaned_file(tmp_path, packet, 'av1', [(0, len(packet))])
    assert len(content) == len(packet) and content.startswith(kept) and SECRET not in content[len(kept):]
    assert content[len(kept)] >> 3 & 15 == 15


def test_av1_metadata_in_the_files_configuration_goes_too(tmp_path):
    path = tmp_path / 'video.mp4'
    large = (1).to_bytes(4, 'big') + b'free' + (24).to_bytes(8, 'big') + SECRET + b'\0\0'
    last = b'\0\0\0\0mdat' + b'av1C' + SECRET   # to the end of the file
    before = large + index(obu(1, b'sequence') + obu(5, b'\x04' + SECRET)) + last
    path.write_bytes(before)
    clean_picture(str(path), 'av1', [], 0, 60)
    after = path.read_bytes()
    assert len(after) == len(before) and after.startswith(large) and after.endswith(last)
    assert after.count(SECRET) == 2 and b'sequence' in after


@pytest.mark.parametrize('content, why', [(index(entry=b'mp4v'), 'no AV1 configuration'), (b'\0\0\0\x09moov', 'runs past'),
                                          (b'\0\0\0\x04moov', 'runs past'), (box(b'moov', b'\0\0\0\x20trak'), 'runs past')])
def test_an_av1_file_whose_configuration_cannot_be_found_is_refused(tmp_path, content, why):
    path = tmp_path / 'video.mp4'
    path.write_bytes(content)
    with pytest.raises(ValueError, match=why):
        clean_picture(str(path), 'av1', [], 0, 60)


@pytest.mark.parametrize('length_size', [0, -1, 3, 5])
def test_an_impossible_length_size_is_refused(tmp_path, length_size):
    with pytest.raises(ValueError, match='length size'):
        cleaned_file(tmp_path, b'\0' * 100, 'h264', [(0, 100)], length_size)


@pytest.mark.parametrize('codec, content', [('h264', b'\0' * 100), ('av1', b'\x12\0' * 50)])
def test_a_file_that_takes_too_long_is_refused(tmp_path, codec, content):
    with pytest.raises(ValueError, match='too long'):
        cleaned_file(tmp_path, content, codec, [(0, len(content))], timeout_s=-1)


def test_a_huge_sei_unit_is_overwritten_unread(tmp_path, monkeypatch):
    monkeypatch.setattr(picture_metadata, '_sei_messages', None)
    monkeypatch.setattr(picture_metadata, '_PIECE', 1000)
    unit = b'\x06' + SECRET * 20_000
    content = cleaned_file(tmp_path, len(unit).to_bytes(4, 'big') + unit + b'after', 'h264', [(0, 4 + len(unit))])
    assert content == len(unit).to_bytes(4, 'big') + b'\x0c' + b'\xff' * (len(unit) - 2) + b'\x80after'


@pytest.mark.parametrize('codec, content', [('h264', b'\0\0\0\x09\x06'), ('av1', b'\x2a\x09x'), ('av1', b'\x2a'), ('av1', b'\x2c'),
                                            ('av1', b'\x2a' + b'\x80' * 9)])
def test_a_unit_that_does_not_fit_its_packet_is_refused(tmp_path, codec, content):
    with pytest.raises(ValueError):
        cleaned_file(tmp_path, content, codec, [(0, len(content))])


def test_a_packet_outside_the_file_is_refused(tmp_path):
    with pytest.raises(ValueError, match='past the file'):
        cleaned_file(tmp_path, b'x', 'h264', [(0, 2)])
