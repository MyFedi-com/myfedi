"""No request path rewrites Pillow's process-wide pixel ceiling.

`Image.MAX_IMAGE_PIXELS` is a class attribute shared by the whole process, so an assignment in one upload path would
undo the ceiling for every other. app/__init__.py sets it once, to half IMAGE_PIXEL_CAP, because Pillow raises
DecompressionBombError only above twice the ceiling and merely warns above it.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_no_app_code_assigns_the_pillow_pixel_ceiling():
    pattern = re.compile(r'MAX_IMAGE_PIXELS\s*=(?!=)')
    hits = [f'{path.relative_to(ROOT)}:{number}'
            for path in sorted((ROOT / 'app').rglob('*.py'))
            for number, line in enumerate(path.read_text().splitlines(), start=1)
            if pattern.search(line)]

    assert hits == ['app/__init__.py:' + str(_the_one_assignment())]


def _the_one_assignment():
    """The line number of the one assignment allowed."""
    lines = (ROOT / 'app' / '__init__.py').read_text().splitlines()
    return next(number for number, line in enumerate(lines, start=1)
                if 'Image.MAX_IMAGE_PIXELS = IMAGE_PIXEL_CAP // 2' in line)


def test_pillow_refuses_exactly_above_the_cap():
    """IMAGE_PIXEL_CAP is the largest image any decode path accepts."""
    import app  # NOQA  # the import is what sets the ceiling
    from PIL import Image

    from app.constants import IMAGE_PIXEL_CAP

    assert IMAGE_PIXEL_CAP == 50_000_000
    assert Image.MAX_IMAGE_PIXELS * 2 == IMAGE_PIXEL_CAP
    Image._decompression_bomb_check((IMAGE_PIXEL_CAP, 1))
    try:
        Image._decompression_bomb_check((IMAGE_PIXEL_CAP + 1, 1))
    except Image.DecompressionBombError:
        pass
    else:
        raise AssertionError('one pixel over the cap was not refused')
