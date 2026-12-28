"""Keyword filters from a Mastodon app (v2: /api/v2/filters and their keywords; v1: /api/v1/filters, one keyword
each), kept as PieFed's own filters (app.models.Filter), which the listings apply: the web's filter page and an app
show the same ones, and either may change them."""
from datetime import date, timedelta

import pytest

from app import db
from app.keyword_filters import AnywhereKeyword
from app.mastodon import ids
from app.models import Filter
from app.oauth_server import tokens
from app.utils import user_filters_home
from tests.factories import make_community, make_post, make_user


class _PinnedDate(date):
    """Stands in for `date` in app.mastodon.filters. `today()` is one day for the whole test, so a filter made just
    before midnight and checked just after is still dated from the same day.
    """
    pinned = None

    @classmethod
    def today(cls):
        return cls.pinned


@pytest.fixture(autouse=True)
def today(monkeypatch):
    """The day the filters module counts expiry from. Compare against this, not the clock."""
    monkeypatch.setattr(_PinnedDate, 'pinned', date.today())
    monkeypatch.setattr('app.mastodon.filters.date', _PinnedDate)
    return _PinnedDate.pinned


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Phanpy', ['https://app.example/cb'], 'read write', None)
    me, other = make_user(None, 'filterer', local=True), make_user(None, 'otherfilterer', local=True)
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write')
    theirs, _refresh = tokens.issue_token(registered, other, 'read write')
    return {'me': me, 'other': other, 'token': access, 'theirs': theirs, 'client': app.test_client()}


def _call(world, method, path, token=None, **kwargs):
    return getattr(world['client'], method)(path, headers={'Authorization': f"Bearer {token or world['token']}"},
                                            **kwargs)


def _mine(world):
    return Filter.query.filter_by(user_id=world['me'].id).all()


def test_a_v2_filter_is_made_as_the_sites_own(world, today):
    response = _call(world, 'post', '/api/v2/filters', json={
        'title': 'No spoilers', 'context': ['home', 'public'], 'filter_action': 'hide', 'expires_in': 86400 * 3,
        'keywords_attributes': [{'keyword': 'finale', 'whole_word': True}, {'keyword': 'Episode 9'}]})
    assert response.status_code == 200, response.get_data(as_text=True)
    [made] = _mine(world)
    assert (made.title, made.filter_home, made.filter_posts, made.filter_replies, made.hide_type) == (
        'No spoilers', True, True, False, 1)
    assert made.keywords.splitlines() == ['finale', 'Episode 9'] and made.expire_after == today + timedelta(3)
    body = response.get_json()
    assert body['id'] == str(made.id) and body['title'] == 'No spoilers' and body['filter_action'] == 'hide'
    assert sorted(body['context']) == ['home', 'public'] and body['statuses'] == []
    assert [k['keyword'] for k in body['keywords']] == ['finale', 'Episode 9']
    assert body['expires_at'].startswith((today + timedelta(3)).isoformat())


def test_a_form_encoded_filter_warns_on_threads(world):
    """Rails-style form fields (context[], keywords_attributes[][keyword]), as some apps send them. Warn and blur are
    both the site's semi-transparent filter.
    """
    response = _call(world, 'post', '/api/v2/filters', data={
        'title': 'Gentle', 'context[]': ['thread'], 'filter_action': 'blur',
        'keywords_attributes[][keyword]': ['soft', 'quiet']})
    assert response.status_code == 200, response.get_data(as_text=True)
    [made] = _mine(world)
    assert (made.filter_home, made.filter_posts, made.filter_replies, made.hide_type) == (False, False, True, 0)
    assert made.keywords.splitlines() == ['soft', 'quiet'] and made.expire_after is None
    assert response.get_json()['filter_action'] == 'warn' and response.get_json()['context'] == ['thread']


def test_filters_are_listed_read_changed_and_deleted(world):
    db.session.add(Filter(title='Web made', filter_home=True, filter_posts=False, filter_replies=False, hide_type=0,
                          keywords='cats\ndogs', user_id=world['me'].id))
    db.session.add(Filter(title='Not mine', keywords='x', user_id=world['other'].id))
    db.session.commit()
    [listed] = _call(world, 'get', '/api/v2/filters').get_json()
    assert listed['title'] == 'Web made' and listed['context'] == ['home'] and listed['filter_action'] == 'warn'
    assert _call(world, 'get', f"/api/v2/filters/{listed['id']}").get_json() == listed
    changed = _call(world, 'put', f"/api/v2/filters/{listed['id']}", json={
        'title': 'Renamed', 'context': ['public'], 'filter_action': 'hide',
        'keywords_attributes': [{'id': listed['keywords'][0]['id'], '_destroy': True}, {'keyword': 'birds'}]})
    assert changed.status_code == 200, changed.get_data(as_text=True)
    [row] = _mine(world)
    assert (row.title, row.filter_home, row.filter_posts, row.hide_type) == ('Renamed', False, True, 1)
    assert row.keywords.splitlines() == ['dogs', 'birds']
    assert _call(world, 'delete', f"/api/v2/filters/{listed['id']}").get_json() == {}
    assert _mine(world) == []


def test_a_filters_keywords_are_their_own_resources(world):
    made = _call(world, 'post', '/api/v2/filters', json={'title': 'Words', 'context': ['home'],
                                                          'keywords_attributes': [{'keyword': 'alpha'}]}).get_json()
    added = _call(world, 'post', f"/api/v2/filters/{made['id']}/keywords", json={'keyword': 'beta'})
    assert added.status_code == 200 and added.get_json()['keyword'] == 'beta'
    keywords = _call(world, 'get', f"/api/v2/filters/{made['id']}/keywords").get_json()
    assert [k['keyword'] for k in keywords] == ['alpha', 'beta']
    assert _call(world, 'get', f"/api/v2/filters/keywords/{keywords[1]['id']}").get_json()['keyword'] == 'beta'
    renamed = _call(world, 'put', f"/api/v2/filters/keywords/{keywords[0]['id']}", json={'keyword': 'gamma'})
    assert renamed.get_json()['keyword'] == 'gamma'
    assert _call(world, 'delete', f"/api/v2/filters/keywords/{keywords[1]['id']}").get_json() == {}
    assert _mine(world)[0].keywords.splitlines() == ['gamma']


def test_a_keyword_is_at_mastodons_path_alone(world):
    """Apps use /api/v2/filters/keywords/:id. /api/v2/filter_keywords/:id is no Mastodon path and must stay a 404."""
    made = _call(world, 'post', '/api/v2/filters', json={'title': 'Words', 'context': ['home'],
                                                          'keywords_attributes': [{'keyword': 'alpha'}]}).get_json()
    keyword = made['keywords'][0]['id']
    assert _call(world, 'get', f'/api/v2/filters/keywords/{keyword}').get_json()['keyword'] == 'alpha'
    for method in ('get', 'put', 'delete'):
        assert _call(world, method, f'/api/v2/filter_keywords/{keyword}', json={'keyword': 'k'}).status_code == 404
    assert _mine(world)[0].keywords.splitlines() == ['alpha']


def test_v1_filters_are_one_keyword_each(world, today):
    made = _call(world, 'post', '/api/v1/filters', json={'phrase': 'politics', 'context': ['home', 'thread'],
                                                          'irreversible': True, 'expires_in': 3600})
    assert made.status_code == 200, made.get_data(as_text=True)
    body = made.get_json()
    assert body['phrase'] == 'politics' and sorted(body['context']) == ['home', 'thread']
    assert body['irreversible'] is True and body['whole_word'] is True
    [row] = _mine(world)
    assert row.title == 'politics' and row.hide_type == 1 and row.keywords == 'politics'
    assert row.expire_after == today + timedelta(1)
    assert [f['phrase'] for f in _call(world, 'get', '/api/v1/filters').get_json()] == ['politics']
    changed = _call(world, 'put', f"/api/v1/filters/{body['id']}", json={'phrase': 'elections', 'context': ['public'],
                                                                         'irreversible': False}).get_json()
    assert changed['phrase'] == 'elections' and changed['context'] == ['public'] and changed['irreversible'] is False
    assert _call(world, 'get', f"/api/v1/filters/{body['id']}").get_json()['phrase'] == 'elections'
    assert _call(world, 'delete', f"/api/v1/filters/{body['id']}").get_json() == {} and _mine(world) == []


def test_a_v2_filter_of_several_keywords_is_several_v1_filters(world):
    _call(world, 'post', '/api/v2/filters', json={'title': 'Pair', 'context': ['home'],
                                                  'keywords_attributes': [{'keyword': 'one'}, {'keyword': 'two'}]})
    assert [f['phrase'] for f in _call(world, 'get', '/api/v1/filters').get_json()] == ['one', 'two']


@pytest.mark.parametrize('method, path, body', [
    ('post', '/api/v2/filters', {'context': ['home'], 'keywords_attributes': [{'keyword': 'x'}]}),
    ('post', '/api/v2/filters', {'title': 'No', 'context': ['home'], 'keywords_attributes': []}),
    ('post', '/api/v2/filters', {'title': 'Notes', 'context': ['notifications', 'account']}),
    ('post', '/api/v2/filters', {'title': 'Notes', 'context': ['home'], 'filter_action': 'shout'}),
    ('post', '/api/v2/filters', {'title': 'Notes', 'context': 'home'}),
    ('post', '/api/v2/filters', {'title': 'Notes', 'context': ['home'], 'expires_in': 'soon'}),
    ('post', '/api/v2/filters', {'title': 'Notes', 'context': ['home'],
                                 'keywords_attributes': [{'keyword': 'x' * 501}]}),
    ('post', '/api/v2/filters', {'title': 'Notes', 'context': ['home'], 'keywords_attributes': [{'keyword': ' '}]}),
    ('post', '/api/v1/filters', {'context': ['home']}),
    ('post', '/api/v1/filters', {'phrase': 'x', 'context': ['account']}),
    ('post', '/api/v2/filters', {'title': 'Notes', 'context': ['home', 'elsewhere']}),
], ids=['no-title', 'short-title', 'context', 'action', 'context-not-a-list', 'expiry', 'long', 'blank-keyword',
        'no-phrase', 'v1-context', 'unknown-context'])
def test_what_cannot_be_a_filter_is_refused(world, method, path, body):
    response = _call(world, method, path, json=body)
    assert response.status_code == 422 and 'error' in response.get_json(), response.get_data(as_text=True)
    assert _mine(world) == []


def test_another_persons_filter_is_not_found(world):
    theirs = Filter(title='Theirs', keywords='secret', user_id=world['other'].id, filter_home=True)
    db.session.add(theirs)
    db.session.commit()
    keyword = str(theirs.id * 1000 + 1)
    for method, path in [('get', f'/api/v2/filters/{theirs.id}'), ('put', f'/api/v2/filters/{theirs.id}'),
                         ('delete', f'/api/v2/filters/{theirs.id}'), ('get', f'/api/v2/filters/{theirs.id}/keywords'),
                         ('post', f'/api/v2/filters/{theirs.id}/keywords'), ('get', f'/api/v2/filters/keywords/{keyword}'),
                         ('put', f'/api/v2/filters/keywords/{keyword}'), ('delete', f'/api/v2/filters/keywords/{keyword}'),
                         ('get', f'/api/v1/filters/{keyword}'), ('put', f'/api/v1/filters/{keyword}'),
                         ('delete', f'/api/v1/filters/{keyword}'), ('get', '/api/v2/filters/99999999999'),
                         ('get', '/api/v2/filters/keywords/x')]:
        response = _call(world, method, path, json={'keyword': 'k', 'title': 'Title', 'phrase': 'p'})
        assert response.status_code == 404, (method, path, response.get_data(as_text=True))
    assert db.session.get(Filter, theirs.id).keywords == 'secret'


def test_a_change_needs_a_token_that_may_write(world):
    registered, _secret = tokens.register_app('Reader', ['https://app.example/cb'], 'read', None)
    reader, _refresh = tokens.issue_token(registered, world['me'], 'read')
    response = _call(world, 'post', '/api/v2/filters', token=reader, json={'title': 'Words', 'context': ['home']})
    assert response.status_code in (401, 403) and _mine(world) == []
    assert _call(world, 'get', '/api/v2/filters', token=reader).status_code == 200


def test_a_partial_change_keeps_what_it_does_not_name(world):
    made = _call(world, 'post', '/api/v2/filters', json={
        'title': 'Kept', 'context': ['home'], 'filter_action': 'hide', 'expires_in': 86400,
        'keywords_attributes': [{'keyword': 'one'}, {'keyword': 'two'}]}).get_json()
    first = made['keywords'][0]['id']
    changed = _call(world, 'put', f"/api/v2/filters/{made['id']}", json={
        'expires_in': '', 'keywords_attributes': [{'id': first, 'keyword': 'uno'}, {'id': first}]})
    assert changed.status_code == 200, changed.get_data(as_text=True)
    [row] = _mine(world)
    assert (row.title, row.filter_home, row.hide_type, row.expire_after) == ('Kept', True, 1, None)
    assert row.keywords.splitlines() == ['uno', 'two']


@pytest.mark.parametrize('body', [
    {'keywords_attributes': 'one'}, {'keywords_attributes': ['one']},
    {'keywords_attributes': [{'id': '1', '_destroy': True}]},           # a keyword of no filter of this one's
    {'expires_in': -5}, {'keywords_attributes': [{'keyword': 'two\nlines'}]},
], ids=['attributes-not-a-list', 'attribute-not-an-object', 'foreign-keyword', 'past', 'two-lines'])
def test_a_change_that_cannot_be_made_changes_nothing(world, body):
    made = _call(world, 'post', '/api/v2/filters', json={'title': 'Stays', 'context': ['home'],
                                                          'keywords_attributes': [{'keyword': 'stay'}]}).get_json()
    response = _call(world, 'put', f"/api/v2/filters/{made['id']}", json=body)
    assert response.status_code == 422, response.get_data(as_text=True)
    assert _mine(world)[0].keywords == 'stay'


def test_a_v1_change_keeps_what_it_does_not_name_and_a_delete_keeps_the_other_keywords(world, today):
    made = _call(world, 'post', '/api/v2/filters', json={'title': 'Pair', 'context': ['home'], 'filter_action': 'hide',
                                                          'keywords_attributes': [{'keyword': 'one'},
                                                                                  {'keyword': 'two'}]}).get_json()
    first, second = (keyword['id'] for keyword in made['keywords'])
    changed = _call(world, 'put', f'/api/v1/filters/{second}', json={'expires_in': 86400}).get_json()
    assert changed['phrase'] == 'two' and changed['irreversible'] is True and changed['context'] == ['home']
    assert _call(world, 'delete', f'/api/v1/filters/{first}').get_json() == {}
    [row] = _mine(world)
    assert row.keywords == 'two' and row.expire_after == today + timedelta(1)


def test_a_v1_phrase_too_short_for_a_title_is_still_its_title(world):
    _call(world, 'post', '/api/v1/filters', json={'phrase': 'ok', 'context': ['home']})
    assert _mine(world)[0].title == 'ok.'


def test_a_form_with_numbered_keyword_attributes(world):
    response = _call(world, 'post', '/api/v2/filters', data={
        'title': 'Numbered', 'context[]': 'home', 'keywords_attributes[1][keyword]': 'second',
        'keywords_attributes[0][keyword]': 'first'})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert _mine(world)[0].keywords.splitlines() == ['first', 'second']


def test_a_keyword_id_past_a_filters_lines_or_too_big_is_not_found(world):
    made = _call(world, 'post', '/api/v2/filters', json={'title': 'Short', 'context': ['home'],
                                                          'keywords_attributes': [{'keyword': 'only'}]}).get_json()
    assert _call(world, 'get', f"/api/v2/filters/keywords/{int(made['id']) * 1000 + 2}").status_code == 404
    assert _call(world, 'get', f'/api/v2/filters/keywords/{2 ** 64}').status_code == 404


def test_a_form_filter_without_keywords_and_a_filter_id_too_big(world):
    response = _call(world, 'post', '/api/v2/filters', data={'title': 'Bare', 'context[]': 'public'})
    assert response.status_code == 200 and _mine(world)[0].keywords == ''
    assert _call(world, 'get', f'/api/v2/filters/{2 ** 62}').status_code == 404


def test_contexts_the_site_has_no_counterpart_of_are_left_out(world):
    """Phanpy ticks every context, and PieFed has no counterpart of notifications and account."""
    response = _call(world, 'post', '/api/v2/filters', json={
        'title': 'Everywhere', 'context': ['home', 'notifications', 'public', 'thread', 'account'],
        'keywords_attributes': [{'keyword': 'all'}]})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert sorted(response.get_json()['context']) == ['home', 'public', 'thread']


def test_a_status_says_which_of_the_viewers_filters_it_matches(world, today):
    """Mastodon's v2 filters act in the app: it warns or hides by each status's `filtered`, so without that field a
    filter would do nothing there.
    """
    post = make_post(make_community('filtered'), world['other'], ap_id='https://piefed.example/filtered/1',
                     title='The Season Finale tonight')
    plain = make_post(make_community('unfiltered'), world['other'], ap_id='https://piefed.example/filtered/2',
                      title='Nothing to see')
    made = _call(world, 'post', '/api/v2/filters', json={
        'title': 'Spoilers', 'context': ['home'], 'filter_action': 'hide',
        'keywords_attributes': [{'keyword': 'finale'}, {'keyword': 'season'}, {'keyword': 'absent'}]}).get_json()
    db.session.add(Filter(user_id=world['me'].id, title='Old', keywords='finale', expire_after=today - timedelta(1)))
    db.session.add(Filter(user_id=world['other'].id, title='Theirs', keywords='finale'))
    db.session.commit()
    status = _call(world, 'get', f'/api/v1/statuses/{ids.status_id(post)}').get_json()
    assert status['filtered'] == [{'filter': made, 'keyword_matches': ['finale', 'season'], 'status_matches': []}]
    assert _call(world, 'get', f'/api/v1/statuses/{ids.status_id(plain)}').get_json()['filtered'] == []
    anonymous = world['client'].get(f'/api/v1/statuses/{ids.status_id(post)}').get_json()
    assert 'filtered' not in anonymous


def test_a_keyword_matches_inside_words_only_when_the_app_says_so(world):
    """whole_word false reaches the website's own filters and the status an app reads; true, or nothing, keeps whole
    words, and a keyword the website wrote is one."""
    post = make_post(make_community('words'), world['other'], ap_id='https://piefed.example/words/1',
                     title='A classic goalkeeper')
    db.session.add(Filter(title='Website', filter_home=True, keywords='keeper', user_id=world['me'].id))
    db.session.commit()
    made = _call(world, 'post', '/api/v2/filters', json={'title': 'App', 'context': ['home'], 'keywords_attributes': [
        {'keyword': 'Class', 'whole_word': False}, {'keyword': 'goal', 'whole_word': True},
        {'keyword': 'sic'}]}).get_json()
    assert [keyword['whole_word'] for keyword in made['keywords']] == [False, True, True]
    status = _call(world, 'get', f'/api/v1/statuses/{ids.status_id(post)}').get_json()
    assert [(found['filter']['title'], found['keyword_matches']) for found in status['filtered']] == [('App', ['Class'])]
    assert post.blocked_by_content_filter(user_filters_home(world['me'].id), world['me'].id) == 'App'


def test_whole_word_is_changed_alone_and_kept_when_not_named(world):
    made = _call(world, 'post', '/api/v2/filters', json={
        'title': 'Words', 'context': ['home'],
        'keywords_attributes': [{'keyword': 'one', 'whole_word': False}, {'keyword': 'two'}]}).get_json()
    first, second = (keyword['id'] for keyword in made['keywords'])
    filter_path = f"/api/v2/filters/{made['id']}"

    renamed = _call(world, 'put', f'/api/v2/filters/keywords/{first}', json={'keyword': 'uno'}).get_json()
    assert (renamed['keyword'], renamed['whole_word']) == ('uno', False)
    both = _call(world, 'put', filter_path, json={'keywords_attributes': [
        {'id': first, 'whole_word': True}, {'id': second, 'whole_word': 'false'}]}).get_json()
    assert [(k['keyword'], k['whole_word']) for k in both['keywords']] == [('uno', True), ('two', False)]
    flagged = _call(world, 'put', f'/api/v2/filters/keywords/{first}', json={'whole_word': False}).get_json()
    assert (flagged['keyword'], flagged['whole_word']) == ('uno', False)
    added = _call(world, 'post', f'{filter_path}/keywords', json={'keyword': 'three', 'whole_word': False}).get_json()
    assert added['whole_word'] is False
    _call(world, 'delete', f'/api/v2/filters/keywords/{first}')
    left = _call(world, 'get', filter_path).get_json()['keywords']
    assert [(k['keyword'], k['whole_word']) for k in left] == [('two', False), ('three', False)]


def test_a_v1_filter_carries_whole_word(world):
    made = _call(world, 'post', '/api/v1/filters', json={'phrase': 'ball', 'context': ['home'],
                                                          'whole_word': False}).get_json()
    assert made['whole_word'] is False
    path = f"/api/v1/filters/{made['id']}"
    assert _call(world, 'put', path, json={'phrase': 'foot'}).get_json()['whole_word'] is False
    changed = _call(world, 'put', path, json={'whole_word': True}).get_json()
    assert (changed['phrase'], changed['whole_word']) == ('foot', True)


def test_the_website_editing_a_filter_keeps_whole_word_for_the_keywords_left(world):
    """Any writer of Filter.keywords: a removed keyword that comes back starts from whole words."""
    _call(world, 'post', '/api/v2/filters', json={'title': 'Words', 'context': ['home'], 'keywords_attributes': [
        {'keyword': 'one', 'whole_word': False}, {'keyword': 'two', 'whole_word': False}]})
    [row] = _mine(world)
    row.keywords = 'ONE\nthree'
    db.session.commit()
    row.keywords = 'ONE\ntwo'
    db.session.commit()
    assert [(keyword, isinstance(keyword, AnywhereKeyword)) for keyword in row.keyword_list()] == [
        ('ONE', True), ('two', False)]


def test_a_blank_line_among_the_keywords_catches_nothing(world):
    post = make_post(make_community('blank'), world['other'], ap_id='https://piefed.example/blank/1',
                     title='Nothing to see here!')
    db.session.add(Filter(title='Gap', filter_home=True, keywords='cats\n\ndogs', user_id=world['me'].id))
    db.session.commit()
    found = user_filters_home(world['me'].id)
    assert found == {'Gap': {'cats', 'dogs'}}
    assert post.blocked_by_content_filter(found, world['me'].id) is False


def test_a_keyword_held_both_ways_in_one_group_matches_anywhere(world):
    """Two filters that hide completely share one group, where the same word may be a whole word in one of them."""
    for anywhere in ([], ['ball'], []):
        db.session.add(Filter(title='Ball', filter_home=True, hide_type=1, keywords='ball', anywhere_keywords=anywhere,
                              user_id=world['me'].id))
    db.session.commit()
    [keyword] = user_filters_home(world['me'].id)['-1']
    assert isinstance(keyword, AnywhereKeyword)
