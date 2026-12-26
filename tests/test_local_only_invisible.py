"""Local-only accounts, communities and content do not exist to other servers (plan B task 8).

What another server can ask for, it is answered 404: the ActivityPub documents and collections, WebFinger, and the
NodeInfo counts leave them out. A local-only account cannot be made a moderator of a federating community.
"""
from datetime import datetime
from types import SimpleNamespace

import pytest
from flask import g

from sqlalchemy import update

from app import db
from app.constants import SRC_API
from app.models import CommunityMember, PostBoost, PostReplyVote, PostVote, SiteDomain, UserFollower, utcnow
from app.shared import community as shared_community
from app.storefront import clear_domain_cache, domain_for_host
from tests.factories import make_community, make_feed_item, make_feed_member, make_instance, make_local_feed, \
    make_post, make_post_reply, make_user
from tests.test_community_lifecycle import login
from tests.test_per_domain_ap_routes import PROXY
from tests.test_per_domain_html_routes import Visitor
from tests.two_domains import ONION

pytestmark = pytest.mark.usefixtures('site')

AP = {'Accept': 'application/activity+json'}


def _post(app, community, author, local_only=False, sticky=False):
    post = make_post(community, author, None)
    post.ap_id = f"{app.config['SERVER_URL']}/post/{post.id}"
    post.local_only = local_only
    post.sticky = sticky
    db.session.commit()
    return post


def _reply(app, post, author, local_only=False):
    reply = make_post_reply(post, author)
    reply.ap_id = f"{app.config['SERVER_URL']}/comment/{reply.id}"
    reply.local_only = local_only
    db.session.commit()
    return reply


def _get(app, path, host=None):
    headers = {**AP, 'Host': host} if host else AP
    return app.test_client().get(path, headers=headers)


def _webfinger(app, resource):
    return app.test_client().get(f'/.well-known/webfinger?resource={resource}')


def test_a_local_only_account_is_404_to_webfinger_and_activitypub(app, local_only_invisible_world):
    for path in ('/u/onionite', '/u/onionite/outbox', '/u/onionite/followers', '/u/onionite/following',
                 '/u/onionite/liked'):
        assert _get(app, path).status_code == 404, path
        assert _get(app, path, host='abc.onion').status_code == 404, path
    assert app.test_client().head('/u/onionite', headers=AP).status_code == 404
    for path in ('/u/onionite@abc.onion', '/u/onionite@abc.onion/outbox', '/u/onionite@abc.onion/followers'):
        assert _get(app, path).status_code == 404, path   # named from the primary domain: still local-only
    assert _webfinger(app, 'acct:onionite@abc.onion').status_code == 404
    assert _webfinger(app, f"acct:onionite@{app.config['SERVER_NAME']}").status_code == 404
    # the primary domain's own account is served as before
    assert _get(app, '/u/alice').status_code == 200
    assert _webfinger(app, f"acct:alice@{app.config['SERVER_NAME']}").status_code == 200


def test_a_local_only_community_is_404_too(app, local_only_invisible_world):
    for path in ('/c/hidden', '/c/hidden/outbox', '/c/hidden/featured', '/c/hidden/moderators',
                 '/c/hidden/followers', '/c/hidden/following'):
        assert _get(app, path).status_code == 404, path
        assert _get(app, path, host='abc.onion').status_code == 404, path
    for path in ('/c/hidden@abc.onion', '/c/hidden@abc.onion/outbox', '/c/hidden@abc.onion/followers'):
        assert _get(app, path).status_code == 404, path   # named from the primary domain: still local-only
    assert _webfinger(app, 'acct:hidden@abc.onion').status_code == 404
    assert _get(app, '/c/clearnet').status_code == 200


def test_a_local_only_post_and_comment_are_404_as_activitypub(app, local_only_invisible_world):
    federated = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice, local_only=True)
    in_hidden = _post(app, local_only_invisible_world.hidden, local_only_invisible_world.alice, local_only=True)
    in_hidden.ap_id = f'http://abc.onion/post/{in_hidden.id}'   # its own host: must not be a 301 there either
    reply = _reply(app, federated, local_only_invisible_world.alice, local_only=True)
    db.session.commit()
    for path in (f'/post/{post.id}', f'/post/{post.id}/replies', f'/post/{post.id}/context',
                 f'/post/{post.id}/likes', f'/post/{post.id}/dislikes', f'/post/{post.id}/shares',
                 f'/post/{in_hidden.id}', f'/comment/{reply.id}', f'/comment/{reply.id}/likes',
                 f'/comment/{reply.id}/dislikes'):
        assert _get(app, path).status_code == 404, path
    assert app.test_client().head(f'/post/{post.id}', headers=AP).status_code == 404
    assert _get(app, f'/post/{federated.id}').status_code == 200


def test_replies_and_context_of_a_federated_post_omit_local_only_replies(app, local_only_invisible_world):
    post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    ordinary = _reply(app, post, local_only_invisible_world.alice)
    hidden = _reply(app, post, local_only_invisible_world.alice, local_only=True)
    replies = _get(app, f'/post/{post.id}/replies').json
    assert [item['id'] for item in replies['orderedItems']] == [ordinary.ap_id]
    assert replies['totalItems'] == 1
    context = _get(app, f'/post/{post.id}/context').json
    assert context['orderedItems'] == [post.ap_id, ordinary.ap_id]
    assert hidden.ap_id not in context['orderedItems']


def test_outbox_and_featured_omit_local_only_posts(app, local_only_invisible_world):
    local_only_invisible_world.alice.microblog_feed = 'all'   # her outbox lists her community posts and comments
    db.session.commit()
    federated = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice, sticky=True)
    _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice, local_only=True, sticky=True)
    ordinary = _reply(app, federated, local_only_invisible_world.alice)
    _reply(app, federated, local_only_invisible_world.alice, local_only=True)

    outbox = _get(app, '/c/clearnet/outbox').json
    assert outbox['totalItems'] == 1
    assert [item['object']['object']['id'] for item in outbox['orderedItems']] == [federated.ap_id]
    featured = _get(app, '/c/clearnet/featured').json
    assert featured['totalItems'] == 1
    assert [item['id'] for item in featured['orderedItems']] == [federated.ap_id]
    user_outbox = _get(app, '/u/alice/outbox').json
    assert user_outbox['totalItems'] == 2
    assert {item['object']['id'] for item in user_outbox['orderedItems']} == {federated.ap_id, ordinary.ap_id}


def test_liked_omits_local_only_posts_and_comments(app, local_only_invisible_world):
    """Task 7 carry: federated_like is set before the outbound guard refuses a vote on local-only content."""
    federated = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.bob)
    hidden_post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.bob, local_only=True)
    hidden_reply = _reply(app, federated, local_only_invisible_world.bob, local_only=True)
    for post in (federated, hidden_post):
        db.session.add(PostVote(user_id=local_only_invisible_world.alice.id, author_id=local_only_invisible_world.bob.id, post_id=post.id, effect=1,
                                federated_like=True))
    db.session.add(PostReplyVote(user_id=local_only_invisible_world.alice.id, author_id=local_only_invisible_world.bob.id, post_reply_id=hidden_reply.id,
                                 effect=1, federated_like=True))
    db.session.commit()
    assert _get(app, '/u/alice/liked').json['totalItems'] == 1


def test_shares_of_a_federated_post_leave_local_only_boosters_out(app, local_only_invisible_world):
    post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    db.session.add_all([PostBoost(user_id=local_only_invisible_world.bob.id, post_id=post.id),
                        PostBoost(user_id=local_only_invisible_world.onionite.id, post_id=post.id)])
    db.session.commit()
    assert _get(app, f'/post/{post.id}/shares').json['totalItems'] == 1


def test_nodeinfo_counts_leave_local_only_rows_out(app, local_only_invisible_world):
    federated = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice, local_only=True)
    _post(app, local_only_invisible_world.hidden, local_only_invisible_world.onionite, local_only=True)
    _reply(app, federated, local_only_invisible_world.alice)
    _reply(app, federated, local_only_invisible_world.onionite, local_only=True)
    for path in ('/nodeinfo/2.0', '/nodeinfo/2.1'):
        usage = _get(app, path).json['usage']
        assert usage['users'] == {'total': 2, 'activeHalfyear': 2, 'activeMonth': 2}, path
        assert usage['localPosts'] == 1, path
        assert usage['localComments'] == 1, path
    stats = _get(app, '/api/v1/instance').json['stats']
    assert stats['user_count'] == 2
    assert stats['status_count'] == 2
    counts = _get(app, '/api/v3/site').json['site_view']['counts']
    assert (counts['users'], counts['posts'], counts['comments'], counts['communities']) == (2, 1, 1, 1)
    assert (counts['users_active_day'], counts['users_active_week']) == (2, 2)


def test_a_federating_communitys_moderators_and_counts_leave_local_only_members_out(app, local_only_invisible_world):
    db.session.add_all([CommunityMember(user_id=local_only_invisible_world.bob.id, community_id=local_only_invisible_world.clearnet.id),
                        # a moderator row made before this task refused it
                        CommunityMember(user_id=local_only_invisible_world.onionite.id, community_id=local_only_invisible_world.clearnet.id,
                                        is_moderator=True),
                        CommunityMember(user_id=local_only_invisible_world.onionite.id, community_id=local_only_invisible_world.hidden.id)])
    # onionite follows alice; bob follows alice; alice follows onionite and joined the hidden community
    db.session.add_all([UserFollower(local_user_id=local_only_invisible_world.onionite.id, remote_user_id=local_only_invisible_world.alice.id,
                                     is_accepted=True, is_inward=False),
                        UserFollower(local_user_id=local_only_invisible_world.bob.id, remote_user_id=local_only_invisible_world.alice.id,
                                     is_accepted=True, is_inward=False),
                        UserFollower(local_user_id=local_only_invisible_world.alice.id, remote_user_id=local_only_invisible_world.onionite.id,
                                     is_accepted=True, is_inward=False)])
    db.session.commit()
    moderators = _get(app, '/c/clearnet/moderators').json
    assert moderators['orderedItems'] == [local_only_invisible_world.alice.public_url()]
    assert moderators['totalItems'] == 1
    assert _get(app, '/c/clearnet/followers').json['totalItems'] == 2   # alice and bob
    assert _get(app, '/u/alice/followers').json['totalItems'] == 1     # bob
    assert _get(app, '/u/alice/following').json['totalItems'] == 1    # clearnet; not onionite, not hidden


def test_a_local_only_account_cannot_be_made_moderator_of_a_federating_community(app, local_only_invisible_world, monkeypatch):
    monkeypatch.setattr('app.shared.community.authorise_api_user', lambda *a, **k: local_only_invisible_world.alice)
    # its own app context: the anonymous user flask_login loads into g here (a queued task reads who is acting,
    # plan C3) must not still be in g when the test client's request below runs in the test's app context
    # on the onion: off it the onion's account answers as an id nobody holds (follow-up F6)
    with app.app_context(), app.test_request_context():
        g.storefront = domain_for_host(ONION)
        with pytest.raises(Exception, match='local_only_moderator'):
            shared_community.add_mod_to_community(local_only_invisible_world.clearnet.id, local_only_invisible_world.onionite.id, SRC_API, auth='token')
        # the onion's own community may have it, and a primary-domain account may moderate the primary domain's
        shared_community.add_mod_to_community(local_only_invisible_world.hidden.id, local_only_invisible_world.onionite.id, SRC_API, auth='token')
        shared_community.add_mod_to_community(local_only_invisible_world.clearnet.id, local_only_invisible_world.bob.id, SRC_API, auth='token')
    assert not CommunityMember.query.filter_by(community_id=local_only_invisible_world.clearnet.id, user_id=local_only_invisible_world.onionite.id).count()
    assert CommunityMember.query.filter_by(community_id=local_only_invisible_world.hidden.id, user_id=local_only_invisible_world.onionite.id,
                                           is_moderator=True).count() == 1

    # on the onion: off it the onion's account answers as an id nobody holds (follow-up F6)
    visitor = Visitor(app, local_only_invisible_world.alice, ONION)
    response = visitor.post(f'/community/community/{local_only_invisible_world.clearnet.id}/moderators/add/{local_only_invisible_world.onionite.id}')
    assert response.status_code == 302
    with visitor.client.session_transaction(base_url=visitor.base) as session:
        assert any('cannot moderate' in message for _, message in session.get('_flashes', []))
    assert not CommunityMember.query.filter_by(community_id=local_only_invisible_world.clearnet.id, user_id=local_only_invisible_world.onionite.id).count()


def test_a_public_feed_leaves_local_only_communities_out(app, local_only_invisible_world):
    feed = make_local_feed('news', public=True)
    feed.user_id = local_only_invisible_world.alice.id
    for community in (local_only_invisible_world.clearnet, local_only_invisible_world.hidden):
        make_feed_item(feed, community)
    db.session.commit()
    outbox = _get(app, '/f/news/outbox').json
    assert (outbox['totalItems'], outbox['orderedItems']) == (1, [local_only_invisible_world.clearnet.public_url()])
    following = _get(app, '/f/news/following').json
    assert (following['totalItems'], following['items']) == (1, [local_only_invisible_world.clearnet.public_url()])


def test_a_deleted_local_only_account_is_404_not_gone(app, local_only_invisible_world):
    """A deleted federated account is a Tombstone (410) so peers purge it; a local-only one never reached them."""
    for user in (local_only_invisible_world.onionite, local_only_invisible_world.bob):
        user.deleted = True
    db.session.commit()
    assert _get(app, '/u/onionite').status_code == 404
    assert _get(app, '/u/onionite/outbox').status_code == 404
    assert _get(app, '/u/bob').status_code == 410
    assert _get(app, '/u/bob/outbox').status_code == 410


def test_when_the_primary_domain_does_not_federate_its_unstamped_accounts_are_local_only(app, local_only_invisible_world):
    """bob has no site_domain_id: he belongs to the primary domain, so its federates setting decides. The lock on
    federates is bypassed here; this is the state the filters must still read right."""
    db.session.execute(update(SiteDomain).where(SiteDomain.id == local_only_invisible_world.default.id).values(federates=False))
    db.session.commit()
    clear_domain_cache()
    assert local_only_invisible_world.bob.site_domain_id is None
    server = app.config['SERVER_NAME']
    assert _webfinger(app, f'acct:bob@{server}').status_code == 404
    assert _webfinger(app, f'acct:clearnet@{server}').status_code == 404
    # a domain that federates with no one describes no server to one (plan C3, task 4)
    assert _get(app, '/nodeinfo/2.0').status_code == 404
    assert _get(app, '/api/v3/site').status_code == 404
    assert _get(app, '/api/v1/instance/domain_blocks').status_code == 404
    assert _get(app, '/api/v3/federated_instances').status_code == 404


def test_when_every_domain_federates_nothing_is_left_out(app, local_only_invisible_world):
    """With no domain closed the filters are a plain true: the onion's account counts and resolves as any other."""
    db.session.execute(update(SiteDomain).where(SiteDomain.id == local_only_invisible_world.onion.id).values(federates=True))
    db.session.commit()
    clear_domain_cache()
    assert _webfinger(app, 'acct:onionite@abc.onion').status_code == 404   # the onion's to answer, not the primary domain's
    assert _webfinger(app, f"acct:~nofeed@{app.config['SERVER_NAME']}").status_code == 404   # the feed lookup runs
    assert _get(app, '/nodeinfo/2.0').json['usage']['users']['total'] == 3
    assert _get(app, '/api/v3/site').json['site_view']['counts']['communities'] == 2


def test_federated_objects_pass_the_new_checks(app, local_only_invisible_world):
    """The other side of each local-only check: an ordinary comment, a federating community's following and a feed
    with no local owner are served."""
    post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    reply = _reply(app, post, local_only_invisible_world.alice)
    assert _get(app, f'/comment/{reply.id}').status_code == 200
    assert _get(app, f'/comment/{reply.id}/likes').status_code == 200
    assert _get(app, '/c/clearnet/following').status_code == 200
    make_local_feed('orphan', public=True)   # user_id None
    assert _get(app, '/f/orphan').status_code == 200


def test_a_non_owner_still_gets_401_adding_a_moderator(app, local_only_invisible_world):
    # on the onion: off it the onion's account answers as an id nobody holds (follow-up F6)
    response = Visitor(app, local_only_invisible_world.bob, ONION).post(
        f'/community/community/{local_only_invisible_world.clearnet.id}/moderators/add/{local_only_invisible_world.onionite.id}')
    assert response.status_code == 401


def _onion_feeds(world):
    secret = make_local_feed('secret', public=True)
    mine = make_local_feed('mine/onionite', public=True)
    news = make_local_feed('news', public=True)
    secret.user_id = mine.user_id = world.onionite.id
    news.user_id = world.alice.id
    db.session.commit()
    return secret, mine, news


def test_a_feed_owned_by_a_local_only_account_is_404_too(app, local_only_invisible_world):
    _onion_feeds(local_only_invisible_world)
    for path in ('/f/secret', '/f/secret/outbox', '/f/secret/following', '/f/secret/moderators',
                 '/f/secret/followers', '/f/mine/onionite'):
        assert _get(app, path).status_code == 404, path
    server = app.config['SERVER_NAME']
    assert _webfinger(app, f'acct:~secret@{server}').status_code == 404
    assert _webfinger(app, f'acct:secret@{server}').status_code == 404
    assert _get(app, '/f/news').status_code == 200
    assert _webfinger(app, f'acct:~news@{server}').status_code == 200


def test_a_federated_feeds_child_feeds_leave_local_only_feeds_out(app, local_only_invisible_world):
    secret, mine, news = _onion_feeds(local_only_invisible_world)
    child = make_local_feed('sports', public=True)
    child.user_id = local_only_invisible_world.bob.id
    secret.parent_feed_id = child.parent_feed_id = news.id
    db.session.commit()
    assert _get(app, '/f/news').json['childFeeds'] == [child.ap_profile_id]


def test_a_federated_feeds_followers_leave_local_only_members_out(app, local_only_invisible_world):
    news = _onion_feeds(local_only_invisible_world)[2]
    for user in (local_only_invisible_world.alice, local_only_invisible_world.bob, local_only_invisible_world.onionite):
        make_feed_member(user, news)
    assert _get(app, '/f/news/followers').json['totalItems'] == 2


def test_a_logged_in_browser_sees_local_only_pages_on_the_onion_only(app, local_only_invisible_world, monkeypatch):
    """Only the ActivityPub answer is refused here: what a local viewer's browser is shown is plan B task 9's
    business, and since follow-up F6 a logged-in browser is shown them on the onion and nowhere else."""
    # the post page renders form.csrf_token(), which does not exist while CSRF is off
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    monkeypatch.setitem(app.config, 'ONION_PROXY_IP', PROXY)
    post = _post(app, local_only_invisible_world.hidden, local_only_invisible_world.onionite, local_only=True)
    client = app.test_client()
    login(client, local_only_invisible_world.alice)
    for path in ('/u/onionite@abc.onion', '/c/hidden@abc.onion', f'/post/{post.id}'):   # named from the primary domain
        assert client.get(path, headers={'Accept': 'text/html'}).status_code == 404, path
    onion = Visitor(app, local_only_invisible_world.alice, ONION)
    for path in ('/u/onionite', '/c/hidden', f'/post/{post.id}'):
        assert onion.get(path, headers={'Accept': 'text/html'}).status_code == 200, path


def _snapshot_world(app, world):
    world.alice.public_key = 'ALICE-PUBLIC-KEY'
    world.alice.created = datetime(2026, 1, 2, 3, 4, 5)
    world.alice.title = 'Alice'
    world.clearnet.public_key = 'CLEARNET-PUBLIC-KEY'
    world.clearnet.created_at = datetime(2026, 1, 2, 3, 4, 5)
    world.clearnet.last_active = datetime(2026, 2, 3, 4, 5, 6)
    news = make_local_feed('news', public=True)
    news.user_id = world.alice.id
    news.public_key = 'NEWS-PUBLIC-KEY'
    news.created_at = datetime(2026, 1, 2, 3, 4, 5)
    news.last_edit = datetime(2026, 2, 3, 4, 5, 6)
    db.session.commit()


ALICE_ACTOR = (b'{"@context":["https://www.w3.org/ns/activitystreams","https://w3id.org/security/v1",{"Hashtag":"as:Hashtag","endorseme'
    b'nts":{"@id":"toot:endorsements","@type":"@id"},"featuredTags":{"@id":"toot:featuredTags","@type":"@id"},"toot":"http:/'
    b'/joinmastodon.org/ns#"},{"Feed":"c2s:Feed","Filter":"c2s:Filter","action":{"@id":"c2s:action"},"blocked":{"@id":"https'
    b'://purl.archive.org/socialweb/blocked#blocked","@type":"@id"},"blockedCommunities":{"@id":"c2s:blockedCommunities","@t'
    b'ype":"@id"},"blockedServers":{"@id":"c2s:blockedServers","@type":"@id"},"blockedWebsites":{"@id":"c2s:blockedWebsites"'
    b',"@type":"@id"},"bookmarks":{"@id":"c2s:bookmarks","@type":"@id"},"boostable":{"@id":"c2s:boostable","@type":"xsd:bool'
    b'ean"},"boosted":{"@id":"c2s:boosted","@type":"xsd:boolean"},"c2s":"https://test.piefed.local/ns#","children":{"@id":"c'
    b'2s:children"},"comments":{"@id":"c2s:comments","@type":"@id"},"communities":{"@id":"c2s:communities","@type":"@id"},"c'
    b'ommunitiesTimeline":{"@id":"c2s:communitiesTimeline","@type":"@id"},"communityDirectory":{"@id":"c2s:communityDirector'
    b'y","@type":"@id"},"conversations":{"@id":"c2s:conversations","@type":"@id"},"defaultSort":{"@id":"c2s:defaultSort"},"d'
    b'ownvotable":{"@id":"c2s:downvotable","@type":"xsd:boolean"},"downvoted":{"@id":"c2s:downvoted","@type":"xsd:boolean"},'
    b'"federatedTimeline":{"@id":"c2s:federatedTimeline","@type":"@id"},"feedDirectory":{"@id":"c2s:feedDirectory","@type":"'
    b'@id"},"feeds":{"@id":"c2s:feeds","@type":"@id"},"filtered":{"@id":"c2s:filtered"},"filters":{"@id":"c2s:filters","@typ'
    b'e":"@id"},"followingTimeline":{"@id":"c2s:followingTimeline","@type":"@id"},"highlight":{"@id":"c2s:highlight","@type"'
    b':"@id"},"joined":{"@id":"c2s:joined","@type":"xsd:boolean"},"keywords":{"@id":"c2s:keywords"},"latest":{"@id":"c2s:lat'
    b'est"},"localOnly":{"@id":"c2s:localOnly","@type":"xsd:boolean"},"localTimeline":{"@id":"c2s:localTimeline","@type":"@i'
    b'd"},"message":{"@id":"c2s:message","@type":"@id"},"muted":{"@id":"c2s:muted","@type":"@id"},"notification":{"@id":"c2s'
    b':notification","@type":"@id"},"notificationKind":{"@id":"c2s:notificationKind"},"notifications":{"@id":"c2s:notificati'
    b'ons","@type":"@id"},"nsfl":{"@id":"c2s:nsfl","@type":"xsd:boolean"},"owned":{"@id":"c2s:owned","@type":"xsd:boolean"},'
    b'"participants":{"@id":"c2s:participants"},"person":{"@id":"c2s:person","@type":"@id"},"places":{"@id":"c2s:places"},"p'
    b'osts":{"@id":"c2s:posts","@type":"@id"},"public":{"@id":"c2s:public","@type":"xsd:boolean"},"request":{"@id":"c2s:requ'
    b'est","@type":"xsd:boolean"},"saved":{"@id":"c2s:saved","@type":"xsd:boolean"},"search":{"@id":"c2s:search","@type":"@i'
    b'd"},"sorts":{"@id":"c2s:sorts"},"subscribed":{"@id":"c2s:subscribed","@type":"xsd:boolean"},"tagPosts":{"@id":"c2s:tag'
    b'Posts","@type":"@id"},"topics":{"@id":"c2s:topics","@type":"@id"},"tubeLocal":{"@id":"c2s:tubeLocal","@type":"@id"},"t'
    b'ubeRecent":{"@id":"c2s:tubeRecent","@type":"@id"},"tubeSubscriptions":{"@id":"c2s:tubeSubscriptions","@type":"@id"},"t'
    b'ubeTrending":{"@id":"c2s:tubeTrending","@type":"@id"},"unread":{"@id":"c2s:unread","@type":"xsd:boolean"},"votable":{"'
    b'@id":"c2s:votable","@type":"xsd:boolean"},"voted":{"@id":"c2s:voted"}}],"acceptPrivateMessages":3,"attributionDomains"'
    b':["test.piefed.local"],"blocked":"https://test.piefed.local/u/alice/blocked","blockedCommunities":"https://test.piefed'
    b'.local/u/alice/blocked/communities","blockedServers":"https://test.piefed.local/u/alice/blocked/servers","blockedWebsi'
    b'tes":"https://test.piefed.local/u/alice/blocked/websites","bookmarks":"https://test.piefed.local/u/alice/bookmarks","c'
    b'ommunities":"https://test.piefed.local/u/alice/communities","communitiesTimeline":"https://test.piefed.local/u/alice/t'
    b'imelines/communities","communityDirectory":"https://test.piefed.local/u/alice/communities/all","conversations":"https:'
    b'//test.piefed.local/u/alice/conversations","discoverable":true,"endorsements":"https://test.piefed.local/u/alice/endor'
    b'sements","endpoints":{"oauthAuthorizationEndpoint":"https://test.piefed.local/oauth/authorize","oauthTokenEndpoint":"h'
    b'ttps://test.piefed.local/oauth/token","proxyUrl":"https://test.piefed.local/u/alice/proxy","sharedInbox":"https://test'
    b'.piefed.local/inbox","uploadMedia":"https://test.piefed.local/u/alice/media"},"featured":"https://test.piefed.local/u/'
    b'alice/featured","featuredTags":"https://test.piefed.local/u/alice/featured_tags","federatedTimeline":"https://test.pie'
    b'fed.local/u/alice/timelines/federated","feedDirectory":"https://test.piefed.local/u/alice/feeds/all","feeds":"https://'
    b'test.piefed.local/u/alice/feeds/own","filters":"https://test.piefed.local/u/alice/filters","followers":"https://test.p'
    b'iefed.local/u/alice/followers","following":"https://test.piefed.local/u/alice/following","followingTimeline":"https://'
    b'test.piefed.local/u/alice/timelines/following","id":"https://test.piefed.local/u/alice","inbox":"https://test.piefed.l'
    b'ocal/u/alice/inbox","indexable":true,"liked":"https://test.piefed.local/u/alice/liked","localTimeline":"https://test.p'
    b'iefed.local/u/alice/timelines/local","manuallyApprovesFollowers":false,"muted":"https://test.piefed.local/u/alice/mute'
    b'd","name":"Alice","notifications":"https://test.piefed.local/u/alice/notifications","outbox":"https://test.piefed.loca'
    b'l/u/alice/outbox","person":"https://test.piefed.local/u/alice/person","preferredUsername":"alice","publicKey":{"id":"h'
    b'ttps://test.piefed.local/u/alice#main-key","owner":"https://test.piefed.local/u/alice","publicKeyPem":"ALICE-PUBLIC-KE'
    b'Y"},"published":"2026-01-02T03:04:05+00:00","reposter":false,"search":"https://test.piefed.local/u/alice/search","stre'
    b'ams":["https://test.piefed.local/u/alice/notifications","https://test.piefed.local/u/alice/communities","https://test.'
    b'piefed.local/u/alice/communities/all","https://test.piefed.local/u/alice/conversations","https://test.piefed.local/u/a'
    b'lice/feeds/own","https://test.piefed.local/u/alice/feeds/all","https://test.piefed.local/u/alice/topics"],"tagPosts":"'
    b'https://test.piefed.local/u/alice/tag","topics":"https://test.piefed.local/u/alice/topics","tubeLocal":"https://test.p'
    b'iefed.local/u/alice/tube/local","tubeRecent":"https://test.piefed.local/u/alice/tube/recent","tubeSubscriptions":"http'
    b's://test.piefed.local/u/alice/tube/subscriptions","tubeTrending":"https://test.piefed.local/u/alice/tube/trending","ty'
    b'pe":"Person"}\n')
ALICE_WEBFINGER = (b'{"aliases":["https://test.piefed.local/u/alice"],"links":[{"href":"https://test.piefed.local/u/alice","rel":"h'
    b'ttp://webfinger.net/rel/profile-page","type":"text/html"},{"href":"https://test.piefed.local/u/alice","propert'
    b'ies":{"https://www.w3.org/ns/activitystreams#type":"Person"},"rel":"self","type":"application/activity+json"},'
    b'{"rel":"https://w3id.org/fep/3b86/Create","template":"https://test.piefed.local/share?url={object}"}],"subject'
    b'":"acct:alice@test.piefed.local"}\n')
CLEARNET_ACTOR = (b'{"@context":["https://www.w3.org/ns/activitystreams","https://w3id.org/security/v1"],"attributedTo":"https://t'
    b'est.piefed.local/c/clearnet/moderators","contentRetention":-1,"defaultHashtag":"","defaultPostType":null,"endpoints":{"sharedInbox":"https://test.piefed'
    b'.local/inbox"},"featured":"https://test.piefed.local/c/clearnet/featured","followers":"https://test.piefed.loc'
    b'al/c/clearnet/followers","following":"https://test.piefed.local/c/clearnet/following","genAI":false,"id":"http'
    b's://test.piefed.local/c/clearnet","inbox":"https://test.piefed.local/c/clearnet/inbox","language":[],"lemmy:ta'
    b'gsForPosts":[],"moderators":"https://test.piefed.local/c/clearnet/moderators","name":"clearnet","newModsWanted'
    b'":false,"outbox":"https://test.piefed.local/c/clearnet/outbox","postUrlType":"friendly","postingRestrictedToMo'
    b'ds":false,"postingWarning":null,"preferredUsername":"clearnet","privateMods":false,"publicKey":{"id":"https://'
    b'test.piefed.local/c/clearnet#main-key","owner":"https://test.piefed.local/c/clearnet","publicKeyPem":"CLEARNET'
    b'-PUBLIC-KEY"},"published":"2026-01-02T03:04:05+00:00","questionAnswer":false,"sensitive":false,"tag":[],"type"'
    b':"Group","updated":"2026-02-03T04:05:06+00:00","url":"https://test.piefed.local/c/clearnet"}\n')   # contentRetention: v1.9.3
CLEARNET_WEBFINGER = (b'{"aliases":["https://test.piefed.local/c/clearnet"],"links":[{"href":"https://test.piefed.local/c/clearnet","r'
    b'el":"http://webfinger.net/rel/profile-page","type":"text/html"},{"href":"https://test.piefed.local/c/clearnet"'
    b',"properties":{"https://www.w3.org/ns/activitystreams#type":"Group"},"rel":"self","type":"application/activity'
    b'+json"},{"rel":"https://w3id.org/fep/3b86/Follow","template":"{object}/subscribe"}],"subject":"acct:clearnet@t'
    b'est.piefed.local"}\n')

NEWS_ACTOR = (b'{"@context":["https://www.w3.org/ns/activitystreams","https://w3id.org/security/v1"],"attributedTo":"https://t'
    b'est.piefed.local/f/news/moderators","childFeeds":[],"endpoints":{"sharedInbox":"https://test.piefed.local/inbo'
    b'x"},"followers":"https://test.piefed.local/f/news/followers","following":"https://test.piefed.local/f/news/fol'
    b'lowing","id":"https://test.piefed.local/f/news","inbox":"https://test.piefed.local/f/news/inbox","moderators":'
    b'"https://test.piefed.local/f/news/moderators","name":"news","outbox":"https://test.piefed.local/f/news/outbox"'
    b',"preferredUsername":"news","publicKey":{"id":"https://test.piefed.local/f/news#main-key","owner":"https://tes'
    b't.piefed.local/f/news","publicKeyPem":"NEWS-PUBLIC-KEY"},"published":"2026-01-02T03:04:05+00:00","sensitive":f'
    b'alse,"type":"Feed","updated":"2026-02-03T04:05:06+00:00","url":"https://test.piefed.local/f/news"}\n')
NEWS_WEBFINGER = (b'{"aliases":["https://test.piefed.local/f/news"],"links":[{"href":"https://test.piefed.local/f/news","rel":"htt'
    b'p://webfinger.net/rel/profile-page","type":"text/html"},{"href":"https://test.piefed.local/f/news","properties'
    b'":{"https://www.w3.org/ns/activitystreams#type":"Feed"},"rel":"self","type":"application/activity+json"}],"sub'
    b'ject":"acct:news@test.piefed.local"}\n')
NEWS_MODERATORS = (b'{"@context":["https://www.w3.org/ns/activitystreams","https://w3id.org/security/v1"],"id":"https://test.piefed'
    b'.local/f/news/moderators","orderedItems":["https://test.piefed.local/u/alice"],"totalItems":1,"type":"OrderedC'
    b'ollection"}\n')


def test_default_domain_actor_and_webfinger_are_byte_identical(app, local_only_invisible_world):
    """A snapshot of the documents taken on the code before this task: an account and a community of the primary domain
    (the primary domain) are served exactly as they were."""
    _snapshot_world(app, local_only_invisible_world)
    server = app.config['SERVER_NAME']
    assert _get(app, '/u/alice').data == ALICE_ACTOR
    assert _webfinger(app, f'acct:alice@{server}').data == ALICE_WEBFINGER
    assert _get(app, '/c/clearnet').data == CLEARNET_ACTOR
    assert _webfinger(app, f'acct:clearnet@{server}').data == CLEARNET_WEBFINGER
    assert _get(app, '/f/news').data == NEWS_ACTOR
    assert _webfinger(app, f'acct:~news@{server}').data == NEWS_WEBFINGER
    assert _get(app, '/f/news/moderators').data == NEWS_MODERATORS
