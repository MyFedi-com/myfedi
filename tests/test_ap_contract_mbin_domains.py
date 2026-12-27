"""What each hosted domain serves, Mbin 1.11.2 can read: the golden world on the primary domain and a sister, as
tests/test_ap_contract_lemmy_domains.py checks it for Lemmy. The post and the comment are the sister's only.

Mbin reads an `icon` or `image` only as an image object or a list of them, a `url` only as a string or a list, and the
flags (`discoverable`, `indexable`, `manuallyApprovesFollowers`, `sensitive`) only as booleans.
"""
import pytest

from app import db
from app.models import Community, User
from tests.ap_peer_contract import check, contract
from tests.factories import make_post, make_post_reply
from tests.mbin_inbox import created, mbin_reads
from tests.test_ap_contract_lemmy_domains import _served
from tests.test_c3_golden_documents import SHOP
from tests.two_domains import FIRST

pytestmark = pytest.mark.usefixtures('golden_site', 'shop_rows')


@pytest.mark.parametrize('host', [FIRST, SHOP])
@pytest.mark.parametrize('path, kind', [('/u/goldie', 'Person'), ('/c/goldart', 'Group'), ('/actor', 'Person'),
                                        ('/.well-known/webfinger?resource=acct:goldie@{host}', 'Webfinger')])
def test_mbin_reads_each_domains_documents(app, host, path, kind):
    document = _served(app, path, host)
    assert mbin_reads(document, kind) == [], f'{path} on {host}'
    if path in ('/u/goldie', '/c/goldart'):
        assert document.get('icon'), 'the golden world has an avatar: the image rules are exercised'


@pytest.mark.parametrize('host', [FIRST, SHOP])
def test_mbin_reads_each_domains_moderators(app, host):
    group = _served(app, '/c/goldart', host)
    moderators = _served(app, group['attributedTo'].removeprefix(f'https://{host}'), host)
    assert check(moderators, 'Collection', contract('mbin')) == ([], [])
    assert all(isinstance(item, str) for item in moderators.get('orderedItems', moderators.get('items')) or [None])


@pytest.mark.parametrize('path', ['/post/{post}', '/comment/{reply}'])
def test_mbin_reads_a_sister_domains_post_and_comment(app, path):
    goldie = User.query.filter_by(user_name='goldie', site_domain_id=Community.query.filter_by(
        ap_domain=SHOP).first().site_domain_id).one()
    community = Community.query.filter_by(ap_domain=SHOP).one()
    post = make_post(community, goldie, None, title='a shop post')
    post.ap_id = f'https://{SHOP}/post/{post.id}'
    reply = make_post_reply(post, goldie)
    reply.ap_id = f'https://{SHOP}/comment/{reply.id}'
    db.session.commit()
    document = _served(app, path.format(post=post.id, reply=reply.id), SHOP)
    refusals, losses = check(document, 'CreatedObject', contract('mbin'))
    assert refusals + losses + created(document, '$', None) == []
