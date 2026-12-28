"""The modern component library (app/templates/ui/modern/_components/) and the partials built from it.

Those tested are rendered on their own, with the context a page gives them, and their branches are looked at: what a
viewer sees signed out and signed in, what their settings hide or blur, and that a hidden score leaves no number behind.
"""
from datetime import timedelta

import flask
import pytest
from bs4 import BeautifulSoup
from flask_login import login_user

from app import db
from app.constants import (POST_TYPE_ARTICLE, POST_TYPE_EVENT, POST_TYPE_GALLERY, POST_TYPE_IMAGE, POST_TYPE_LINK,
                           POST_TYPE_POLL, POST_TYPE_VIDEO)
from app.models import File, default_config
from app.storefront import clear_domain_cache
from app.utils import utcnow
from tests.test_post_actions import a_reply, env  # noqa: F401  (env is a fixture)

pytestmark = pytest.mark.usefixtures('site')

TEASER = 'ui/modern/post/_post_teaser.html'


def scores(value):
    """Set when the default domain shows scores."""
    row = default_config()
    row.show_scores = value
    db.session.commit()
    clear_domain_cache()


def render(app, name, user=None, **context):
    """A template's parsed HTML, rendered for `user` or a visitor."""
    with app.test_request_context('/'):
        if user is not None:
            login_user(user)
        return BeautifulSoup(flask.render_template(name, **context), 'html.parser')


def macro(app, source, user=None, **context):
    """Parsed HTML of an inline template, for calling a component's macro."""
    with app.test_request_context('/'):
        if user is not None:
            login_user(user)
        html = flask.render_template_string(source, **context)
    return BeautifulSoup(html, 'html.parser')


def link(soup, text):
    """The link whose visible text, icons and hidden words aside, starts with `text`."""
    return next((a for a in soup.find_all('a') if a.get_text(' ', strip=True).startswith(text)), None)


def card(app, post, user=None, **context):
    """The post card with a feed's context; `context` replaces any of it."""
    base = {'post': post, 'show_post_community': True, 'recently_upvoted': [], 'recently_downvoted': [],
            'content_filters': {}, 'reported_posts': [], 'joined_communities': [], 'moderated_community_ids': []}
    base.update(context)
    return render(app, TEASER, user, **base)


class TestVote:
    """The vote control: arrows, pressed state and score."""
    def control(self, app, item, user=None, kind='post', up=(), down=(), **kwargs):
        """The control for `item`; `up` and `down` are the ids the viewer has voted on."""
        source = ("{% from 'ui/modern/_components/vote.html' import vote with context %}"
                  "{{ vote(item, kind, up, down, item.community, label='THE ITEM', **kwargs) }}")
        return macro(app, source, user, item=item, kind=kind, up=sorted(up), down=sorted(down), kwargs=kwargs)

    def test_a_member_gets_two_forms_that_work_without_scripts(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        soup = self.control(app, post, outsider)
        forms = soup.find_all('form')
        assert [f['action'] for f in forms] == [f'/post/{post.id}/upvote/default', f'/post/{post.id}/downvote/default']
        for form in forms:
            assert form['method'] == 'post' and form['hx-post'] == form['action']
            assert form.find('input', attrs={'name': 'csrf_token'})['value']
            assert form.find('input', attrs={'name': 'back'})['value'] == '1'
        assert soup.find('button', class_='m-vote-up')['aria-label'] == 'Upvote: THE ITEM'
        assert soup.find('button', class_='m-vote-up')['aria-pressed'] == 'false'

    def test_the_pressed_state_follows_the_viewers_votes(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        soup = self.control(app, post, outsider, up=[post.id])
        assert soup.find('button', class_='m-vote-up')['aria-pressed'] == 'true'
        assert soup.find(class_='m-vote')['data-voted'] == 'up'
        soup = self.control(app, post, outsider, down=[post.id])
        assert soup.find('button', class_='m-vote-down')['aria-pressed'] == 'true'
        assert soup.find(class_='m-vote')['data-voted'] == 'down'

    def test_a_visitor_is_asked_to_log_in(self, app, env):  # noqa: F811
        _client, _community, post, *_rest = env
        soup = self.control(app, post)
        assert not soup.find('form')
        login = soup.find('a', class_='m-vote-button')
        assert login['href'].startswith('/auth/login') and 'Log in to vote' in login.get_text()

    def test_voting_turned_off_shows_no_buttons(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        assert not self.control(app, post, outsider, disable_voting=True).find(['form', 'a'])
        assert not self.control(app, post, None, disable_voting=True).find(['form', 'a'])

    def test_an_unverified_member_is_sent_to_log_in_as_a_visitor_is(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        outsider.verified = False
        db.session.commit()
        assert not self.control(app, post, outsider).find('form')

    def test_a_comment_posts_to_the_comment_routes(self, app, env):  # noqa: F811
        _client, _community, post, _mod, author, outsider = env
        reply = a_reply(post, author)
        soup = self.control(app, reply, outsider, kind='comment')
        assert soup.find('form')['action'] == f'/comment/{reply.id}/upvote/default'
        assert soup.find(class_='m-vote')['id'] == f'm-vote-comment-{reply.id}'

    def test_the_score_shows_always_by_default(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        post.up_votes, post.down_votes = 1234, 4
        db.session.commit()
        assert self.control(app, post, outsider).find(class_='m-score').get_text(' ', strip=True).startswith('1.2k')
        assert self.control(app, post).find(class_='m-score')

    def test_a_hidden_score_leaves_no_trace(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        post.up_votes, post.down_votes = 777, 0
        db.session.commit()
        scores('after_vote')
        for user in (outsider, None):
            soup = self.control(app, post, user)
            assert not soup.find(class_='m-score') and '777' not in str(soup)
        assert '777' in str(self.control(app, post, outsider, up=[post.id]))

    def test_the_partials_render_the_control(self, app, env):  # noqa: F811
        _client, community, post, _mod, author, outsider = env
        for name in ('ui/modern/post/_post_voting_buttons.html', 'ui/modern/post/_post_voting_buttons_masonry.html'):
            soup = render(app, name, outsider, post=post, community=community, recently_upvoted=[post.id],
                          recently_downvoted=[])
            assert soup.find(id=f'm-vote-post-{post.id}').find('button', attrs={'aria-pressed': 'true'})
        reply = a_reply(post, author)
        soup = render(app, 'ui/modern/post/_comment_voting_buttons.html', outsider, comment=reply, community=community,
                      recently_upvoted_replies=[], recently_downvoted_replies=[reply.id])
        assert soup.find(id=f'm-vote-comment-{reply.id}').find('button', class_='m-vote-down')['aria-pressed'] == 'true'


class TestPeople:
    """A person's name with the marks beside it, avatars and community links."""
    def name(self, app, who, viewer=None, **kwargs):
        """The `username` macro for `who`, as `viewer` sees it."""
        source = ("{% from 'ui/modern/_components/people.html' import username with context %}"
                  "{{ username(who, **kwargs) }}")
        return macro(app, source, viewer, who=who, kwargs=kwargs)

    def marks(self, soup):
        """The text of each mark, in order."""
        return [mark.get_text(' ', strip=True) for mark in soup.find_all(class_='m-mark')]

    def test_a_plain_local_name(self, app, env):  # noqa: F811
        _client, _community, _post, _mod, author, _outsider = env
        author.created = utcnow() - timedelta(days=60)
        db.session.commit()
        soup = self.name(app, author)
        assert soup.find('a')['href'] == f'/u/{author.link()}' and not soup.find(class_='m-name-domain')
        assert self.marks(soup) == []

    def test_every_mark_is_words(self, app, env):  # noqa: F811
        _client, _community, _post, mod, author, outsider = env
        author.created = utcnow()
        author.bot = True
        author.reputation = -20
        db.session.commit()
        soup = self.name(app, author, outsider, op_id=author.id, mod_ids=[author.id], user_notes={author.id: 'met at the fair'},
                         pronouns='they/them')
        assert self.marks(soup) == ['they/them', 'OP', 'Mod', 'New here', 'Bot', 'Very low reputation',
                                    'Your note: met at the fair']

    def test_flair_wins_over_pronouns_and_a_reposter_is_named(self, app, env):  # noqa: F811
        _client, _community, _post, _mod, author, outsider = env
        author.created = utcnow() - timedelta(days=60)
        author.reposter = True
        author.reputation = -5
        db.session.commit()
        marks = self.marks(self.name(app, author, outsider, flair='Carpenter', pronouns='she/her'))
        assert marks == ['Carpenter', 'Reposter', 'Low reputation']

    def test_pronouns_already_in_the_name_are_not_repeated(self, app, env):  # noqa: F811
        _client, _community, _post, _mod, author, _outsider = env
        author.title = 'Sam (they/them)'
        author.created = utcnow() - timedelta(days=60)
        db.session.commit()
        assert self.marks(self.name(app, author, pronouns='they/them')) == []

    def test_your_own_name_has_no_warnings_about_you(self, app, env):  # noqa: F811
        _client, _community, _post, _mod, author, _outsider = env
        author.reputation = -20
        author.created = utcnow() - timedelta(days=60)
        db.session.commit()
        assert self.marks(self.name(app, author, author, user_notes={author.id: 'me'})) == []

    def test_a_remote_and_a_bluesky_account(self, app, env):  # noqa: F811
        from tests.factories import make_instance, make_user
        remote = make_user(make_instance('far.example'), 'faraway')
        remote.created = utcnow() - timedelta(days=60)
        sky = make_user(make_instance('bsky.app'), 'someone.bsky.social')
        sky.created = utcnow() - timedelta(days=60)
        db.session.commit()
        assert self.name(app, remote).find(class_='m-name-domain').get_text() == '@far.example'
        soup = self.name(app, sky)
        assert soup.find('a').get_text(strip=True) == '@someone.bsky.social' and self.marks(soup) == ['Bluesky']
        sky.title = 'Some One'
        db.session.commit()
        assert self.name(app, sky).find('a').get_text(strip=True) == 'Some One'

    def test_a_deleted_account(self, app, env):  # noqa: F811
        from tests.factories import make_admin
        _client, _community, _post, _mod, author, outsider = env
        author.deleted = True
        db.session.commit()
        soup = self.name(app, author, outsider)
        assert soup.get_text(strip=True) == '[deleted]' and not soup.find('a')
        assert self.name(app, author, make_admin(outsider)).find('a')['href'] == f'/u/{author.link()}'

    def test_avatars_and_community_links(self, app, env):  # noqa: F811
        _client, community, _post, _mod, author, _outsider = env
        source = ("{% from 'ui/modern/_components/people.html' import avatar, community_link with context %}"
                  "{{ avatar(who) }}{{ avatar(place, 'small') }}{{ community_link(place) }}")
        soup = macro(app, source, who=author, place=community)
        first, second = soup.find_all(class_='m-avatar')
        assert first['aria-hidden'] == 'true' and first.get_text() == author.display_name()[:1].upper()
        assert 'm-avatar-small' in second['class']
        assert soup.find('a', class_='m-community-link')['href'] == f'/c/{community.link()}'


class TestPostCard:
    """The card a post has in a feed."""
    def test_a_discussion(self, app, env):  # noqa: F811
        _client, community, post, _mod, author, outsider = env
        post.type = POST_TYPE_ARTICLE
        post.reply_count = 3
        db.session.commit()
        soup = card(app, post, outsider)
        article = soup.find('article', id=f'post_{post.id}')
        assert article['aria-labelledby'] == f'post_title_{post.id}'
        title = article.find(id=f'post_title_{post.id}')
        assert title.get_text() == 'THETITLE' and title.find_parent('h3')
        assert article.find('a', class_='m-community-link')
        assert article.find(class_='m-post-preview').get_text(strip=True) == 'THEBODY'
        assert link(article, '3 comments')
        assert article.find(id=f'm-vote-post-{post.id}')
        menu = article.find('details', class_='m-menu')
        assert menu.find('a')['href'] == f'/post/{post.id}/options_menu'   # without scripts
        assert menu.find(attrs={'hx-get': f'/post/{post.id}/options_menu'})

    def test_a_link_shows_its_domain_and_opens_it(self, app, env):  # noqa: F811
        from tests.factories import make_domain
        _client, _community, post, *_rest = env
        domain = make_domain('news.example')
        domain.post_warning = 'Known for misleading headlines'
        post.type, post.url, post.domain_id = POST_TYPE_LINK, 'https://news.example/story', domain.id
        db.session.commit()
        soup = card(app, post)
        assert soup.find('a', class_='m-chip-quiet')['href'] == f'/d/{domain.id}'
        assert soup.find(string='Known for misleading headlines')
        assert soup.find('a', href='https://news.example/story')['rel'] == ['nofollow', 'ugc']

    def test_media_types(self, app, env):  # noqa: F811
        _client, _community, post, *_rest = env
        image = File(source_url='https://test.piefed.local/static/x.png', file_path='app/static/x.png', width=10,
                     height=10, alt_text='a picture')
        db.session.add(image)
        db.session.commit()
        post.image_id = image.id
        post.type = POST_TYPE_IMAGE
        db.session.commit()
        assert card(app, post).find('img', alt='a picture')
        assert not card(app, post, low_bandwidth=True).find('img')
        post.type, post.gallery_count = POST_TYPE_GALLERY, 4
        db.session.commit()
        assert card(app, post).find(string='4 images')
        post.type, post.url = POST_TYPE_VIDEO, 'https://test.piefed.local/clip.webm'
        db.session.commit()
        video = card(app, post).find('video')
        assert video.find('source')['type'] == 'video/webm' and video['poster']
        post.url = 'https://videos.example/w/abc'
        db.session.commit()
        assert link(card(app, post), 'Watch')
        post.type = POST_TYPE_POLL
        db.session.commit()
        assert link(card(app, post), 'Vote in the poll')

    def test_an_event_shows_when_it_starts(self, app, env, template_global):  # noqa: F811
        _client, _community, post, *_rest = env
        post.type = POST_TYPE_EVENT
        db.session.commit()
        start = utcnow().replace(year=2030, month=1, day=2, hour=3, minute=4, second=0)
        template_global('get_event_start', lambda post_id: start)
        assert card(app, post).find(class_='m-post-link').find('time')['datetime'] == '2030-01-02T03:04:00Z'

    @pytest.mark.usefixtures('nsfw_shown')
    def test_marks_flair_and_warnings(self, app, env):  # noqa: F811
        from app.models import CommunityFlair
        _client, community, post, *_rest = env
        flair = CommunityFlair(community_id=community.id, flair='Restoration', text_color='#000000',
                               background_color='#ffeecc')
        db.session.add(flair)
        post.flair.append(flair)
        post.nsfw = post.nsfl = post.ai_generated = post.sticky = post.local_only = post.deleted = True
        post.visibility = 'followers'
        db.session.commit()
        soup = card(app, post, reported_posts=[post.id])
        chips = [chip.get_text(strip=True) for chip in soup.find_all(class_=['m-chip', 'm-mark'])]
        for expected in ('Restoration', 'NSFW', 'NSFL', 'AI generated', 'Reported', 'Deleted', 'Local',
                         'Followers only', 'Pinned'):
            assert expected in chips, expected
        assert soup.find('a', class_='m-flair')['href'].endswith('?flair=Restoration')

    def test_a_keyword_filtered_post_is_not_rendered(self, app, env, monkeypatch):  # noqa: F811
        from app.models import Post
        _client, _community, post, *_rest = env
        monkeypatch.setattr(Post, 'blocked_by_content_filter', lambda self, filters, user_id: '-1')
        assert not card(app, post).find('article')

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_post_the_viewers_settings_hide_is_folded(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        outsider.hide_nsfw = 3
        post.nsfw = True
        db.session.commit()
        folded = card(app, post, outsider).find('details', class_='m-filtered')
        assert folded.find('summary').get_text(strip=True).startswith('Hidden by your filters')
        assert folded.find(class_='m-post-title')

    def test_a_keyword_match_names_the_keyword(self, app, env, monkeypatch):  # noqa: F811
        from app.models import Post
        _client, _community, post, *_rest = env
        monkeypatch.setattr(Post, 'blocked_by_content_filter', lambda self, filters, user_id: 'spoilers')
        assert 'spoilers' in card(app, post).find('summary').get_text()

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blurred_post_needs_a_reveal(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        outsider.hide_nsfw = 2
        post.nsfw = True
        db.session.commit()
        blur = card(app, post, outsider).find('details', class_='m-blur')
        assert blur.find(class_='m-post-preview')

    def test_a_microblog_post_is_named_for_its_author(self, app, env):  # noqa: F811
        from tests.factories import make_community, make_post
        _client, _community, _post, _mod, author, _outsider = env
        post = make_post(make_community('microblogs'), author, 'https://test.piefed.local/p/mb', microblog=True)
        soup = card(app, post)
        assert soup.find(id=f'post_title_{post.id}').get_text() == f'Post by {author.display_name()}'
        assert not soup.find('a', class_='m-community-link')

    def test_join_shows_for_a_community_the_viewer_is_not_in(self, app, env):  # noqa: F811
        _client, community, post, _mod, _author, outsider = env
        form = card(app, post, outsider, joined_communities=[-1]).find('form', action=f'/community/{community.link()}/subscribe')
        assert form.find('input', attrs={'name': 'csrf_token'})
        assert not card(app, post, outsider, joined_communities=[community.id]).find('form', action=f'/community/{community.link()}/subscribe')

    def test_awaiting_approval_shows_to_moderators(self, app, env):  # noqa: F811
        _client, community, post, mod, *_rest = env
        post.status = 0
        db.session.commit()
        assert card(app, post, mod, moderated_community_ids=[community.id]).find(string='Awaiting approval')
        assert not card(app, post).find(string='Awaiting approval')

    def test_reactions_and_crossposts(self, app, env):  # noqa: F811
        _client, _community, post, *_rest = env
        post.emoji_reactions = [{'token': '🎉', 'url': None, 'count': 2, 'authors': ['a', 'b']},
                                {'token': ':party:', 'url': 'https://emoji.example/party.png', 'count': 1,
                                 'authors': ['c']}]
        post.cross_posts = [99]
        db.session.commit()
        soup = card(app, post)
        assert [li.get_text(' ', strip=True) for li in soup.find('ul', class_='m-reactions').find_all('li')] == ['🎉 2', '1']
        assert link(soup, '1 crosspost')
        assert not card(app, post, low_bandwidth=True).find('ul', class_='m-reactions')


class TestComment:
    """One comment in a thread, with what folds, nests and locks it."""
    def tree(self, app, reply, user=None, children=(), **context):
        """The comment with a thread's context; `context` replaces any of it."""
        base = {'post_reply': reply, 'children': list(children), 'recently_upvoted_replies': [],
                'recently_downvoted_replies': [], 'THREAD_CUTOFF_DEPTH': 4, 'nonce': 'n0nce'}
        base.update(context)
        return render(app, 'ui/modern/post/_post_reply_teaser.html', user, **base)

    def test_a_comment_opens_and_names_its_author(self, app, env):  # noqa: F811
        _client, _community, post, _mod, author, outsider = env
        reply = a_reply(post, author, body='well said')
        soup = self.tree(app, reply, outsider)
        item = soup.find('li', id=f'comment_{reply.id}')
        details = item.find('details', class_='m-comment-fold')
        assert details.has_attr('open')
        assert 'OP' in [m.get_text() for m in item.find('header', class_='m-comment-head').find_all(class_='m-mark')]
        assert not item.find('summary').find('a')   # nothing interactive inside the fold's control (axe)
        assert details.find(class_='m-comment-body').get_text(strip=True) == 'well said'
        reply_link = link(details, 'Reply')
        assert reply_link['href'].endswith(f'/comment/{reply.id}/reply') and reply_link['hx-target'] == f'#reply_to_{reply.id}'
        assert details.find(id=f'm-vote-comment-{reply.id}')
        assert details.find(id=f'reply_to_{reply.id}') is not None

    def test_a_visitor_is_sent_to_log_in_to_reply(self, app, env):  # noqa: F811
        _client, _community, post, _mod, author, _outsider = env
        reply = a_reply(post, author)
        assert link(self.tree(app, reply), 'Reply')['href'].startswith('/auth/login')

    def test_low_scores_and_deleted_comments_start_folded(self, app, env):  # noqa: F811
        _client, _community, post, _mod, author, outsider = env
        reply = a_reply(post, author, score=-50, up_votes=0, down_votes=50)
        assert not self.tree(app, reply).find('details', class_='m-comment-fold').has_attr('open')
        assert self.tree(app, reply, no_collapse=True).find('details', class_='m-comment-fold').has_attr('open')
        gone = a_reply(post, author, deleted=True, deleted_by=author.id)
        soup = self.tree(app, gone, outsider)
        assert not soup.find('details', class_='m-comment-fold').has_attr('open')
        assert soup.find(string='Deleted by the author')
        gone.deleted_by = outsider.id
        db.session.commit()
        assert self.tree(app, gone, outsider).find(string='Deleted by a moderator')
        assert not self.tree(app, gone, outsider, show_deleted=True).find(string='Deleted by a moderator')

    def test_a_filtered_comment_says_why(self, app, env, template_global):  # noqa: F811
        _client, _community, post, _mod, author, outsider = env
        reply = a_reply(post, author)
        template_global('reply_filter_keyword', lambda reply: 'politics')
        soup = self.tree(app, reply, outsider)
        assert not soup.find('details', class_='m-comment-fold').has_attr('open') and soup.find(string='Filtered: politics')
        assert self.tree(app, reply, outsider, no_content_filter=True).find('details', class_='m-comment-fold').has_attr('open')

    def test_replies_nest_and_stop_at_the_cutoff(self, app, env):  # noqa: F811
        from app.visibility import RestrictedReply
        _client, _community, post, _mod, author, outsider = env
        parent, child = a_reply(post, author, body='parent'), a_reply(post, outsider, body='child')
        hidden = RestrictedReply(id=999999, depth=1, parent_id=parent.id, post_id=post.id)
        children = [{'comment': child, 'replies': []}, {'comment': hidden, 'replies': [], 'restricted': True}]
        soup = self.tree(app, parent, outsider, children=children)
        nested = soup.find('li', id=f'comment_{parent.id}').find('ol', class_='m-comments')
        assert nested.find('li', id=f'comment_{child.id}')
        assert nested.find('li', id='comment_999999').find(string='Visible to followers only')
        parent.depth = 9
        db.session.commit()
        cut = self.tree(app, parent, outsider, children=children)
        link = cut.find('a', string='Continue this thread')
        assert link['href'].endswith(f'/comment/{parent.id}#replies') and link['hx-target'] == f'#comment_{parent.id}'

    def test_a_restricted_comment_has_replies_and_a_cutoff_too(self, app, env):  # noqa: F811
        from app.visibility import RestrictedReply
        _client, _community, post, _mod, author, _outsider = env
        child = a_reply(post, author, body='under it')
        hidden = RestrictedReply(id=888888, depth=1, parent_id=None, post_id=post.id)
        context = {'post_reply': hidden, 'children': [{'comment': child, 'replies': []}], 'THREAD_CUTOFF_DEPTH': 4,
                   'recently_upvoted_replies': [], 'recently_downvoted_replies': [], 'nonce': 'n0nce'}
        soup = render(app, 'ui/modern/post/_post_reply_restricted.html', **context)
        assert soup.find('li', id=f'comment_{child.id}')
        context['post_reply'] = RestrictedReply(id=888888, depth=9, parent_id=None, post_id=post.id)
        soup = render(app, 'ui/modern/post/_post_reply_restricted.html', **context)
        assert soup.find('a', string='Continue this thread')

    def test_the_teaser_form_names_the_post_and_community(self, app, env):  # noqa: F811
        _client, community, post, _mod, author, _outsider = env
        reply = a_reply(post, author)
        context = self.tree(app, reply, teaser=True).find(class_='m-comment-context')
        assert 'THETITLE' in context.get_text() and context.find('a', class_='m-community-link')
        post.deleted = True
        db.session.commit()
        assert 'a deleted post' in self.tree(app, reply, teaser=True).find(class_='m-comment-context').get_text()

    def test_locked_banned_and_marked_comments(self, app, env):  # noqa: F811
        _client, community, post, mod, author, outsider = env
        reply = a_reply(post, author, distinguished=True, answer=True, local_only=True, edited_at=utcnow())
        post.comments_enabled = False
        db.session.commit()
        soup = self.tree(app, reply, outsider)
        assert soup.find(string='Locked') and not link(soup, 'Reply')
        marks = [m.get_text() for m in soup.find('header', class_='m-comment-head').find_all(class_='m-mark')]
        assert {'Mod', 'Chosen answer', 'Local'} <= set(marks)
        assert soup.find(class_='m-comment-time').get_text().startswith('edited')
        assert not self.tree(app, reply, outsider, banned_from_community=True).find('footer')


class TestPostMedia:
    """What a post shows above its text: an embed, a player, an image or an event."""
    def media(self, app, post, **context):
        """The media partial for this post."""
        return render(app, 'ui/modern/post/_post_media.html', post=post, **context)

    def test_embeds_have_titles_and_keep_classics_sources(self, app, env):  # noqa: F811
        _client, _community, post, *_rest = env
        post.type, post.url = POST_TYPE_VIDEO, 'https://vimeo.com/123'
        db.session.commit()
        frame = self.media(app, post).find('iframe')
        assert frame['src'] == 'https://player.vimeo.com/video/123' and frame['title'] == 'Video: THETITLE'
        for url, src in (('https://streamable.com/abc', 'https://streamable.com/e/abc'),
                         ('https://www.redgifs.com/watch/abc', 'https://www.redgifs.com/ifr/abc')):
            for kind in (POST_TYPE_VIDEO, POST_TYPE_LINK):
                post.type, post.url = kind, url
                db.session.commit()
                assert self.media(app, post).find('iframe')['src'] == src

    def test_direct_video_audio_and_youtube(self, app, env):  # noqa: F811
        _client, _community, post, *_rest = env
        post.type, post.url = POST_TYPE_VIDEO, 'https://test.piefed.local/a.mp4?x=1'
        db.session.commit()
        assert self.media(app, post, autoplay=True).find('video').has_attr('autoplay')
        post.type, post.url = POST_TYPE_LINK, 'https://test.piefed.local/a.mp3'
        db.session.commit()
        assert self.media(app, post).find('audio')['src'] == post.url
        post.url = 'https://test.piefed.local/a.webm'
        db.session.commit()
        assert self.media(app, post).find('source')['type'] == 'video/webm'
        post.url = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
        db.session.commit()
        assert 'youtube-nocookie.com/embed/' in self.media(app, post).find('iframe')['src']
        post.type, post.url = POST_TYPE_VIDEO, 'https://videos.example/videos/watch/abc'
        db.session.commit()
        assert self.media(app, post).find('iframe')

    def test_images_galleries_and_events(self, app, env):  # noqa: F811
        from types import SimpleNamespace
        _client, _community, post, *_rest = env
        post.type, post.url = POST_TYPE_IMAGE, 'https://images.example/x.png'
        db.session.commit()
        assert self.media(app, post).find('img')['src'] == 'https://images.example/x.png'
        image = File(source_url='https://test.piefed.local/static/y.png', file_path='app/static/y.png', width=100,
                     height=400)
        db.session.add(image)
        db.session.commit()
        post.image_id = image.id
        db.session.commit()
        assert not self.media(app, post).find('img').has_attr('srcset')   # portrait: no srcset
        post.type = POST_TYPE_EVENT
        db.session.commit()
        event = SimpleNamespace(start=utcnow(), end=utcnow(), online=False, online_link='', more_info_url='https://e.example',
                                max_attendees=20, join_mode='free', location=SimpleNamespace(address='1 Main St',
                                                                                            city='Town', country='Land'))
        soup = self.media(app, post, event=event)
        assert [dt.get_text() for dt in soup.find_all('dt')] == ['When', 'Location', 'More information',
                                                                 'Max attendees', 'Join mode']
        event.online, event.online_link = True, 'https://meet.example/x'
        assert self.media(app, post, event=event).find('a', href='https://meet.example/x')
        post.deleted = True
        db.session.commit()
        assert not self.media(app, post, event=event).find(['dl', 'img'])


class TestPoll:
    """The poll in a post, before and after voting."""
    def poll(self, app, post, user=None, **context):
        """The poll partial for two choices with four votes; `context` replaces any of it."""
        from types import SimpleNamespace
        choices = [SimpleNamespace(id=1, choice_text='Oak', percentage=lambda total: 75),
                   SimpleNamespace(id=2, choice_text='Ash', percentage=lambda total: 25)]
        base = {'post': post, 'poll_choices': choices, 'poll_total_votes': 4, 'has_voted': False,
                'poll_finished': False, 'poll_results': False,
                'poll_data': SimpleNamespace(mode='single', end_poll=utcnow())}
        base.update(context)
        return render(app, 'ui/modern/post/_poll.html', user, **base)

    def test_a_member_votes_with_a_form_and_can_peek(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        soup = self.poll(app, post, outsider)
        form = soup.find('form', class_='m-poll-form')
        assert form['action'] == f'/poll/{post.id}/vote' and form['method'] == 'post'
        assert [r['type'] for r in form.find_all('input', attrs={'name': 'poll_choice'})] == ['radio', 'radio']
        assert soup.find('details', class_='m-poll-peek').find(string='Oak')
        multi = self.poll(app, post, outsider, poll_data=__import__('types').SimpleNamespace(mode='multiple', end_poll=utcnow()))
        assert len(multi.find_all('input', attrs={'name': 'poll_choice[]', 'type': 'checkbox'})) == 2

    def test_a_visitor_is_sent_to_log_in(self, app, env):  # noqa: F811
        _client, _community, post, *_rest = env
        form = self.poll(app, post).find('form')
        assert form['action'] == '/auth/login' and form['method'] == 'get'
        assert not self.poll(app, post, poll_total_votes=0).find('details')

    def test_results_after_voting_or_closing(self, app, env):  # noqa: F811
        _client, _community, post, _mod, _author, outsider = env
        for state in ({'has_voted': True}, {'poll_results': True}):
            soup = self.poll(app, post, outsider, **state)
            assert not soup.find('form') and soup.find(class_='m-poll-share').get_text() == '75%'
        closed = self.poll(app, post, outsider, poll_finished=True, poll_total_votes=0)
        assert closed.find(string='The poll has finished, yet no votes were cast.')


class TestFormFields:
    """A form's fields through the shared macro: labels, hints and errors."""
    def form(self, app, **errors):
        """The reply form with these errors on its fields."""
        from app.post.forms import NewReplyForm
        with app.test_request_context('/'):
            form = NewReplyForm(meta={'csrf': False})
            form.language_id.choices = [(1, 'English')]
            for name, messages in errors.items():
                getattr(form, name).errors = messages
            source = ("{% from 'ui/modern/_components/form.html' import field, errors_summary with context %}"
                      "{{ errors_summary(form) }}{{ field(form.body, hint='Be kind') }}{{ field(form.notify_author) }}"
                      "{{ field(form.language_id) }}{{ field(form.submit, wrap='m-wide') }}")
            return BeautifulSoup(flask.render_template_string(source, form=form), 'html.parser')

    def test_labels_hints_and_required(self, app):
        soup = self.form(app)
        body = soup.find('textarea', id='body')
        assert soup.find('label', attrs={'for': 'body'}) and body.has_attr('required')
        assert body['aria-describedby'] == 'body-hint' and soup.find(id='body-hint').get_text() == 'Be kind'
        assert 'm-textarea' in body['class']
        box = soup.find('input', id='notify_author')
        assert box['type'] == 'checkbox' and box.find_parent('label') and not box.has_attr('required')
        assert soup.find('select', id='language_id')
        submit = soup.find('button', attrs={'type': 'submit'})
        assert submit.get_text() == 'Comment' and 'm-wide' in submit['class']
        assert not soup.find(class_='m-error-summary')

    def test_errors_are_tied_and_summarised(self, app):
        soup = self.form(app, body=['This field is required.'], notify_author=['Odd'])
        body = soup.find('textarea', id='body')
        assert body['aria-invalid'] == 'true' and body['aria-describedby'] == 'body-hint body-errors'
        assert soup.find(id='body-errors').get_text(strip=True) == 'This field is required.'
        assert soup.find(id='notify_author-errors')
        summary = soup.find(class_='m-error-summary')
        assert [a['href'] for a in summary.find_all('a')] == ['#body', '#notify_author']
        assert summary.find('h2').get_text() == 'There are 2 problems with this form'
