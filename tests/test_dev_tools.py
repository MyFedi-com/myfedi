"""The developer tools page and the ActivityPub replay form (`app/dev/routes.py`).

Both answer 404 unless the server is in debug, which the tests are not, so most tests use the `dev_mode` fixture.
"""
import pytest
from unittest.mock import patch

from flask import session
from flask_wtf.csrf import generate_csrf

from app import db
from app.models import Community, CommunityMember, Site, Topic
from tests.factories import grant_permission, make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def dev_mode(app):
    """Turn `app.debug` on for the test and restore it after: left on, it changes how later tests' errors propagate."""
    was = app.debug
    app.debug = True
    yield app
    app.debug = was


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def _seed():
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    alice = make_user(instance, 'alice', local=True)
    grant_permission(alice, 'change instance settings')
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    return instance, alice


def _topic(name, machine_name=None):
    topic = Topic(name=name, machine_name=machine_name or name.lower().replace('_', '-'),
                  num_communities=0)
    db.session.add(topic)
    db.session.commit()
    return topic


def _submit(app, client, field, value='Go'):
    token = csrf(app, client)
    with patch('app.dev.routes.render_template', return_value='rendered'):
        return client.post('/dev/tools', data={field: value, 'csrf_token': token})


def test_deleting_dev_topics_reports_how_many_went(app, db_session, dev_mode):
    """The developer has only this message to go by."""
    instance, alice = _seed()
    for index in range(3):
        _topic(f'dev_Topic_{index:02d}')
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.flash') as flashed:
        response = _submit(app, client, 'delete_topics_submit')

    assert response.status_code == 302
    assert Topic.query.count() == 0
    assert '3' in str(flashed.call_args.args[0])
    assert '0 Dev Topics' not in str(flashed.call_args.args[0])


def test_a_topic_that_still_has_communities_is_kept_and_counted_separately(app, db_session,
                                                                          dev_mode):
    """Both numbers at once."""
    instance, alice = _seed()
    # Two deletable and one occupied, so swapped numbers would show.
    _topic('dev_Topic_00')
    _topic('dev_Topic_01')
    occupied = _topic('dev_Topic_02')
    community = make_community('microblogs')
    community.topic_id = occupied.id
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.flash') as flashed:
        _submit(app, client, 'delete_topics_submit')

    remaining = [t.name for t in Topic.query.all()]
    assert remaining == ['dev_Topic_02']
    message = str(flashed.call_args.args[0])
    assert message.startswith('2 Dev Topics Deleted.')
    assert '1 Dev Topics remain' in message


def test_topics_that_are_not_dev_topics_are_left_alone(app, db_session, dev_mode):
    """The name filter is all that keeps this button away from a real topic list."""
    instance, alice = _seed()
    _topic('dev_Topic_00')
    _topic('Technology', 'technology')
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.flash'):
        _submit(app, client, 'delete_topics_submit')

    assert [t.name for t in Topic.query.all()] == ['Technology']


def test_populating_topics_with_no_communities_says_so(app, db_session, dev_mode):
    """A fresh instance has no communities, and choosing from an empty list would be a 500."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.flash') as flashed:
        response = _submit(app, client, 'topics_submit')

    assert response.status_code == 302
    assert Topic.query.count() == 0
    assert 'communit' in str(flashed.call_args.args[0]).lower()


def test_populating_topics_with_communities_present_still_works(app, db_session, dev_mode):
    """A guard that always refused would pass the test above. The generator picks ten communities."""
    instance, alice = _seed()
    for index in range(10):
        make_community(f'community{index:02d}')
    client = app.test_client()
    login(client, alice)

    # `random.choice` can pick the same community twice. Cycling gives each topic its own, so the assertions per topic
    # can hold.
    cursors = {}

    def cycling_choice(population):
        # One cursor per population, because the route chooses from communities and then from topics. The key uses the
        # text of the items, not `.id`: the patch reaches the whole `random` module, so other callers arrive here with
        # lists of strings.
        key = tuple(str(item) for item in population)
        index = cursors.get(key, 0)
        cursors[key] = index + 1
        return population[index % len(population)]

    with patch('app.dev.routes.flash'), \
         patch('app.dev.routes.random.choice', side_effect=cycling_choice):
        response = _submit(app, client, 'topics_submit')

    assert response.status_code == 302
    assert Topic.query.count() == 10
    assert sorted(t.machine_name for t in Topic.query.all())[0] == 'dev-topic-00'
    # Each topic's count was written back, not left at zero.
    assigned = Community.query.filter(Community.topic_id.isnot(None)).all()
    assert len({c.topic_id for c in assigned}) == 10
    assert sorted(t.num_communities for t in Topic.query.all()) == [1] * 10


@pytest.mark.parametrize('path', ['/dev/tools', '/dev/tools/activitypub'])
def test_both_tools_are_a_404_when_the_server_is_not_in_debug(app, db_session, path):
    """The only thing between a production instance and a button that deletes communities. No `dev_mode` here."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.render_template', return_value='rendered'):
        assert client.get(path).status_code == 404


@pytest.mark.parametrize('path', ['/dev/tools', '/dev/tools/activitypub'])
def test_both_tools_need_the_instance_settings_permission(app, db_session, dev_mode, path):
    """Debug alone is not enough. The user is logged in without the permission, so this is not `login_required`'s
    redirect.
    """
    instance, alice = _seed()
    ordinary = make_user(instance, 'ordinary', local=True)
    client = app.test_client()
    login(client, ordinary)

    with patch('app.dev.routes.render_template', return_value='rendered'):
        response = client.get(path)

    assert response.status_code == 302
    assert response.headers['Location'] == '/auth/permission_denied'


def test_the_tools_page_renders_its_four_forms(app, db_session, dev_mode):
    """Naming the four forms shows a dropped button."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.render_template', return_value='rendered') as render:
        response = client.get('/dev/tools')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'dev/tools.html'
    assert set(render.call_args.kwargs) >= {'communities_form', 'topics_form',
                                            'delete_communities_form',
                                            'delete_topics_form', 'inoculation'}


def test_the_inoculation_block_follows_the_site_setting(app, db_session, dev_mode):
    instance, alice = _seed()
    site = db.session.get(Site, 1)
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.render_template', return_value='rendered') as render:
        site.show_inoculation_block = False
        db.session.commit()
        client.get('/dev/tools')
        assert render.call_args.kwargs['inoculation'] is None

        site.show_inoculation_block = True
        db.session.commit()
        client.get('/dev/tools')
        assert render.call_args.kwargs['inoculation'] is not None


def test_populating_communities_makes_thirty_the_caller_moderates(app, db_session, dev_mode):
    """A developer needs the membership, which a count of communities would not show."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.activitypub.signature.RsaKeys.generate_keypair',
               return_value=('private', 'public')):
        response = _submit(app, client, 'communities_submit')

    assert response.status_code == 302
    assert response.headers['Location'] == '/communities'
    communities = Community.query.order_by(Community.name).all()
    assert len(communities) == 30
    assert communities[0].name == 'dev_Community_00'
    assert communities[0].local_only is True
    assert communities[0].ap_profile_id.endswith('/c/dev_community_00')
    # The last membership has no later commit to flush it, so it needs its own.
    memberships = CommunityMember.query.filter_by(user_id=alice.id).all()
    assert len(memberships) == 30
    assert all(m.is_owner and m.is_moderator for m in memberships)


def test_a_generated_community_named_for_memes_is_marked_low_quality(app, db_session,
                                                                     dev_mode):
    """No generated name contains "memes", so the flag is always False here. The expression comes from the community
    form, where a person types the name.
    """
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.activitypub.signature.RsaKeys.generate_keypair',
               return_value=('private', 'public')):
        _submit(app, client, 'communities_submit')

    assert Community.query.filter_by(low_quality=True).count() == 0


def test_deleting_dev_communities_unsubscribes_and_removes_them(app, db_session, dev_mode):
    """The admin module's unsubscribe-and-delete is patched: what matters here is which communities reach it."""
    instance, alice = _seed()
    dev_one = make_community('dev_Community_00')
    dev_one.local_only = True
    dev_two = make_community('dev_Community_01')
    dev_two.local_only = True
    keeper = make_community('microblogs')
    keeper.local_only = True
    remote = make_community('dev_Community_99')
    remote.local_only = False
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.unsubscribe_everyone_then_delete') as deleter, \
         patch('app.dev.routes.flash') as flashed:
        response = _submit(app, client, 'delete_communities_submit')

    assert response.status_code == 302
    assert response.headers['Location'] == '/communities'
    deleted_ids = sorted(call.args[0] for call in deleter.call_args_list)
    assert deleted_ids == sorted([dev_one.id, dev_two.id])
    db.session.expire_all()
    assert db.session.get(Community, dev_one.id).banned is True
    assert db.session.get(Community, keeper.id).banned is False
    assert '2' in str(flashed.call_args.args[0])


def test_deleting_dev_communities_with_none_to_delete_says_so(app, db_session, dev_mode):
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.unsubscribe_everyone_then_delete') as deleter, \
         patch('app.dev.routes.flash') as flashed:
        response = _submit(app, client, 'delete_communities_submit')

    assert response.status_code == 302
    assert deleter.call_count == 0
    assert '0' in str(flashed.call_args.args[0])


def test_the_activitypub_form_renders(app, db_session, dev_mode):
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.render_template', return_value='rendered') as render:
        response = client.get('/dev/tools/activitypub')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'admin/dev_activitypub.html'


def test_valid_activitypub_is_replayed_into_the_inbox(app, db_session, dev_mode):
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.dev.routes.render_template', return_value='rendered'), \
         patch('app.dev.routes.replay_inbox_request') as replay, \
         patch('app.dev.routes.flash') as flashed:
        response = client.post('/dev/tools/activitypub',
                               data={'json': '{"type": "Create", "id": "https://x/1"}',
                                     'csrf_token': token})

    assert response.status_code == 200
    assert replay.call_args.args[0] == {'type': 'Create', 'id': 'https://x/1'}
    assert 'sent to inbox' in str(flashed.call_args.args[0])


def test_invalid_json_is_refused_without_reaching_the_inbox(app, db_session, dev_mode):
    """The replay is patched to show that it did not run."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.dev.routes.render_template', return_value='rendered'), \
         patch('app.dev.routes.replay_inbox_request') as replay, \
         patch('app.dev.routes.flash') as flashed:
        response = client.post('/dev/tools/activitypub',
                               data={'json': 'not json at all', 'csrf_token': token})

    assert response.status_code == 200
    assert replay.call_count == 0
    assert 'Invalid json' in str(flashed.call_args.args[0])
    assert flashed.call_args.args[1] == 'error'


def test_the_buttons_own_validate_call_is_belt_and_braces(app, db_session, dev_mode):
    """`login_required` checks the same token on every POST before the view runs, so the `form.validate()` beside each
    button can never be what refuses.
    """
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.render_template', return_value='rendered'):
        response = client.post('/dev/tools',
                               data={'communities_submit': 'Go',
                                     'csrf_token': 'forged'})

    assert response.status_code == 400
    assert Community.query.count() == 0
    assert Topic.query.count() == 0


def test_a_banned_community_does_not_count_as_something_to_assign_topics_to(app, db_session,
                                                                            dev_mode):
    """A banned community cannot take a topic, so a database with only banned ones counts as empty."""
    instance, alice = _seed()
    banned = make_community('bannedcomm')
    banned.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.flash') as flashed:
        response = _submit(app, client, 'topics_submit')

    assert response.status_code == 302
    assert Topic.query.count() == 0
    assert 'communit' in str(flashed.call_args.args[0]).lower()


def test_an_already_banned_dev_community_is_not_deleted_again(app, db_session, dev_mode):
    """It would be handed to the unsubscribe-and-delete a second time."""
    instance, alice = _seed()
    live = make_community('dev_Community_00')
    live.local_only = True
    already = make_community('dev_Community_01')
    already.local_only = True
    already.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.dev.routes.unsubscribe_everyone_then_delete') as deleter, \
         patch('app.dev.routes.flash'):
        _submit(app, client, 'delete_communities_submit')

    assert [call.args[0] for call in deleter.call_args_list] == [live.id]
