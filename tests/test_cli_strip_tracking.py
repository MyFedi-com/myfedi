"""app.cli.strip_tracking, which every item link that `flask rss-feeds` imports goes through before make_post. It runs
outside the per-item try, so a link furl cannot read must come back unchanged, for make_post to refuse, rather than
raise and end the whole feed's run.
"""
import pytest

from app.cli import strip_tracking


def test_tracking_parameters_are_removed_and_the_rest_kept():
    assert strip_tracking('https://e.example/a?utm_source=x&id=2&at_medium=y&traffic_source=z') == (
        'https://e.example/a?id=2')


@pytest.mark.parametrize('url', [None, ''])
def test_no_link_is_the_empty_string(url):
    assert strip_tracking(url) == ''


@pytest.mark.parametrize('url', ['https://[x/?utm_a=1', 'https://e.example:port/?utm_a=1', 'https://%zz/?utm_a=1'])
def test_a_link_furl_cannot_read_comes_back_unchanged(url):
    assert strip_tracking(url) == url
