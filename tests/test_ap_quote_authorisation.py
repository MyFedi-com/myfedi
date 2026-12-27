"""Two ActivityPub endpoints that ask for no signature outside secure mode: `/quote_boost_auth` and
`/activitypub/externalInteraction`.

`/quote_boost_auth` is the `result` URL of a FEP-044f `Accept`, which a peer dereferences to check that a quote was
authorised. Its stamp is `<quoted id>;<quoting id>`, and anyone can make one up. So it answers only for a quote that
`process_quote_boost` accepted and recorded, of a public or unlisted post or reply by a local author. Everything else is
a 404.
"""
import pytest
from flask import g
from unittest.mock import patch

from app import db
from app.activitypub.util import process_quote_boost
from app.models import Community, Post, PostReply, QuoteAuthorization, Site
from tests.factories import (make_community, make_instance, make_post,
                             make_post_reply, make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'
PEER = 'peer.test'

# Stamps that never reach a lookup: empty, without a separator, or with nothing on one side of it.
UNUSABLE_STAMPS = ['abc', '', 'no-semicolon-here', 'https://test.piefed.local/post/1',
                   ';', ';https://peer.test/p/2', 'https://test.piefed.local/post/1;']


@pytest.fixture
def env(app, db_session):
    """A local post and reply whose authors are local, plus a post by a remote author."""
    from types import SimpleNamespace
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    g.admin_ids = []
    db.session.commit()
    local = make_instance(HOST, software='piefed')
    make_user(local, 'founder', local=True)
    author = make_user(local, 'author', local=True)
    community = make_community('general')
    db.session.commit()
    # A local post carries this instance's own url as its `ap_id`, as `Post.generate_ap_id` sets it. Without one
    # `get_by_ap_id` would not find it, and the tests that expect an approval would fail for the wrong reason.
    post = make_post(community, author,
                     f'https://{HOST}/c/general@{HOST}/p/1/a-local-post',
                     title='A LOCAL POST')
    reply = make_post_reply(post, author, body='a local reply')
    reply.ap_id = f'https://{HOST}/comment/1'
    peer = make_instance(PEER)
    stranger = make_user(peer, 'stranger')
    remote_post = make_post(community, stranger, f'https://{PEER}/p/9',
                            title='A REMOTE POST')
    db.session.commit()
    return SimpleNamespace(app=app, client=app.test_client(), post=post,
                           reply=reply, remote_post=remote_post, author=author,
                           stranger=stranger, community=community)


def _auth(env, stamp):
    return env.client.get('/quote_boost_auth', query_string={'stamp': stamp})


def _approve(quoted, quoting_uri):
    """The row process_quote_boost writes when it accepts a QuoteRequest."""
    if isinstance(quoted, Post):
        db.session.add(QuoteAuthorization(post_id=quoted.id, quoting_uri=quoting_uri))
    else:
        db.session.add(QuoteAuthorization(post_reply_id=quoted.id, quoting_uri=quoting_uri))
    db.session.commit()


def _accept_a_quote_request(env, quoted_ap_id, quoting_uri):
    """process_quote_boost, as the inbox calls it, with the delivery doubled."""
    activity = {'type': 'QuoteRequest', 'id': f'https://{PEER}/activities/1',
                'actor': env.stranger.ap_profile_id, 'object': quoted_ap_id,
                'instrument': {'id': quoting_uri}}
    env.stranger.instance.inbox = f'https://{PEER}/inbox'
    db.session.commit()
    with patch('app.activitypub.util.find_actor_or_create_cached', return_value=env.stranger), \
            patch('app.activitypub.util.send_post_request') as send:
        process_quote_boost(activity, quoted_ap_id, quoting_uri)
    return send


class TestTheStamp:
    """The stamp's shape: both halves must be there."""
    def test_an_absent_stamp_is_a_404(self, env):
        assert env.client.get('/quote_boost_auth').status_code == 404

    @pytest.mark.parametrize('stamp', UNUSABLE_STAMPS)
    def test_a_stamp_that_does_not_split_is_a_404(self, env, stamp):
        assert _auth(env, stamp).status_code == 404

    def test_the_absent_and_empty_stamps_are_refused_the_same_way(self, env):
        assert env.client.get('/quote_boost_auth').status_code == 404
        assert _auth(env, '').status_code == 404

    def test_a_real_target_with_no_quoting_object_is_refused(self, env):
        """The other unusable stamps are refused by the lookup anyway, because their left half names no local post.
        This one names a real one, so only the check for both halves refuses it.
        """
        response = _auth(env, f'{env.post.profile_id()};')

        assert response.status_code == 404

    def test_a_quoting_object_with_no_target_is_refused(self, env):
        response = _auth(env, f';https://{PEER}/p/2')

        assert response.status_code == 404

    def test_the_separator_is_the_first_one(self, env):
        """A quoting url may hold its own `;`, so the split is at the first one. The quoted id is what this instance
        vouches for and must not shift.
        """
        remote = f'https://{PEER}/p/9;extra'
        _approve(env.post, remote)

        response = _auth(env, f'{env.post.profile_id()};{remote}')

        assert response.status_code == 200
        body = response.get_json()
        assert body['interactionTarget'] == env.post.profile_id()
        assert body['interactingObject'] == remote


class TestWhatItAuthorises:
    """Which quoted objects the endpoint vouches for. The first three refusals have no quote recorded, so the check for
    a recorded one would refuse them too.
    """
    def test_a_post_this_instance_does_not_host_is_refused(self, env):
        response = _auth(env, f'https://evil.test/p/1;https://{PEER}/p/2')

        assert response.status_code == 404

    def test_a_target_that_names_nothing_at_all_is_refused(self, env):
        response = _auth(env, f'anything;https://{PEER}/p/2')

        assert response.status_code == 404

    def test_a_local_post_by_a_remote_author_is_refused(self, env):
        """The post is in a local community but its author is remote. `process_quote_boost` never accepts a quote of
        such a post, so the endpoint must not vouch for one.
        """
        response = _auth(env, f'{env.remote_post.profile_id()};https://{PEER}/p/2')

        assert response.status_code == 404

    def test_a_local_post_by_a_local_author_is_authorised(self, env):
        """The control: a check that refused everything would pass every refusal above."""
        _approve(env.post, f'https://{PEER}/p/2')
        response = _auth(env, f'{env.post.profile_id()};https://{PEER}/p/2')

        assert response.status_code == 200
        body = response.get_json()
        assert body['type'] == 'QuoteAuthorization'
        assert body['interactionTarget'] == env.post.profile_id()
        assert body['interactingObject'] == f'https://{PEER}/p/2'

    def test_a_local_reply_is_authorised_too(self, env):
        _approve(env.reply, f'https://{PEER}/p/2')
        response = _auth(env, f'{env.reply.profile_id()};https://{PEER}/p/2')

        assert response.status_code == 200
        assert response.get_json()['interactionTarget'] == env.reply.profile_id()

    @pytest.mark.parametrize('which', ['post', 'reply'])
    def test_a_followers_only_object_is_not_vouched_for_even_if_recorded(self, env, which):
        """A followers-only object's canQuote names only its author, so even a recorded QuoteAuthorization must not be
        honoured.
        """
        quoted = getattr(env, which)
        _approve(quoted, f'https://{PEER}/p/2')
        quoted.visibility = 'followers'
        db.session.commit()
        assert _auth(env, f'{quoted.profile_id()};https://{PEER}/p/2').status_code == 404

    def test_the_document_is_served_as_activitypub(self, env):
        _approve(env.post, f'https://{PEER}/p/2')
        response = _auth(env, f'{env.post.profile_id()};https://{PEER}/p/2')

        assert response.headers['Content-Type'] == 'application/activity+json'

    def test_the_id_echoes_the_stamp_it_was_asked_about(self, env):
        """The `id` is this same URL, percent-encoded, so a consumer can tell two authorisations apart."""
        _approve(env.post, f'https://{PEER}/p/2')
        response = _auth(env, f'{env.post.profile_id()};https://{PEER}/p/2')

        body = response.get_json()
        assert body['id'].startswith('https://test.piefed.local/quote_boost_auth?stamp=')
        assert '%3A%2F%2F' in body['id']
        assert body['attributedTo'] == 'https://test.piefed.local'


class TestOnlyARecordedApprovalIsAuthorised:
    """process_quote_boost records each QuoteRequest it accepts, and the endpoint answers only for a recorded one."""

    def test_accepting_a_quote_request_records_the_approval(self, env):
        _accept_a_quote_request(env, env.post.ap_id, f'https://{PEER}/p/2')

        row = QuoteAuthorization.query.one()
        assert (row.post_id, row.post_reply_id, row.quoting_uri) == (env.post.id, None, f'https://{PEER}/p/2')
        assert row.approved_at is not None

    def test_accepting_a_quote_of_a_reply_records_the_reply(self, env):
        _accept_a_quote_request(env, env.reply.ap_id, f'https://{PEER}/p/2')

        row = QuoteAuthorization.query.one()
        assert (row.post_id, row.post_reply_id) == (None, env.reply.id)

    def test_accepting_the_same_request_twice_records_it_once(self, env):
        _accept_a_quote_request(env, env.post.ap_id, f'https://{PEER}/p/2')
        _accept_a_quote_request(env, env.post.ap_id, f'https://{PEER}/p/2')

        assert QuoteAuthorization.query.count() == 1

    def test_a_refused_request_records_nothing(self, env):
        _accept_a_quote_request(env, env.remote_post.ap_id, f'https://{PEER}/p/2')

        assert QuoteAuthorization.query.count() == 0

    def test_an_accepted_request_is_then_authorised(self, env):
        _accept_a_quote_request(env, env.post.ap_id, f'https://{PEER}/p/2')

        assert _auth(env, f'{env.post.profile_id()};https://{PEER}/p/2').status_code == 200

    def test_a_quote_nobody_approved_is_a_404(self, env):
        """A real local post by a local author, beside a quoting object this instance never accepted a request from.
        """
        assert _auth(env, f'{env.post.profile_id()};https://{PEER}/p/2').status_code == 404

    def test_an_approval_for_another_quoting_object_does_not_carry_over(self, env):
        _approve(env.post, f'https://{PEER}/p/3')

        assert _auth(env, f'{env.post.profile_id()};https://{PEER}/p/2').status_code == 404

    def test_an_approval_of_the_post_does_not_cover_its_reply(self, env):
        _approve(env.post, f'https://{PEER}/p/2')

        assert _auth(env, f'{env.reply.profile_id()};https://{PEER}/p/2').status_code == 404


def test_the_endpoint_asks_the_same_question_process_quote_boost_asks():
    """`process_quote_boost` decides whether to issue one of these URLs and the endpoint whether to honour it, so both
    must look up a Post or PostReply by ap_id and require a local author. This checks their source for both calls.
    """
    import ast
    import inspect

    import app.activitypub.routes as routes
    import app.activitypub.util as util

    def reads(function_source):
        """The attribute names used in a function's source."""
        tree = ast.parse(function_source.lstrip())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
        return names

    endpoint = reads(inspect.getsource(routes.quote_boost_auth))
    producer = reads(inspect.getsource(util.process_quote_boost))

    for required in ('get_by_ap_id', 'is_local'):
        assert required in endpoint, required
        assert required in producer, required


class TestTheExternalInteractionHandOff:
    """The page another server sends a visitor to, to join the community named by `uri`."""
    def test_a_missing_uri_is_a_404_not_a_crash(self, env):
        assert env.client.get('/activitypub/externalInteraction').status_code == 404

    @pytest.mark.parametrize('uri', ['', '   '])
    def test_an_empty_uri_is_a_404(self, env, uri):
        response = env.client.get('/activitypub/externalInteraction',
                                  query_string={'uri': uri})

        assert response.status_code == 404

    def test_a_uri_naming_no_community_is_a_404(self, env):
        """`find_actor_or_create_cached` is patched because it would try the network; the question is what the route
        does with its answer.
        """
        with patch('app.activitypub.routes.find_actor_or_create_cached',
                   return_value=None):
            response = env.client.get('/activitypub/externalInteraction',
                                      query_string={'uri': 'https://peer.test/c/nope'})

        assert response.status_code == 404

    def test_a_uri_naming_something_that_is_not_a_community_is_a_404(self, env):
        """The redirect builds a community url, so the route checks the type of what it was given although it asks
        with `community_only=True`.
        """
        with patch('app.activitypub.routes.find_actor_or_create_cached',
                   return_value=env.author):
            response = env.client.get('/activitypub/externalInteraction',
                                      query_string={'uri': f'https://{HOST}/u/author'})

        assert response.status_code == 404

    def test_a_community_is_redirected_to_its_subscribe_page(self, env):
        with patch('app.activitypub.routes.find_actor_or_create_cached',
                   return_value=env.community) as lookup:
            response = env.client.get(
                '/activitypub/externalInteraction',
                query_string={'uri': f'https://{HOST}/c/general'})

        assert response.status_code == 302
        # The community page, where Join is a CSRF-checked form: a hand-off cannot join by GET.
        assert response.headers['Location'] == f'/c/{env.community.link()}'
        assert lookup.call_args.kwargs == {'community_only': True}
