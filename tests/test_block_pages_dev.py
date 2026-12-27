"""The `block_pages_dev` setting: links to *.pages.dev sites are refused until an admin turns the rule off. Tested for
posts received, edited on another server, made here and edited here.
"""
import pytest

from app import cache, db
from app.activitypub.util import create_post, update_post_from_activity
from app.constants import POST_TYPE_LINK, SRC_API
from app.models import ActivityPubLog, Post
from app.shared.post import edit_post, make_post
from app.utils import domain_refused, set_setting
from tests.factories import bearer, make_domain, make_user
from tests.test_inbox_dispatch_announce import _seed_announcing_community
from tests.test_shared_post_edit import _api_input as edit_input, _seed as seed_edit
from tests.test_shared_post_make import _api_input as make_input, seed_make_context

URL = 'https://pet.pages.dev/'


@pytest.fixture(autouse=True)
def no_memoized_answers():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def no_link_preview(monkeypatch):
    """Stop the code that makes and edits posts from fetching the linked page."""
    monkeypatch.setattr('app.shared.new_content.opengraph_parse', lambda url: None)
    monkeypatch.setattr('app.shared.post.opengraph_parse', lambda url: None)
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: 'text/html')


@pytest.mark.parametrize('name, banned, setting, refused', [
    ('pet.pages.dev', False, None, True),  # on by default
    ('pet.pages.dev', False, True, True),
    ('pet.pages.dev', False, False, False),
    ('pet.pages.dev', True, False, True),  # a ban holds whatever the setting says
    ('notpages.dev', False, True, False),
    ('ordinary.example', False, True, False),
    ('ordinary.example', True, False, True),
])
def test_which_domains_are_refused(db_session, name, banned, setting, refused):
    domain = make_domain(name)
    domain.banned = banned
    db.session.commit()
    if setting is not None:
        set_setting('block_pages_dev', setting)

    assert domain_refused(domain) is refused


def _received(app, monkeypatch):
    """Receive a post from another server that links to URL."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    author = make_user(instance, 'alice')
    note = {'id': 'https://peer.example/post/7', 'type': 'Page', 'name': 'Pet the Cat',
            'attributedTo': author.ap_profile_id, 'to': ['https://www.w3.org/ns/activitystreams#Public'],
            'attachment': [{'type': 'Link', 'href': URL}]}
    return create_post(True, community, {'id': 'https://peer.example/activities/create/7', 'type': 'Create',
                                         'actor': author.ap_profile_id, 'to': note['to'], 'object': note}, author)


def test_a_received_post_is_refused_by_default(app, db_session, monkeypatch):
    assert _received(app, monkeypatch) is None
    assert ActivityPubLog.query.one().exception_message == 'pet.pages.dev is blocked by admin'


def test_a_received_post_is_stored_once_the_rule_is_off(app, db_session, monkeypatch):
    set_setting('block_pages_dev', False)

    assert _received(app, monkeypatch).url == URL


def test_a_post_can_be_made_here_once_the_rule_is_off(db_session):
    s = seed_make_context()
    set_setting('block_pages_dev', False)

    make_post(make_input(url=URL), s.community, POST_TYPE_LINK, SRC_API, auth=bearer(s.author))

    assert Post.query.one().url == URL


def test_a_post_can_be_edited_here_once_the_rule_is_off(db_session):
    s = seed_edit(domain_name='pet.pages.dev')
    set_setting('block_pages_dev', False)

    edit_post(edit_input(url=URL), s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

    assert s.post.url == URL


@pytest.mark.parametrize('setting, stored', [(True, 'https://ordinary.example/'), (False, URL)])
def test_another_servers_edit_is_held_to_the_rule(app, db_session, monkeypatch, setting, stored):
    monkeypatch.setattr('app.activitypub.util.opengraph_parse', lambda url: None)
    set_setting('block_pages_dev', False)
    post = _received(app, monkeypatch)
    post.url = 'https://ordinary.example/'
    db.session.commit()
    set_setting('block_pages_dev', setting)

    update_post_from_activity(post, {'type': 'Update', 'object': {
        'id': post.ap_id, 'type': 'Page', 'name': 'Pet the Cat', 'attachment': [{'type': 'Link', 'href': URL}]}})

    assert post.url == stored
