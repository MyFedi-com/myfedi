"""Three small modules under app/api/alpha/utils: domain.py (blocking a domain), topic.py (the topic tree) and upload.py
(image uploads, their storage quota and deletion).
"""
import pytest
from unittest.mock import patch

from flask_login import login_user

from app import db
from app.api.alpha.utils.domain import post_domain_block
from app.api.alpha.utils.topic import get_topic_list
from app.api.alpha.utils.upload import (post_image_delete, post_upload_community_image,
                                        post_upload_image, post_upload_user_image)
from app.models import Community, Domain, DomainBlock, Topic
from tests.factories import bearer, make_community, make_domain, make_file

pytestmark = pytest.mark.usefixtures('site')


def test_blocking_a_domain_through_the_api_records_the_block(app, db_session,
                                                             api_baseline):
    user = api_baseline.user1
    domain = make_domain('blocked.example')

    with app.test_request_context('/'):
        result = post_domain_block(bearer(user), {'domain': 'blocked.example',
                                                  'block': True})

    assert result is True
    assert DomainBlock.query.filter_by(user_id=user.id, domain_id=domain.id).first()


def test_unblocking_a_domain_through_the_api_removes_the_block(app, db_session,
                                                               api_baseline):
    """The block is made first, so its removal is what is seen."""
    user = api_baseline.user1
    domain = make_domain('blocked.example')
    db.session.add(DomainBlock(user_id=user.id, domain_id=domain.id))
    db.session.commit()

    with app.test_request_context('/'):
        result = post_domain_block(bearer(user), {'domain': 'blocked.example',
                                                  'block': False})

    assert result is False
    assert DomainBlock.query.filter_by(user_id=user.id, domain_id=domain.id).first() is None


def test_a_domain_block_needs_a_token(app, db_session, api_baseline):
    """There is no anonymous way in: app/shared/domain.py refuses a missing token."""
    make_domain('blocked.example')

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='incorrect_login'):
            post_domain_block(None, {'domain': 'blocked.example', 'block': True})


def _topic(name, parent=None):
    """A topic, under `parent` when one is given."""
    topic = Topic(name=name.title(), machine_name=name, num_communities=0,
                  parent_id=parent.id if parent else None,
                  show_posts_in_children=False)
    db.session.add(topic)
    db.session.commit()
    return topic


def _in_topic(topic, name):
    """A new community in `topic`."""
    community = make_community(name)
    community.topic_id = topic.id
    db.session.commit()
    return community


def test_the_topic_list_is_returned_as_a_tree(app, db_session, api_baseline):
    """Checks the nesting: a flat list would pass a test that only counted topics."""
    parent = _topic('fediverse')
    _topic('microblogging', parent=parent)
    _topic('unrelated')

    with app.test_request_context('/'):
        result = get_topic_list(None, {})

    names = {t['name']: t for t in result['topics']}
    assert set(names) == {'fediverse', 'unrelated'}
    assert [c['name'] for c in names['fediverse']['children']] == ['microblogging']
    assert names['unrelated']['children'] == []


def test_a_leaf_topic_carries_an_empty_children_list(app, db_session, api_baseline):
    """The key must be present and empty, or a client walking the tree has to treat leaves apart."""
    _topic('fediverse')

    with app.test_request_context('/'):
        result = get_topic_list(None, {})

    assert result['topics'][0]['children'] == []


def test_the_topic_list_includes_each_topics_communities_by_default(app, db_session,
                                                                    api_baseline):
    topic = _topic('fediverse')
    _in_topic(topic, 'microblogs')

    with app.test_request_context('/'):
        result = get_topic_list(None, {})

    assert [c['name'] for c in result['topics'][0]['communities']] == ['microblogs']


def test_the_communities_can_be_left_out(app, db_session, api_baseline):
    """As an index listing asks for."""
    topic = _topic('fediverse')
    _in_topic(topic, 'microblogs')

    with app.test_request_context('/'):
        result = get_topic_list(None, {'include_communities': False})

    assert result['topics'][0]['communities'] == []


def test_an_authorised_reader_gets_the_same_tree(app, db_session, api_baseline):
    """A reader's own lookups must not change the tree when they blocked nothing."""
    user = api_baseline.user1
    topic = _topic('fediverse')
    _in_topic(topic, 'microblogs')

    with app.test_request_context('/'):
        result = get_topic_list(bearer(user), {})

    assert [t['name'] for t in result['topics']] == ['fediverse']


def test_a_reader_is_not_shown_a_community_they_blocked(app, db_session, api_baseline):
    from tests.factories import make_community_block

    user = api_baseline.user1
    topic = _topic('fediverse')
    _in_topic(topic, 'microblogs')
    blocked = _in_topic(topic, 'blockedcomm')
    make_community_block(user, blocked)
    db.session.commit()

    with app.test_request_context('/'):
        result = get_topic_list(bearer(user), {})

    names = [c['name'] for c in result['topics'][0]['communities']]
    assert 'microblogs' in names
    assert 'blockedcomm' not in names


def test_a_reader_is_not_shown_a_community_on_an_instance_they_blocked(app, db_session,
                                                                       api_baseline):
    """Blocked instances reach the view separately from blocked communities, so the test above does not cover them."""
    from tests.factories import make_instance, make_instance_block

    user = api_baseline.user1
    peer = make_instance('blocked-peer.example', software='lemmy')
    topic = _topic('fediverse')
    _in_topic(topic, 'microblogs')
    elsewhere = _in_topic(topic, 'elsewhere')
    elsewhere.instance_id = peer.id
    db.session.commit()
    make_instance_block(user, peer)
    db.session.commit()

    with app.test_request_context('/'):
        result = get_topic_list(bearer(user), {})

    names = [c['name'] for c in result['topics'][0]['communities']]
    assert 'microblogs' in names
    assert 'elsewhere' not in names


def test_an_anonymous_reader_is_passed_empty_filter_lists(app, db_session,
                                                          api_baseline):
    topic = _topic('fediverse')
    _in_topic(topic, 'microblogs')
    _in_topic(topic, 'another')

    with app.test_request_context('/'):
        result = get_topic_list(None, {})

    names = sorted(c['name'] for c in result['topics'][0]['communities'])
    assert names == ['another', 'microblogs']


def test_a_user_id_may_be_supplied_without_a_token(app, db_session, api_baseline):
    """For a caller that has already authorised the user."""
    user = api_baseline.user1
    topic = _topic('fediverse')
    _in_topic(topic, 'microblogs')

    with app.test_request_context('/'):
        result = get_topic_list(None, {}, user_id=user.id)

    assert [t['name'] for t in result['topics']] == ['fediverse']


def test_an_image_upload_returns_the_stored_url(app, db_session, api_baseline):
    user = api_baseline.user1

    with app.test_request_context('/'):
        with patch('app.api.alpha.utils.upload.process_upload',
                   return_value='https://cdn.example/a.png') as upload:
            result = post_upload_image(bearer(user), image_file='FILE')

    assert result == {'url': 'https://cdn.example/a.png'}
    assert upload.call_args.args[0] == 'FILE'
    assert upload.call_args.kwargs['user'].id == user.id


@pytest.mark.parametrize('endpoint', [post_upload_image, post_upload_community_image, post_upload_user_image])
def test_an_upload_is_refused_once_the_storage_quota_is_used_up(app, db_session, api_baseline, monkeypatch, endpoint):
    """The quota holds here as on the website and the other client APIs, for the community and account images too. The
    refusal is a bare Exception, which the API answers with 400.
    """
    user = api_baseline.user1
    monkeypatch.setitem(app.config, 'FILE_UPLOAD_QUOTA', 0)
    db_session.execute(db.text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:f, :u, 1)'),
                       {'f': make_file(source_url='https://cdn.example/old.png').id, 'u': user.id})
    db_session.commit()
    with app.test_request_context('/'):
        with patch('app.api.alpha.utils.upload.process_upload') as upload:
            with pytest.raises(Exception) as refused:
                endpoint(bearer(user), image_file='FILE')
    assert type(refused.value) is Exception and str(refused.value) == 'Validation failed: your storage quota is used up'
    upload.assert_not_called()


@pytest.mark.parametrize('endpoint, destination', [
    (post_upload_community_image, 'communities'),
    (post_upload_user_image, 'users'),
])
def test_the_scoped_uploads_name_their_destination(app, db_session, api_baseline,
                                                   endpoint, destination):
    user = api_baseline.user1

    with app.test_request_context('/'):
        with patch('app.api.alpha.utils.upload.process_upload',
                   return_value='https://cdn.example/a.png') as upload:
            result = endpoint(bearer(user), image_file='FILE')

    assert result == {'url': 'https://cdn.example/a.png'}
    assert upload.call_args.kwargs['destination'] == destination
    # counted against the uploader, on the domain acting
    assert upload.call_args.kwargs['user'].id == user.id
    assert upload.call_args.kwargs['owner'] is not None


@pytest.mark.parametrize('endpoint', [post_upload_community_image, post_upload_user_image])
def test_the_scoped_uploads_refuse_an_unauthorised_caller(app, db_session,
                                                          api_baseline, endpoint):
    """A signed-in session does not stand in for a bad token."""
    user = api_baseline.user1

    with app.test_request_context('/'):
        login_user(user)
        with patch('app.api.alpha.utils.upload.process_upload') as upload:
            with pytest.raises(Exception, match='incorrect_login'):
                endpoint('Bearer not-a-real-token', image_file='FILE')

        assert upload.call_args_list == []


def test_an_upload_with_a_bad_token_is_refused_even_with_a_session(app, db_session,
                                                                   api_baseline):
    """A token that was sent is the only credential considered: falling back to the session would never tell the client
    to refresh it.
    """
    user = api_baseline.user1

    with app.test_request_context('/'):
        login_user(user)
        with patch('app.api.alpha.utils.upload.process_upload') as upload:
            with pytest.raises(Exception, match='incorrect_login'):
                post_upload_image('Bearer not-a-real-token', image_file='FILE')

        assert upload.call_args_list == []


def test_an_upload_with_no_token_uses_the_session(app, db_session, api_baseline):
    """With no Authorization header, the browser session identifies the caller."""
    user = api_baseline.user1

    with app.test_request_context('/'):
        login_user(user)
        with patch('app.api.alpha.utils.upload.process_upload',
                   return_value='https://cdn.example/a.png') as upload:
            result = post_upload_image(None, image_file='FILE')

        # Asserted inside the request context: the user passed is `current_user`, a LocalProxy, which is None once the
        # context has exited.
        assert upload.call_args.kwargs['user'].id == user.id

    assert result == {'url': 'https://cdn.example/a.png'}


def test_an_upload_with_a_bad_token_and_no_session_is_refused(app, db_session,
                                                              api_baseline):
    with app.test_request_context('/'):
        with patch('app.api.alpha.utils.upload.process_upload') as upload:
            with pytest.raises(Exception, match='incorrect_login'):
                post_upload_image('Bearer not-a-real-token', image_file='FILE')

        assert upload.call_args_list == []


def test_an_upload_within_the_storage_quota_is_taken(app, db_session, api_baseline, monkeypatch):
    user = api_baseline.user1
    # user_file.file_id is a foreign key, so the row needs a File behind it.
    stored = make_file(source_url='https://cdn.example/old.png')
    db.session.execute(db.text('INSERT INTO "user_file" (user_id, file_id, size) VALUES (:u, :f, 4096)'),
                       {'u': user.id, 'f': stored.id})
    db.session.commit()
    monkeypatch.setitem(app.config, 'FILE_UPLOAD_QUOTA', 4096)   # used up to it, not past it
    with app.test_request_context('/'):
        with patch('app.api.alpha.utils.upload.process_upload', return_value='https://cdn.example/a.png'):
            assert post_upload_image(bearer(user), image_file='FILE') == {'url': 'https://cdn.example/a.png'}


def test_deleting_an_image_reports_success(app, db_session, api_baseline):
    user = api_baseline.user1

    with app.test_request_context('/'):
        with patch('app.api.alpha.utils.upload.process_file_delete') as delete:
            result = post_image_delete(bearer(user), {'file': 'https://cdn.example/a.png'})

    assert result == {'result': 'ok'}
    assert delete.call_args.args[0] == 'https://cdn.example/a.png'
    assert delete.call_args.kwargs['user_id'] == user.id


def test_deleting_an_image_with_a_bad_token_is_refused_even_with_a_session(app, db_session,
                                                                           api_baseline):
    """The delete endpoint follows the same rule as the upload."""
    user = api_baseline.user1

    with app.test_request_context('/'):
        login_user(user)
        with patch('app.api.alpha.utils.upload.process_file_delete') as delete:
            with pytest.raises(Exception, match='incorrect_login'):
                post_image_delete('Bearer not-a-real-token',
                                  {'file': 'https://cdn.example/a.png'})

        assert delete.call_args_list == []


def test_deleting_an_image_with_no_token_uses_the_session(app, db_session, api_baseline):
    user = api_baseline.user1

    with app.test_request_context('/'):
        login_user(user)
        with patch('app.api.alpha.utils.upload.process_file_delete') as delete:
            result = post_image_delete(None, {'file': 'https://cdn.example/a.png'})

    assert result == {'result': 'ok'}
    assert delete.call_args.kwargs['user_id'] == user.id


def test_deleting_an_image_with_no_credentials_is_refused(app, db_session,
                                                          api_baseline):
    with app.test_request_context('/'):
        with patch('app.api.alpha.utils.upload.process_file_delete') as delete:
            with pytest.raises(Exception, match='incorrect_login'):
                post_image_delete('Bearer not-a-real-token',
                                  {'file': 'https://cdn.example/a.png'})

        assert delete.call_args_list == []
