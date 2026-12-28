"""The object id of an incoming Create is stored as `ap_id`, so it must be an http(s) url.

The sender chooses it, and it is rendered as a link to the original, used as the key that finds
the row for a later Update or Delete, and fetched. `ensure_domains_match` refuses a bad one only when the
Create comes straight from its author; an Announce skips that check, so `create_post` and `create_post_reply`
refuse it themselves, and so does the comment backfill.

The whole object is refused, not only its id: a post without an id could never be updated or deleted by its
author.
"""
import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.util import create_post, create_post_reply
from app.models import ActivityPubLog, Post, PostReply, utcnow
from tests.factories import make_community, make_post, make_site, make_user, seed_community_owner
from tests.test_inbox_dispatch_new_content import announced_activity, content_object, direct_activity
from tests.test_inbox_dispatch_preamble import dispatch

HOST = 'peer.example'
HOSTILE = 'javascript:alert(document.domain)'

NOT_AP_IDS = [
    HOSTILE,
    'JavaScript:alert(1)',
    ' javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    # Not dangerous, but not a url this instance can fetch either.
    'magnet:?xt=urn:btih:0123456789abcdef',
    'tag:peer.example,2026:objects/1',
    'urn:uuid:1f0c3a6e-0000-0000-0000-000000000000',
    '//peer.example/p/1',
    '/p/1',
    'peer.example/p/1',
    '',
    None,
]


@pytest.fixture
def env(app, db_session, monkeypatch):
    """A remote author and a community. The `can_create_*` checks are doubled because the factory author has no
    `ap_domain`, which `instance_banned` refuses; that would hide the refusal under test. `ap_fetched_at` is
    set so no actor fetch is scheduled.
    """
    from types import SimpleNamespace
    make_site()
    instance = seed_community_owner(HOST)
    community = make_community(host=HOST)
    author = make_user(instance, 'author')
    author.ap_fetched_at = utcnow()
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: True)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply',
                        lambda user, content: True)
    monkeypatch.setattr('app.activitypub.util.make_image_sizes', lambda *a, **k: None)
    monkeypatch.setattr('app.shared.new_content.make_image_sizes', lambda *a, **k: None)
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')
    return SimpleNamespace(instance=instance, community=community, author=author)


def _object(ap_id, **extra):
    """A public Page. Without `to` it would count as a direct message, and `create_post` would refuse it before
    it reads the id.
    """
    return content_object(ap_id, name='A post', content='<p>hi</p>',
                          to=['https://www.w3.org/ns/activitystreams#Public'], **extra)


def _reply_object(ap_id, in_reply_to, **extra):
    """A public Note under `in_reply_to`, without a `name`: the dispatcher takes a Note with both as a poll
    vote.
    """
    return content_object(ap_id, object_type='Note', in_reply_to=in_reply_to,
                          content='<p>hi</p>',
                          to=['https://www.w3.org/ns/activitystreams#Public'], **extra)


def _log_messages():
    return [row.exception_message for row in ActivityPubLog.query.all()]


class TestAnAnnouncedCreate:
    @pytest.fixture(autouse=True)
    def logging_on(self, app, monkeypatch):
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    @pytest.mark.parametrize('ap_id', [HOSTILE, 'data:text/html,<script>alert(1)</script>',
                                       'magnet:?xt=urn:btih:abc', '/p/1'])
    def test_a_post_whose_id_is_not_an_http_url_is_not_stored(self, env, ap_id):
        obj = _object(ap_id, attributedTo=env.author.ap_profile_id,
                      audience=env.community.ap_profile_id)

        dispatch(announced_activity(env.community, env.author, obj))

        assert Post.query.count() == 0
        assert 'Object id is not an http(s) url' in _log_messages()

    def test_a_post_with_a_real_id_still_arrives(self, env):
        """Shows that this path reaches `create_post` at all; the refusals above only assert an absence."""
        obj = _object(f'https://{HOST}/p/1', attributedTo=env.author.ap_profile_id,
                      audience=env.community.ap_profile_id)

        dispatch(announced_activity(env.community, env.author, obj))

        post = Post.query.one()
        assert post.ap_id == f'https://{HOST}/p/1'
        assert post.title == 'A post'

    def test_a_reply_whose_id_is_not_an_http_url_is_not_stored(self, env):
        parent = make_post(env.community, env.author, f'https://{HOST}/p/parent')
        db.session.commit()
        obj = _reply_object(HOSTILE, parent.ap_id,
                            attributedTo=env.author.ap_profile_id,
                            audience=env.community.ap_profile_id)

        dispatch(announced_activity(env.community, env.author, obj))

        assert PostReply.query.count() == 0
        assert 'Object id is not an http(s) url' in _log_messages()

    def test_a_reply_with_a_real_id_still_arrives(self, env):
        parent = make_post(env.community, env.author, f'https://{HOST}/p/parent2')
        db.session.commit()
        obj = _reply_object(f'https://{HOST}/comment/1', parent.ap_id,
                            attributedTo=env.author.ap_profile_id,
                            audience=env.community.ap_profile_id)

        dispatch(announced_activity(env.community, env.author, obj))

        assert PostReply.query.one().ap_id == f'https://{HOST}/comment/1'


def test_the_direct_path_still_refuses_for_its_own_reason(app, db_session, env,
                                                          monkeypatch):
    """`ensure_domains_match` refuses it here before `create_post` is reached, so on this path there are two
    independent guards.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    obj = _object(HOSTILE, attributedTo=env.author.ap_profile_id,
                  audience=env.community.ap_profile_id)

    dispatch(direct_activity(env.author, obj))

    assert Post.query.count() == 0
    assert 'Domains do not match' in _log_messages()


class TestTheBoundaries:
    @pytest.mark.parametrize('ap_id', NOT_AP_IDS)
    def test_create_post_refuses_every_id_that_is_not_an_http_url(self, env, ap_id):
        activity = {'id': f'https://{HOST}/activities/1', 'type': 'Create',
                    'actor': env.author.ap_profile_id,
                    'object': _object(ap_id, attributedTo=env.author.ap_profile_id,
                                      audience=env.community.ap_profile_id)}

        assert create_post(False, env.community, activity, env.author) is None
        assert Post.query.count() == 0

    @pytest.mark.parametrize('ap_id', NOT_AP_IDS)
    def test_create_post_reply_refuses_every_id_that_is_not_an_http_url(self, env, ap_id):
        parent = make_post(env.community, env.author, f'https://{HOST}/p/x{abs(hash(str(ap_id)))}')
        db.session.commit()
        activity = {'id': f'https://{HOST}/activities/2', 'type': 'Create',
                    'actor': env.author.ap_profile_id,
                    'object': _reply_object(ap_id, parent.ap_id,
                                            attributedTo=env.author.ap_profile_id,
                                            audience=env.community.ap_profile_id)}

        assert create_post_reply(False, env.community, parent.ap_id, activity,
                                 env.author) is None
        assert PostReply.query.count() == 0

    @pytest.mark.parametrize('shape', [{}, {'object': None}, {'object': 'a string'},
                                       {'object': ['a', 'list']}, {'object': {}},
                                       {'object': {'id': 5}}])
    def test_an_object_that_is_not_a_dict_with_an_id_is_refused_not_a_crash(self, env,
                                                                           shape):
        """A peer can send any JSON type as `object`."""
        activity = {'id': f'https://{HOST}/activities/3', 'type': 'Create',
                    'actor': env.author.ap_profile_id}
        activity.update(shape)

        assert create_post(False, env.community, activity, env.author) is None

    def test_create_post_accepts_a_real_id(self, env):
        activity = {'id': f'https://{HOST}/activities/4', 'type': 'Create',
                    'actor': env.author.ap_profile_id,
                    'object': _object(f'https://{HOST}/p/ok',
                                      attributedTo=env.author.ap_profile_id,
                                      audience=env.community.ap_profile_id)}

        post = create_post(False, env.community, activity, env.author)

        assert post is not None
        assert post.ap_id == f'https://{HOST}/p/ok'


def test_a_fetched_comment_tree_skips_a_reply_whose_id_is_not_an_http_url(db_session):
    """The backfill stores the replies of a collection it fetched, which never pass through the inbox. The id names the
    community's own host, as the backfill drops any other for that alone; the good reply beside it is stored."""
    from tests.test_community_backfill_body import backfill, a_reply, an_announce, a_post, outbox, replies

    make_site()
    seed_community_owner('test.piefed.local')
    community = make_community('faraway', host='remote.test')
    community.ap_id = 'faraway@remote.test'
    community.ap_outbox_url = 'https://remote.test/c/faraway/outbox'
    community.ap_moderators_url = community.ap_featured_url = None
    author = make_user(community.instance, 'someone')
    author.ap_profile_id = 'https://remote.test/u/someone'
    author.ap_fetched_at = utcnow()
    db.session.commit()
    collection = 'https://remote.test/p/1/replies'

    backfill(community, {community.ap_outbox_url: outbox(an_announce(a_post(replies=collection))),
                         collection: replies(a_reply('ftp://remote.test/r/1'), a_reply('https://remote.test/r/2'))})

    assert [reply.ap_id for reply in PostReply.query.all()] == ['https://remote.test/r/2']


def test_the_templates_still_render_ap_id_as_an_href():
    """Why the id has to be checked on the way in: the templates do not check it. If one of these starts to,
    this test says so.
    """
    from pathlib import Path

    templates = Path(__file__).resolve().parent.parent / 'app' / 'templates' / 'post'

    assert 'href="{{ post.ap_id }}"' in (templates / 'post_options.html').read_text()
    assert 'href="{{ post_reply.ap_id }}"' in \
        (templates / 'post_reply_options.html').read_text()
