"""The image helpers in app/utils.py: colour profiles, resizing an animated GIF, and saving without metadata."""
import io

import pytest
from PIL import Image, ImageCms

from app.utils import get_new_frames, save_image_without_metadata, save_new_gif, scale_gif, to_srgb
from tests.image_samples import MALFORMED_EXIF, assert_no_metadata, jpeg_with_gps_exif, jpeg_with_malformed_exif


def make_gif(path, frames=3, size=(64, 64)):
    """Write an animated GIF whose frames differ in colour, so that Pillow keeps each of them."""
    images = [Image.new('RGBA', size, (i * 60 % 255, 0, 0, 255)) for i in range(frames)]
    images[0].save(path, save_all=True, append_images=images[1:], duration=40, loop=0)
    return path


class TestToSrgb:
    """`to_srgb` with no profile, a good one, one that does not fit the image, and corrupt ones."""

    def test_cmyk_is_converted_to_rgb(self):
        """A transform cannot take CMYK directly, so the image is converted first."""
        result = to_srgb(Image.new('CMYK', (8, 8)))
        assert result.mode == 'RGB'

    def test_rgb_without_a_profile_is_returned_as_rgb(self):
        result = to_srgb(Image.new('RGB', (8, 8), (10, 20, 30)))
        assert result.mode == 'RGB'

    def test_an_embedded_profile_is_used_as_the_source(self):
        image = Image.new('RGB', (8, 8), (10, 20, 30))
        image.info['icc_profile'] = ImageCms.ImageCmsProfile(
            ImageCms.createProfile('sRGB')).tobytes()

        result = to_srgb(image)

        assert result.mode == 'RGB'
        assert 'icc_profile' in result.info

    def test_output_carries_an_srgb_tag(self):
        result = to_srgb(Image.new('RGB', (8, 8), (10, 20, 30)))
        assert 'icc_profile' in result.info

    def test_an_incompatible_embedded_profile_falls_back_to_a_plain_convert(self):
        """A LAB profile is valid, but no transform can be built from it for an RGB image, so littlecms raises
        PyCMSError. The untouched profile bytes show the plain convert ran: the transform path would have written an
        sRGB tag.
        """
        image = Image.new('RGB', (8, 8), (10, 20, 30))
        lab_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile('LAB')).tobytes()
        image.info['icc_profile'] = lab_bytes

        result = to_srgb(image)

        assert result.mode == 'RGB'
        assert result.info.get('icc_profile') == lab_bytes

    CORRUPT_PROFILES = [
        # b'' is left out: it is falsy, so it counts as no profile and never reaches the parser.
        ('not_a_profile', b'this is not an ICC profile at all'),
        ('truncated_header', b'\x00\x00\x02\x0c' + b'A' * 100),
        ('valid_prefix_then_garbage',
         ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()[:64] + b'\xff' * 64),
    ]

    @pytest.mark.parametrize('icc_bytes', [b for _, b in CORRUPT_PROFILES],
                             ids=[i for i, _ in CORRUPT_PROFILES])
    def test_a_corrupt_embedded_profile_falls_back_instead_of_escaping(self, icc_bytes):
        """The bytes come from an uploaded or federated image. littlecms raises OSError, not PyCMSError, on bytes it
        cannot parse, and an exception that escaped would be shown to the user as the upload's error.
        """
        image = Image.new('RGB', (8, 8), (10, 20, 30))
        image.info['icc_profile'] = icc_bytes

        result = to_srgb(image)

        assert result.mode == 'RGB'

    def test_a_corrupt_profile_on_a_cmyk_image_still_converts(self):
        """CMYK is the mode `to_srgb` exists for: the fallback must still convert it, not hand it back."""
        image = Image.new('CMYK', (8, 8), (10, 20, 30, 40))
        image.info['icc_profile'] = b'this is not an ICC profile at all'

        result = to_srgb(image)

        assert result.mode == 'RGB'
        assert result.size == (8, 8)

    def test_a_corrupt_profile_falls_back_to_the_assume_profile_not_a_plain_convert(self):
        """The mode is RGB either way. Only a transform from the assumed profile writes the sRGB tag; a plain convert
        would leave the corrupt bytes in place.
        """
        srgb_tag = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
        image = Image.new('RGB', (8, 8), (10, 20, 30))
        image.info['icc_profile'] = b'this is not an ICC profile at all'

        result = to_srgb(image)

        assert result.info.get('icc_profile') == srgb_tag


class TestGetNewFrames:
    """get_new_frames, the scaled frames of a GIF."""

    def test_every_frame_is_returned(self, tmp_path):
        with Image.open(make_gif(tmp_path / 'frames.gif', frames=4)) as gif:
            assert len(get_new_frames(gif, (16, 16))) == 4

    def test_frames_are_thumbnailed_to_fit_the_scale(self, tmp_path):
        with Image.open(make_gif(tmp_path / 'frames2.gif', size=(64, 64))) as gif:
            frames = get_new_frames(gif, (16, 16))
        assert all(f.width <= 16 and f.height <= 16 for f in frames)

    def test_frames_are_rgba(self, tmp_path):
        with Image.open(make_gif(tmp_path / 'frames3.gif')) as gif:
            frames = get_new_frames(gif, (16, 16))
        assert all(f.mode == 'RGBA' for f in frames)


    def test_a_still_image_without_a_frame_count_is_one_frame(self, tmp_path):
        """`save_icon_file` sends any upload named .gif here, and Pillow gives a JPEG no `n_frames` attribute, so a
        JPEG icon named .gif must not raise AttributeError.
        """
        path = tmp_path / 'photo.gif'
        Image.new('RGB', (64, 48), (10, 20, 30)).save(path, format='JPEG')
        with Image.open(path) as still:
            frames = get_new_frames(still, (16, 16))
        assert len(frames) == 1
        assert frames[0].size == (16, 12) and frames[0].mode == 'RGBA'


class TestScaleGif:
    """scale_gif, on real files."""

    def test_scaling_in_place_shrinks_the_file(self, tmp_path):
        path = tmp_path / 'anim.gif'
        make_gif(path, frames=3, size=(128, 128))

        scale_gif(str(path), (16, 16))

        with Image.open(path) as result:
            assert result.width <= 16
            assert result.n_frames == 3

    def test_scaling_to_a_new_path_leaves_the_original(self, tmp_path):
        source = tmp_path / 'source.gif'
        target = tmp_path / 'target.gif'
        make_gif(source, size=(128, 128))

        scale_gif(str(source), (16, 16), new_path=str(target))

        with Image.open(source) as original:
            assert original.width == 128
        with Image.open(target) as scaled:
            assert scaled.width <= 16


class TestSaveNewGif:
    """save_new_gif, on a real file."""

    def test_writes_an_animation_with_every_frame(self, tmp_path):
        target = tmp_path / 'out.gif'
        frames = [Image.new('RGBA', (8, 8), (i * 80 % 255, 0, 0, 255)) for i in range(3)]
        info = {'loop': True, 'duration': 40, 'background': 223,
                'extension': b'NETSCAPE2.0', 'transparency': 223}

        save_new_gif(frames, info, str(target))

        with Image.open(target) as result:
            assert result.n_frames == 3


class TestSaveImageWithoutMetadata:
    """Every re-encode of an upload or a peer's image is saved this way. Pillow keeps a JPEG's EXIF and XMP in
    `img.info` through a convert, and pillow_avif writes them into the new file, which would publish the uploader's GPS
    position. Malformed EXIF makes that writer raise, or write an AVIF that Pillow cannot reopen.
    """

    @pytest.mark.parametrize('fmt', ['AVIF', 'WEBP', 'PNG', 'JPEG'])
    def test_gps_exif_and_xmp_are_not_written(self, fmt):
        img = Image.open(io.BytesIO(jpeg_with_gps_exif()))
        assert 'exif' in img.info and 'xmp' in img.info
        img = img.convert('RGB' if fmt == 'JPEG' else 'RGBA')
        out = io.BytesIO()

        save_image_without_metadata(img, out, format=fmt, optimize=True, quality=80)

        assert_no_metadata(io.BytesIO(out.getvalue()), fmt)

    @pytest.mark.parametrize('name', MALFORMED_EXIF)
    def test_malformed_exif_is_saved_and_reopens(self, name):
        img = Image.open(io.BytesIO(jpeg_with_malformed_exif(name))).convert('RGBA')
        out = io.BytesIO()

        save_image_without_metadata(img, out, format='AVIF', optimize=True)

        assert_no_metadata(io.BytesIO(out.getvalue()), 'AVIF')
