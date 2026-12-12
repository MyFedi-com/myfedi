"""Entity-tags and If-None-Match as RFC 9110 defines them (audit 2026-12-12, H6).

Every view sent its validator unquoted (`5hot_0`), which RFC 9110 section 8.8.3 does not allow
(`entity-tag = [ weak ] opaque-tag`, `opaque-tag = DQUOTE *etagc DQUOTE`), and request_etag_matches compared the
whole If-None-Match field with it as one string, so a weakened validator (`W/"x"`, as a compressing proxy sends), a
list (`"a", "x"`) and `*` never matched (section 13.1.2).
"""
import pytest

from app.utils import etag_opaque, quoted_etag, request_etag_matches, return_304
from tests.conftest import forget_login

CURRENT = '5hot_0'


def test_an_etag_is_sent_quoted():
    assert quoted_etag(CURRENT) == '"5hot_0"'


@pytest.mark.parametrize('state, opaque', [
    ('hot_all_piefed.example:8443_1700000000000', 'hot_all_piefed.example:8443_1700000000000'),
    ('7@3hot_-12', '7@3hot_-12'),
    ('a b"c\\d%e', 'a%20b%22c%5Cd%25e'),
    ('café', 'caf%C3%A9'),
])
def test_only_etagc_characters_reach_the_header(state, opaque):
    """Section 8.8.3's etagc excludes space, DQUOTE and controls; a sort or host taken from the request may carry
    them, so they are percent-encoded (and '%' too, so two states never share a tag)."""
    assert etag_opaque(state) == opaque
    assert quoted_etag(state) == f'"{opaque}"'


@pytest.mark.parametrize('if_none_match, matches', [
    ('"5hot_0"', True),
    ('W/"5hot_0"', True),
    ('w/"5hot_0"', True),
    ('"other", "5hot_0"', True),
    ('"other",W/"5hot_0" , "third"', True),
    ('*', True),
    ('5hot_0', True),
    ('"other"', False),
    ('"5hot_00"', False),
    ('W/"other", "x"', False),
    ('', False),
], ids=['strong', 'weak', 'weak lowercase prefix', 'in a list', 'weak in a list', 'star',
        'unquoted as sent before', 'another', 'a longer one', 'list of others', 'empty'])
def test_if_none_match_is_a_list_compared_weakly(app, if_none_match, matches):
    """Section 13.1.2: If-None-Match uses the weak comparison over a list, and `*` matches any current
    representation. An unquoted validator, as this app sent before, still matches, so no cached page is lost."""
    with app.test_request_context('/', headers={'If-None-Match': if_none_match}):
        assert request_etag_matches(CURRENT) is matches


def test_no_if_none_match_matches_nothing(app):
    with app.test_request_context('/'):
        assert request_etag_matches(CURRENT) is False


def test_a_state_with_escaped_characters_matches_its_own_tag(app):
    state = 'a b"c'
    with app.test_request_context('/', headers={'If-None-Match': quoted_etag(state)}):
        assert request_etag_matches(state) is True


@pytest.mark.parametrize('if_none_match', ['*', '"other", W/"5hot_0"'])
def test_a_304_carries_the_current_quoted_etag_not_the_field_sent(app, if_none_match):
    """The 304 echoed the If-None-Match field back as the ETag, so a `*` or a list became the validator."""
    forget_login()   # an anonymous caller: the session-wide app context still holds whoever an earlier test logged in
    with app.test_request_context('/', headers={'If-None-Match': if_none_match}):
        response = return_304(CURRENT, 'application/rss+xml')
    assert response.status_code == 304
    assert response.headers['ETag'] == '"5hot_0"'
    assert response.headers['Content-Type'] == 'application/rss+xml'
