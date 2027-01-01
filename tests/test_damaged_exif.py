"""A good picture whose EXIF is damaged is stored, upright, rather than refused (app.utils.upright): the function itself,
and a peer's image through it. An upload is in test_c2s_media_upload.py."""
import io
import pathlib
import re

import pytest
from PIL import Image, ImageOps

from app.utils import upright
from tests import test_ap_make_image_sizes as sizes
from tests.test_ap_make_image_sizes import a_file, answered_with, run

ORIENTATION = 0x0112
DAMAGED = b'Exif\0\0' + bytes(16)
env = sizes.env   # the resizer tests' fixture


def picture(kind='PNG', exif=DAMAGED, size=(60, 40)) -> bytes:
    """A picture of `size` in the format `kind`, with `exif` in it as given."""
    out = io.BytesIO()
    Image.effect_noise(size, 90).convert('RGB').save(out, kind, exif=exif)
    return out.getvalue()


def turned_by(orientation) -> bytes:
    """A 60x40 PNG whose EXIF says only `orientation`."""
    exif = Image.Exif()
    exif[ORIENTATION] = orientation
    return picture(exif=exif)


def break_once(monkeypatch, owner, name, error):
    """Make the first call of `owner.name` raise `error`; later ones work."""
    real, calls = getattr(owner, name), []

    def broken(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise error
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, broken)


@pytest.mark.parametrize('kind', ['PNG', 'WEBP'])
def test_exif_that_cannot_be_read_is_dropped(kind):
    data = picture(kind)
    with pytest.raises(SyntaxError):
        ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    image = upright(Image.open(io.BytesIO(data)))
    assert image.size == (60, 40)
    assert 'exif' not in image.info


def test_an_exif_profile_in_a_png_text_chunk_is_dropped_too():
    image = Image.open(io.BytesIO(picture(exif=b'')))
    image.load()
    image.info['Raw profile type exif'] = '\nexif\n  4\nnothex\n'
    with pytest.raises(ValueError):
        image.copy().getexif()
    assert upright(image).size == (60, 40)


def test_good_exif_turns_the_picture_as_before():
    assert upright(Image.open(io.BytesIO(turned_by(6)))).size == (40, 60)
    assert upright(Image.open(io.BytesIO(turned_by(1)))).size == (60, 40)


def test_exif_that_cannot_be_written_back_still_turns_the_picture(monkeypatch):
    break_once(monkeypatch, ImageOps, 'exif_transpose', TypeError('a tag of the wrong type'))
    image = upright(Image.open(io.BytesIO(turned_by(6))))
    assert image.size == (40, 60)
    assert ORIENTATION not in image.getexif()


@pytest.mark.parametrize('orientation', [0, 9, 65535])
def test_an_orientation_that_means_nothing_turns_nothing(monkeypatch, orientation):
    break_once(monkeypatch, ImageOps, 'exif_transpose', TypeError('a tag of the wrong type'))
    assert upright(Image.open(io.BytesIO(turned_by(orientation)))).size == (60, 40)


def test_an_orientation_that_cannot_be_read_either_is_left_out(monkeypatch):
    break_once(monkeypatch, ImageOps, 'exif_transpose', TypeError('a tag of the wrong type'))
    image = Image.open(io.BytesIO(turned_by(6)))
    break_once(monkeypatch, type(image), 'getexif', SyntaxError('not a TIFF file'))
    assert upright(image).size == (60, 40)


def test_pixels_that_cannot_be_decoded_are_still_refused():
    with pytest.raises((OSError, SyntaxError)):
        upright(Image.open(io.BytesIO(picture(size=(300, 300))[:5000])))


def test_a_peers_image_gets_its_sizes(env):
    stored = run(a_file(env), answered_with(picture(size=(400, 300))))
    assert stored.file_path and stored.thumbnail_path and stored.local_copy_failed is False


def test_nothing_in_the_app_turns_a_picture_any_other_way():
    app = pathlib.Path(__file__).resolve().parent.parent / 'app'
    calls = {str(path.relative_to(app)): len(re.findall(r'\bexif_transpose\(', path.read_text()))
             for path in app.rglob('*.py')}
    assert {path: count for path, count in calls.items() if count} == {'utils.py': 2}
