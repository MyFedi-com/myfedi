"""The main ported pages (home, community, post, profile, compose, search, notifications, settings) and their fragments,
rendered by their real routes with the modern UI on.

Pages are checked for their landmarks, one h1 and controls, as the visitors and members who may see them, and for being
the modern template, not the compatibility shell. `build_world`, `fetch` and `is_ported` are shared with other tests.
"""
import gzip
import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app import db
from app.models import Site
from tests.conftest import forget_login
from tests.factories import make_community, make_community_member, make_instance, make_post, make_post_reply, make_user
from tests.test_admin_site_profile import login
from tests.test_modern_ui import configure

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    """`build_world`'s dict: the member, the community and the post."""
    return build_world()


def build_world():
    """A public site with a member, a community they joined and a post in it, the modern UI the default."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local', software='piefed')
    make_user(local, 'founder', local=True)
    member = make_user(local, 'member', local=True, with_keys=True)
    member.verified = True
    community = make_community('woodworking')
    db.session.commit()
    make_community_member(member, community)
    post = make_post(community, member, 'https://test.piefed.local/post/1', title='THE BENCH')
    post.body_html = '<p>where do I start</p>'
    db.session.commit()
    configure(default_ui='modern')
    return {'member': member, 'community': community, 'post': post}


def fetch(app, path, user=None, **kwargs):
    """(response, parsed page) for `path` as `user` or a visitor."""
    forget_login()
    client = app.test_client()
    if user is not None:
        login(client, user)
    forget_login()
    response = client.get(path, **kwargs)
    return response, BeautifulSoup(response.get_data(as_text=True), 'html.parser')


def is_ported(soup):
    """Whether the page is a modern template of its own, not a classic one in the compatibility shell."""
    main = soup.find('main', id='m-main')
    return main is not None and 'm-compat' not in (main.get('class') or []) and not soup.find(id='outer_container')


class TestHome:
    """The home page and its feed."""
    @pytest.mark.parametrize('who', [None, 'member'])
    def test_it_is_the_modern_home(self, app, world, who):
        response, soup = fetch(app, '/', world.get(who))
        assert response.status_code == 200 and is_ported(soup)
        assert len(soup.find_all('h1')) == 1
        assert soup.find('nav', attrs={'aria-label': 'Show posts from'})
        sorts = soup.find('nav', attrs={'aria-label': 'Sort posts by'})
        assert sorts.find('a', attrs={'aria-current': 'page'})
        assert soup.find('aside', class_='m-side').find(id='active_communities_card')

    def test_a_visitor_is_invited_to_sign_up(self, app, world):
        _response, soup = fetch(app, '/')
        assert soup.find(string='Create an account to tailor this feed to your interests.')
        tabs = [a.get_text() for a in soup.find('nav', attrs={'aria-label': 'Show posts from'}).find_all('a')]
        assert 'Joined' not in tabs and 'All' in tabs

    def test_a_member_sees_joined_and_the_post(self, app, world):
        _response, soup = fetch(app, '/home/new/all', world['member'])
        tabs = soup.find('nav', attrs={'aria-label': 'Show posts from'})
        assert tabs.find('a', attrs={'aria-current': 'page'}).get_text() == 'All'
        assert 'Joined' in [a.get_text() for a in tabs.find_all('a')]
        card = soup.find('article', id=f"post_{world['post'].id}")
        assert card and card.find(class_='m-post-title').get_text(strip=True) == 'THE BENCH'

    def test_the_top_periods_name_the_current_one(self, app, world):
        _response, soup = fetch(app, '/home/top_1w/all', world['member'])
        more = soup.find('details', class_='m-sort-more')
        assert more.find('summary').get_text(strip=True) == 'Top: Week'
        assert more.find('a', attrs={'aria-current': 'page'})['href'] == '/home/top_1w/all'

    def test_an_empty_feed_says_what_to_do(self, app, world):
        world['post'].deleted = True
        db.session.commit()
        _response, soup = fetch(app, '/home/new/all')
        assert soup.find(class_='m-empty').find('a', href='/communities')

    def test_the_fragment_is_the_modern_one_for_a_modern_page(self, app, world):
        _response, soup = fetch(app, '/home/new/all?fragment=1', world['member'],
                                headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        assert soup.find('article', class_='m-post') and not soup.find('html')
        _response, soup = fetch(app, '/home/new/all?fragment=1', world['member'], headers={'HX-Request': 'true'})
        assert not soup.find('article', class_='m-post') and soup.find(class_='post_teaser')   # a shell page's

    def test_classic_is_unchanged(self, app, world):
        configure(default_ui='classic')
        _response, soup = fetch(app, '/')
        assert not soup.find(class_='m-body') and soup.find(id='side_pane')


class TestCommunity:
    """A community's page for a visitor, a member and an outsider."""
    def path(self, world):
        return f"/c/{world['community'].link()}"

    def test_a_visitor_sees_the_front_door(self, app, world):
        response, soup = fetch(app, self.path(world))
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('h1').get_text(strip=True) == world['community'].title
        assert len(soup.find_all('h1')) == 1
        assert soup.find('nav', attrs={'aria-label': 'In this community'}).find('a', attrs={'aria-current': 'page'})
        assert soup.find('nav', attrs={'aria-label': 'Sort posts by'})
        assert soup.find('article', id=f"post_{world['post'].id}")
        assert soup.find(id='about_community') and not soup.find(class_='m-front-actions')

    def test_a_member_can_leave_and_toggle(self, app, world):
        _response, soup = fetch(app, self.path(world), world['member'])
        actions = soup.find(class_='m-front-actions')
        assert actions.find('form', action=f"/community/{world['community'].link()}/unsubscribe")
        toggles = actions.find(id=f"community-{world['community'].id}-notification-toggle")
        for form in toggles.find_all('form'):
            assert form.find('input', attrs={'name': 'back'})['value'] == '1'
        assert soup.find('a', string='New post')

    def test_someone_not_in_it_can_join(self, app, world):
        from tests.factories import make_user
        outsider = make_user(world['member'].instance, 'outsider', local=True)
        outsider.verified = True
        db.session.commit()
        _response, soup = fetch(app, self.path(world), outsider)
        assert soup.find(class_='m-front-actions').find('form', action=f"/community/{world['community'].link()}/subscribe")

    def test_the_communitys_tokens_apply(self, app, world):
        from app.tokens import store
        from tests.test_modern_ui_tokens import default_data
        assert store('community', world['community'].id, default_data()) == []
        db.session.commit()
        _response, soup = fetch(app, self.path(world))
        hrefs = [link['href'] for link in soup.find_all('link', rel='stylesheet')]
        assert any(href.startswith(f"/tokens/community/{world['community'].id}.css") for href in hrefs)

    def test_a_private_community_is_for_its_members(self, app, world):
        world['community'].private = True
        db.session.commit()
        from tests.factories import make_user
        outsider = make_user(world['member'].instance, 'outsider2', local=True)
        db.session.commit()
        assert fetch(app, self.path(world), outsider)[0].status_code == 403   # the route refuses, as in classic
        response, soup = fetch(app, self.path(world), world['member'])
        assert response.status_code == 200 and soup.find('article', id=f"post_{world['post'].id}")

    def test_the_comments_tab(self, app, world):
        from tests.factories import make_post_reply
        reply = make_post_reply(world['post'], world['member'], body='nice bench')
        reply.body_html = '<p>nice bench</p>'
        db.session.commit()
        _response, soup = fetch(app, self.path(world) + '?content_type=comments')
        item = soup.find('li', id=f'comment_{reply.id}')
        assert item and 'THE BENCH' in item.find(class_='m-comment-context').get_text()

    def test_an_empty_community_invites_a_first_post(self, app, world):
        world['post'].deleted = True
        db.session.commit()
        _response, soup = fetch(app, self.path(world), world['member'])
        assert soup.find(class_='m-empty').find('a', string='Write the first post')

    def test_a_flair_filter_says_so(self, app, world):
        _response, soup = fetch(app, self.path(world) + '?flair=Restoration')
        assert soup.find(string=lambda text: text and 'Showing posts with the flair Restoration' in text)

    def test_joining_from_a_modern_page_gets_the_modern_leave_button(self, app, world):
        from tests.factories import make_user
        from tests.test_admin_site_profile import csrf
        outsider = make_user(world['member'].instance, 'joiner', local=True, with_keys=True)
        outsider.verified = True
        db.session.commit()
        forget_login()
        client = app.test_client()
        login(client, outsider)
        token = csrf(app, client)
        forget_login()
        response = client.post(f"/community/{world['community'].link()}/subscribe", data={'csrf_token': token},
                               headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
        assert response.status_code == 200, response.get_data(as_text=True)[:300]
        assert soup.find('button', class_='m-button-secondary'), response.get_data(as_text=True)[:600]
        assert soup.find('button', class_='m-button-secondary').get_text(' ', strip=True).startswith('Leave')


class TestPost:
    """A post's page: reading, replying, comments turned off, a deleted post, a hidden score, and comments loaded late.
    """
    def path(self, world):
        return f"/post/{world['post'].id}"

    def test_a_visitor_reads_the_post(self, app, world):
        from tests.factories import make_post_reply
        reply = make_post_reply(world['post'], world['member'], body='start with the vise')
        reply.body_html = '<p>start with the vise</p>'
        world['post'].reply_count = 1
        db.session.commit()
        response, soup = fetch(app, self.path(world))
        assert response.status_code == 200 and is_ported(soup)
        h1 = soup.find_all('h1')
        assert len(h1) == 1 and h1[0].get_text(strip=True) == 'THE BENCH'
        assert soup.find(class_='m-thread-body').get_text(strip=True) == 'where do I start'
        assert soup.find('a', string='Log in to comment')
        assert soup.find('ol', id='replies').find('li', id=f'comment_{reply.id}')
        assert soup.find('nav', attrs={'aria-label': 'Sort comments by'})
        assert soup.find('a', href=f"/honey/{world['post'].id}")
        # The classic page's hidden text for AI crawlers, carried over word for word (read from the classic template so
        # the text itself lives in one place)
        classic = (Path(app.root_path) / 'templates/post/post.html').read_text()
        hidden = re.search(r'<p class="visually-hidden">([^<]+)</p>', classic).group(1)
        assert soup.find('p', class_='m-visually-hidden', string=hidden)

    def test_a_member_gets_the_reply_box(self, app, world):
        world['community'].posting_warning = 'Be kind to beginners.'
        db.session.commit()
        _response, soup = fetch(app, self.path(world), world['member'])
        box = soup.find('section', class_='m-reply-box')
        assert 'Be kind to beginners.' in box.find(class_='m-guidelines').get_text()
        body = box.find('textarea', attrs={'name': 'body'})
        assert box.find('label', attrs={'for': body['id']}) and body.has_attr('required')
        assert box.find('input', attrs={'name': 'csrf_token'})
        assert box.find('button', attrs={'type': 'submit'}).get_text(strip=True) == 'Comment'
        assert not box.find('input', attrs={'name': 'distinguished'})   # moderators only
        assert soup.find('form', action=f"/post/{world['post'].id}/notification")

    def test_an_empty_reply_is_summarised(self, app, world):
        from tests.test_admin_site_profile import csrf
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        soup = BeautifulSoup(client.post(self.path(world), data={'csrf_token': token, 'body': '', 'language_id': '0'})
                             .get_data(as_text=True), 'html.parser')
        summary = soup.find(class_='m-error-summary')
        assert summary and summary['role'] == 'alert'
        link = summary.find('a', href='#body')
        assert link and soup.find('textarea', id='body')['aria-invalid'] == 'true'

    def test_comments_disabled(self, app, world):
        world['post'].comments_enabled = False
        db.session.commit()
        box = fetch(app, self.path(world), world['member'])[1].find('section', class_='m-reply-box')
        assert box.find(string='Comments are disabled.')
        assert not box.find('textarea')

    def test_an_archived_post_takes_no_comments(self, app, world, tmp_path):
        """Its body comes from the archive file, and the reply box says why there is no form."""
        archive = tmp_path / 'post.json.gz'
        archive.write_bytes(gzip.compress(b'{"body_html": "<p>kept in the archive</p>", "replies": []}'))
        world['post'].archived = str(archive)
        db.session.commit()
        response, soup = fetch(app, self.path(world), world['member'])
        assert response.status_code == 200
        box = soup.find('section', class_='m-reply-box')
        assert box.find(id='post_archived_notice') and not box.find('textarea')
        assert not box.find(string='Comments are disabled.')
        assert 'kept in the archive' in soup.get_text()

    def test_a_post_deleted_by_its_author(self, app, world):
        world['post'].deleted = True
        world['post'].deleted_by = world['member'].id
        db.session.commit()
        from tests.factories import make_user
        reader = make_user(world['member'].instance, 'reader', local=True)
        db.session.commit()
        response, soup = fetch(app, self.path(world), reader)
        assert response.status_code == 200, response.status_code
        assert soup.find('h1').get_text(strip=True) == 'Deleted by the author'
        assert 'where do I start' not in soup.get_text()
        assert 'THE BENCH' not in str(soup)   # not in a label, nor the page's title
        _response, lazy = fetch(app, f"/post/{world['post'].id}/lazy_replies/abc", reader)
        assert lazy.find('h1').get_text(strip=True) == 'Comments on a deleted post' and 'THE BENCH' not in str(lazy.find('main'))

    def test_a_hidden_score_says_how_to_see_it(self, app, world):
        from tests.factories import make_user
        configure(show_scores='after_vote')
        reader = make_user(world['member'].instance, 'reader2', local=True)
        reader.verified = True
        db.session.commit()
        _response, soup = fetch(app, self.path(world), reader)
        assert soup.find(string='Score shows after you vote') and not soup.find(class_='m-score')

    def test_lazy_comments_are_a_fragment_or_a_page(self, app, world):
        from tests.factories import make_post_reply
        reply = make_post_reply(world['post'], world['member'], body='lazy')
        reply.body_html = '<p>lazy</p>'
        db.session.commit()
        path = f"/post/{world['post'].id}/lazy_replies/abc"
        _response, soup = fetch(app, path, headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        assert soup.find('li', id=f'comment_{reply.id}') and not soup.find('html')
        _response, soup = fetch(app, path)
        assert soup.find('h1').get_text(strip=True) == 'Comments on THE BENCH' and soup.find('li', id=f'comment_{reply.id}')


class TestALowScoringComment:
    """A comment at the reader's threshold starts folded, except their own, as in the classic UI."""

    @pytest.mark.parametrize('mine, deleted, is_open', [(True, False, True), (False, False, False), (True, True, False)])
    def test_it_is_folded_unless_it_is_your_own(self, app, world, mine, deleted, is_open):
        other = make_user(world['member'].instance, 'other', local=True)
        reply = make_post_reply(world['post'], world['member'] if mine else other)
        reply.path, reply.root_id = [0, reply.id], reply.id
        reply.score, reply.collapsible, reply.deleted = -12, True, deleted
        db.session.commit()
        _response, soup = fetch(app, f"/post/{world['post'].id}", world['member'])
        fold = soup.find(id=f'comment_{reply.id}').find('details', class_='m-comment-fold')
        assert fold.has_attr('open') is is_open


class TestInlineReply:
    """The reply form that opens under a comment, and the new reply that lands nested under it."""
    def setup(self, app, world):
        """A signed-in client, its token, a parent comment and the address of its reply form."""
        from tests.factories import make_post_reply, make_user
        from tests.test_admin_site_profile import csrf
        parent = make_post_reply(world['post'], world['member'], body='first')
        parent.body_html = '<p>first</p>'
        replier = make_user(world['member'].instance, 'replier', local=True, with_keys=True)
        replier.verified = True
        world['community'].posting_warning = 'Cite your sources.'
        db.session.commit()
        forget_login()
        client = app.test_client()
        login(client, replier)
        token = csrf(app, client)
        forget_login()
        return client, token, parent, f"/post/{world['post'].id}/comment/{parent.id}/reply_inline/n0nce"

    def test_the_form_comes_modern_to_a_modern_page(self, app, world):
        client, _token, parent, path = self.setup(app, world)
        soup = BeautifulSoup(client.get(path, headers={'HX-Request': 'true', 'X-PF-UI': 'modern'}).get_data(as_text=True),
                             'html.parser')
        form = soup.find('form', class_='m-inline-reply')
        assert form['hx-post'] == path and form['hx-target'] == f'#reply_to_{parent.id}'
        textarea = form.find('textarea', attrs={'name': 'body'})
        assert soup.find('label', attrs={'for': textarea['id']}) and textarea.has_attr('required')
        assert 'Cite your sources.' in form.find(class_='m-guidelines').get_text()
        assert form.find('input', attrs={'name': 'csrf_token'})['value']
        forget_login()
        classic = client.get(path, headers={'HX-Request': 'true'}).get_data(as_text=True)
        assert 'm-inline-reply' not in classic and 'form-control' in classic   # a shell page's

    def test_the_new_reply_lands_nested_under_its_parent(self, app, world):
        from app.models import Language
        client, token, parent, path = self.setup(app, world)
        english = Language(code='en', name='English')
        db.session.add(english)
        db.session.commit()
        response = client.post(path, data={'csrf_token': token, 'body': 'a second thought', 'language_id': str(english.id)},
                               headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
        assert soup.find('div', id=f'reply_to_{parent.id}')
        new = soup.find('ol', class_='m-new-reply').find('li', class_='m-comment-item')
        assert 'a second thought' in new.find(class_='m-comment-body').get_text()

    @pytest.mark.parametrize('language_id', ['0', '-3', '99999999999', '2147483647', 'en', ''])
    def test_a_language_that_names_nothing_falls_back(self, app, world, language_id):
        """The language is a number the sender chooses, so one naming no language falls back instead of failing the
        reply.
        """
        from app.models import PostReply
        client, token, parent, path = self.setup(app, world)
        response = client.post(path, data={'csrf_token': token, 'body': f'reply [{language_id}]', 'language_id': language_id},
                               headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        assert response.status_code == 200
        reply = PostReply.query.filter_by(body=f'reply [{language_id}]').one()
        assert reply.language_id is None or reply.language_id > 0


class TestMenus:
    """The More menus of a post and of a comment."""
    HX = {'HX-Request': 'true', 'X-PF-UI': 'modern'}

    def items(self, soup):
        """What the menu offers, without the buttons inside a confirmation."""
        return [item.get_text(' ', strip=True) for item in soup.find('ul', class_='m-menu-list').find_all(['a', 'summary', 'button'])
                if not item.find_parent('details', class_='m-confirm') or item.name == 'summary']

    def test_the_author_can_edit_delete_and_bookmark(self, app, world):
        _response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", world['member'], headers=self.HX)
        items = self.items(soup)
        assert {'Edit', 'Delete', 'Bookmark', 'Remind me about this', 'Report to moderators'} <= set(items)
        assert not soup.find('html') and 'Sticky' not in items
        form = soup.find('button', string='Bookmark').find_parent('form')
        assert form['method'] == 'post' and form.find('input', attrs={'name': 'back'})['value'] == '1'

    def test_a_deleted_post_asks_before_purging(self, app, world):
        world['post'].deleted = True
        world['post'].deleted_by = world['member'].id
        db.session.commit()
        _response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", world['member'], headers=self.HX)
        purge = next(d for d in soup.find_all('details', class_='m-confirm') if d.find('summary').get_text() == 'Purge')
        assert 'gone for good' in purge.get_text() and purge.find('form')['method'] == 'post'

    def test_a_moderator_gets_moderation(self, app, world):
        from tests.factories import make_community_member, make_user
        mod = make_user(world['member'].instance, 'themod', local=True)
        db.session.commit()
        make_community_member(mod, world['community'], is_moderator=True)
        _response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", mod, headers=self.HX)
        items = self.items(soup)
        assert {'Flair and labels', 'Sticky', 'Lock', 'View voting activity'} <= set(items)   # the page offers 'Set flair'
        assert any(item.startswith('Ban post author') for item in items)

    def groups(self, soup):
        """Each group as (heading, '' for none; its items in order; whether it is the danger group)."""
        out = []
        for group in soup.find('ul', class_='m-menu-list').find_all('li', class_='m-menu-group', recursive=False):
            heading = group.find('span', class_='m-menu-heading')
            items = [i.get_text(' ', strip=True) for i in group.find_all(['a', 'summary', 'button'])
                     if not i.find_parent('details', class_='m-confirm') or i.name == 'summary']
            out.append((heading.get_text() if heading else '', items, 'm-menu-group-danger' in group['class']))
        return out

    def test_the_menu_is_grouped_with_deleting_last(self, app, world):
        """The reader's items come first, then Hide and block, Moderation, and Delete apart, so Delete is not the first
        thing under the pointer. A group with nothing in it is not shown.
        """
        from tests.factories import make_community_member, make_user
        mod = make_user(world['member'].instance, 'groupmod', local=True)
        db.session.commit()
        make_community_member(mod, world['community'], is_moderator=True)
        _response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", mod, headers=self.HX)
        groups = self.groups(soup)
        assert [heading for heading, _items, _danger in groups] == ['', 'Hide and block', 'Moderation', '']
        assert groups[0][1][:5] == ['Flair and labels', 'Move to another community', 'Bookmark', 'Share',
                                    'Remind me about this']
        assert 'Flair and labels' not in groups[2][1]   # with the post's own items, for its author as for a moderator
        assert 'Report to moderators' in groups[1][1] and any(i.startswith('Block post author') for i in groups[1][1])
        assert {'Sticky', 'Lock', 'View voting activity'} <= set(groups[2][1])
        assert groups[-1] == ('', ['Delete'], True)
        moderation = soup.find('span', string='Moderation').find_next_sibling('ul')
        assert moderation['aria-label'] == 'Moderation'   # the heading is for the eye; the list carries the name
        _response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", world['member'], headers=self.HX)
        groups = self.groups(soup)
        assert [heading for heading, _items, _danger in groups] == ['', 'Hide and block', '']
        assert groups[0][1][:3] == ['Edit', 'Flair and labels', 'Move to another community']
        assert groups[1][1] == ['Hide this post from me', 'Show less from woodworking', 'Report to moderators']
        _response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", headers=self.HX)
        assert [heading for heading, _items, _danger in self.groups(soup)] == ['', 'Hide and block']

    def test_the_comment_menu_is_grouped_too(self, app, world):
        from tests.factories import make_post_reply, make_user
        other = make_user(world['member'].instance, 'replier', local=True)
        reply = make_post_reply(world['post'], other, body='theirs')
        db.session.commit()
        _response, soup = fetch(app, f"/post/{world['post'].id}/comment/{reply.id}/options_menu", world['member'],
                                headers=self.HX)
        groups = self.groups(soup)
        assert [heading for heading, _items, _danger in groups] == ['', 'Hide and block']
        assert groups[1][1][0] == 'Block @replier' and groups[1][1][-1] == 'Report to moderators'

    def test_a_visitor_gets_share_and_report(self, app, world):
        _response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", headers=self.HX)
        assert 'Share' in self.items(soup) and 'Edit' not in self.items(soup)

    def test_without_scripts_the_menu_is_a_page(self, app, world):
        response, soup = fetch(app, f"/post/{world['post'].id}/options_menu", world['member'])
        assert response.status_code == 200 and soup.find('h1').get_text() == 'Actions' and is_ported(soup)

    def test_the_comment_menu(self, app, world):
        from tests.factories import make_post_reply
        reply = make_post_reply(world['post'], world['member'], body='mine')
        db.session.commit()
        path = f"/post/{world['post'].id}/comment/{reply.id}/options_menu"
        _response, soup = fetch(app, path, world['member'], headers=self.HX)
        assert {'Edit', 'Delete', 'Bookmark'} <= set(self.items(soup))
        reply.deleted, reply.deleted_by = True, world['member'].id
        db.session.commit()
        _response, soup = fetch(app, path, world['member'], headers=self.HX)
        summaries = [d.find('summary').get_text() for d in soup.find_all('details', class_='m-confirm')]
        assert summaries == ['Restore', 'Purge']
        response, page = fetch(app, path, world['member'])
        assert page.find('h1').get_text() == 'Actions'

    def test_the_bookmark_toggle_flips(self, app, world):
        from tests.test_admin_site_profile import csrf
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        response = client.post(f"/post/{world['post'].id}/bookmark", data={'csrf_token': token}, headers=self.HX)
        form = BeautifulSoup(response.get_data(as_text=True), 'html.parser').find('form')
        assert form['action'] == f"/post/{world['post'].id}/remove_bookmark" and form.find('button').get_text() == 'Remove bookmark'


class TestThreadFragments:
    """Pieces of a thread that load in place. A deep comment and the crossposts are pages of their own too."""
    HX = {'HX-Request': 'true', 'X-PF-UI': 'modern'}

    def test_continuing_a_thread_as_a_page_and_in_place(self, app, world):
        from tests.factories import make_post_reply
        reply = make_post_reply(world['post'], world['member'], body='deep')
        reply.body_html = '<p>deep</p>'
        db.session.commit()
        response, soup = fetch(app, f"/post/{world['post'].id}/comment/{reply.id}")
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('ol', id='replies').find('li', id=f'comment_{reply.id}')
        assert soup.find('a', string='Back to main discussion')
        forget_login()
        client = app.test_client()
        forget_login()
        fragment = BeautifulSoup(client.post(f"/post/{world['post'].id}/comment/{reply.id}/ajax/n0nce",
                                             headers=self.HX).get_data(as_text=True), 'html.parser')
        assert fragment.find('li', id=f'comment_{reply.id}') and not fragment.find('ol', id='replies')

    def test_crossposts_as_a_page(self, app, world):
        from tests.factories import make_community, make_post
        other = make_post(make_community('joinery'), world['member'], 'https://test.piefed.local/post/2', title='SAME')
        world['post'].cross_posts = [other.id]
        db.session.commit()
        response, soup = fetch(app, f"/post/{world['post'].id}/cross_posts")
        assert response.status_code == 200 and soup.find('h1').get_text() == 'Crossposts'
        assert soup.find('ul', class_='m-list').find('a', href=f'/post/{other.id}')
        _response, fragment = fetch(app, f"/post/{world['post'].id}/cross_posts", headers=self.HX)
        assert not fragment.find('h1') and fragment.find('ul', class_='m-list')

    def test_the_preview_is_only_the_text(self, app, world):
        from tests.test_admin_site_profile import csrf
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        response = client.post(f"/post_preview?type=comment&id={world['post'].id}&top=True",
                               data={'csrf_token': token, 'body': '**bold**'}, headers=self.HX)
        soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
        assert soup.find(class_='m-prose').find('strong').get_text() == 'bold' and not soup.find('a')


class TestProfile:
    """A person's profile as a visitor, another member and its owner see it."""
    def path(self, world):
        return f"/u/{world['member'].link()}"

    def test_a_visitor_sees_the_profile(self, app, world):
        world['member'].about_html = '<p>I fix old benches.</p>'
        db.session.commit()
        response, soup = fetch(app, self.path(world))
        assert response.status_code == 200 and is_ported(soup)
        assert len(soup.find_all('h1')) == 1 and soup.find('h1').get_text() == world['member'].display_name()
        assert not soup.find(class_='m-bio')   # a new account's bio is for members only, as in classic (spam)
        _response, signed_in = fetch(app, self.path(world), world['member'])
        assert 'I fix old benches.' in signed_in.find(class_='m-bio').get_text()
        tabs = [a['href'] for a in soup.find('nav', attrs={'aria-label': 'On this profile'}).find_all('a')]
        assert '#posts' in tabs
        panels = soup.find(class_='m-panels').find_all('section', class_='m-panel')
        assert sum('m-panel-first' in p['class'] for p in panels) == 1
        assert signed_in.find('article', id=f"post_{world['post'].id}")   # what a visitor sees is the route's (privacy)
        assert not soup.find(class_='m-front-actions')

    def test_another_member_can_follow_and_block(self, app, world):
        from tests.factories import make_user
        reader = make_user(world['member'].instance, 'reader3', local=True)
        db.session.commit()
        _response, soup = fetch(app, self.path(world), reader)
        actions = soup.find(class_='m-front-actions')
        assert actions.find('form', action=f"/u/{world['member'].link()}/follow")
        block = next(d for d in actions.find_all('details', class_='m-confirm') if d.find('summary').get_text().startswith('Block'))
        assert block.find('form')['action'] == f"/u/{world['member'].link()}/block"
        assert actions.find('form', action=f"/user/{world['member'].id}/notification").find('input', attrs={'name': 'back'})

    def test_your_own_profile_offers_to_manage_it(self, app, world):
        _response, soup = fetch(app, self.path(world), world['member'])
        actions = soup.find(class_='m-front-actions')
        assert [(a['href'], a.get_text()) for a in actions.find_all('a')] == [
            (f"/u/{world['member'].link()}/profile", 'Edit profile'), ('/user/settings', 'Settings'), ('/user/files', 'Files')]
        assert not actions.find('form')
        assert not soup.find(id='manage_profile')
        assert soup.find(id='profile_voting')

    def test_the_person_notification_toggle_goes_back_without_scripts(self, app, world):
        from tests.factories import make_user
        from tests.test_admin_site_profile import csrf
        reader = make_user(world['member'].instance, 'reader4', local=True)
        db.session.commit()
        forget_login()
        client = app.test_client()
        login(client, reader)
        token = csrf(app, client)
        forget_login()
        here = f"https://test.piefed.local{self.path(world)}"
        response = client.post(f"/user/{world['member'].id}/notification", data={'csrf_token': token, 'back': '1'},
                               headers={'Referer': here})
        assert response.status_code == 302 and response.location == here
        forget_login()
        response = client.post(f"/user/{world['member'].id}/notification", data={'csrf_token': token},
                               headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        assert BeautifulSoup(response.get_data(as_text=True), 'html.parser').find('button')['aria-pressed'] in ('true', 'false')


class TestCompose:
    """The compose forms for each type of post, choosing a community first, and the reply form as a page."""
    def test_a_discussion_form(self, app, world):
        response, soup = fetch(app, f"/community/{world['community'].link()}/submit/discussion", world['member'])
        assert response.status_code == 200 and is_ported(soup), response.status_code
        assert soup.find('h1').get_text() == 'Create post'
        kinds = soup.find('nav', attrs={'aria-label': 'Type of post'})
        assert kinds.find('a', attrs={'aria-current': 'page'}).get_text() == 'Discussion'
        form = soup.find('form', class_='m-compose')
        title = form.find('input', attrs={'name': 'title'})
        assert form.find('label', attrs={'for': title['id']}) and title.has_attr('required')
        assert form.find('input', attrs={'name': 'communities'})['value'] == str(world['community'].id)
        assert form['enctype'] == 'multipart/form-data'
        assert soup.find('html')['lang'] not in ('None', '')   # a member without an interface language

    @pytest.mark.parametrize('kind, expected', [('link', 'link_url'), ('image', 'image_file'), ('video', 'video_url'),
                                                ('poll', 'choice_1'), ('event', 'start_datetime')])
    def test_each_type_has_its_fields(self, app, world, kind, expected):
        _response, soup = fetch(app, f"/community/{world['community'].link()}/submit/{kind}", world['member'])
        assert soup.find(attrs={'name': expected}), kind

    def test_a_poll_keeps_choices_past_four_reachable(self, app, world):
        _response, soup = fetch(app, f"/community/{world['community'].link()}/submit/poll", world['member'])
        more = soup.find('fieldset', id='pollChoicesFieldset').find('details')
        assert more and more.find(attrs={'name': 'choice_5'})

    def test_a_failed_submit_is_summarised(self, app, world):
        from tests.test_admin_site_profile import csrf
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        response = client.post(f"/community/{world['community'].link()}/submit/discussion",
                               data={'csrf_token': token, 'title': '', 'communities': world['community'].id})
        soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
        summary = soup.find(class_='m-error-summary')
        assert summary and summary.find('a', href='#title')

    def test_choosing_a_community(self, app, world):
        response, soup = fetch(app, '/add_post', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('a', href=f"/add_post?community={world['community'].id}")

    def test_replying_on_a_page_of_its_own(self, app, world):
        from tests.factories import make_post_reply
        reply = make_post_reply(world['post'], world['member'], body='answer me')
        reply.body_html = '<p>answer me</p>'
        db.session.commit()
        response, soup = fetch(app, f"/post/{world['post'].id}/comment/{reply.id}/reply", world['member'])
        assert response.status_code == 200 and is_ported(soup)
        assert 'answer me' in soup.find('blockquote', class_='m-quote').get_text()
        assert soup.find('textarea', attrs={'name': 'body'})


class TestSearch:
    """The search page: its form, the results keeping the query, and what it says when nothing matches."""
    def test_the_start_page(self, app, world):
        response, soup = fetch(app, '/search')
        assert response.status_code == 200 and is_ported(soup)
        form = soup.find('form', class_='m-search-form')
        assert form['method'] == 'get' and form['action'] == '/search'
        for control in form.find_all(['input', 'select']):
            if control.get('type') in ('hidden', 'radio', 'checkbox'):
                continue
            assert form.find('label', attrs={'for': control['id']}), control.get('name')
        assert [r['value'] for r in form.find_all('input', attrs={'name': 'search_for'})] == ['posts', 'comments', 'communities', 'people']
        assert soup.find('dl', class_='m-examples')

    def test_results_keep_the_query(self, app, world):
        response, soup = fetch(app, '/search?q=bench')
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('h1').get_text().startswith('Search results')
        assert soup.find('main').find('details').find('input', id='search_term')['value'] == 'bench'

    def test_no_comments_says_so(self, app, world):
        _response, soup = fetch(app, '/search?q=zzzznothing&search_for=comments')
        assert soup.find(string='No comments match your search.') and not soup.find(string='No posts match your search.')


class TestNotifications:
    """The notifications page has a row for every type of notification, and marking one read answers with its row."""
    def notify(self, world, notif_type, subtype=None, **targets):
        """A notification of this type for the member; `targets` replaces keys of the usual ones."""
        from app.models import Notification
        base = {'gen': '0', 'post_id': world['post'].id, 'post_title': 'THE BENCH', 'author_user_name': 'member',
                'community_name': 'woodworking', 'comment_body': 'a **reply**', 'post_body': 'a body',
                'orig_post_title': 'REPORTED', 'orig_post_body': 'bad', 'suspect_user_user_name': 'member',
                'parent_reply_body': 'parent', 'topic_name': 'Crafts', 'topic_machine_name': 'crafts',
                'feed_name': 'Feedy', 'feed_link': None, 'reason': 'spam', 'orig_comment_body': 'nasty'}
        base.update(targets)
        notification = Notification(title=f'type {notif_type}', user_id=world['member'].id, author_id=world['member'].id,
                                    notif_type=notif_type, subtype=subtype, targets=base)
        db.session.add(notification)
        db.session.commit()
        return notification

    def test_every_classic_type_has_a_modern_row(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent / 'app' / 'templates'
        classic = {p.name for p in (root / 'user' / 'notifs').glob('*.html')} - {'_time_and_buttons.html'}
        modern = {p.name for p in (root / 'ui' / 'modern' / 'user' / 'notifs').glob('*.html')}
        assert classic <= modern, classic - modern   # a type added upstream needs its modern row

    def test_the_list(self, app, world):
        made = [self.notify(world, t) for t in (0, 1, 2, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 40, 41, 42, 999)]
        made += [self.notify(world, 3), self.notify(world, 4), self.notify(world, 6, 'comment_mention'),
                 self.notify(world, 6, 'post_mention'), self.notify(world, 6, 'community_move_request')]
        made += [self.notify(world, 20, kind) for kind in ('post_reported', 'user_reported', 'comment_reported',
                                                           'post_from_suspicious_domain', 'post_with_suspicious_image',
                                                           'chat_conversation_reported')]
        old = self.notify(world, 1, gen='1')
        response, soup = fetch(app, '/notifications', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        rows = soup.find('ol', class_='m-notifs').find_all('li', class_='m-notif')
        assert len(rows) == len(made) + 1
        assert all('m-notif-unread' in row['class'] and row.find(class_='m-mark-new') for row in rows)
        reply = soup.find('li', id=f'notification_{made[17].id}')
        assert reply.find('details', class_='m-notif-preview').find('strong').get_text() == 'reply'
        report = soup.find('li', id=f'notification_{made[22].id}')
        assert 'Post Reported' in report.find(class_='m-notif-heading').get_text()
        assert soup.find('li', id=f'notification_{old.id}')
        filters = soup.find('nav', attrs={'aria-label': 'Filter notifications'})
        assert filters.find('a', attrs={'aria-current': 'page'}).get_text() == 'All'
        assert soup.find('form', action=lambda a: a and a.startswith('/notifications/all_read'))

    def test_marking_read_returns_the_modern_row(self, app, world):
        from tests.test_admin_site_profile import csrf
        notification = self.notify(world, 1)
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        response = client.post(f'/notification/{notification.id}/read', data={'csrf_token': token},
                               headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        row = BeautifulSoup(response.get_data(as_text=True), 'html.parser').find('li')
        assert 'm-notif-unread' not in row['class'] and row.find('button', string='Mark as unread')

    def test_nothing_yet(self, app, world):
        _response, soup = fetch(app, '/notifications', world['member'])
        assert soup.find(string='No notifications to show.')


class TestSettings:
    """The settings and profile forms have every control of classic's, and what cannot be undone asks first."""
    def names(self, soup):
        """The names of the controls in the page's main form."""
        form = next(f for f in soup.find_all('form') if f.find(attrs={'name': 'submit'}) or f.find('button', attrs={'name': 'submit'}))
        return {c['name'] for c in form.find_all(['input', 'select', 'textarea', 'button']) if c.get('name')}

    @pytest.mark.parametrize('path', ['/user/settings', '/u/{link}/profile'])
    def test_every_classic_control_is_here(self, app, world, path, monkeypatch):
        monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # classic's forms render their own token
        path = path.format(link=world['member'].link())
        configure(default_ui='classic', offer_modern_ui=True)
        _response, classic = fetch(app, path, world['member'])
        configure(default_ui='modern')
        response, modern = fetch(app, path, world['member'])
        assert response.status_code == 200 and is_ported(modern)
        assert self.names(classic) - {'csrf_token'} <= self.names(modern), self.names(classic) - self.names(modern)
        assert len(modern.find_all('h1')) == 1
        assert modern.find('nav', attrs={'aria-label': 'Settings pages'}).find('a', attrs={'aria-current': 'page'})

    def test_the_settings_sections_and_the_interface_choice(self, app, world):
        _response, soup = fetch(app, '/user/settings', world['member'])
        assert [a['href'] for a in soup.find('nav', attrs={'aria-label': 'Settings sections'}).find_all('a')] == \
            ['#privacy', '#feed', '#appearance', '#email', '#time']
        assert soup.find('section', id='appearance').find('select', attrs={'name': 'ui'})

    def test_the_irreversible_actions_ask_first(self, app, world):
        _response, soup = fetch(app, f"/u/{world['member'].link()}/profile", world['member'])
        zones = soup.find_all('details', class_='m-danger-zone')
        assert [z.find('form')['action'] for z in zones] == ['/community/leave_all', '/delete_account']
        assert all(not z.has_attr('open') for z in zones)
        assert 'permanently delete' in zones[1].get_text()

    def test_removing_the_picture_goes_back_without_scripts(self, app, world):
        from tests.test_admin_site_profile import csrf
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        token = csrf(app, client)
        forget_login()
        here = f"https://test.piefed.local/u/{world['member'].link()}/profile"
        for route in ('/user/remove_avatar', '/user/remove_cover'):
            response = client.post(route, data={'csrf_token': token, 'back': '1'}, headers={'Referer': here})
            assert (route, response.status_code, response.location) == (route, 302, here)
