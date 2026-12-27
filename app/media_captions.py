"""Captions, transcripts and chapters of a video or an episode.

A caption file is WebVTT that someone uploaded, so nothing in it is trusted. `parse_vtt` keeps cues and their timings
alone: it drops styles, regions, notes, cue settings and every tag inside a cue's text, checks each time, and refuses a
file past the caps. What is stored and served is `serialize_vtt` of what it kept, never the upload itself.

Chapters are `Post.extensions['chapters']`: a sorted list of {start_s, title}, from lines like "2:14 Marking out" (the
web form) or the PeerTube API's {timecode, title} list.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass

MAX_VTT_BYTES = 512 * 1024
MAX_CUES = 5000
MAX_CUE_TEXT = 500
MAX_SECONDS = 100 * 3600
MAX_CHAPTERS = 100
MAX_CHAPTER_TITLE = 100
MAX_CAPTIONS = 20
MAX_LINE = 4096     # no regex runs on a longer line

_TIME = r'(?:(\d{1,3}):)?([0-5]\d):([0-5]\d)\.(\d{3})'
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]')
_TIMING = re.compile(rf'^{_TIME}[ \t]+-->[ \t]+{_TIME}(?:[ \t].*)?$')
_TAG = re.compile(r'<[^<>]*>')   # [^<>]: each try stops at the next '<', so a line of '<' is linear
_CHAPTER = re.compile(r'^(?:(\d{1,3}):)?(\d{1,2}):([0-5]\d)\s+(\S.*)$')   # matched on a stripped line: linear


class CaptionError(ValueError):
    """The file is not WebVTT this site will keep; the message says why, for the uploader."""


@dataclass(frozen=True)
class Cue:
    """One caption: its text, on one line and free of markup, and when it shows, in milliseconds."""
    start_ms: int
    end_ms: int
    text: str


def _ms(hours, minutes, seconds, millis) -> int:
    """A matched timing's parts as milliseconds."""
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis)


def parse_vtt(raw: bytes | str) -> list[Cue]:
    """The cues of a WebVTT file, or CaptionError."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_VTT_BYTES:
            raise CaptionError('The caption file is too big.')
        try:
            raw = raw.decode('utf-8-sig')
        except UnicodeDecodeError as error:
            raise CaptionError('The caption file is not UTF-8 text.') from error
    elif len(raw.encode()) > MAX_VTT_BYTES:
        raise CaptionError('The caption file is too big.')
    lines = raw.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    if not lines or not lines[0].startswith('WEBVTT'):
        raise CaptionError('This is not a WebVTT file: it must start with WEBVTT.')
    if any(len(line) > MAX_LINE for line in lines):
        raise CaptionError('A line of the caption file is too long.')
    cues, block = [], []
    for line in lines[1:] + ['']:
        if line.strip():
            block.append(line)
            continue
        if block:
            cue = _cue(block)
            if cue is not None:
                cues.append(cue)
                if len(cues) > MAX_CUES:
                    raise CaptionError('The caption file has too many cues.')
            block = []
    if not cues:
        raise CaptionError('The caption file has no cues.')
    return cues


def _cue(block: list[str]) -> Cue | None:
    """One block: a cue (an optional identifier, a timing line, text), or None for anything else (NOTE, STYLE,
    REGION, or a block without timing)."""
    timing_at = next((index for index, line in enumerate(block[:2]) if '-->' in line), None)
    if timing_at is None:
        return None
    match = _TIMING.match(block[timing_at].strip())
    if match is None:
        raise CaptionError(f'A cue has a timing this site cannot read: {block[timing_at][:60]}')
    start, end = _ms(*match.groups()[:4]), _ms(*match.groups()[4:])
    if end < start or end > MAX_SECONDS * 1000:
        raise CaptionError(f'A cue ends before it starts, or too late: {block[timing_at][:60]}')
    words = ' '.join(html.unescape(_TAG.sub('', line)) for line in block[timing_at + 1:])
    # A character reference (&#10;, &NewLine;) must not become a line, which would let the text write a cue of its own
    # with settings
    text = ' '.join(_CONTROL.sub(' ', words).split())
    return Cue(start, end, text[:MAX_CUE_TEXT]) if text else None


def _stamp(ms: int) -> str:
    """Milliseconds as WebVTT writes a time."""
    hours, rest = divmod(ms, 3600000)
    minutes, rest = divmod(rest, 60000)
    seconds, millis = divmod(rest, 1000)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}'


def serialize_vtt(cues: list[Cue]) -> str:
    """WebVTT of `cues`: plain text, with the three characters WebVTT gives meaning escaped."""
    out = ['WEBVTT', '']
    for cue in cues:
        text = cue.text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        out += [f'{_stamp(cue.start_ms)} --> {_stamp(cue.end_ms)}', text, '']
    return '\n'.join(out)


def clean_vtt(raw: bytes | str) -> str:
    """An upload made into what is stored: parsed, then written again, and within the size cap after escaping too (an
    '&' becomes five characters)."""
    written = serialize_vtt(parse_vtt(raw))
    if len(written.encode()) > MAX_VTT_BYTES:
        raise CaptionError('The caption file is too big.')
    return written


def transcript(vtt: str) -> list[tuple[int, str]]:
    """The stored captions as a transcript: (start in seconds, text), with consecutive repeats merged."""
    rows = []
    for cue in parse_vtt(vtt):
        if rows and rows[-1][1] == cue.text:
            continue
        rows.append((cue.start_ms // 1000, cue.text))
    return rows


def parse_chapters(text: str) -> list[dict]:
    """Chapters from lines of "M:SS Title" or "H:MM:SS Title", or CaptionError naming the first bad line."""
    chapters = {}
    for line in (text or '').splitlines():
        if not line.strip():
            continue
        match = _CHAPTER.fullmatch(line.strip()) if len(line) <= MAX_LINE else None
        if match is None:
            raise CaptionError(f'Write each chapter as a time and a title, like "2:14 Marking out": {line[:60]}')
        hours, minutes, seconds, title = match.groups()
        title = ' '.join(title.split())
        start = (int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)
        if start > MAX_SECONDS:
            raise CaptionError(f'A chapter starts too late: {line[:60]}')
        chapters[start] = title[:MAX_CHAPTER_TITLE]
    if len(chapters) > MAX_CHAPTERS:
        raise CaptionError('There are too many chapters.')
    return [{'start_s': start, 'title': chapters[start]} for start in sorted(chapters)]


def chapters_from_peertube(items) -> list[dict]:
    """The PeerTube API's [{timecode, title}], checked as the form's lines are."""
    if not isinstance(items, list):
        raise CaptionError('chapters must be a list')
    lines = []
    for item in items[:MAX_CHAPTERS + 1]:
        if not isinstance(item, dict) or isinstance(item.get('timecode'), bool) or \
                not isinstance(item.get('timecode'), int) or not isinstance(item.get('title'), str):
            raise CaptionError('each chapter needs a whole-second timecode and a title')
        if item['timecode'] < 0:
            raise CaptionError('a timecode cannot be negative')
        title = ' '.join(item['title'].split())
        if not title:
            raise CaptionError('a chapter needs a title')
        lines.append(f"{format_time(item['timecode'])} {title}")
    return parse_chapters('\n'.join(lines))


def format_time(seconds: int) -> str:
    """Seconds as a person writes a time, "2:14" or "1:02:14": in the chapter form and on pages."""
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f'{hours}:{minutes:02d}:{secs:02d}' if hours else f'{minutes}:{secs:02d}'


def chapters_text(chapters: list[dict]) -> str:
    """Chapters as the form's lines, for editing."""
    return '\n'.join(f"{format_time(chapter['start_s'])} {chapter['title']}" for chapter in chapters or [])


def chapters_of(post) -> list[dict]:
    """A post's chapters as stored; anything malformed in the column reads as none."""
    stored = (post.extensions or {}).get('chapters')
    if not isinstance(stored, list):
        return []
    return [chapter for chapter in stored if isinstance(chapter, dict) and isinstance(chapter.get('start_s'), int)
            and isinstance(chapter.get('title'), str)]


def with_chapters(post, chapters: list[dict]) -> None:
    """Set `post`'s chapters, or remove them when `chapters` is empty. It assigns a new dict, as SQLAlchemy does not see
    a change inside the old one. The caller commits.
    """
    extensions = dict(post.extensions or {})
    if chapters:
        extensions['chapters'] = chapters
    else:
        extensions.pop('chapters', None)
    post.extensions = extensions
