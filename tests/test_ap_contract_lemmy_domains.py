"""What each hosted domain serves parses as the type Lemmy reads it into, on the primary domain and on a sister
(shop.example) whose documents carry their own ids, names and keys. Two do not, a feed and NodeInfo 2.1.

Covers the actors, the collections and the discovery documents (WebFinger, NodeInfo). The world is the golden
one of tests/test_c3_golden_documents.py, with a post and a comment on the sister.
"""
import pytest

from app import db
from app.models import Community, Post, PostReply, User
from tests.ap_peer_contract import check, contract
from tests.factories import make_post, make_post_reply
from tests.test_c3_golden_documents import AP, SHOP
from tests.two_domains import FIRST

pytestmark = pytest.mark.usefixtures('golden_site', 'shop_rows')

ACTORS = {'/u/goldie': 'Person', '/c/goldart': 'Group', '/c/goldart/outbox': 'GroupOutbox',
          '/c/goldart/followers': 'GroupFollowers', '/c/goldart/moderators': 'GroupModerators',
          '/c/goldart/featured': 'GroupFeatured', '/actor': 'Instance', '/': 'Instance'}
DISCOVERY = {'/.well-known/webfinger?resource=acct:goldie@{host}': 'Webfinger',
             '/.well-known/webfinger?resource=acct:goldart@{host}': 'Webfinger',
             '/.well-known/webfinger?resource=acct:{host}@{host}': 'Webfinger',
             '/.well-known/nodeinfo': 'NodeInfoWellKnown'}


def _served(app, path, host):
    """GET `path` from `host` as a peer, and return its JSON."""
    headers = AP if not path.startswith(('/.well-known/', '/nodeinfo/')) else {}
    response = app.test_client().get(path.format(host=host), headers=headers, base_url=f'https://{host}')
    assert response.status_code == 200, (host, path, response.status_code)
    return response.get_json()


def _readable(document, kind, what):
    """Assert that Lemmy parses `document` as `kind` and drops none of its fields."""
    refusals, losses = check(document, kind, contract('lemmy'))
    assert not refusals, f'Lemmy 0.19 refuses {what} as a {kind}: {refusals}'
    assert not losses, f'Lemmy 0.19 drops these fields of {what}: {losses}'


@pytest.mark.parametrize('host', [FIRST, SHOP])
@pytest.mark.parametrize('path, kind', {**ACTORS, **DISCOVERY}.items())
def test_lemmy_reads_each_domains_documents(app, host, path, kind):
    _readable(_served(app, path, host), kind, f'{path} on {host}')


@pytest.mark.parametrize('host', [FIRST, SHOP])
def test_lemmy_reads_the_nodeinfo_it_follows(app, host):
    """Lemmy (src/scheduled_tasks.rs) follows the first link whose rel starts with
    `http://nodeinfo.diaspora.software/ns/schema/2.` and reads the server's software and version there. Ours
    lists 2.0 first, so 2.0 is the one that must parse.
    """
    links = _served(app, '/.well-known/nodeinfo', host)['links']
    followed = next(link['href'] for link in links
                    if link['rel'].startswith('http://nodeinfo.diaspora.software/ns/schema/2.'))
    assert followed == f'https://{host}/nodeinfo/2.0'
    _readable(_served(app, followed.removeprefix(f'https://{host}'), host), 'NodeInfo', followed)


def test_nodeinfo_2_1_is_one_lemmy_could_not_read(app):
    """A known limit, kept: `metadata.capabilities` is an array, and Lemmy reads `metadata` as text to text. It
    does no harm while 2.0 is listed first (above).
    """
    refusals, _losses = check(_served(app, '/nodeinfo/2.1', FIRST), 'NodeInfo', contract('lemmy'))
    assert refusals == ['$.metadata.capabilities: not a string: ["fep-1b12", "fep-1a11", "fep-7888", "fep-c0e0", '
                        '"fep-5feb"]']


def test_lemmy_cannot_read_a_feed_and_says_only_that_it_is_no_actor_it_knows(app):
    """`Feed` is PieFed's own kind of actor. Lemmy meets one only when its search resolves the address, and the
    type must be the only thing it refuses.
    """
    refusals, _losses = check(_served(app, '/f/goldfeed', FIRST), 'PersonOrGroup', contract('lemmy'))
    assert refusals == ['$: matches no variant of PersonOrGroup; closest, Person: $.type: "Feed" is not one of '
                        "['Person', 'Service', 'Organization'] (UserTypes)"]
    feed_as_group = dict(_served(app, '/f/goldfeed', FIRST), type='Group')
    assert check(feed_as_group, 'Group', contract('lemmy')) == ([], [])


def test_the_webfinger_links_lemmy_follows_lead_to_documents_it_reads(app):
    """Lemmy takes the `self` link of type application/activity+json and fetches it as the actor it searched for."""
    for host in (FIRST, SHOP):
        links = _served(app, '/.well-known/webfinger?resource=acct:goldart@{host}', host)['links']
        actor = [link['href'] for link in links if link.get('rel') == 'self'
                 and link.get('type') == 'application/activity+json']
        assert actor == [f'https://{host}/c/goldart']


@pytest.mark.parametrize('path, kind', [('/post/{post}', 'Page'), ('/comment/{reply}', 'Note')])
def test_lemmy_reads_a_sister_domains_post_and_comment(app, path, kind):
    goldie = User.query.filter_by(user_name='goldie', site_domain_id=Community.query.filter_by(
        ap_domain=SHOP).first().site_domain_id).one()
    community = Community.query.filter_by(ap_domain=SHOP).one()
    post = make_post(community, goldie, None, title='a shop post')
    post.ap_id = f'https://{SHOP}/post/{post.id}'
    reply = make_post_reply(post, goldie)
    reply.ap_id = f'https://{SHOP}/comment/{reply.id}'
    db.session.commit()
    document = _served(app, path.format(post=post.id, reply=reply.id), SHOP)
    assert document['id'].startswith(f'https://{SHOP}/')
    _readable(document, kind, f'{path} on {SHOP}')
    assert db.session.get(Post, post.id) and db.session.get(PostReply, reply.id)
