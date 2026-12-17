"""v1.9.3's alpha API additions for accounts: activity alerts (/user/activity_alert*), keyword filters
(/user/filter*), every kind of block in one list (/user/block/list_all), the captcha, and matrix_user_id in
/user/save_user_settings. Driven over HTTP with the API switched on, so each response is checked against its schema."""
from datetime import date
from types import SimpleNamespace

import pytest
from flask import current_app, g

import app.api.alpha.utils.user as api_user
from app import db
from app.api.alpha.views import captcha_view, filter_view
from app.constants import NOTIF_COMMUNITY, NOTIF_FEED, NOTIF_POST, NOTIF_REPLY, NOTIF_TOPIC, NOTIF_USER
from app.models import (CommunityFlair, CommunityFlairBlock, CommunityMember, Filter, InstanceBlock,
                        NotificationSubscription, Site, Topic)
from tests.factories import (make_community, make_community_block, make_domain, make_domain_block, make_instance,
                             make_local_feed, make_post, make_post_reply, make_user, make_user_block)

TOO_BIG = 2 ** 31


def auth(user):
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    g.admin_ids = [api_baseline.user1.id]
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
    b = api_baseline
    return SimpleNamespace(client=app.test_client(), me=b.user2, other=b.user3, b=b)


def call(env, method, path, user=None, **kwargs):
    headers = auth(user) if user is not None else {}
    return getattr(env.client, method)(f'/api/alpha{path}', headers=headers, **kwargs)


def subscribe(user, entity_id, type_, name='x'):
    db.session.add(NotificationSubscription(name=name, user_id=user.id, entity_id=entity_id, type=type_))
    db.session.commit()


def alerts(env, **query):
    response = call(env, 'get', '/user/activity_alert/list', env.me, query_string=query)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


# ----- the activity alert list -----

def post_ids(body):
    return [p['post']['id'] for p in body['posts']]


def comment_ids(body):
    return [c['comment']['id'] for c in body['comments']]


def community_ids(body):
    return [c['community']['id'] for c in body['communities']]


def test_post_alerts_by_filter(env):
    mine = env.b.post1                                           # by user2, me
    theirs = make_post(env.b.community1, env.other, 'https://remote.piefed.test/posts/9', title='theirs')
    subscribe(env.me, mine.id, NOTIF_POST)
    subscribe(env.me, theirs.id, NOTIF_POST)
    assert set(post_ids(alerts(env))) == {mine.id, theirs.id}
    assert post_ids(alerts(env, filter='Mine')) == [mine.id]
    assert post_ids(alerts(env, filter='Others')) == [theirs.id]


def test_alerts_sort_and_page(env):
    first, second = env.b.post1, env.b.post2
    subscribe(env.me, first.id, NOTIF_POST)
    subscribe(env.me, second.id, NOTIF_POST)
    newest = alerts(env, limit=1)
    assert [p['post']['id'] for p in newest['posts']] == [second.id]
    assert newest['next_page'] == '2'
    oldest = alerts(env, limit=1, sort='Old')
    assert [p['post']['id'] for p in oldest['posts']] == [first.id]
    assert alerts(env, limit=1, page=2)['next_page'] is None


def test_comment_alerts_by_filter(env):
    mine = env.b.reply1                                          # by user2, me
    theirs = make_post_reply(env.b.post1, env.other, body='theirs')
    subscribe(env.me, mine.id, NOTIF_REPLY)
    subscribe(env.me, theirs.id, NOTIF_REPLY)
    assert set(comment_ids(alerts(env, type_='Comments'))) == {mine.id, theirs.id}
    assert comment_ids(alerts(env, type_='Comments', filter='Mine')) == [mine.id]
    assert comment_ids(alerts(env, type_='Comments', filter='Others')) == [theirs.id]


def test_community_alerts_by_filter(env):
    modded, joined = env.b.community1, env.b.community2
    db.session.add(CommunityMember(user_id=env.me.id, community_id=modded.id, is_moderator=True))
    db.session.commit()                                          # user2 already joined community2, not as a mod
    subscribe(env.me, modded.id, NOTIF_COMMUNITY)
    subscribe(env.me, joined.id, NOTIF_COMMUNITY)
    assert set(community_ids(alerts(env, type_='Communities'))) == {modded.id, joined.id}
    assert community_ids(alerts(env, type_='Communities', filter='Mine')) == [modded.id]
    assert community_ids(alerts(env, type_='Communities', filter='Others')) == [joined.id]


def test_user_topic_and_feed_alerts(env):
    topic = Topic(name='Science', machine_name='science', num_communities=0)
    db.session.add(topic)
    db.session.commit()
    feed = make_local_feed('afeed', public=True, user=env.other)
    subscribe(env.me, env.other.id, NOTIF_USER)
    subscribe(env.me, topic.id, NOTIF_TOPIC)
    subscribe(env.me, feed.id, NOTIF_FEED)
    assert [u['person']['id'] for u in alerts(env, type_='Users')['users']] == [env.other.id]
    topics = alerts(env, type_='Topics')['topics']
    assert [(t['id'], t['children']) for t in topics] == [(topic.id, [])]
    assert [f['id'] for f in alerts(env, type_='Feeds')['feeds']] == [feed.id]


def test_alerts_need_an_account(env):
    assert call(env, 'get', '/user/activity_alert/list').status_code == 401


# ----- adding and removing activity alerts -----

def alert(env, path='/user/activity_alert', **body):
    return call(env, 'post', path, env.me, json=body)


def alert_count(env, type_):
    return NotificationSubscription.query.filter_by(user_id=env.me.id, type=type_).count()


def test_an_alert_on_each_kind_of_thing_is_made_and_removed(env):
    topic = Topic(name='Science', machine_name='science', num_communities=0)
    db.session.add(topic)
    db.session.commit()
    feed = make_local_feed('afeed', public=True, user=env.other)
    ids = {'post_id': env.b.post1.id, 'comment_id': env.b.reply1.id, 'person_id': env.other.id,
           'topic_id': topic.id, 'feed_id': feed.id, 'community_id': env.b.community1.id}
    kinds = [NOTIF_POST, NOTIF_REPLY, NOTIF_USER, NOTIF_TOPIC, NOTIF_FEED, NOTIF_COMMUNITY]
    response = alert(env, **ids)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body['post']['post']['id'] == env.b.post1.id
    assert body['comment']['comment']['id'] == env.b.reply1.id
    assert body['user']['person']['id'] == env.other.id
    assert (body['topic']['id'], body['topic']['children']) == (topic.id, [])
    assert body['feed']['id'] == feed.id
    assert body['community']['community']['id'] == env.b.community1.id
    assert [alert_count(env, kind) for kind in kinds] == [1] * 6

    again = alert(env, **ids)   # each "already existed" is ignored
    assert again.status_code == 200, again.get_json()
    assert [alert_count(env, kind) for kind in kinds] == [1] * 6

    gone = alert(env, '/user/activity_alert/delete', **ids)
    assert gone.status_code == 200, gone.get_json()
    assert [alert_count(env, kind) for kind in kinds] == [0] * 6
    twice = alert(env, '/user/activity_alert/delete', **ids)   # each "did not exist" is ignored
    assert twice.status_code == 200, twice.get_json()


@pytest.mark.parametrize('field, target', [
    ('post_id', 'subscribe_post'), ('comment_id', 'subscribe_reply'), ('person_id', 'subscribe_user'),
    ('topic_id', 'subscribe_topic'), ('feed_id', 'subscribe_feed'), ('community_id', 'subscribe_community')])
def test_any_other_failure_to_subscribe_is_the_answer(env, monkeypatch, field, target):
    topic = Topic(name='Science', machine_name='science', num_communities=0)
    db.session.add(topic)
    db.session.commit()
    feed = make_local_feed('afeed', public=True, user=env.other)
    ids = {'post_id': env.b.post1.id, 'comment_id': env.b.reply1.id, 'person_id': env.other.id,
           'topic_id': topic.id, 'feed_id': feed.id, 'community_id': env.b.community1.id}
    module = {'subscribe_post': api_user.shared_post, 'subscribe_reply': api_user.shared_reply,
              'subscribe_user': api_user.shared_user, 'subscribe_topic': api_user.shared_topic,
              'subscribe_feed': api_user.shared_feed, 'subscribe_community': api_user.shared_community}[target]

    def refuse(*args, **kwargs):
        raise Exception('refused for a reason of its own')
    monkeypatch.setattr(module, target, refuse)
    response = alert(env, **{field: ids[field]})
    assert response.status_code == 400
    assert response.get_json()['message'] == 'refused for a reason of its own'


@pytest.mark.parametrize('topic_id', [999999, TOO_BIG])
def test_an_alert_on_a_topic_nobody_holds_is_refused(env, topic_id):
    response = alert(env, topic_id=topic_id)
    assert response.status_code == 400
    assert response.get_json()['message'] == 'topic not found'


def test_an_alert_names_at_least_one_thing(env):
    assert alert(env).status_code == 400


# ----- block/list_all -----

def test_every_kind_of_block_in_one_list(env):
    blocked = env.other
    make_user_block(env.me, blocked)
    make_community_block(env.me, env.b.community1)
    domain = make_domain('spam.example')
    make_domain_block(env.me, domain)
    peer = make_instance('bad.example')
    db.session.add(InstanceBlock(user_id=env.me.id, instance_id=peer.id))
    flair = CommunityFlair(community_id=env.b.community1.id, flair='meme', text_color='#000000',
                           background_color='#DEDDDA')
    db.session.add(flair)
    db.session.commit()
    db.session.add(CommunityFlairBlock(user_id=env.me.id, community_flair_id=flair.id))
    db.session.commit()
    response = call(env, 'get', '/user/block/list_all', env.me)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert [u['person']['id'] for u in body['users']] == [blocked.id]
    assert [c['community']['id'] for c in body['communities']] == [env.b.community1.id]
    assert [(d['name'], d['blocked']) for d in body['domains']] == [('spam.example', True)]
    assert [i['domain'] for i in body['instances']] == ['bad.example']
    assert [f['flair_title'] for f in body['flair']] == ['meme']
    assert body['next_page'] is None


@pytest.mark.parametrize('kind', ['users', 'communities', 'domains', 'instances', 'flair'])
def test_list_all_has_a_next_page_when_any_kind_runs_over(env, kind):
    def two_users():
        make_user_block(env.me, env.other)
        make_user_block(env.me, env.b.user4)

    def two_communities():
        make_community_block(env.me, env.b.community1)
        make_community_block(env.me, env.b.community2)

    def two_domains():
        make_domain_block(env.me, make_domain('a.example'))
        make_domain_block(env.me, make_domain('b.example'))

    def two_instances():
        for name in ('a.example', 'b.example'):
            db.session.add(InstanceBlock(user_id=env.me.id, instance_id=make_instance(name).id))
        db.session.commit()

    def two_flairs():
        for name in ('one', 'two'):
            flair = CommunityFlair(community_id=env.b.community1.id, flair=name, text_color='#000000',
                                   background_color='#DEDDDA')
            db.session.add(flair)
            db.session.commit()
            db.session.add(CommunityFlairBlock(user_id=env.me.id, community_flair_id=flair.id))
        db.session.commit()

    {'users': two_users, 'communities': two_communities, 'domains': two_domains, 'instances': two_instances,
     'flair': two_flairs}[kind]()
    response = call(env, 'get', '/user/block/list_all', env.me, query_string={'limit': 1})
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body['next_page'] == '2'
    assert len(body[kind]) == 1


# ----- keyword filters -----

FILTER = {'title': 'No spoilers', 'filter_home': True, 'filter_posts': False, 'filter_replies': False,
          'hide_type': 'Transparent', 'expire_after': '2030-01-02', 'keywords': 'finale\nending'}


def test_a_keyword_filter_is_made_read_listed_edited_and_deleted(env):
    made = call(env, 'post', '/user/filter', env.me, json=FILTER)
    assert made.status_code == 200, made.get_json()
    body = made.get_json()
    assert (body['title'], body['hide_type'], body['expire_after'], body['keywords']) == \
        ('No spoilers', 'Transparent', '2030-01-02', 'finale\nending')
    filter_id = body['id']
    stored = db.session.get(Filter, filter_id)
    assert (stored.user_id, stored.hide_type) == (env.me.id, 0)

    read = call(env, 'get', '/user/filter', env.me, query_string={'filter_id': filter_id})
    assert read.status_code == 200 and read.get_json()['id'] == filter_id

    hide = call(env, 'post', '/user/filter', env.me, json={**FILTER, 'title': 'Another', 'hide_type': 'Hide',
                                                            'expire_after': None})
    assert hide.get_json()['hide_type'] == 'Hide' and hide.get_json()['expire_after'] is None
    listed = call(env, 'get', '/user/filter/list', env.me, query_string={'limit': 1})
    assert listed.status_code == 200, listed.get_json()
    assert [f['title'] for f in listed.get_json()['filters']] == ['Another']
    assert listed.get_json()['next_page'] == '2'
    assert call(env, 'get', '/user/filter/list', env.me).get_json()['next_page'] is None

    edited = call(env, 'put', '/user/filter', env.me, json={'filter_id': filter_id, 'title': 'Renamed',
                                                             'hide_type': 'Hide', 'keywords': 'cliffhanger'})
    assert edited.status_code == 200, edited.get_json()
    assert (edited.get_json()['title'], edited.get_json()['hide_type'], edited.get_json()['keywords'],
            edited.get_json()['filter_home']) == ('Renamed', 'Hide', 'cliffhanger', True)
    back = call(env, 'put', '/user/filter', env.me, json={'filter_id': filter_id, 'hide_type': 'Transparent'})
    assert back.get_json()['hide_type'] == 'Transparent' and back.get_json()['title'] == 'Renamed'
    unchanged = call(env, 'put', '/user/filter', env.me, json={'filter_id': filter_id})
    assert unchanged.get_json() == back.get_json()

    deleted = call(env, 'post', '/user/filter/delete', env.me, json={'filter_id': filter_id})
    assert deleted.status_code == 200
    assert db.session.get(Filter, filter_id) is None


@pytest.mark.parametrize('whose', ['someone_elses', 'nobodys', 'too_big'])
def test_a_filter_not_the_callers_is_one_nobody_holds(env, whose):
    theirs = Filter(title='Theirs', user_id=env.other.id, keywords='x')
    db.session.add(theirs)
    db.session.commit()
    filter_id = {'someone_elses': theirs.id, 'nobodys': 999999, 'too_big': TOO_BIG}[whose]
    for method, path, kwargs in [('get', '/user/filter', {'query_string': {'filter_id': filter_id}}),
                                 ('put', '/user/filter', {'json': {'filter_id': filter_id, 'title': 'Mine now'}}),
                                 ('post', '/user/filter/delete', {'json': {'filter_id': filter_id}})]:
        response = call(env, method, path, env.me, **kwargs)
        assert response.status_code == 400, (method, response.get_json())
        assert response.get_json()['message'] == 'filter does not exist'
    db.session.refresh(theirs)
    assert theirs.title == 'Theirs'


def test_filter_view_by_id(env):
    keep = Filter(title='Kept', user_id=env.me.id, keywords='x', hide_type=1)
    db.session.add(keep)
    db.session.commit()
    assert filter_view(keep.id, variant=1)['hide_type'] == 'Hide'
    from sqlalchemy.exc import NoResultFound
    with pytest.raises(NoResultFound):
        filter_view(999999, variant=1)
    assert keep.expire_after is None
    keep.expire_after = date(2031, 5, 6)
    db.session.commit()
    assert filter_view(keep, variant=1)['expire_after'] == '2031-05-06'


# ----- the captcha -----

def test_the_captcha_view_strips_each_data_uri():
    view = captcha_view({'image': 'data:image/jpeg;base64,IMG', 'audio': 'data:audio/wav;base64,WAV', 'uuid': 'u-1'})
    assert view == {'png': 'IMG', 'wav': 'WAV', 'uuid': 'u-1'}


# ----- matrix_user_id -----

def test_a_matrix_user_id_must_start_with_an_at(env):
    response = call(env, 'put', '/user/save_user_settings', env.me, json={'matrix_user_id': 'someone:matrix.org'})
    assert response.status_code == 400
    assert response.get_json()['message'] == 'Matrix user ids start with @'


def test_an_alert_on_one_person_answers_with_that_person_alone(env):
    response = alert(env, person_id=env.other.id)
    assert response.status_code == 200, response.get_json()
    assert set(response.get_json()) == {'user'}
    assert alert_count(env, NOTIF_USER) == 1
