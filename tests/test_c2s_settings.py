"""Account settings through the C2S API (docs/superpowers/specs/2026-12-28-c2s-settings-design.md): the settings
document (S1) and its fields (S2), changing them with an Update in the outbox (S3), and the account pages (S4).
"""
import json

import pytest

import app.activitypub.c2s_settings as c2s_settings
from app import db
from app.activitypub.person import SETTINGS_TERMS
from app.models import ActivityPubLog, Language, Post, User
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_user

AS = 'application/activity+json'
CONTEXT = 'https://www.w3.org/ns/activitystreams'
BASE = 'https://test.piefed.local'

# a value of each field other than the one a new account has, and the column it lands in
CHANGED = {'nsfwPosts': (2, 'hide_nsfw', 2), 'nsflPosts': (3, 'hide_nsfl', 3), 'botPosts': (1, 'ignore_bots', 1),
           'reposterPosts': (2, 'ignore_reposters', 2), 'aiGeneratedPosts': (1, 'hide_gen_ai', 1),
           'hideLowQuality': (True, 'hide_low_quality', True),
           'communityKeywordFilter': ('crypto', 'community_keyword_filter', 'crypto'),
           'hideReadPosts': (True, 'hide_read_posts', True), 'followedTagsInHome': (True, 'home_followed_tags', True),
           'defaultSort': ('scaled', 'default_sort', 'scaled'),
           'defaultCommentSort': ('old', 'default_comment_sort', 'old'),
           'defaultFilter': ('popular', 'default_filter', 'popular'),
           'replyCollapseThreshold': (-3, 'reply_collapse_threshold', -3),
           'replyHideThreshold': (-7, 'reply_hide_threshold', -7), 'searchable': (False, 'searchable', False),
           'indexable': (False, 'indexable', False), 'profileInSearch': (True, 'profile_in_search', True),
           'manuallyApprovesFollowers': (True, 'ap_manually_approves_followers', True),
           'federateVotes': (False, 'vote_privately', True),
           'acceptPrivateMessages': (1, 'accept_private_messages', 1),
           'showJoinedCommunities': (True, 'show_subscribed_communities', True),
           'profileCommunityPosts': (True, 'profile_community_posts', True),
           'profileComments': (True, 'profile_comments', True),
           'profileFollowers': ('count', 'profile_followers', 'count'),
           'microblogPrivacy': ('private', 'microblogs_private', True),
           'emailUnread': (False, 'email_unread', False), 'newsletter': (False, 'newsletter', False)}


@pytest.fixture
def world(app, api_baseline):
    """`me` and `other`, each with a token covering write:accounts, `me` also one that does not; three languages."""
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write', None)
    people = {name: make_user(None, f'set32{name}', local=True, with_keys=True) for name in ('me', 'other')}
    for person in people.values():
        person.ap_profile_id = f'{BASE}/u/{person.user_name}'
    languages = [Language(code=code, name=name) for code, name in (('xa', 'Zeta'), ('xb', 'Alpha'), ('xc', 'Mid'))]
    db.session.add_all(languages)
    db.session.commit()
    tokens_by = {name: tokens.issue_token(registered, person, 'read write')[0] for name, person in people.items()}
    tokens_by['read_only'] = tokens.issue_token(registered, people['me'], 'read')[0]
    return {**people, 'tokens': tokens_by, 'client': app.test_client(), 'languages': languages}


def _url(world, who='me') -> str:
    return f"/u/{world[who].user_name}/settings"


def _id(world, who='me') -> str:
    return f'{BASE}{_url(world, who)}'


def _get(world, path=None, who='me'):
    headers = {'Accept': AS}
    if who is not None:
        headers['Authorization'] = f"Bearer {world['tokens'].get(who, who)}"
    return world['client'].get(path or _url(world), headers=headers)


def _send(world, body, who='me'):
    person = world['me']
    return world['client'].post(f'/u/{person.user_name}/outbox', data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {world['tokens'][who]}"}, content_type=AS)


def _change(world, **fields):
    return _send(world, {'type': 'Update', 'object': {'type': 'Settings', 'id': _id(world), **fields}})


def _fresh(world, who='me') -> User:
    db.session.expire_all()
    return db.session.get(User, world[who].id)


# S1: the settings document

def test_every_actor_names_its_settings(world):
    actor = world['client'].get(f"/u/{world['me'].user_name}", headers={'Accept': AS}).get_json()
    assert actor['settings'] == _id(world)
    terms = next(item for item in actor['@context'] if isinstance(item, dict) and 'settings' in item)
    assert terms['settings'] == {'@id': 'c2s:settings', '@type': '@id'} and terms['Settings'] == 'c2s:Settings'


def test_the_terms_are_the_fields_the_context_does_not_already_name(world):
    named_elsewhere = {'defaultSort', 'indexable', 'manuallyApprovesFollowers'}
    fields = set(c2s_settings.FIELDS) | {'contentLanguages', 'languages', 'accountPages', 'notice'}
    assert set(SETTINGS_TERMS) == fields - named_elsewhere and len(SETTINGS_TERMS) == len(set(SETTINGS_TERMS))


def test_the_owner_reads_their_settings(world):
    response = _get(world)

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    document = response.get_json()
    assert document['type'] == 'Settings' and document['id'] == _id(world)
    me = world['me']
    assert {name: document[name] for name in c2s_settings.FIELDS} == \
        {name: field.read(me) for name, field in c2s_settings.FIELDS.items()}
    assert document['contentLanguages'] == []
    names = [language['name'] for language in document['languages']]
    assert names == sorted(names) and {'Alpha', 'Mid', 'Zeta'} <= set(names)
    alpha = next(language for language in document['languages'] if language['name'] == 'Alpha')
    assert alpha['id'] == world['languages'][1].id
    assert document['accountPages'] == {'profile': f'{BASE}/u/{me.user_name}/profile',
                                        'twoFactor': f'{BASE}/user/totp/setup',
                                        'export': f'{BASE}/user/settings/import_export',
                                        'delete': f'{BASE}/delete_account',
                                        'emoji': f'{BASE}/user/settings/emoji'}


def test_a_new_account_reads_as_the_site_treats_it(world):
    document = _get(world).get_json()
    assert document['nsfwPosts'] == 1 and document['nsflPosts'] == 1 and document['aiGeneratedPosts'] == 2
    assert document['defaultSort'] == 'hot' and document['federateVotes'] is True
    assert document['microblogPrivacy'] == 'public' and document['profileFollowers'] == 'list'


def test_an_unset_column_reads_as_the_site_treats_it(world):
    me = world['me']
    for column in ('hide_nsfw', 'ignore_bots', 'default_sort', 'vote_privately', 'accept_private_messages',
                   'community_keyword_filter', 'email_unread'):
        setattr(me, column, None)
    db.session.commit()

    document = _get(world).get_json()

    assert (document['nsfwPosts'], document['botPosts'], document['defaultSort']) == (0, 0, 'hot')
    assert document['federateVotes'] is True and document['acceptPrivateMessages'] == 0
    assert document['communityKeywordFilter'] == '' and document['emailUnread'] is False


def test_the_read_refuses_everyone_but_the_owner(world):
    assert _get(world, who=None).status_code == 401
    assert _get(world, who='nonsense').status_code == 401
    assert _get(world, who='other').status_code == 403
    refused = _get(world, who='read_only')
    assert refused.status_code == 403 and 'scope="write:accounts"' in refused.headers['WWW-Authenticate']


def test_a_deleted_account_has_no_settings(world):
    world['me'].deleted = True
    db.session.commit()
    assert _get(world).status_code == 410


def test_a_browser_is_sent_to_the_profile(world):
    response = world['client'].get(_url(world), headers={'Accept': 'text/html'})
    assert response.status_code == 302 and response.headers['Location'].endswith(f"/u/{world['me'].user_name}")


# S2, S3: changing settings

@pytest.mark.parametrize('name', sorted(CHANGED))
def test_each_setting_is_saved_and_read_back(world, name):
    value, column, stored = CHANGED[name]

    response = _change(world, **{name: value})

    assert response.status_code == 201, response.get_data(as_text=True)
    assert response.get_json()['object'][name] == value
    assert getattr(_fresh(world), column) == stored
    assert _get(world).get_json()[name] == value


def test_every_field_is_tried(world):
    assert set(CHANGED) == set(c2s_settings.FIELDS)


def test_only_the_fields_named_change(world):
    before = {name: value for name, value in _get(world).get_json().items() if name != '@context'}
    after = _change(world, emailUnread=False).get_json()['object']
    assert {name: value for name, value in after.items() if name != 'emailUnread'} == \
        {name: value for name, value in before.items() if name != 'emailUnread'}


def test_several_fields_at_once(world):
    _change(world, nsfwPosts=0, defaultCommentSort='new', microblogPrivacy='private')
    me = _fresh(world)
    assert (me.hide_nsfw, me.default_comment_sort, me.microblogs_private) == (0, 'new', True)


def test_content_languages_are_chosen_and_cleared(world):
    ids = [world['languages'][0].id, world['languages'][2].id]
    assert _change(world, contentLanguages=ids).get_json()['object']['contentLanguages'] == ids
    assert _fresh(world).read_language_ids == ids
    assert _change(world, contentLanguages=[]).get_json()['object']['contentLanguages'] == []
    assert _fresh(world).read_language_ids == []


def test_indexable_is_carried_to_the_owners_posts(world):
    post = make_post(make_community('set32c'), world['me'], f'{BASE}/post/set32')
    db.session.commit()
    _change(world, indexable=False)
    db.session.expire_all()
    assert db.session.get(Post, post.id).indexable is False


def test_the_answer_is_the_update_and_the_log_keeps_only_the_address(world):
    response = _change(world, newsletter=False)
    answer = response.get_json()
    assert answer['type'] == 'Update' and response.headers['Location'] == answer['id']
    assert answer['object']['type'] == 'Settings' and 'accountPages' in answer['object']
    logged = json.loads(ActivityPubLog.query.filter_by(activity_id=answer['id']).one().activity_json)
    assert logged['object'] == {'type': 'Settings', 'id': _id(world)}
    assert 'to' not in logged and 'cc' not in logged


def test_nothing_is_federated(world, monkeypatch):
    sent = []
    monkeypatch.setattr('app.activitypub.c2s.federate_profile', lambda *args: sent.append(args))
    _change(world, searchable=False, manuallyApprovesFollowers=True)
    assert sent == []


@pytest.mark.parametrize('fields, words', [
    ({'colour': 'red'}, 'colour is not a setting'),
    ({'nsfwPosts': 4}, 'nsfwPosts must be one of 0, 1, 2, 3'),
    ({'nsfwPosts': '1'}, 'nsfwPosts must be one of'),
    ({'nsfwPosts': True}, 'nsfwPosts must be one of'),
    ({'defaultSort': 'best'}, 'defaultSort must be one of hot, top, new, old, active, scaled'),
    ({'searchable': 1}, 'searchable must be true or false'),
    ({'replyHideThreshold': 1.5}, 'replyHideThreshold must be a whole number'),
    ({'replyHideThreshold': True}, 'replyHideThreshold must be a whole number'),
    ({'replyHideThreshold': 2 ** 31}, 'replyHideThreshold must be a whole number'),
    ({'communityKeywordFilter': 5}, 'communityKeywordFilter must be text'),
    ({'communityKeywordFilter': 'x' * 151}, 'communityKeywordFilter must be at most 150 characters'),
    ({'contentLanguages': 'en'}, 'contentLanguages must be a list of different language ids'),
    ({'contentLanguages': ['1']}, 'contentLanguages must be a list'),
    ({'contentLanguages': [True]}, 'contentLanguages must be a list'),
    ({'contentLanguages': [-1]}, 'contentLanguages names a language this server does not have'),
])
def test_a_wrong_value_is_refused_naming_its_field(world, fields, words):
    response = _change(world, **fields)
    assert response.status_code == 400 and words in response.get_json()['error']


def test_the_longest_keyword_filter_is_taken(world):
    assert _change(world, communityKeywordFilter='x' * 150).status_code == 201
    assert _change(world, replyHideThreshold=-2 ** 31).status_code == 201


def test_a_repeated_language_is_refused(world):
    language = world['languages'][0].id
    response = _change(world, contentLanguages=[language, language])
    assert response.status_code == 400 and 'different language ids' in response.get_json()['error']


def test_all_or_nothing(world):
    response = _change(world, newsletter=False, emailUnread=False, nsfwPosts=9)
    assert response.status_code == 400
    me = _fresh(world)
    assert me.newsletter is True and me.email_unread is True


def test_another_persons_settings_are_refused(world):
    response = _send(world, {'type': 'Update', 'object': {'type': 'Settings', 'id': _id(world, 'other'),
                                                         'newsletter': False}})
    assert response.status_code == 400 and 'not your settings' in response.get_json()['error']
    assert _fresh(world, 'other').newsletter is True


def test_a_change_takes_write_accounts(world):
    response = _send(world, {'type': 'Update', 'object': {'type': 'Settings', 'id': _id(world), 'newsletter': False}},
                     who='read_only')
    assert response.status_code == 403 and 'scope="write:accounts"' in response.headers['WWW-Authenticate']


def test_an_undo_of_a_settings_update_is_refused(world):
    done = _change(world, newsletter=False).get_json()
    response = _send(world, {'type': 'Undo', 'object': done['id']})
    assert response.status_code == 422
    assert _fresh(world).newsletter is False


def test_the_restricted_country_rule_keeps_nsfw_hidden(world, monkeypatch):
    monkeypatch.setattr(c2s_settings, 'user_in_restricted_country', lambda user: True)
    world['me'].ip_address_country = 'XX'
    db.session.commit()

    answer = _change(world, nsfwPosts=0, nsflPosts=1).get_json()['object']

    assert answer['notice'] == c2s_settings.RESTRICTED_NOTICE
    assert (answer['nsfwPosts'], answer['nsflPosts']) == (1, 1)
    me = _fresh(world)
    assert (me.hide_nsfw, me.hide_nsfl) == (1, 1)
    assert 'notice' not in _change(world, nsfwPosts=1).get_json()['object']
    assert 'notice' not in _change(world, newsletter=False).get_json()['object']


def test_without_a_known_country_the_rule_does_not_apply(world, monkeypatch):
    monkeypatch.setattr(c2s_settings, 'user_in_restricted_country', lambda user: True)
    answer = _change(world, nsfwPosts=0).get_json()['object']
    assert answer['nsfwPosts'] == 0 and 'notice' not in answer


def test_the_caches_the_website_clears(world, monkeypatch):
    forgotten = []
    ours = {'user_view', 'filtered_out_communities', 'user_filters_languages'}
    monkeypatch.setattr(c2s_settings.cache, 'delete_memoized',
                        lambda fn, *args: forgotten.append(fn.__name__) if fn.__name__ in ours else None)

    _change(world, newsletter=False)
    assert forgotten == ['user_view']

    forgotten.clear()
    _change(world, botPosts=1)
    assert forgotten == ['user_view', 'filtered_out_communities']

    forgotten.clear()
    _change(world, contentLanguages=[world['languages'][0].id])
    assert forgotten == ['user_view', 'user_filters_languages']

    forgotten.clear()
    _change(world, contentLanguages=[world['languages'][0].id])
    assert forgotten == ['user_view']
