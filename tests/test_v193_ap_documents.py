"""v1.9.3's ActivityPub documents in app/activitypub/routes.py: a blocklist's are served on the primary domain only, a
local-only comment's URL is never given out, and the profile of an account barred from posting has no bio.
"""
import pytest

from app import db
from app.activitypub.actor_lookup import find_actor_by_url
from app.constants import SRC_API
from app.models import User
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user
from tests.test_per_domain_object_ids import FIRST_BASE, SHOP_BASE

pytestmark = pytest.mark.usefixtures('site')

AP = {'Accept': 'application/activity+json'}


@pytest.mark.parametrize('suffix', ['', '/outbox', '/following', '/followers', '/moderators'])
def test_a_blocklists_documents_are_served_on_the_primary_domain_alone(app, sites, monkeypatch, suffix):
    import app.shared.blocklist as shared_blocklist
    monkeypatch.setattr(shared_blocklist, 'authorise_api_user',
                        lambda auth, return_type=None: sites.sam if return_type == 'model' else sites.sam.id)
    shared_blocklist.make_blocklist({'url': 'samlist', 'title': 'Sam'}, SRC_API, 'token')
    client = app.test_client()
    assert client.get(f'/b/samlist{suffix}', headers=AP, base_url=FIRST_BASE).status_code == 200
    assert client.get(f'/b/samlist{suffix}', headers=AP, base_url=SHOP_BASE).status_code == 404
    assert 'https://www.w3.org/ns/activitystreams' in \
        client.get(f'/b/samlist{suffix}', headers=AP, base_url=FIRST_BASE).json['@context']


@pytest.fixture
def local_world(app):
    """The local instance and a member who is not user 1, whose id is special."""
    local = make_instance('test.piefed.local', software='piefed')
    make_user(local, 'burnseat', local=True)
    author = make_user(local, 'author', local=True)
    return local, author


def test_a_local_only_comments_url_is_not_given_out(app, local_world):
    local, author = local_world
    community = make_community('here')
    post = make_post(community, author, ap_id=None)
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://peer.example/comment/{reply.id}'  # even one that would only redirect
    reply.local_only = True
    db.session.commit()
    client = app.test_client()
    assert client.get(f'/comment/{reply.id}', headers=AP).status_code == 404
    reply.local_only = False
    db.session.commit()
    response = client.get(f'/comment/{reply.id}', headers=AP)
    assert response.status_code == 301 and response.headers['Location'] == reply.ap_id   # the control


def test_the_profile_of_an_account_barred_from_posting_has_no_bio(app, local_world):
    local, author = local_world
    author.about, author.about_html = 'buy my stuff', '<p>buy my stuff</p>'
    db.session.commit()
    client = app.test_client()
    shown = client.get('/u/author', headers=AP).json
    assert shown['summary'] == '<p>buy my stuff</p>'
    assert shown['source'] == {'content': 'buy my stuff', 'mediaType': 'text/markdown'}
    author.ban_posts = True
    db.session.commit()
    barred = client.get('/u/author', headers=AP).json
    assert 'summary' not in barred and 'source' not in barred


def test_an_unknown_remote_blocklist_url_is_found_nowhere(app, local_world):
    with app.test_request_context():
        assert find_actor_by_url('https://peer.example/b/unknown') is None
    assert db.session.query(User).count() == 2
