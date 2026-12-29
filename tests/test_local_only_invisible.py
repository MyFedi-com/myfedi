"""Local-only accounts, communities and content do not exist to other servers. Their ActivityPub documents, collections
and WebFinger are 404, and the NodeInfo counts leave them out. A local-only account cannot be made a moderator of a
federating community.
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
        assert _get(app, path).status_code == 404, path  # named from the primary domain
    assert _webfinger(app, 'acct:onionite@abc.onion').status_code == 404
    assert _webfinger(app, f"acct:onionite@{app.config['SERVER_NAME']}").status_code == 404
    assert _get(app, '/u/alice').status_code == 200
    assert _webfinger(app, f"acct:alice@{app.config['SERVER_NAME']}").status_code == 200


def test_a_local_only_community_is_404_too(app, local_only_invisible_world):
    for path in ('/c/hidden', '/c/hidden/outbox', '/c/hidden/featured', '/c/hidden/moderators',
                 '/c/hidden/followers', '/c/hidden/following'):
        assert _get(app, path).status_code == 404, path
        assert _get(app, path, host='abc.onion').status_code == 404, path
    for path in ('/c/hidden@abc.onion', '/c/hidden@abc.onion/outbox', '/c/hidden@abc.onion/followers'):
        assert _get(app, path).status_code == 404, path  # named from the primary domain
    assert _webfinger(app, 'acct:hidden@abc.onion').status_code == 404
    assert _get(app, '/c/clearnet').status_code == 200


def test_a_local_only_post_and_comment_are_404_as_activitypub(app, local_only_invisible_world):
    federated = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice, local_only=True)
    in_hidden = _post(app, local_only_invisible_world.hidden, local_only_invisible_world.alice, local_only=True)
    in_hidden.ap_id = f'http://abc.onion/post/{in_hidden.id}'  # its own host, but still not a 301 to there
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
    """`federated_like` is set even when the vote was never sent."""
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
                        CommunityMember(user_id=local_only_invisible_world.onionite.id, community_id=local_only_invisible_world.clearnet.id,
                                        is_moderator=True),
                        CommunityMember(user_id=local_only_invisible_world.onionite.id, community_id=local_only_invisible_world.hidden.id)])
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
    assert _get(app, '/u/alice/following').json['totalItems'] == 1  # clearnet only


def test_a_local_only_account_cannot_be_made_moderator_of_a_federating_community(app, local_only_invisible_world, monkeypatch):
    monkeypatch.setattr('app.shared.community.authorise_api_user', lambda *a, **k: local_only_invisible_world.alice)
    # Its own app context, because flask_login loads an anonymous user into `g` here. That user must not still be there
    # when the test client makes its request below.
    # 
    # On the onion, because elsewhere the onion's account answers as an id nobody holds.
    with app.app_context(), app.test_request_context():
        g.storefront = domain_for_host(ONION)
        with pytest.raises(Exception, match='local_only_moderator'):
            shared_community.add_mod_to_community(local_only_invisible_world.clearnet.id, local_only_invisible_world.onionite.id, SRC_API, auth='token')
        shared_community.add_mod_to_community(local_only_invisible_world.hidden.id, local_only_invisible_world.onionite.id, SRC_API, auth='token')
        shared_community.add_mod_to_community(local_only_invisible_world.clearnet.id, local_only_invisible_world.bob.id, SRC_API, auth='token')
    assert not CommunityMember.query.filter_by(community_id=local_only_invisible_world.clearnet.id, user_id=local_only_invisible_world.onionite.id).count()
    assert CommunityMember.query.filter_by(community_id=local_only_invisible_world.hidden.id, user_id=local_only_invisible_world.onionite.id,
                                           is_moderator=True).count() == 1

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
    """bob has no site_domain_id, so he belongs to the primary domain and its `federates` decides. The app does not let
    that be turned off, so it is set in the database.
    """
    db.session.execute(update(SiteDomain).where(SiteDomain.id == local_only_invisible_world.default.id).values(federates=False))
    db.session.commit()
    clear_domain_cache()
    assert local_only_invisible_world.bob.site_domain_id is None
    server = app.config['SERVER_NAME']
    assert _webfinger(app, f'acct:bob@{server}').status_code == 404
    assert _webfinger(app, f'acct:clearnet@{server}').status_code == 404
    # A domain that federates with no one does not describe its server to one.
    assert _get(app, '/nodeinfo/2.0').status_code == 404
    assert _get(app, '/api/v3/site').status_code == 404
    assert _get(app, '/api/v1/instance/domain_blocks').status_code == 404
    assert _get(app, '/api/v3/federated_instances').status_code == 404


def test_when_every_domain_federates_nothing_is_left_out(app, local_only_invisible_world):
    """With every domain federating, the onion's account counts and resolves as any other."""
    db.session.execute(update(SiteDomain).where(SiteDomain.id == local_only_invisible_world.onion.id).values(federates=True))
    db.session.commit()
    clear_domain_cache()
    assert _webfinger(app, 'acct:onionite@abc.onion').status_code == 404  # the onion's to answer
    assert _webfinger(app, f"acct:~nofeed@{app.config['SERVER_NAME']}").status_code == 404  # the feed lookup runs
    assert _get(app, '/nodeinfo/2.0').json['usage']['users']['total'] == 3
    assert _get(app, '/api/v3/site').json['site_view']['counts']['communities'] == 2


def test_federated_objects_pass_the_new_checks(app, local_only_invisible_world):
    """The other side of the checks: an ordinary comment, a federating community's following and a feed with no local
    owner are served.
    """
    post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    reply = _reply(app, post, local_only_invisible_world.alice)
    assert _get(app, f'/comment/{reply.id}').status_code == 200
    assert _get(app, f'/comment/{reply.id}/likes').status_code == 200
    assert _get(app, '/c/clearnet/following').status_code == 200
    make_local_feed('orphan', public=True)   # user_id None
    assert _get(app, '/f/orphan').status_code == 200


def test_a_non_owner_still_gets_401_adding_a_moderator(app, local_only_invisible_world):
    # On the onion, because elsewhere the onion's account answers as an id nobody holds.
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
    """The 404 above is for ActivityPub requests; a browser follows the rule for people."""
    # the post page renders form.csrf_token(), which does not exist while CSRF is off
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    monkeypatch.setitem(app.config, 'ONION_PROXY_IP', PROXY)
    post = _post(app, local_only_invisible_world.hidden, local_only_invisible_world.onionite, local_only=True)
    client = app.test_client()
    login(client, local_only_invisible_world.alice)
    for path in ('/u/onionite@abc.onion', '/c/hidden@abc.onion', f'/post/{post.id}'):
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


ALICE_ACTOR = (b'{"@context":["https://www.w3.org/ns/activitystreams","https://w3id.org/security/v1",{"Hashtag":"as:H'
               b'ashtag","endorsements":{"@id":"toot:endorsements","@type":"@id"},"featuredTags":{"@id":"toot:feature'
               b'dTags","@type":"@id"},"toot":"http://joinmastodon.org/ns#"},{"CommunityForm":"c2s:CommunityForm","Fe'
               b'ed":"c2s:Feed","Filter":"c2s:Filter","Settings":"c2s:Settings","acceptPrivateMessages":{"@id":"c2s:a'
               b'cceptPrivateMessages"},"accountPages":{"@id":"c2s:accountPages"},"action":{"@id":"c2s:action"},"addr'
               b'essMax":{"@id":"c2s:addressMax"},"aiGeneratedPosts":{"@id":"c2s:aiGeneratedPosts"},"alsoResolveOther'
               b's":{"@id":"c2s:alsoResolveOthers","@type":"xsd:boolean"},"bans":{"@id":"c2s:bans","@type":"@id"},"bl'
               b'ocked":{"@id":"https://purl.archive.org/socialweb/blocked#blocked","@type":"@id"},"blockedCommunitie'
               b's":{"@id":"c2s:blockedCommunities","@type":"@id"},"blockedServers":{"@id":"c2s:blockedServers","@typ'
               b'e":"@id"},"blockedWebsites":{"@id":"c2s:blockedWebsites","@type":"@id"},"bookmarks":{"@id":"c2s:book'
               b'marks","@type":"@id"},"boostable":{"@id":"c2s:boostable","@type":"xsd:boolean"},"boosted":{"@id":"c2'
               b's:boosted","@type":"xsd:boolean"},"botPosts":{"@id":"c2s:botPosts"},"c2s":"https://test.piefed.local'
               b'/ns#","children":{"@id":"c2s:children"},"comments":{"@id":"c2s:comments","@type":"@id"},"communities'
               b'":{"@id":"c2s:communities","@type":"@id"},"communitiesTimeline":{"@id":"c2s:communitiesTimeline","@t'
               b'ype":"@id"},"communityDirectory":{"@id":"c2s:communityDirectory","@type":"@id"},"communityForm":{"@i'
               b'd":"c2s:communityForm","@type":"@id"},"communityKeywordFilter":{"@id":"c2s:communityKeywordFilter"},'
               b'"communitySettings":{"@id":"c2s:communitySettings","@type":"@id"},"contentLanguages":{"@id":"c2s:con'
               b'tentLanguages"},"conversations":{"@id":"c2s:conversations","@type":"@id"},"count":{"@id":"c2s:count"'
               b'},"defaultCommentSort":{"@id":"c2s:defaultCommentSort"},"defaultFilter":{"@id":"c2s:defaultFilter"},'
               b'"defaultSort":{"@id":"c2s:defaultSort"},"descriptionMax":{"@id":"c2s:descriptionMax"},"downvotable":'
               b'{"@id":"c2s:downvotable","@type":"xsd:boolean"},"downvoted":{"@id":"c2s:downvoted","@type":"xsd:bool'
               b'ean"},"emailUnread":{"@id":"c2s:emailUnread"},"emoji":{"@id":"c2s:emoji"},"favourites":{"@id":"c2s:f'
               b'avourites"},"favouritesPage":{"@id":"c2s:favouritesPage"},"federateVotes":{"@id":"c2s:federateVotes"'
               b'},"federatedTimeline":{"@id":"c2s:federatedTimeline","@type":"@id"},"feedDirectory":{"@id":"c2s:feed'
               b'Directory","@type":"@id"},"feeds":{"@id":"c2s:feeds","@type":"@id"},"filtered":{"@id":"c2s:filtered"'
               b'},"filters":{"@id":"c2s:filters","@type":"@id"},"flairMax":{"@id":"c2s:flairMax"},"followedTagsInHom'
               b'e":{"@id":"c2s:followedTagsInHome"},"followingTimeline":{"@id":"c2s:followingTimeline","@type":"@id"'
               b'},"hideLowQuality":{"@id":"c2s:hideLowQuality"},"hideReadPosts":{"@id":"c2s:hideReadPosts"},"highlig'
               b'ht":{"@id":"c2s:highlight","@type":"@id"},"isOwner":{"@id":"c2s:isOwner","@type":"xsd:boolean"},"joi'
               b'ned":{"@id":"c2s:joined","@type":"xsd:boolean"},"joiningProcess":{"@id":"c2s:joiningProcess"},"joini'
               b'ngProcesses":{"@id":"c2s:joiningProcesses"},"keywords":{"@id":"c2s:keywords"},"languages":{"@id":"c2'
               b's:languages"},"latest":{"@id":"c2s:latest"},"localOnly":{"@id":"c2s:localOnly","@type":"xsd:boolean"'
               b'},"localTimeline":{"@id":"c2s:localTimeline","@type":"@id"},"management":{"@id":"c2s:management"},"m'
               b'ayCreate":{"@id":"c2s:mayCreate","@type":"xsd:boolean"},"message":{"@id":"c2s:message","@type":"@id"'
               b'},"microblogPrivacy":{"@id":"c2s:microblogPrivacy"},"moderation":{"@id":"c2s:moderation"},"moderator'
               b'List":{"@id":"c2s:moderatorList","@type":"@id"},"muted":{"@id":"c2s:muted","@type":"@id"},"nameMax":'
               b'{"@id":"c2s:nameMax"},"newModsWanted":{"@id":"c2s:newModsWanted","@type":"xsd:boolean"},"newsletter"'
               b':{"@id":"c2s:newsletter"},"notice":{"@id":"c2s:notice"},"notification":{"@id":"c2s:notification","@t'
               b'ype":"@id"},"notificationKind":{"@id":"c2s:notificationKind"},"notifications":{"@id":"c2s:notificati'
               b'ons","@type":"@id"},"nsfl":{"@id":"c2s:nsfl","@type":"xsd:boolean"},"nsflAllowed":{"@id":"c2s:nsflAl'
               b'lowed","@type":"xsd:boolean"},"nsflPosts":{"@id":"c2s:nsflPosts"},"nsfwAllowed":{"@id":"c2s:nsfwAllo'
               b'wed","@type":"xsd:boolean"},"nsfwPosts":{"@id":"c2s:nsfwPosts"},"owned":{"@id":"c2s:owned","@type":"'
               b'xsd:boolean"},"owners":{"@id":"c2s:owners","@type":"@id"},"participants":{"@id":"c2s:participants"},'
               b'"person":{"@id":"c2s:person","@type":"@id"},"places":{"@id":"c2s:places"},"popular":{"@id":"c2s:popu'
               b'lar"},"postingRestrictedToMods":{"@id":"https://join-lemmy.org/ns#postingRestrictedToMods","@type":"'
               b'xsd:boolean"},"postingWarning":{"@id":"c2s:postingWarning"},"postingWarningMax":{"@id":"c2s:postingW'
               b'arningMax"},"posts":{"@id":"c2s:posts","@type":"@id"},"private":{"@id":"c2s:private","@type":"xsd:bo'
               b'olean"},"profileComments":{"@id":"c2s:profileComments"},"profileCommunityPosts":{"@id":"c2s:profileC'
               b'ommunityPosts"},"profileFollowers":{"@id":"c2s:profileFollowers"},"profileInSearch":{"@id":"c2s:prof'
               b'ileInSearch"},"public":{"@id":"c2s:public","@type":"xsd:boolean"},"publicize":{"@id":"c2s:publicize"'
               b',"@type":"xsd:boolean"},"publicizeDefault":{"@id":"c2s:publicizeDefault","@type":"xsd:boolean"},"que'
               b'stionAnswer":{"@id":"c2s:questionAnswer","@type":"xsd:boolean"},"reactable":{"@id":"c2s:reactable"},'
               b'"reacted":{"@id":"c2s:reacted"},"reactionEmoji":{"@id":"c2s:reactionEmoji","@type":"@id"},"reactions'
               b'":{"@id":"c2s:reactions"},"removeComments":{"@id":"c2s:removeComments","@type":"xsd:boolean"},"remov'
               b'ePosts":{"@id":"c2s:removePosts","@type":"xsd:boolean"},"replyCollapseThreshold":{"@id":"c2s:replyCo'
               b'llapseThreshold"},"replyHideThreshold":{"@id":"c2s:replyHideThreshold"},"reportKind":{"@id":"c2s:rep'
               b'ortKind"},"reports":{"@id":"c2s:reports","@type":"@id"},"reposterPosts":{"@id":"c2s:reposterPosts"},'
               b'"request":{"@id":"c2s:request","@type":"xsd:boolean"},"results":{"@id":"c2s:results"},"reviewQueue":'
               b'{"@id":"c2s:reviewQueue","@type":"@id"},"saved":{"@id":"c2s:saved","@type":"xsd:boolean"},"search":{'
               b'"@id":"c2s:search","@type":"@id"},"searchable":{"@id":"c2s:searchable"},"settings":{"@id":"c2s:setti'
               b'ngs","@type":"@id"},"showJoinedCommunities":{"@id":"c2s:showJoinedCommunities"},"sorts":{"@id":"c2s:'
               b'sorts"},"subscribed":{"@id":"c2s:subscribed","@type":"xsd:boolean"},"tagPosts":{"@id":"c2s:tagPosts"'
               b',"@type":"@id"},"textForModeratorsOnly":{"@id":"c2s:textForModeratorsOnly","@type":"xsd:boolean"},"t'
               b'opics":{"@id":"c2s:topics","@type":"@id"},"tubeLocal":{"@id":"c2s:tubeLocal","@type":"@id"},"tubeRec'
               b'ent":{"@id":"c2s:tubeRecent","@type":"@id"},"tubeSubscriptions":{"@id":"c2s:tubeSubscriptions","@typ'
               b'e":"@id"},"tubeTrending":{"@id":"c2s:tubeTrending","@type":"@id"},"unread":{"@id":"c2s:unread","@typ'
               b'e":"xsd:boolean"},"votable":{"@id":"c2s:votable","@type":"xsd:boolean"},"voted":{"@id":"c2s:voted"}}'
               b'],"acceptPrivateMessages":3,"attributionDomains":["test.piefed.local"],"blocked":"https://test.piefe'
               b'd.local/u/alice/blocked","blockedCommunities":"https://test.piefed.local/u/alice/blocked/communities'
               b'","blockedServers":"https://test.piefed.local/u/alice/blocked/servers","blockedWebsites":"https://te'
               b'st.piefed.local/u/alice/blocked/websites","bookmarks":"https://test.piefed.local/u/alice/bookmarks",'
               b'"communities":"https://test.piefed.local/u/alice/communities","communitiesTimeline":"https://test.pi'
               b'efed.local/u/alice/timelines/communities","communityDirectory":"https://test.piefed.local/u/alice/co'
               b'mmunities/all","communityForm":"https://test.piefed.local/u/alice/communities/form","conversations":'
               b'"https://test.piefed.local/u/alice/conversations","discoverable":true,"endorsements":"https://test.p'
               b'iefed.local/u/alice/endorsements","endpoints":{"oauthAuthorizationEndpoint":"https://test.piefed.loc'
               b'al/oauth/authorize","oauthTokenEndpoint":"https://test.piefed.local/oauth/token","proxyUrl":"https:/'
               b'/test.piefed.local/u/alice/proxy","sharedInbox":"https://test.piefed.local/inbox","uploadMedia":"htt'
               b'ps://test.piefed.local/u/alice/media"},"featured":"https://test.piefed.local/u/alice/featured","feat'
               b'uredTags":"https://test.piefed.local/u/alice/featured_tags","federatedTimeline":"https://test.piefed'
               b'.local/u/alice/timelines/federated","feedDirectory":"https://test.piefed.local/u/alice/feeds/all","f'
               b'eeds":"https://test.piefed.local/u/alice/feeds/own","filters":"https://test.piefed.local/u/alice/fil'
               b'ters","followers":"https://test.piefed.local/u/alice/followers","following":"https://test.piefed.loc'
               b'al/u/alice/following","followingTimeline":"https://test.piefed.local/u/alice/timelines/following","i'
               b'd":"https://test.piefed.local/u/alice","inbox":"https://test.piefed.local/u/alice/inbox","indexable"'
               b':true,"liked":"https://test.piefed.local/u/alice/liked","localTimeline":"https://test.piefed.local/u'
               b'/alice/timelines/local","manuallyApprovesFollowers":false,"muted":"https://test.piefed.local/u/alice'
               b'/muted","name":"Alice","notifications":"https://test.piefed.local/u/alice/notifications","outbox":"h'
               b'ttps://test.piefed.local/u/alice/outbox","person":"https://test.piefed.local/u/alice/person","prefer'
               b'redUsername":"alice","publicKey":{"id":"https://test.piefed.local/u/alice#main-key","owner":"https:/'
               b'/test.piefed.local/u/alice","publicKeyPem":"ALICE-PUBLIC-KEY"},"published":"2026-01-02T03:04:05+00:0'
               b'0","reactionEmoji":"https://test.piefed.local/u/alice/emoji","reposter":false,"reviewQueue":"https:/'
               b'/test.piefed.local/u/alice/review","search":"https://test.piefed.local/u/alice/search","settings":"h'
               b'ttps://test.piefed.local/u/alice/settings","streams":["https://test.piefed.local/u/alice/notificatio'
               b'ns","https://test.piefed.local/u/alice/communities","https://test.piefed.local/u/alice/communities/a'
               b'll","https://test.piefed.local/u/alice/conversations","https://test.piefed.local/u/alice/feeds/own",'
               b'"https://test.piefed.local/u/alice/feeds/all","https://test.piefed.local/u/alice/topics"],"tagPosts"'
               b':"https://test.piefed.local/u/alice/tag","topics":"https://test.piefed.local/u/alice/topics","tubeLo'
               b'cal":"https://test.piefed.local/u/alice/tube/local","tubeRecent":"https://test.piefed.local/u/alice/'
               b'tube/recent","tubeSubscriptions":"https://test.piefed.local/u/alice/tube/subscriptions","tubeTrendin'
               b'g":"https://test.piefed.local/u/alice/tube/trending","type":"Person"}\n')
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
    b':"Group","updated":"2026-02-03T04:05:06+00:00","url":"https://test.piefed.local/c/clearnet"}\n')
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
    """A snapshot: hiding local-only actors must not change what a federating domain serves."""
    _snapshot_world(app, local_only_invisible_world)
    server = app.config['SERVER_NAME']
    assert _get(app, '/u/alice').data == ALICE_ACTOR
    assert _webfinger(app, f'acct:alice@{server}').data == ALICE_WEBFINGER
    assert _get(app, '/c/clearnet').data == CLEARNET_ACTOR
    assert _webfinger(app, f'acct:clearnet@{server}').data == CLEARNET_WEBFINGER
    assert _get(app, '/f/news').data == NEWS_ACTOR
    assert _webfinger(app, f'acct:~news@{server}').data == NEWS_WEBFINGER
    assert _get(app, '/f/news/moderators').data == NEWS_MODERATORS
