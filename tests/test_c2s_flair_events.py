"""Post flair and event posts through the C2S API (docs/superpowers/specs/2026-12-27-c2s-flair-events-design.md): a
community's flairs on its item (F1), its posts of one flair (F2), flair on a new or edited post and the edit that used
to remove it (F3, F4), events made and edited through the outbox (F5), the posts of hidden flairs left out of the reads
(F6), and event posts in the community reads (F7).
"""
import json
from datetime import timedelta
from itertools import count
from urllib.parse import quote

import pytest

import app.activitypub.actor as activitypub_actor
from app import db
from app.constants import POST_TYPE_EVENT
from app.models import Domain, Event, Instance, Post, utcnow
from app.oauth_server import tokens
from app.shared.post_fields import tags_from_string_old
from tests.factories import make_community, make_community_flair, make_community_member, make_flair_block, make_post, \
    make_user

_SERIAL = count()
AS = 'application/activity+json'
CONTEXT = 'https://www.w3.org/ns/activitystreams'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
FLAIR = 'lemmy:CommunityTag'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A local person with a full token, another person, and a community they both belong to, with two flairs (one
    blurring pictures) and none in a second community. Any fetch of a URL fails the test."""
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'c2s30me', local=True, with_keys=True)
    other = make_user(None, 'c2s30other', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    cooking = make_community('cooking30')
    plain = make_community('plain30')
    db.session.commit()
    for community in (cooking, plain):
        make_community_member(me, community)
        make_community_member(other, community)
    recipes = make_community_flair(cooking, 'Recipes', text_color='#ffffff', background_color='#1a5fb4')
    spoilers = make_community_flair(cooking, 'spoilers')
    spoilers.blur_images = True
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'other': other, 'cooking': cooking, 'plain': plain, 'recipes': recipes, 'spoilers': spoilers,
            'token': access, 'client': app.test_client()}


def _send(world, body):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {world['token']}"}, content_type=AS)


def _get(world, path):
    return world['client'].get(path, headers={'Accept': AS, 'Authorization': f"Bearer {world['token']}"})


def _created(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, error, status=400):
    assert (response.status_code, response.get_json()) == (status, {'error': error}), response.get_data(as_text=True)


def _item(world, community) -> dict:
    """The community's item as the owner's joined communities list it."""
    response = _get(world, f"/u/{world['me'].user_name}/communities?page=true")
    assert response.status_code == 200, response.get_data(as_text=True)
    return next(item for item in response.get_json()['orderedItems'] if item['preferredUsername'] == community.name)


def _flair_id(world, flair) -> str:
    """The id F1 names for `flair`."""
    return next(entry['id'] for entry in _item(world, world['cooking'])['lemmy:tagsForPosts']
                if entry['display_name'] == flair.flair)


def _tag(world, *flairs) -> list[dict]:
    return [{'type': FLAIR, 'id': _flair_id(world, flair)} for flair in flairs]


def _page(world, community, query='page=true') -> dict:
    response = _get(world, f"/u/{world['me'].user_name}/communities/{community.id}?{query}")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _titles(document) -> list[str]:
    return [item['object']['name'] for item in document['orderedItems']]


def _post(world, community=None, title='A post', author=None, flairs=()):
    """A post by `author` (the other person) in `community` (cooking), with `flairs`."""
    post = make_post(community or world['cooking'], author or world['other'], title=title,
                     ap_id=f'https://test.piefed.local/post/c2s30-{next(_SERIAL)}')
    post.flair = list(flairs)
    db.session.commit()
    return post


def _note(world, **overrides) -> dict:
    """A titled post to cooking, as a client sends it. An override of None leaves its key out."""
    note = {'type': 'Page', 'name': 'Soup', 'content': 'A good soup.', 'to': [PUBLIC],
            'cc': [world['cooking'].public_url()]}
    note.update(overrides)
    return {key: value for key, value in note.items() if value is not None}


def _create(world, obj):
    return _send(world, {'type': 'Create', 'to': obj.get('to', []), 'cc': obj.get('cc', []), 'object': obj})


def _made(world, obj) -> Post:
    created = _created(_create(world, obj))
    return Post.query.filter_by(ap_id=created['object']['id']).one()


def _iso(delta: timedelta) -> str:
    return (utcnow() + delta).replace(microsecond=0).isoformat() + 'Z'


def _event(world, **overrides) -> dict:
    """An online event to cooking, starting in two days for two hours. An override of None leaves its key out."""
    event = {'type': 'Event', 'name': 'Soup night', 'content': 'Bring a bowl.', 'to': [PUBLIC],
             'cc': [world['cooking'].public_url()], 'startTime': _iso(timedelta(days=2)),
             'endTime': _iso(timedelta(days=2, hours=2)), 'timezone': 'Europe/Berlin', 'isOnline': True,
             'onlineLink': 'https://meet.example/soup'}
    event.update(overrides)
    return {key: value for key, value in event.items() if value is not None}


def _update(world, post, obj):
    return _send(world, {'type': 'Update', 'object': {'id': post.ap_id, **obj}})


# F1: a community's flairs

def test_a_community_names_its_flairs_by_name_as_its_group_does(world):
    flairs = _item(world, world['cooking'])['lemmy:tagsForPosts']
    assert [entry['display_name'] for entry in flairs] == ['Recipes', 'spoilers']
    recipes = flairs[0]
    assert (recipes['type'], recipes['text_color'], recipes['background_color'], recipes['blur_images']) == \
        (FLAIR, '#ffffff', '#1a5fb4', False)
    assert flairs[1]['blur_images'] is True
    assert flairs == sorted(world['cooking'].flair_for_ap(version=1), key=lambda e: e['display_name'].lower())


def test_a_community_without_flair_names_none(world):
    assert 'lemmy:tagsForPosts' not in _item(world, world['plain'])


# F2: posts of one flair

def test_a_community_read_narrowed_to_a_flair_lists_only_its_posts_and_keeps_it_in_every_link(world):
    _post(world, title='Plain soup')
    _post(world, title='Tomato soup', flairs=[world['recipes']])
    _post(world, title='Spoiled', flairs=[world['spoilers']])
    named = quote(_flair_id(world, world['recipes']), safe='')
    page = _page(world, world['cooking'], f'flair={named}&page=true')
    assert _titles(page) == ['Tomato soup']
    assert page['id'].startswith(f"{page['partOf']}&page=true") and f'flair={named}' in page['partOf']
    collection = _page(world, world['cooking'], f'flair={named}')
    assert collection['first'].endswith(f'?flair={named}&page=true')
    assert _titles(_page(world, world['cooking'], f'flair={named}&sort=new&page=1')) == ['Tomato soup']
    assert f'flair={named}&sort=new' in _page(world, world['cooking'], f'flair={named}&sort=new')['first']


def test_a_narrowed_read_pages_on_with_its_flair(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    _post(world, title='One', flairs=[world['recipes']])
    _post(world, title='Plain')
    _post(world, title='Two', flairs=[world['recipes']])
    named = quote(_flair_id(world, world['recipes']), safe='')
    first = _page(world, world['cooking'], f'flair={named}&page=true')
    assert _titles(first) == ['Two'] and f'flair={named}&page=true&max_id=' in first['next']
    second = _get(world, first['next'].replace('https://test.piefed.local', ''))
    assert _titles(second.get_json()) == ['One']
    sorted_first = _page(world, world['cooking'], f'flair={named}&sort=new&page=1')
    assert sorted_first['next'].endswith(f'flair={named}&sort=new&page=2')


@pytest.mark.parametrize('named', ['https://test.piefed.local/c/plain30/tag/999999', 'not a flair', '',
                                   'https://test.piefed.local/c/cooking30/tag/x'])
def test_a_flair_of_no_flair_of_the_community_lists_nothing(world, named):
    _post(world, title='Tomato soup', flairs=[world['recipes']])
    assert _titles(_page(world, world['cooking'], f"flair={quote(named, safe='')}&page=true")) == []
    assert _titles(_page(world, world['cooking'], f"flair={quote(named, safe='')}&sort=hot&page=1")) == []


def test_another_communitys_flair_lists_nothing(world):
    theirs = make_community_flair(world['plain'], 'Recipes')
    _post(world, title='Tomato soup', flairs=[world['recipes']])
    named = quote(f"{world['plain'].public_url()}/tag/{theirs.id}", safe='')
    assert _titles(_page(world, world['cooking'], f'flair={named}&page=true')) == []


def test_a_flair_is_found_by_its_stored_id_too(world):
    world['recipes'].ap_id = 'https://elsewhere.example/c/cooking/tag/7'
    db.session.commit()
    _post(world, title='Tomato soup', flairs=[world['recipes']])
    named = quote(world['recipes'].ap_id, safe='')
    assert _titles(_page(world, world['cooking'], f'flair={named}&page=true')) == ['Tomato soup']


# F3: flair on a new post

def test_a_new_post_takes_the_flairs_its_tag_names_once_each(world):
    tags = _tag(world, world['recipes'], world['spoilers'], world['recipes'])
    post = _made(world, _note(world, tag=[*tags, {'type': 'Hashtag', 'name': '#soup'}, 'junk']))
    assert sorted(flair.flair for flair in post.flair) == ['Recipes', 'spoilers']
    shown = _titles(_page(world, world['cooking'], f"flair={quote(tags[0]['id'], safe='')}&page=true"))
    assert shown == ['Soup']


def test_a_new_post_without_tag_has_no_flair(world):
    assert _made(world, _note(world)).flair == []


def test_a_single_tag_object_is_read_as_a_list(world):
    post = _made(world, _note(world, tag=_tag(world, world['recipes'])[0]))
    assert [flair.flair for flair in post.flair] == ['Recipes']


def test_a_new_post_naming_another_communitys_flair_is_refused_and_not_made(world):
    theirs = make_community_flair(world['plain'], 'Elsewhere')
    named = f"{world['plain'].public_url()}/tag/{theirs.id}"
    before = Post.query.count()
    _refused(_create(world, _note(world, tag=[{'type': FLAIR, 'id': named}])), f'{named} is not a flair of cooking30')
    _refused(_create(world, _note(world, tag=[{'type': FLAIR}])), 'None is not a flair of cooking30')
    assert Post.query.count() == before


def test_a_poll_takes_flair_too(world):
    poll = {'type': 'Question', 'name': 'Pie or cake?', 'to': [PUBLIC], 'cc': [world['cooking'].public_url()],
            'duration': 'P1D', 'oneOf': [{'type': 'Note', 'name': 'Pie'}, {'type': 'Note', 'name': 'Cake'}],
            'tag': _tag(world, world['recipes'])}
    assert [flair.flair for flair in _made(world, poll).flair] == ['Recipes']


# F4: flair on an edit, and the edit that removed it

def test_an_edit_without_tag_keeps_the_posts_flair_and_hashtags(world):
    post = _made(world, _note(world, tag=_tag(world, world['recipes'])))
    post.tags = tags_from_string_old('soup, dinner')
    db.session.commit()
    _created(_update(world, post, {'type': 'Page', 'content': 'A better soup.'}))
    db.session.expire_all()
    post = db.session.get(Post, post.id)
    assert ([flair.flair for flair in post.flair], sorted(tag.name for tag in post.tags), post.body) == \
        (['Recipes'], ['dinner', 'soup'], 'A better soup.')


def test_an_edit_naming_flairs_replaces_them_and_an_empty_tag_removes_them(world):
    post = _made(world, _note(world, tag=_tag(world, world['recipes'])))
    post.tags = tags_from_string_old('soup')
    db.session.commit()
    _created(_update(world, post, {'type': 'Page', 'tag': _tag(world, world['spoilers'])}))
    db.session.expire_all()
    assert [flair.flair for flair in db.session.get(Post, post.id).flair] == ['spoilers']
    _created(_update(world, post, {'type': 'Page', 'tag': [{'type': 'Hashtag', 'name': '#soup'}]}))
    db.session.expire_all()
    post = db.session.get(Post, post.id)
    assert (post.flair, [tag.name for tag in post.tags]) == ([], ['soup'])


def test_an_edit_naming_a_foreign_flair_is_refused_and_changes_nothing(world):
    post = _made(world, _note(world, tag=_tag(world, world['recipes'])))
    _refused(_update(world, post, {'type': 'Page', 'content': 'Changed', 'tag': [{'type': FLAIR, 'id': 'x'}]}),
             'x is not a flair of cooking30')
    db.session.expire_all()
    post = db.session.get(Post, post.id)
    assert ([flair.flair for flair in post.flair], post.body) == (['Recipes'], 'A good soup.')


# F5: events

def test_an_online_event_is_made_with_its_fields_in_utc_and_read_back_as_an_event(world):
    obj = _event(world, joinMode='donation', maximumAttendeeCapacity=12, tag=_tag(world, world['recipes']),
                 attachment=[{'type': 'Link', 'href': 'https://soup.example/night', 'name': 'More info'}],
                 startTime='2031-03-01T19:00:00+01:00', endTime='2031-03-01T21:30:00+01:00')
    post = _made(world, obj)
    event = db.session.get(Event, post.id)
    assert post.type == POST_TYPE_EVENT and post.url is None and [f.flair for f in post.flair] == ['Recipes']
    assert (event.start.isoformat(), event.end.isoformat(), event.timezone) == \
        ('2031-03-01T18:00:00', '2031-03-01T20:30:00', 'Europe/Berlin')
    assert (event.online, event.online_link, event.join_mode, event.max_attendees, event.more_info_url) == \
        (True, 'https://meet.example/soup', 'donation', 12, 'https://soup.example/night')
    shown = next(item['object'] for item in _page(world, world['cooking'])['orderedItems']
                 if item['object']['name'] == 'Soup night')
    assert (shown['type'], shown['startTime'], shown['endTime'], shown['timezone'], shown['isOnline']) == \
        ('Event', '2031-03-01T18:00:00+00:00', '2031-03-01T20:30:00+00:00', 'Europe/Berlin', True)
    assert any(tag.get('type') == FLAIR for tag in shown['tag'])


def test_a_bare_event_is_wrapped_in_a_create_and_made_as_a_bare_page_is(world):
    created = _created(_send(world, _event(world, tag=_tag(world, world['recipes']))))
    assert created['type'] == 'Create' and created['object']['type'] == 'Event'
    post = Post.query.filter_by(ap_id=created['object']['id']).one()
    event = db.session.get(Event, post.id)
    assert post.type == POST_TYPE_EVENT and [f.flair for f in post.flair] == ['Recipes']
    assert (event.timezone, event.online, event.online_link) == ('Europe/Berlin', True, 'https://meet.example/soup')


def test_a_bare_event_attributed_to_another_actor_is_refused_and_not_made(world):
    before = Post.query.count()
    response = _send(world, _event(world, attributedTo=world['other'].public_url()))
    assert response.status_code == 403
    assert Post.query.count() == before


def test_an_event_in_person_keeps_its_place_and_is_free_with_no_limit_at_first(world):
    place = {'address': ' 1 Main St ', 'city': 'Nashua', 'country': 'US'}
    post = _made(world, _event(world, isOnline=None, onlineLink=None, location=place))
    event = db.session.get(Event, post.id)
    assert (event.online, event.online_link, event.location, event.join_mode, event.max_attendees) == \
        (False, None, {'address': '1 Main St', 'city': 'Nashua', 'country': 'US'}, 'free', 0)


def test_an_events_one_picture_is_its_banner(world, monkeypatch):
    class Picture:
        source_url = 'https://test.piefed.local/static/media/banner.png'
        alt_text = None
    monkeypatch.setattr('app.activitypub.c2s.c2s_media.pictures', lambda obj, owner: [Picture()])
    monkeypatch.setattr('app.shared.post.make_image_sizes', lambda *args, **kwargs: None)
    monkeypatch.setattr('app.shared.post.is_image_url', lambda url: url.endswith('.png'))
    post = _made(world, _event(world))
    assert post.type == POST_TYPE_EVENT and post.url is None and post.image is not None
    monkeypatch.setattr('app.activitypub.c2s.c2s_media.pictures', lambda obj, owner: [Picture(), Picture()])
    _refused(_create(world, _event(world)), 'An event has one picture, its banner')


@pytest.mark.parametrize('overrides, error', [
    ({'startTime': None}, 'An event needs a startTime'),
    ({'endTime': '  '}, 'An event needs a endTime'),
    ({'startTime': 'tomorrow'}, 'startTime must be a time'),
    ({'startTime': '2031-03-01T19:00:00'}, 'startTime must name its offset'),
    ({'timezone': 'Mars/Olympus'}, 'An event needs a timezone this server knows'),
    ({'timezone': None}, 'An event needs a timezone this server knows'),
    ({'startTime': '2001-01-01T00:00:00Z'}, 'This time is in the past.'),
    ({'endTime': '2001-01-01T00:00:00Z'}, 'This time is in the past.'),
    ({'startTime': '2031-03-02T00:00:00Z', 'endTime': '2031-03-01T00:00:00Z'}, 'Start must be less than end.'),
    ({'isOnline': 'yes'}, 'isOnline must be true or false'),
    ({'onlineLink': None}, 'Online link is required for online events.'),
    ({'onlineLink': 'ftp://meet.example'}, 'The online link must start with http:// or https://'),
    ({'onlineLink': 'https://soup.example/' + 'a' * 1004}, 'Links can be at most 1024 characters.'),
    ({'onlineLink': 7}, 'The online link must start with http:// or https://'),
    ({'joinMode': 'restricted'}, 'joinMode must be one of free, donation, paid'),
    ({'maximumAttendeeCapacity': -1}, 'maximumAttendeeCapacity must be a whole number from 0'),
    ({'maximumAttendeeCapacity': True}, 'maximumAttendeeCapacity must be a whole number from 0'),
    ({'maximumAttendeeCapacity': '5'}, 'maximumAttendeeCapacity must be a whole number from 0'),
    ({'attachment': [{'type': 'Link', 'href': 'javascript:x', 'name': 'More info'}]},
     'The more information link must start with http:// or https://'),
    ({'attachment': [{'type': 'Link', 'href': 'https://soup.example'}]},
     'An event has no link but its more information link'),
    ({'url': 'https://soup.example'}, 'An event has no link but its more information link'),
    ({'name': None}, "Validation failed: Title can't be blank"),
    ({'content': 'x' * 5001}, 'Validation failed: Text is longer than 5000 characters'),
    ({'cc': []}, 'An event goes to a community'),
])
def test_an_event_the_websites_form_would_refuse_is_refused_and_not_made(world, overrides, error):
    before = Post.query.count()
    status = 422 if error.startswith('Validation failed: Text') else 400
    _refused(_create(world, _event(world, **overrides)), error, status)
    assert Post.query.count() == before


@pytest.mark.parametrize('location, error', [
    (None, 'location names an address, a city and a country'),
    ({'address': '1 Main St', 'city': 'Nashua', 'country': 'US', 'zip': '03061'},
     'location names an address, a city and a country'),
    ({'address': '1 Main St', 'city': ' ', 'country': 'US'}, 'City is required for physical events.'),
    ({'address': '1 Main St', 'city': 'Nashua'}, 'Country is required for physical events.'),
    ({'address': 5, 'city': 'Nashua', 'country': 'US'}, 'Address is required for physical events.'),
])
def test_an_event_in_person_needs_its_whole_place(world, location, error):
    _refused(_create(world, _event(world, isOnline=False, onlineLink=None, location=location)), error)


@pytest.mark.parametrize('overrides', [
    {'onlineLink': 'https://banned.example/meet'},
    {'attachment': [{'type': 'Link', 'href': 'https://banned.example/info', 'name': 'More info'}]},
])
def test_an_event_link_to_a_banned_domain_is_refused_as_the_websites_form_refuses_it(world, overrides):
    db.session.add(Domain(name='banned.example', banned=True))
    db.session.commit()
    before = Post.query.count()
    _refused(_create(world, _event(world, **overrides)), 'Links to banned.example are not allowed.')
    assert Post.query.count() == before
    post = _made(world, _event(world))
    _refused(_update(world, post, _event(world, to=None, cc=None, **overrides)),
             'Links to banned.example are not allowed.')


@pytest.mark.parametrize('link', ['https://[broken/meet', 'https://banned%2Eexample/meet',
                                  'https://\\banned.example/meet', 'https://banned\u3002example/meet', 'https:///meet'])
def test_an_event_link_that_cannot_be_understood_or_whose_host_a_browser_reads_otherwise_is_refused(world, link):
    _refused(_create(world, _event(world, onlineLink=link)),
             'This URL could not be understood. Please check it and try again.')


def test_an_event_link_to_a_pages_dev_site_is_refused_while_the_setting_is_on(world):
    _refused(_create(world, _event(world, onlineLink='https://soup.pages.dev/meet')),
             'Links to soup.pages.dev are not allowed.')


def test_attendees_left_null_mean_no_limit(world):
    sent = {**_event(world), 'maximumAttendeeCapacity': None}
    post = _made(world, sent)
    assert db.session.get(Event, post.id).max_attendees == 0


def test_a_lemmy_communitys_server_takes_no_events(world):
    lemmy = Instance(domain='lemmy.example', software='lemmy')
    db.session.add(lemmy)
    db.session.commit()
    world['cooking'].instance_id = lemmy.id
    db.session.commit()
    _refused(_create(world, _event(world)), 'Events cannot be posted to cooking30')


def test_an_event_edit_replaces_its_fields_and_keeps_its_flair(world):
    post = _made(world, _event(world, tag=_tag(world, world['recipes'])))
    place = {'address': '1 Main St', 'city': 'Nashua', 'country': 'US'}
    _created(_update(world, post, _event(world, name='Soup night, moved', isOnline=False, onlineLink=None,
                                         location=place, startTime='2031-04-01T10:00:00Z',
                                         endTime='2031-04-01T12:00:00Z', to=None, cc=None)))
    db.session.expire_all()
    post, event = db.session.get(Post, post.id), db.session.get(Event, post.id)
    assert (post.title, [f.flair for f in post.flair], event.online, event.location['city'],
            event.start.isoformat()) == ('Soup night, moved', ['Recipes'], False, 'Nashua', '2031-04-01T10:00:00')


def test_an_event_edited_as_a_page_keeps_its_event(world):
    post = _made(world, _event(world))
    start = db.session.get(Event, post.id).start
    _created(_update(world, post, {'type': 'Page', 'content': 'Bring two bowls.'}))
    db.session.expire_all()
    assert (db.session.get(Post, post.id).body, db.session.get(Event, post.id).start) == ('Bring two bowls.', start)


def test_an_event_edit_is_checked_as_a_new_one(world):
    post = _made(world, _event(world))
    _refused(_update(world, post, _event(world, startTime='2001-01-01T00:00:00Z', to=None, cc=None)),
             'This time is in the past.')
    _refused(_update(world, post, _event(world, url='https://soup.example', to=None, cc=None)),
             'An event has no link but its more information link')


def test_a_post_that_is_not_an_event_refuses_an_event(world):
    post = _made(world, _note(world))
    _refused(_update(world, post, _event(world, to=None, cc=None)), 'This post is not an event')


# F6: hidden flair

def test_the_reads_leave_out_posts_of_a_hidden_flair_but_a_read_of_that_flair(world):
    _post(world, title='Plain soup')
    _post(world, title='Spoiled', flairs=[world['spoilers']])
    make_flair_block(world['me'], world['spoilers'])
    assert _titles(_page(world, world['cooking'])) == ['Plain soup']
    assert _titles(_page(world, world['cooking'], 'sort=new&page=1')) == ['Plain soup']
    named = quote(_flair_id(world, world['spoilers']), safe='')
    assert _titles(_page(world, world['cooking'], f'flair={named}&page=true')) == ['Spoiled']


def test_without_hidden_flair_every_post_is_listed(world):
    _post(world, title='Plain soup')
    _post(world, title='Spoiled', flairs=[world['spoilers']])
    assert sorted(_titles(_page(world, world['cooking']))) == ['Plain soup', 'Spoiled']


# F7: event posts in the reads

def test_the_community_and_joined_reads_list_event_posts(world):
    _made(world, _event(world))
    assert 'Soup night' in _titles(_page(world, world['cooking']))
    assert 'Soup night' in _titles(_page(world, world['cooking'], 'sort=new&page=1'))
    joined = _get(world, f"/u/{world['me'].user_name}/timelines/communities?page=true")
    assert joined.status_code == 200, joined.get_data(as_text=True)
    assert 'Soup night' in _titles(joined.get_json())


def test_the_mastodon_apis_list_timeline_still_leaves_event_posts_out(world):
    from app.mastodon import timelines
    _made(world, _event(world))
    with world['client'].application.test_request_context():
        from flask import g
        g.oauth_user = world['me']
        listed = timelines.community_sources(world['cooking'].id)[0].query.all()
        shown = timelines.community_sources(world['cooking'].id, c2s=True)[0].query.all()
    assert [post.title for post in listed] == [] and [post.title for post in shown] == ['Soup night']
