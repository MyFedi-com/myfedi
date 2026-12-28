"""A community's moderation tools other than banning: wiki, flair and reports. A route that takes a community and a
resource id from the URL must check that the resource belongs to that community; otherwise a moderator of one
community could change another's. A banned account cannot add, edit or revert a wiki page, edit or delete a flair,
act on a report or report a community.

The `render_template` patches keep the tests off the templates.
"""
import re
from datetime import timedelta
from unittest.mock import patch

import pytest

from app import db
from app.models import (CommunityFlair, CommunityWikiPage,
                        CommunityWikiPageRevision, Report, User, utcnow)
from tests.factories import (ban_user_from_community, make_community, make_community_member,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')

REPORT_STATE_NEW = 0


def instance(domain='test.piefed.local', software='piefed'):
    from app.models import Instance

    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A valid CSRF token for a form post, with its raw value put in the client's session."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def url(app, endpoint, **values):
    from flask import url_for

    with app.test_request_context():
        return url_for(endpoint, **values)


@pytest.fixture
def two_communities(app, db_session):
    """A moderator of `mine`, and a second community `theirs` they have no relationship with. The cross-community tests
    act as that moderator on something owned by `theirs`.
    """
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # user 1 passes every permission check
    moderator = make_user(local, 'modofmine', local=True)
    outsider = make_user(local, 'outsider', local=True)
    mine = make_community('mine')
    theirs = make_community('theirs')
    db.session.commit()
    make_community_member(moderator, mine, is_moderator=True)
    db.session.commit()
    return mine, theirs, moderator, outsider


@pytest.fixture
def mod_client(app, two_communities):
    """A client logged in as the moderator of `mine`, and a CSRF token for it."""
    mine, theirs, moderator, outsider = two_communities
    client = app.test_client()
    login(client, moderator)
    return client, csrf(app, client)


def _flair(community, text='their flair'):
    flair = CommunityFlair(community_id=community.id, flair=text,
                           text_color='#000000', background_color='#ffffff')
    db.session.add(flair)
    db.session.commit()
    return flair


def _wiki_page(community, title='Guide', slug='guide', body='original',
               who_can_edit=0):
    page = CommunityWikiPage(community_id=community.id, title=title, slug=slug,
                             body=body, body_html=f'<p>{body}</p>',
                             who_can_edit=who_can_edit)
    db.session.add(page)
    db.session.commit()
    return page


def _revision(page, community, body='revision body'):
    revision = CommunityWikiPageRevision(wiki_page_id=page.id, user_id=1,
                                         community_id=community.id,
                                         title=page.title, body=body,
                                         body_html=f'<p>{body}</p>')
    db.session.add(revision)
    db.session.commit()
    return revision


def test_a_moderator_cannot_edit_another_communitys_wiki_page(app,
                                                              two_communities,
                                                              mod_client):
    """The page comes from an id and the community from the URL, so `can_edit` must compare them."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(theirs)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_wiki_edit', actor=mine.name,
                        page_id=page.id),
                    data={'title': 'Guide', 'slug': 'guide', 'body': 'HIJACKED',
                          'who_can_edit': '0', 'submit': 'Save',
                          'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'original'


def test_a_moderator_can_still_edit_their_own_communitys_wiki_page(
        app, two_communities, mod_client):
    """The control: a `can_edit` that always refused would pass the test above."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_wiki_edit', actor=mine.name,
                        page_id=page.id),
                    data={'title': 'Guide', 'slug': 'guide', 'body': 'rewritten',
                          'who_can_edit': '0', 'submit': 'Save',
                          'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'rewritten'


def test_can_edit_refuses_a_page_from_another_community_directly(app,
                                                                 two_communities):
    """The method itself, because templates also call it to decide whether to show an edit link."""
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(theirs, who_can_edit=3)  # anyone may edit

    assert page.can_edit(moderator, theirs) is True
    assert page.can_edit(moderator, mine) is False, (
        'can_edit answered for the community it was handed, not the page\'s own')


def test_can_edit_refuses_when_no_community_is_given(app, two_communities):
    """`actor_to_community` returns None for an actor it cannot resolve, and the wiki routes pass that straight in."""
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, who_can_edit=3)

    assert page.can_edit(moderator, None) is False


def _untrusted(name='newcomer'):
    """A new account with no reputation, for which `trustworthy()` is False."""
    from app.models import utcnow

    user = make_user(instance(), name, local=True)
    user.created = utcnow()
    user.reputation = 0
    db.session.commit()
    assert user.trustworthy() is False
    return user


def _trusted(name='established'):
    """An account for which `trustworthy()` is True. `make_user` makes a new account with reputation 0, so the
    reputation has to be set.
    """
    user = make_user(instance(), name, local=True)
    user.reputation = 500
    db.session.commit()
    assert user.trustworthy() is True
    return user


@pytest.mark.parametrize('who_can_edit, untrusted, trusted, member', [
    # Three different people, so each level is told apart from its neighbours by at least one of them.
    (0, False, False, False),   # moderators only
    (1, False, True, False),   # + trustworthy
    (2, False, True, True),   # + members
    (3, True, True, True),   # anyone
])
def test_each_who_can_edit_level(app, two_communities, who_can_edit, untrusted,
                                 trusted, member):
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, who_can_edit=who_can_edit)
    newcomer = _untrusted()
    established = _trusted()
    joiner = make_user(instance(), 'joiner', local=True)
    db.session.commit()
    make_community_member(joiner, mine)
    assert not mine.is_member(established)

    assert page.can_edit(newcomer, mine) is untrusted
    assert page.can_edit(established, mine) is trusted
    assert page.can_edit(joiner, mine) is member


def test_an_anonymous_visitor_can_never_edit(app, two_communities):
    from flask_login import AnonymousUserMixin

    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, who_can_edit=3)

    assert page.can_edit(AnonymousUserMixin(), mine) is False


def test_a_moderator_cannot_delete_another_communitys_flair(app,
                                                            two_communities,
                                                            mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    flair = _flair(theirs)

    with patch('app.community.routes.task_selector'):
        response = client.post(url(app, 'community.community_flair_delete',
                                   community_id=mine.id, flair_id=flair.id),
                               data={'csrf_token': token})

    assert response.status_code == 404
    assert db.session.get(CommunityFlair, flair.id) is not None


def test_a_moderator_cannot_rewrite_another_communitys_flair(app,
                                                             two_communities,
                                                             mod_client):
    """The other community's flair reads as absent, so the route adds a new one to this community and leaves the other
    alone.
    """
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    flair = _flair(theirs)

    with patch('app.community.routes.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.community_flair_edit',
                            community_id=mine.id, flair_id=flair.id),
                        data={'flair': 'HIJACKED', 'text_color': '#000000',
                              'background_color': '#ffffff', 'submit': 'Save',
                              'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(CommunityFlair, flair.id).flair == 'their flair'
    created = CommunityFlair.query.filter_by(community_id=mine.id).all()
    assert [row.flair for row in created] == ['HIJACKED']


def test_a_moderator_can_edit_their_own_communitys_flair(app, two_communities,
                                                         mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    flair = _flair(mine, 'mine')

    with patch('app.community.routes.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.community_flair_edit',
                            community_id=mine.id, flair_id=flair.id),
                        data={'flair': 'renamed', 'text_color': '#111111',
                              'background_color': '#eeeeee', 'submit': 'Save',
                              'csrf_token': token})

    db.session.expire_all()
    updated = db.session.get(CommunityFlair, flair.id)
    assert (updated.flair, updated.text_color) == ('renamed', '#111111')
    assert CommunityFlair.query.count() == 1, 'a duplicate was added'


@pytest.mark.parametrize('field,value', [
    ('text_color', 'red; background: url(https://evil.example/x)'),
    ('background_color', '#ffffff\n'),
    ('text_color', '#12345'),
    ('background_color', 'blue'),
], ids=['css_injection', 'trailing_newline', 'five_digits', 'named_colour'])
def test_a_flair_colour_that_is_not_hex_is_refused(app, two_communities, mod_client, field, value):
    """The colour goes into a style attribute and is federated, so the form must refuse what the API and the inbox
    refuse.
    """
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    flair = _flair(mine, 'mine')
    data = {'flair': 'renamed', 'text_color': '#111111', 'background_color': '#eeeeee', 'submit': 'Save',
            'csrf_token': token}
    data[field] = value

    with patch('app.community.routes.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            response = client.post(url(app, 'community.community_flair_edit',
                                       community_id=mine.id, flair_id=flair.id), data=data)

    assert response.status_code == 200
    db.session.expire_all()
    unchanged = db.session.get(CommunityFlair, flair.id)
    assert (unchanged.flair, unchanged.text_color, unchanged.background_color) == ('mine', '#000000', '#ffffff')


@pytest.mark.parametrize('colours', [('#abc', '#DEF'), ('', '')], ids=['shorthand', 'empty'])
def test_a_hex_or_empty_flair_colour_is_still_accepted(app, two_communities, mod_client, colours):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    flair = _flair(mine, 'mine')

    with patch('app.community.routes.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            response = client.post(url(app, 'community.community_flair_edit',
                                       community_id=mine.id, flair_id=flair.id),
                                   data={'flair': 'renamed', 'text_color': colours[0],
                                         'background_color': colours[1], 'submit': 'Save', 'csrf_token': token})

    assert response.status_code == 302
    db.session.expire_all()
    updated = db.session.get(CommunityFlair, flair.id)
    assert (updated.flair, updated.text_color, updated.background_color) == ('renamed',) + colours


def test_a_moderator_can_delete_their_own_communitys_flair(app,
                                                           two_communities,
                                                           mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    flair = _flair(mine, 'mine')

    with patch('app.community.routes.task_selector') as task:
        response = client.post(url(app, 'community.community_flair_delete',
                                   community_id=mine.id, flair_id=flair.id),
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert db.session.get(CommunityFlair, flair.id) is None
    assert task.call_args.args == ('edit_community',)


def test_adding_a_flair_gives_it_an_ap_id(app, two_communities, mod_client):
    """The `ap_id` is built from the row's id, so it needs a second commit. A flair without one cannot federate."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client

    with patch('app.community.routes.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.community_flair_edit',
                            community_id=mine.id, flair_id=0),
                        data={'flair': 'new one', 'text_color': '#000000',
                              'background_color': '#ffffff', 'submit': 'Save',
                              'csrf_token': token})

    created = CommunityFlair.query.filter_by(community_id=mine.id).one()
    assert created.ap_id.endswith(f'/tag/{created.id}')


def test_an_outsider_cannot_touch_flair(app, two_communities):
    """The route's own authorization, separate from the check on which community owns the flair."""
    mine, theirs, moderator, outsider = two_communities
    flair = _flair(mine, 'mine')
    client = app.test_client()
    login(client, outsider)
    token = csrf(app, client)

    edit = client.post(url(app, 'community.community_flair_edit',
                           community_id=mine.id, flair_id=flair.id),
                       data={'flair': 'x', 'text_color': '#000000',
                             'background_color': '#ffffff', 'submit': 'Save',
                             'csrf_token': token})
    delete = client.post(url(app, 'community.community_flair_delete',
                             community_id=mine.id, flair_id=flair.id),
                         data={'csrf_token': token})

    assert (edit.status_code, delete.status_code) == (401, 401)
    db.session.expire_all()
    assert db.session.get(CommunityFlair, flair.id).flair == 'mine'


def test_a_revision_from_another_page_cannot_be_viewed(app, two_communities,
                                                       mod_client):
    """Without the check, any revision on the instance could be read through any page, even one from a community the
    reader cannot see.
    """
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    _wiki_page(mine, slug='guide')
    other_page = _wiki_page(theirs, slug='theirs-guide')
    other_revision = _revision(other_page, theirs, body='their secret draft')

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.get(url(app, 'community.community_wiki_view_revision',
                                  actor=mine.name, slug='guide',
                                  revision_id=other_revision.id))

    assert response.status_code == 404


def test_a_revision_from_another_page_cannot_be_reverted_into_this_one(
        app, two_communities, mod_client):
    """Reverting copies the revision's body into this page, so another page's revision could pull in content the
    moderator may not read.
    """
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide', body='mine')
    other_page = _wiki_page(theirs, slug='theirs-guide')
    other_revision = _revision(other_page, theirs, body='their secret draft')

    response = client.post(url(app, 'community.community_wiki_revert_revision',
                               actor=mine.name, slug='guide',
                               revision_id=other_revision.id),
                           data={'csrf_token': token})

    assert response.status_code == 404
    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'mine'


def test_a_revision_of_this_page_can_be_viewed_and_reverted(app,
                                                            two_communities,
                                                            mod_client):
    """The control for the two tests above. Reverting also records a new revision, so the history only grows."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide', body='current')
    revision = _revision(page, mine, body='the old text')

    with patch('app.community.routes.render_template', return_value='rendered'):
        viewed = client.get(url(app, 'community.community_wiki_view_revision',
                                actor=mine.name, slug='guide',
                                revision_id=revision.id))
    reverted = client.post(url(app, 'community.community_wiki_revert_revision',
                               actor=mine.name, slug='guide',
                               revision_id=revision.id),
                           data={'csrf_token': token})

    assert viewed.status_code == 200
    assert reverted.status_code == 302
    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'the old text'
    assert CommunityWikiPageRevision.query.filter_by(wiki_page_id=page.id).count() == 2


def test_reverting_by_get_or_without_a_token_is_refused(app, two_communities, mod_client):
    """A link or picture pointing at the revert address must not change the page."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide', body='current')
    revision = _revision(page, mine, body='the old text')
    address = url(app, 'community.community_wiki_revert_revision', actor=mine.name, slug='guide',
                  revision_id=revision.id)

    assert client.get(address).status_code == 405
    assert client.post(address).status_code == 400
    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'current'


def test_the_classic_revert_is_a_form_carrying_the_token_and_asks_first(app, two_communities, mod_client):
    """A form, so it works without JavaScript; only an older revision has one."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide')
    older = _revision(page, mine, body='first')
    older.edited_at = utcnow() - timedelta(days=1)
    db.session.commit()
    newest = _revision(page, mine, body='second')

    html = client.get(url(app, 'community.community_wiki_revisions', actor=mine.name, page_id=page.id)).get_data(as_text=True)

    form = re.search(rf'<form method="post" action="[^"]*/wiki/guide/{older.id}/revert[^"]*".*?</form>', html, re.S)
    assert form is not None
    assert 'name="csrf_token"' in form[0] and 'confirm_first' in form[0]
    assert 'data-confirm="Put Guide back to this revision?"' in form[0]
    assert f'/{newest.id}/revert' not in html
    assert not re.search(r'href="[^"]*/revert', html)


def test_a_missing_page_is_a_404(app, two_communities, mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide')
    revision = _revision(page, mine)

    response = client.get(url(app, 'community.community_wiki_view_revision',
                              actor=mine.name, slug='no-such-slug',
                              revision_id=revision.id))

    assert response.status_code == 404


def test_a_banned_moderator_cannot_add_a_wiki_page(app, two_communities):
    """One test per route: each needs a valid form or a real slug before it does any work, so a generic check over all
    routes would stop early whether or not the ban is enforced.
    """
    mine, theirs, moderator, outsider = two_communities
    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_wiki_add', actor=mine.name),
                    data={'title': 'New', 'slug': 'new', 'body': 'text',
                          'who_can_edit': '0', 'submit': 'Save',
                          'csrf_token': token})

    assert CommunityWikiPage.query.count() == 0


def test_a_banned_moderator_cannot_edit_a_wiki_page(app, two_communities):
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, body='original')
    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_wiki_edit', actor=mine.name,
                        page_id=page.id),
                    data={'title': 'Guide', 'slug': 'guide', 'body': 'changed',
                          'who_can_edit': '0', 'submit': 'Save',
                          'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'original'


def test_a_banned_moderator_cannot_delete_a_wiki_page(app, two_communities):
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine)
    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_wiki_delete', actor=mine.name, page_id=page.id),
                           data={'csrf_token': token})

    assert (response.status_code, response.headers['Location']) == (302, url(app, 'main.index'))
    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id) is not None


@pytest.mark.parametrize('banned', [False, True])
@pytest.mark.parametrize('who_can_edit', [2, 3])
def test_someone_banned_from_the_community_changes_none_of_its_wiki(app, two_communities, banned, who_can_edit):
    """The setting lets members (2) or everyone (3) edit; a ban from the community overrides it."""
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, body='current', who_can_edit=who_can_edit)
    revision = _revision(page, mine, body='the old text')
    make_community_member(outsider, mine)
    if banned:
        ban_user_from_community(outsider, mine)
    db.session.commit()
    page_id, client = page.id, app.test_client()
    login(client, outsider)
    data = {'csrf_token': csrf(app, client)}

    client.post(url(app, 'community.community_wiki_revert_revision', actor=mine.name, slug='guide',
                    revision_id=revision.id), data=data)
    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page_id).body == ('current' if banned else 'the old text')

    client.post(url(app, 'community.community_wiki_delete', actor=mine.name, page_id=page_id), data=data)
    db.session.expire_all()
    assert (db.session.get(CommunityWikiPage, page_id) is not None) == banned


def test_a_banned_moderator_cannot_revert_a_wiki_page(app, two_communities):
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, slug='guide', body='current')
    revision = _revision(page, mine, body='the old text')
    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    client.post(url(app, 'community.community_wiki_revert_revision',
                    actor=mine.name, slug='guide', revision_id=revision.id),
                data={'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'current'


@pytest.mark.parametrize('endpoint', [
    'community.community_flair_edit',
    'community.community_flair_delete',
])
def test_a_banned_moderator_cannot_touch_flair(app, two_communities, endpoint):
    mine, theirs, moderator, outsider = two_communities
    flair = _flair(mine, 'mine')
    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    with patch('app.community.routes.task_selector'):
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, endpoint, community_id=mine.id,
                            flair_id=flair.id),
                        data={'flair': 'changed', 'text_color': '#000000',
                              'background_color': '#ffffff', 'submit': 'Save',
                              'csrf_token': token})

    db.session.expire_all()
    surviving = db.session.get(CommunityFlair, flair.id)
    assert surviving is not None and surviving.flair == 'mine'


def test_a_banned_user_cannot_report_a_community(app, two_communities):
    """Every report notifies the admin, so a banned account could otherwise flood them."""
    mine, theirs, moderator, outsider = two_communities
    outsider.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, outsider)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_report', community_id=mine.id),
                    data={'reasons': ['1'], 'description': 'spam',
                          'submit': 'Report', 'csrf_token': token})

    assert Report.query.count() == 0


def _report(community, reporter):
    """A new report about nothing in particular. Set a `suspect_*` id on it to give it a subject."""
    report = Report(reasons='spam', description='original description',
                    type=0, reporter_id=reporter.id,
                    in_community_id=community.id, status=REPORT_STATE_NEW,
                    source_instance_id=1)
    db.session.add(report)
    db.session.commit()
    return report


@pytest.mark.parametrize('endpoint, extra', [
    ('community.community_moderate_report_escalate', {'reason': 'needs admin'}),
    ('community.community_moderate_report_resolve', {}),
    ('community.community_moderate_report_ignore', {}),
])
def test_a_banned_moderator_cannot_act_on_a_report(app, two_communities,
                                                   endpoint, extra):
    mine, theirs, moderator, outsider = two_communities
    report = _report(mine, outsider)
    moderator.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, moderator)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, endpoint, community_id=mine.id,
                        report_id=report.id),
                    data={'submit': 'Go', 'csrf_token': token, **extra})

    db.session.expire_all()
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW


@pytest.mark.parametrize('endpoint, extra', [
    ('community.community_moderate_report_escalate', {'reason': 'needs admin'}),
    ('community.community_moderate_report_resolve', {}),
    ('community.community_moderate_report_ignore', {}),
])
def test_an_outsider_cannot_act_on_a_report(app, two_communities, endpoint,
                                            extra):
    mine, theirs, moderator, outsider = two_communities
    report = _report(mine, outsider)
    client = app.test_client()
    login(client, outsider)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, endpoint, community_id=mine.id,
                                   report_id=report.id),
                               data={'submit': 'Go', 'csrf_token': token, **extra})

    assert response.status_code == 401
    db.session.expire_all()
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW


def test_escalating_a_report_notifies_the_admin_and_records_the_reason(
        app, two_communities, mod_client):
    """The notification is the only thing that tells the admin to look."""
    from app.models import Notification

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(mine, outsider)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(
            url(app, 'community.community_moderate_report_escalate',
                community_id=mine.id, report_id=report.id),
            data={'reason': 'this needs an admin', 'submit': 'Escalate',
                  'csrf_token': token})

    assert response.status_code == 302
    db.session.expire_all()
    updated = db.session.get(Report, report.id)
    assert updated.status != REPORT_STATE_NEW
    assert updated.description == 'this needs an admin'
    notification = Notification.query.filter_by(user_id=1).one()
    assert notification.title == 'Escalated report'


def test_the_escalate_form_is_prefilled_with_the_existing_description(
        app, two_communities, mod_client):
    """The moderator edits what the reporter wrote."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(mine, outsider)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_moderate_report_escalate',
                       community_id=mine.id, report_id=report.id))

    assert render.call_args.kwargs['form'].reason.data == 'original description'


@pytest.mark.parametrize('action', ['resolve', 'ignore'])
def test_a_report_from_another_community_cannot_be_resolved_or_ignored(
        app, two_communities, mod_client, action):
    """Otherwise a moderator of any community could clear another community's queue."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(theirs, outsider)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(
            url(app, f'community.community_moderate_report_{action}',
                community_id=mine.id, report_id=report.id),
            data={'submit': 'Go', 'csrf_token': token})

    assert response.status_code == 404
    db.session.expire_all()
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW


def test_a_report_from_another_community_cannot_be_escalated(app,
                                                             two_communities,
                                                             mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(theirs, outsider)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_moderate_report_escalate',
                        community_id=mine.id, report_id=report.id),
                    data={'reason': 'x', 'submit': 'Escalate',
                          'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW


def _reported_post(community, author):
    from app.models import Post

    post = Post(user_id=author.id, community_id=community.id, title='reported',
                ap_id='https://test.piefed.local/post/reported', reports=3)
    db.session.add(post)
    db.session.commit()
    return post


def _reported_reply(community, author, post):
    from app.models import PostReply

    reply = PostReply(user_id=author.id, post_id=post.id,
                      community_id=community.id, body='reported',
                      ap_id='https://test.piefed.local/comment/reported',
                      reports=3)
    db.session.add(reply)
    db.session.commit()
    return reply


@pytest.mark.parametrize('subject', ['post', 'reply', 'user'])
@pytest.mark.parametrize('action, status_name, counter', [
    ('resolve', 'REPORT_STATE_RESOLVED', 0),
    ('ignore', 'REPORT_STATE_DISCARDED', -1),
])
def test_acting_on_a_report_resets_the_subjects_counter(app, two_communities,
                                                        mod_client, subject,
                                                        action, status_name,
                                                        counter):
    """Resolving sets the counter to 0, so the subject may be reported again. Ignoring sets it to -1, which marks it as
    not to be surfaced again.
    """
    from app import constants

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    post = _reported_post(mine, outsider)
    reply = _reported_reply(mine, outsider, post)
    outsider.reports = 3
    db.session.commit()

    report = _report(mine, outsider)
    if subject == 'post':
        report.suspect_post_id = post.id
    elif subject == 'reply':
        report.suspect_post_reply_id = reply.id
    else:
        report.suspect_user_id = outsider.id
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(
            url(app, f'community.community_moderate_report_{action}',
                community_id=mine.id, report_id=report.id),
            data={'submit': 'Go', 'csrf_token': token})

    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(Report, report.id).status == getattr(constants, status_name)
    subject_row = {'post': db.session.get(type(post), post.id),
                   'reply': db.session.get(type(reply), reply.id),
                   'user': db.session.get(User, outsider.id)}[subject]
    assert subject_row.reports == counter


@pytest.mark.parametrize('action, status_name', [
    ('resolve', 'REPORT_STATE_RESOLVED'),
    ('ignore', 'REPORT_STATE_DISCARDED'),
])
@pytest.mark.parametrize('subject', ['post', 'reply'])
def test_the_sweep_moves_every_other_report_about_the_same_thing(
        app, two_communities, mod_client, action, status_name, subject):
    """One piece of content often draws several reports. A second report about the same subject is what tells the sweep
    from the single update.
    """
    from app import constants

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    post = _reported_post(mine, outsider)
    reply = _reported_reply(mine, outsider, post)

    reports = [_report(mine, outsider) for _ in range(2)]
    for report in reports:
        if subject == 'post':
            report.suspect_post_id = post.id
        else:
            report.suspect_post_reply_id = reply.id
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, f'community.community_moderate_report_{action}',
                        community_id=mine.id, report_id=reports[0].id),
                    data={'also_resolve_others': 'y', 'also_ignore_others': 'y',
                          'submit': 'Go', 'csrf_token': token})

    db.session.expire_all()
    expected = getattr(constants, status_name)
    assert [db.session.get(Report, r.id).status for r in reports] == [expected, expected]


def test_without_the_sweep_only_the_one_report_moves(app, two_communities,
                                                     mod_client):
    """With the box unticked, the other reports stay in the queue."""
    from app import constants

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    post = _reported_post(mine, outsider)
    reports = [_report(mine, outsider) for _ in range(2)]
    for report in reports:
        report.suspect_post_id = post.id
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_moderate_report_resolve',
                        community_id=mine.id, report_id=reports[0].id),
                    data={'submit': 'Go', 'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(Report, reports[0].id).status == constants.REPORT_STATE_RESOLVED
    assert db.session.get(Report, reports[1].id).status == REPORT_STATE_NEW


def test_the_resolve_form_renders_on_a_get(app, two_communities, mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(mine, outsider)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_moderate_report_resolve',
                                  community_id=mine.id, report_id=report.id))

    assert response.status_code == 200
    assert render.call_args.args == ('community/community_moderate_report_resolve.html',)


@pytest.mark.parametrize('action', ['resolve', 'ignore', 'escalate'])
def test_acting_on_a_report_that_does_not_exist_is_a_404(app, two_communities,
                                                         mod_client, action):
    """A report may already be dealt with, or reached from a stale link. A view that returns nothing would be a 500."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(
            url(app, f'community.community_moderate_report_{action}',
                community_id=mine.id, report_id=999999),
            data={'reason': 'x', 'submit': 'Go', 'csrf_token': token})

    assert response.status_code == 404


def test_escalating_a_report_that_is_already_handled_is_a_404(app,
                                                              two_communities,
                                                              mod_client):
    """Two moderators working the queue at once is normal, so a report that is already handled counts as missing."""
    from app import constants

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(mine, outsider)
    report.status = constants.REPORT_STATE_RESOLVED
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(
            url(app, 'community.community_moderate_report_escalate',
                community_id=mine.id, report_id=report.id),
            data={'reason': 'x', 'submit': 'Escalate', 'csrf_token': token})

    assert response.status_code == 404


def test_reporting_a_community_files_it_and_notifies_the_admin(app,
                                                               two_communities):
    from app.models import Notification

    mine, theirs, moderator, outsider = two_communities
    founder = db.session.get(User, 1)
    before = founder.unread_notifications or 0
    client = app.test_client()
    login(client, outsider)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.community_report',
                                   community_id=theirs.id),
                               data={'reasons': ['1'], 'description': 'spam',
                                     'submit': 'Report', 'csrf_token': token})

    assert response.status_code == 302
    report = Report.query.one()
    assert report.reporter_id == outsider.id
    # `theirs` is not community 1, so a hard-coded 1 would fail here.
    assert report.suspect_community_id == theirs.id
    assert theirs.id != 1
    assert report.description == 'spam'
    notification = Notification.query.filter_by(user_id=1).one()
    assert notification.title == 'A community has been reported'
    db.session.expire_all()
    assert db.session.get(User, 1).unread_notifications == before + 1


def test_the_report_form_renders_on_a_get(app, two_communities):
    mine, theirs, moderator, outsider = two_communities
    client = app.test_client()
    login(client, outsider)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_report',
                                  community_id=mine.id))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


def test_asking_to_forward_a_report_of_a_remote_community_only_files_it_here(
        app, two_communities):
    """Forwarding is not implemented yet: the ticked box changes nothing, and the report is filed here."""
    mine, theirs, moderator, outsider = two_communities
    remote_community = make_community('remote_one', host='remote.example')
    # An ap_id is what makes a community remote, not its instance_id.
    remote_community.ap_id = 'remote_one@remote.example'
    remote_community.instance_id = instance('remote.example', 'lemmy').id
    db.session.commit()
    assert not remote_community.is_local()
    client = app.test_client()
    login(client, outsider)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.community_report',
                                   community_id=remote_community.id),
                               data={'reasons': ['1'], 'description': 'spam',
                                     'report_remote': 'y', 'submit': 'Report',
                                     'csrf_token': token})

    assert response.status_code == 302
    report = Report.query.one()
    assert (report.suspect_community_id, report.reporter_id, report.description) == \
        (remote_community.id, outsider.id, 'spam')


def test_reporting_a_community_that_does_not_exist_is_a_404(app,
                                                            two_communities):
    mine, theirs, moderator, outsider = two_communities
    client = app.test_client()
    login(client, outsider)

    assert client.get(url(app, 'community.community_report',
                          community_id=999999)).status_code == 404


def test_ignoring_a_report_cannot_be_driven_by_a_bare_get(app, two_communities,
                                                          mod_client):
    """Ignoring acts at once with no confirmation form, and CSRF is only checked on a POST, so a GET must not be
    accepted.
    """
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(mine, outsider)

    response = client.get(url(app, 'community.community_moderate_report_ignore',
                              community_id=mine.id, report_id=report.id))

    assert response.status_code == 405
    db.session.expire_all()
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW


def test_ignoring_a_report_about_a_user_actually_marks_it(app, two_communities,
                                                          mod_client):
    """The sweep only finds reports that share a post or a reply, so a report about a user must be marked by itself."""
    from app import constants

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(mine, outsider)
    report.suspect_user_id = outsider.id
    db.session.commit()

    client.post(url(app, 'community.community_moderate_report_ignore',
                    community_id=mine.id, report_id=report.id),
                data={'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(Report, report.id).status == constants.REPORT_STATE_DISCARDED
    assert db.session.get(User, outsider.id).reports == -1


@pytest.mark.parametrize('endpoint, template', [
    ('community.community_wiki_list', 'community/community_wiki_list.html'),
    ('community.community_flair', 'community/community_flair.html'),
])
def test_the_moderation_listings_render_for_a_moderator(app, two_communities,
                                                        mod_client, endpoint,
                                                        template):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    _wiki_page(mine, title='Guide', slug='guide')
    _flair(mine, 'mine')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, endpoint, actor=mine.name))

    assert response.status_code == 200
    assert render.call_args.args == (template,)
    assert render.call_args.kwargs['community'].id == mine.id


@pytest.mark.parametrize('endpoint', ['community.community_wiki_list',
                                      'community.community_flair'])
def test_the_moderation_listings_refuse_an_outsider(app, two_communities,
                                                    endpoint):
    mine, theirs, moderator, outsider = two_communities
    client = app.test_client()
    login(client, outsider)

    assert client.get(url(app, endpoint, actor=mine.name)).status_code == 401


@pytest.mark.parametrize('endpoint', ['community.community_wiki_list',
                                      'community.community_flair',
                                      'community.community_wiki_add'])
def test_the_moderation_pages_are_404_for_an_unknown_actor(app,
                                                           two_communities,
                                                           mod_client,
                                                           endpoint):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client

    assert client.get(url(app, endpoint,
                          actor='no-such-community')).status_code == 404


def test_the_wiki_list_shows_only_this_communitys_pages(app, two_communities,
                                                        mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    _wiki_page(mine, title='Ours', slug='ours')
    _wiki_page(theirs, title='Theirs', slug='theirs')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_wiki_list', actor=mine.name))

    assert [page.title for page in render.call_args.kwargs['pages']] == ['Ours']


def test_adding_a_wiki_page_records_an_initial_revision(app, two_communities,
                                                        mod_client):
    """Without an initial revision there would be nothing to revert to."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.community_wiki_add',
                                   actor=mine.name),
                               data={'title': 'New page', 'slug': 'new-page',
                                     'body': '# hello', 'who_can_edit': '2',
                                     'submit': 'Save', 'csrf_token': token})

    assert response.status_code == 302
    page = CommunityWikiPage.query.one()
    assert (page.title, page.slug, page.who_can_edit) == ('New page', 'new-page', 2)
    assert '<h1>hello</h1>' in page.body_html
    revision = CommunityWikiPageRevision.query.filter_by(wiki_page_id=page.id).one()
    assert (revision.body, revision.user_id) == ('# hello', moderator.id)


def test_the_add_page_form_renders_on_a_get(app, two_communities, mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_wiki_add',
                                  actor=mine.name))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


def test_an_outsider_cannot_add_a_wiki_page(app, two_communities):
    mine, theirs, moderator, outsider = two_communities
    client = app.test_client()
    login(client, outsider)
    token = csrf(app, client)

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.community_wiki_add',
                                   actor=mine.name),
                               data={'title': 'x', 'slug': 'x', 'body': 'x',
                                     'who_can_edit': '0', 'submit': 'Save',
                                     'csrf_token': token})

    assert response.status_code == 401
    assert CommunityWikiPage.query.count() == 0


def test_a_wiki_page_renders_with_its_breadcrumbs(app, two_communities,
                                                  mod_client):
    """A nested topic exercises the walk up to the root."""
    from app.models import Topic

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    parent = Topic(name='Parent', machine_name='parent', num_communities=1)
    db.session.add(parent)
    db.session.commit()
    child = Topic(name='Child', machine_name='child', parent_id=parent.id,
                  num_communities=1)
    db.session.add(child)
    db.session.commit()
    mine.topic_id = child.id
    db.session.commit()
    _wiki_page(mine, title='Guide', slug='guide')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_wiki_view',
                                  actor=mine.name, slug='guide'))

    assert response.status_code == 200
    texts = [crumb.text for crumb in render.call_args.kwargs['breadcrumbs']]
    assert texts[0] == 'Home'
    assert 'Topics' in texts


def test_a_wiki_page_renders_without_a_topic(app, two_communities, mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    mine.topic_id = None
    db.session.commit()
    _wiki_page(mine, title='Guide', slug='guide')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_wiki_view',
                                  actor=mine.name, slug='guide'))

    assert response.status_code == 200
    texts = [crumb.text for crumb in render.call_args.kwargs['breadcrumbs']]
    assert texts == ['Home', 'Communities']


def test_a_wiki_page_that_does_not_exist_is_a_404(app, two_communities,
                                                  mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client

    assert client.get(url(app, 'community.community_wiki_view', actor=mine.name,
                          slug='no-such-page')).status_code == 404


def test_the_revisions_list_shows_only_this_pages_revisions(app,
                                                            two_communities,
                                                            mod_client):
    """The page is scoped by its community and the revisions by their page."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide')
    _revision(page, mine, body='ours')
    other_page = _wiki_page(theirs, slug='theirs')
    _revision(other_page, theirs, body='theirs')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_wiki_revisions',
                                  actor=mine.name, page_id=page.id))

    assert response.status_code == 200
    bodies = [r.body for r in render.call_args.kwargs['revisions']]
    assert 'theirs' not in bodies


def test_the_edit_form_is_prefilled_from_the_page(app, two_communities,
                                                  mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, title='Guide', slug='guide', body='original',
                      who_can_edit=2)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_wiki_edit',
                                  actor=mine.name, page_id=page.id))

    assert response.status_code == 200
    form = render.call_args.kwargs['form']
    assert (form.title.data, form.slug.data, form.body.data) == \
        ('Guide', 'guide', 'original')
    assert form.who_can_edit.data == 2


def test_editing_a_wiki_page_records_a_revision(app, two_communities,
                                                mod_client):
    """Every edit adds to the history, which is what makes a revert possible."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide', body='original')

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_wiki_edit', actor=mine.name,
                        page_id=page.id),
                    data={'title': 'Guide', 'slug': 'guide', 'body': 'second',
                          'who_can_edit': '0', 'submit': 'Save',
                          'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'second'
    revisions = CommunityWikiPageRevision.query.filter_by(wiki_page_id=page.id).all()
    assert [r.body for r in revisions] == ['second']


def test_the_flair_edit_form_is_prefilled(app, two_communities, mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    flair = _flair(mine, 'mine')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_flair_edit',
                                  community_id=mine.id, flair_id=flair.id))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'].flair.data == 'mine'


def test_viewing_a_revision_builds_the_topic_breadcrumbs(app, two_communities,
                                                         mod_client):
    """The trail is built separately from the page view's. A nested topic exercises the walk to the root, and the
    outermost topic comes first.
    """
    from app.models import Topic

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    parent = Topic(name='Parent', machine_name='parent', num_communities=1)
    db.session.add(parent)
    db.session.commit()
    child = Topic(name='Child', machine_name='child', parent_id=parent.id,
                  num_communities=1)
    db.session.add(child)
    db.session.commit()
    mine.topic_id = child.id
    db.session.commit()
    page = _wiki_page(mine, slug='guide')
    revision = _revision(page, mine, body='the old text')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.community_wiki_view_revision',
                                  actor=mine.name, slug='guide',
                                  revision_id=revision.id))

    assert response.status_code == 200
    texts = [crumb.text for crumb in render.call_args.kwargs['breadcrumbs']]
    assert texts == ['Home', 'Topics', 'Parent', 'Child']


def test_viewing_a_revision_without_a_topic(app, two_communities, mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    mine.topic_id = None
    db.session.commit()
    page = _wiki_page(mine, slug='guide')
    revision = _revision(page, mine)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.community_wiki_view_revision',
                       actor=mine.name, slug='guide', revision_id=revision.id))

    texts = [crumb.text for crumb in render.call_args.kwargs['breadcrumbs']]
    assert texts == ['Home', 'Communities']


def test_reverting_refuses_somebody_who_cannot_edit(app, two_communities):
    """Reverting is gated as editing is, so a page only moderators may edit cannot be reverted by anyone else."""
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, slug='guide', body='current', who_can_edit=0)
    revision = _revision(page, mine, body='the old text')
    client = app.test_client()
    login(client, outsider)
    token = csrf(app, client)

    response = client.post(url(app, 'community.community_wiki_revert_revision',
                               actor=mine.name, slug='guide',
                               revision_id=revision.id),
                           data={'csrf_token': token})

    assert response.status_code == 401
    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'current'


@pytest.mark.parametrize('return_to, endpoint_fragment', [
    ('list', '/moderate/wiki'),
    ('page', '/wiki/guide'),
])
def test_saving_a_wiki_edit_honours_the_return_parameter(app, two_communities,
                                                         mod_client, return_to,
                                                         endpoint_fragment):
    """The edit form is reached from two places, and each gets the moderator back."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide', body='original')

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(
            url(app, 'community.community_wiki_edit', actor=mine.name,
                page_id=page.id) + f'?return={return_to}',
            data={'title': 'Guide', 'slug': 'guide', 'body': 'changed',
                  'who_can_edit': '0', 'submit': 'Save', 'csrf_token': token})

    assert response.status_code == 302
    assert endpoint_fragment in response.headers['Location']


def test_saving_a_wiki_edit_without_a_return_renders_the_form_again(
        app, two_communities, mod_client):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    page = _wiki_page(mine, slug='guide', body='original')

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.post(
            url(app, 'community.community_wiki_edit', actor=mine.name,
                page_id=page.id),
            data={'title': 'Guide', 'slug': 'guide', 'body': 'changed',
                  'who_can_edit': '0', 'submit': 'Save', 'csrf_token': token})

    assert response.status_code == 200
    assert render.call_args.args == ('community/community_wiki_edit.html',)
    db.session.expire_all()
    assert db.session.get(CommunityWikiPage, page.id).body == 'changed'


@pytest.mark.parametrize('endpoint, kwargs', [
    ('community.community_wiki_revisions', {'page_id': 1}),
    ('community.community_wiki_edit', {'page_id': 1}),
])
def test_the_wiki_pages_are_404_for_an_unknown_actor(app, two_communities,
                                                     mod_client, endpoint,
                                                     kwargs):
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    _wiki_page(mine, slug='guide')

    response = client.get(url(app, endpoint, actor='no-such-community',
                              **kwargs))

    assert response.status_code == 404


def test_an_outsider_cannot_list_revisions(app, two_communities):
    mine, theirs, moderator, outsider = two_communities
    page = _wiki_page(mine, slug='guide', who_can_edit=0)
    client = app.test_client()
    login(client, outsider)

    response = client.get(url(app, 'community.community_wiki_revisions',
                              actor=mine.name, page_id=page.id))

    assert response.status_code == 401


def test_resolving_writes_the_note_to_the_modlog(app, two_communities, mod_client):
    from app.models import ModLog

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    post = _reported_post(mine, outsider)
    report = _report(mine, outsider)
    report.suspect_post_id = post.id
    report.suspect_user_id = outsider.id
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.community_moderate_report_resolve', community_id=mine.id, report_id=report.id),
                    data={'note': 'spam, removed by hand', 'submit': 'Go', 'csrf_token': token})

    entry = ModLog.query.filter_by(action='resolve_report').one()
    assert (entry.user_id, entry.community_id, entry.post_id, entry.target_user_id, entry.reason) == \
        (moderator.id, mine.id, post.id, outsider.id, 'spam, removed by hand')
    assert entry.public is False


def test_ignoring_writes_a_modlog_entry(app, two_communities, mod_client):
    from app.models import ModLog

    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    reply = _reported_reply(mine, outsider, _reported_post(mine, outsider))
    report = _report(mine, outsider)
    report.suspect_post_reply_id = reply.id
    db.session.commit()

    client.post(url(app, 'community.community_moderate_report_ignore', community_id=mine.id, report_id=report.id),
                data={'csrf_token': token})

    entry = ModLog.query.filter_by(action='ignore_report').one()
    assert (entry.user_id, entry.reply_id, entry.reason) == (moderator.id, reply.id, '')


def test_a_report_about_the_moderator_cannot_be_escalated_by_them(app, two_communities, mod_client):
    """Escalating replaces the description, so a moderator could otherwise rewrite a report about themselves."""
    mine, theirs, moderator, outsider = two_communities
    client, token = mod_client
    report = _report(mine, outsider)
    report.suspect_user_id = moderator.id
    db.session.commit()

    response = client.post(url(app, 'community.community_moderate_report_escalate', community_id=mine.id,
                               report_id=report.id), data={'reason': 'not me', 'submit': 'Escalate', 'csrf_token': token})

    assert response.status_code == 403
    db.session.expire_all()
    assert db.session.get(Report, report.id).description == 'original description'
