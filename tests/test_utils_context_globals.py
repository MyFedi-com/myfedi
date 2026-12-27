"""Small helpers in app/utils.py: directories, timezones, themes, file name templates, debug checkpoints, numbers and
dates for people, and JSON responses.
"""

import json
import os
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from flask import g

from app.models import utcnow
from app.utils import (debug_checkpoint, ensure_directory_exists, get_timezones,
                        humanize_number, localize_datetime, orjson_response,
                        render_from_tpl, round_invisible_digits, theme_list)


class TestGetTimezones:
    """The timezone picker's choices, grouped by region."""

    def test_regions_are_grouped(self, app):
        result = get_timezones()
        assert 'Europe' in result
        assert 'America' in result

    def test_excluded_regions_are_absent(self, app):
        """Entries such as Etc/ are noise in a picker."""
        result = get_timezones()
        for region in ['Arctic', 'Atlantic', 'Etc', 'Other']:
            assert region not in result

    def test_entries_are_value_label_pairs(self, app):
        assert ('Europe/London', 'Europe/London') in get_timezones()['Europe']

    def test_zones_without_a_region_are_skipped(self, app):
        """UTC has no slash, so it must not appear as its own region."""
        assert 'UTC' not in get_timezones()


class TestRenderFromTpl:
    """The `{% year %}`-style tags."""

    def test_year_is_substituted(self, app):
        assert render_from_tpl('{% year %}') == str(utcnow().year)

    def test_whitespace_inside_the_tag_is_ignored(self, app):
        assert render_from_tpl('{%year%}') == str(utcnow().year)

    def test_day_and_month_are_zero_padded(self, app):
        now = utcnow()
        assert render_from_tpl('{% day %}') == f'{now.day:02d}'
        assert render_from_tpl('{% month %}') == f'{now.month:02d}'

    def test_week_is_the_iso_week_number(self, app):
        assert render_from_tpl('{% week %}') == f'{utcnow().isocalendar()[1]:02d}'

    def test_an_unknown_tag_is_left_alone(self, app):
        assert render_from_tpl('{% nonsense %}') == '{% nonsense %}'

    def test_text_around_the_tag_survives(self, app):
        assert render_from_tpl('backup-{% year %}.zip').startswith('backup-')


class TestHumanizeNumber:
    """Counts shortened for display."""

    def test_falsy_values_render_as_zero(self, app):
        with app.test_request_context('/'):
            g.locale = 'en'
            assert humanize_number(0) == '0'
            assert humanize_number(None) == '0'

    def test_large_numbers_are_abbreviated(self, app):
        """Babel's compact format has no decimals by default, so this is '1K' and not '1.2K'."""
        with app.test_request_context('/'):
            g.locale = 'en'
            assert humanize_number(1215) == '1K'


class TestRoundInvisibleDigits:
    """The number that picks the plural form for a shortened count."""

    def test_none_becomes_zero(self, app):
        with app.test_request_context('/'):
            g.locale = 'en'
            assert round_invisible_digits(None) == 0

    def test_small_numbers_are_returned_unchanged(self, app):
        with app.test_request_context('/'):
            g.locale = 'en'
            assert round_invisible_digits(123) == 123

    def test_numbers_that_abbreviate_are_rounded_to_the_visible_digits(self, app):
        """1215 shows as '1K', so the plural must be the one for 1000."""
        with app.test_request_context('/'):
            g.locale = 'en'
            assert round_invisible_digits(1215) == 1000


class TestLocalizeDatetime:
    """Times shown relative to now."""

    def test_a_recent_time_reads_as_relative(self, app):
        result = localize_datetime(utcnow() - timedelta(hours=2))
        assert 'hour' in result

    def test_an_unknown_locale_falls_back_to_english(self, app):
        result = localize_datetime(utcnow() - timedelta(hours=2), locale='nonsense')
        assert 'hour' in result


class TestDebugCheckpoint:
    """Timing checkpoints kept on `g`. The `app` fixture holds one app context for the whole run, so `g` outlives each
    request context here and every test clears it first.
    """

    def test_the_first_checkpoint_has_no_delta(self, app):
        with app.test_request_context('/'):
            g.__dict__.clear()
            _, delta = debug_checkpoint('first')
            assert delta == 0

    def test_a_later_checkpoint_measures_from_the_previous_one(self, app):
        with app.test_request_context('/'):
            g.__dict__.clear()
            debug_checkpoint('first')
            _, delta = debug_checkpoint('second')
            assert delta >= 0

    def test_checkpoints_accumulate_on_g(self, app):
        with app.test_request_context('/'):
            g.__dict__.clear()
            debug_checkpoint('first')
            debug_checkpoint('second')
            assert [name for name, _ in g._debug_checkpoints] == ['first', 'second']

    def test_checkpoints_do_not_leak_between_requests(self, app):
        """In production each request has its own `g`; here the clearing stands in for that."""
        with app.test_request_context('/'):
            g.__dict__.clear()
            debug_checkpoint('first')
        with app.test_request_context('/'):
            g.__dict__.clear()
            _, delta = debug_checkpoint('fresh')
            assert delta == 0


class TestThemeList:
    """The choices of the theme picker."""

    def test_the_built_in_theme_is_always_first(self, app):
        assert theme_list()[0] == ('piefed', 'PieFed')

    def test_every_entry_is_a_directory_and_display_name_pair(self, app):
        assert all(isinstance(entry, tuple) and len(entry) == 2 for entry in theme_list())


class TestOrjsonResponse:
    """A JSON response with its status and headers."""

    def test_serialises_the_object_as_json(self, app):
        response = orjson_response({'a': 1})
        assert response.mimetype == 'application/json'
        assert json.loads(response.get_data()) == {'a': 1}

    def test_the_status_and_headers_are_honoured(self, app):
        response = orjson_response({}, status=404, headers={'X-Test': 'yes'})
        assert response.status_code == 404
        assert response.headers['X-Test'] == 'yes'


class TestEnsureDirectoryExists:
    """Absolute and relative paths both work. Most callers in app/ pass a relative one."""

    def test_an_absolute_nested_path_is_created(self, app, tmp_path):
        target = tmp_path / 'a' / 'b' / 'c'

        ensure_directory_exists(str(target))

        assert target.is_dir()

    def test_an_absolute_path_with_a_trailing_slash_is_created(self, app, tmp_path):
        target = tmp_path / 'trailing'

        ensure_directory_exists(str(target) + '/')

        assert target.is_dir()

    def test_a_nested_relative_directory_is_created(self, app, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        ensure_directory_exists('a/b/c')

        assert (tmp_path / 'a' / 'b' / 'c').is_dir()

    def test_a_relative_path_is_created_relative_to_the_cwd_not_the_root(self, app, tmp_path, monkeypatch):
        """A version that put '/' in front of its argument would pass the test above, and write to the filesystem root.
        The name is random because the test container keeps what an earlier run left at the root.
        """
        monkeypatch.chdir(tmp_path)
        unique = f'rel-{uuid4().hex}/target'

        ensure_directory_exists(unique)

        assert (tmp_path / unique).is_dir()
        assert not os.path.isdir('/' + unique)

    def test_an_existing_directory_is_left_alone(self, app, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        os.mkdir('exists')
        with open(os.path.join('exists', 'keep.txt'), 'w') as f:
            f.write('kept')

        ensure_directory_exists('exists')

        with open(os.path.join('exists', 'keep.txt')) as f:
            assert f.read() == 'kept'

    def test_an_existing_absolute_directory_is_left_alone(self, app, tmp_path):
        target = tmp_path / 'exists_abs'
        target.mkdir()
        (target / 'keep.txt').write_text('kept')

        ensure_directory_exists(str(target))

        assert (target / 'keep.txt').read_text() == 'kept'

    def test_an_unwritable_directory_warns_rather_than_raising(self, app, tmp_path, monkeypatch, caplog):
        """os.access is replaced because the test container runs as root, whom the mode bits do not stop."""
        monkeypatch.chdir(tmp_path)
        os.mkdir('readonly')
        monkeypatch.setattr(os, 'access', lambda path, mode: False)

        with caplog.at_level('WARNING'):
            ensure_directory_exists('readonly')

        assert 'not writable' in caplog.text
