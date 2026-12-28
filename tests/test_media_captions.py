"""app/media_captions.py: WebVTT taken apart and written again, transcripts and chapters."""
import time

import pytest

from app.media_captions import (MAX_CAPTIONS, CaptionError, Cue, chapters_from_peertube, chapters_of, chapters_text,
                                clean_vtt, format_time, parse_chapters, parse_vtt, serialize_vtt, transcript,
                                with_chapters)

GOOD = """WEBVTT - with a title

STYLE
::cue { color: red }

NOTE a note

1
00:00:01.000 --> 00:00:03.500 align:start position:10%
<v Ana><b>Hello</b> &amp; welcome</v>
second line

00:04.000 --> 00:05.000
<script>alert(1)</script>tags go

01:00:00.000 --> 01:00:01.000
an hour in
"""


def test_cues_keep_text_and_timing_only():
    cues = parse_vtt(GOOD.encode())
    assert cues == [Cue(1000, 3500, 'Hello & welcome second line'), Cue(4000, 5000, 'alert(1)tags go'),
                    Cue(3600000, 3601000, 'an hour in')]


def test_written_again_escapes_and_drops_everything_else():
    vtt = clean_vtt(GOOD)
    assert vtt.startswith('WEBVTT\n\n00:00:01.000 --> 00:00:03.500\nHello &amp; welcome second line\n')
    assert 'STYLE' not in vtt and 'align' not in vtt and '<' not in vtt.replace('&lt;', '')
    assert parse_vtt(vtt) == parse_vtt(GOOD)


def test_markup_in_text_is_escaped_on_the_way_out():
    assert serialize_vtt([Cue(0, 1, 'a <b> & c')]).endswith('a &lt;b&gt; &amp; c\n')


@pytest.mark.parametrize('raw, why', [
    (b'', 'must start with WEBVTT'), (b'hello', 'must start with WEBVTT'), (b'\xff\xfe', 'not UTF-8'),
    (b'WEBVTT\n\nNOTE only', 'no cues'), (b'WEBVTT\n\n00:01.000 --> nonsense\nx', 'cannot read'),
    (b'WEBVTT\n\n00:05.000 --> 00:01.000\nx', 'ends before'), (b'WEBVTT\n\n999:00:00.000 --> 999:00:01.000\nx', 'too late'),
    (b'WEBVTT\n' + b'x' * (512 * 1024), 'too big'), ('WEBVTT\n' + 'x' * (512 * 1024), 'too big'),
])
def test_refused(raw, why):
    with pytest.raises(CaptionError, match=why):
        parse_vtt(raw)


def test_too_many_cues(monkeypatch):
    import app.media_captions as captions
    monkeypatch.setattr(captions, 'MAX_CUES', 2)
    with pytest.raises(CaptionError, match='too many cues'):
        parse_vtt('WEBVTT\n\n' + '\n\n'.join(f'00:0{n}.000 --> 00:0{n}.500\nc{n}' for n in range(3)))


def test_empty_cues_and_blocks_without_timing_are_skipped():
    assert parse_vtt('WEBVTT\n\nid only\n\n00:01.000 --> 00:02.000\n<i></i>\n\n00:02.000 --> 00:03.000\nkept') == \
        [Cue(2000, 3000, 'kept')]


def test_transcript_merges_repeats():
    vtt = clean_vtt('WEBVTT\n\n00:01.000 --> 00:02.000\nsame\n\n00:02.000 --> 00:03.000\nsame\n\n01:05.000 --> 01:06.000\nnext')
    assert transcript(vtt) == [(1, 'same'), (65, 'next')]


def test_chapters():
    assert parse_chapters('0:00 Tools\n\n2:14 Marking out\n1:02:03  An hour in  \n2:14 Again') == [
        {'start_s': 0, 'title': 'Tools'}, {'start_s': 134, 'title': 'Again'}, {'start_s': 3723, 'title': 'An hour in'}]
    assert parse_chapters('') == [] and parse_chapters(None) == []
    with pytest.raises(CaptionError, match='time and a title'):
        parse_chapters('soon Something')
    with pytest.raises(CaptionError, match='too late'):
        parse_chapters('999:00:00 late')
    with pytest.raises(CaptionError, match='too many'):
        parse_chapters('\n'.join(f'{n // 60}:{n % 60:02d} c' for n in range(101)))
    assert chapters_text(parse_chapters('2:14 Marking out\n1:02:03 Late')) == '2:14 Marking out\n1:02:03 Late'
    assert format_time(59) == '0:59'


def test_chapters_from_the_peertube_api():
    assert chapters_from_peertube([{'timecode': 134, 'title': ' Marking   out '}]) == [{'start_s': 134, 'title': 'Marking out'}]
    for bad in ('x', [1], [{'timecode': True, 'title': 'x'}], [{'timecode': 1.5, 'title': 'x'}],
                [{'timecode': 1, 'title': 3}], [{'timecode': -1, 'title': 'x'}], [{'timecode': 1, 'title': '  '}]):
        with pytest.raises(CaptionError):
            chapters_from_peertube(bad)


class Post:
    def __init__(self, extensions):
        self.extensions = extensions


def test_stored_chapters_read_defensively():
    assert chapters_of(Post(None)) == [] and chapters_of(Post({'chapters': 'x'})) == []
    assert chapters_of(Post({'chapters': [{'start_s': 1, 'title': 'a'}, {'start_s': 'x', 'title': 'b'}, 3]})) == \
        [{'start_s': 1, 'title': 'a'}]
    post = Post({'media': {}})
    with_chapters(post, [{'start_s': 0, 'title': 'a'}])
    assert post.extensions == {'media': {}, 'chapters': [{'start_s': 0, 'title': 'a'}]}
    with_chapters(post, [])
    assert post.extensions == {'media': {}}
    assert MAX_CAPTIONS == 20


class TestSecurityReview:
    """Hostile caption and chapter text is refused or parsed in linear time, and never writes a cue of its own."""

    def test_a_line_of_angle_brackets_is_linear(self):
        started = time.monotonic()
        cues = parse_vtt('WEBVTT\n\n00:00.000 --> 00:01.000\n' + '<' * 4000 + '\n')
        assert cues == [Cue(0, 1000, '<' * 500)]   # kept as text (no tag closes), cut to the cue cap
        assert time.monotonic() - started < 1

    def test_a_line_past_the_cap_is_refused_before_any_regex(self):
        with pytest.raises(CaptionError, match='too long'):
            parse_vtt('WEBVTT\n\n00:00.000 --> 00:01.000\n' + '<' * 5000 + '\n')

    def test_character_references_cannot_write_a_cue(self):
        raw = ('WEBVTT\n\n00:00.000 --> 00:01.000\nhi&#10;&#10;00:00.000 --> 99:00:00.000 line:0 size:100%&NewLine;'
               'Visit evil.example&#13;&#x85;now\n')
        vtt = clean_vtt(raw)
        assert vtt.count('\n') == 4 and vtt.count('-->') == 1   # WEBVTT, blank, the timing, one text line; its > escaped
        words = 'hi 00:00.000 --> 99:00:00.000 line:0 size:100% Visit evil.example \u2026now'   # &#x85; is HTML5's ellipsis
        assert parse_vtt(vtt) == [Cue(0, 1000, words)] and transcript(vtt) == [(0, words)]

    def test_escaping_cannot_grow_past_the_cap(self):
        cues = '\n\n'.join(f'00:{n // 60:02d}:{n % 60:02d}.000 --> 00:{n // 60:02d}:{n % 60:02d}.500\n' + '&' * 480
                            for n in range(1000))
        with pytest.raises(CaptionError, match='too big'):
            clean_vtt('WEBVTT\n\n' + cues)   # about 510 KB sent, 2.5 MB once each & is &amp;

    def test_a_chapter_line_of_spaces_is_linear(self):
        """A pattern that backtracked over the spaces would take minutes on the longest line allowed."""
        started = time.monotonic()
        assert parse_chapters('0:00 a' + ' ' * 4000 + 'b') == [{'start_s': 0, 'title': 'a b'}]
        assert time.monotonic() - started < 1

    def test_a_chapter_line_past_the_cap_is_refused(self):
        with pytest.raises(CaptionError):
            parse_chapters('0:00 a' + ' ' * 19990 + 'b')
