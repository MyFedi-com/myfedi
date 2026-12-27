"""`app.bearer.bearer_credentials`: the token in an `Authorization: Bearer` header, which every reader of such a header
goes through. RFC 9110 §11.1 makes the scheme case-insensitive, with one or more spaces before the token.
"""
import pytest

from app.bearer import bearer_credentials


@pytest.mark.parametrize('header', ['Bearer abc', 'bearer abc', 'BEARER abc', 'bEaReR abc', 'Bearer   abc',
                                    'Bearer abc ', 'Bearer  abc  '])
def test_the_scheme_in_any_case_and_any_number_of_spaces(header):
    assert bearer_credentials(header) == 'abc'


@pytest.mark.parametrize('header', [None, '', 'Bearer', 'Bearer ', 'Bearer    ', 'Basic abc', 'Bearerabc',
                                    'Bearer\tabc', 'Token abc', 'XBearer abc', 'Bеarer abc'])
def test_no_bearer_credentials(header):
    """The odd ones are a tab where a space belongs, and a look-alike letter (a Cyrillic e) in the scheme."""
    assert bearer_credentials(header) is None


def test_the_token_is_kept_as_it_is_between_its_ends():
    assert bearer_credentials('Bearer a.b-c_d~e+f/g==') == 'a.b-c_d~e+f/g=='
