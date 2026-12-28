"""What `Post` says about itself: its ActivityPub id and local path (`generate_ap_id`, `generate_slug`), the tags it
publishes, whether its image is blurred, its relative time, and its PeerTube embed URL.
Peers store the ActivityPub id as the post's identity, so it must never change once it is set.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import Community, CommunityFlair, Emoji, Post, Site, Tag, utcnow
from tests.factories import (make_community, make_community_flair, make_community_member,
                             make_post, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('slugland')
    author = make_user(api_baseline.instance_local, 'slugauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://test.piefed.local/p/1',
                     title='A Post With A Title')
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author, post=post,
                           baseline=api_baseline)


class TestTheUrlAPostGets:
    """`Post.generate_ap_id` and `Post.generate_slug`, in each url format a community can choose."""

    def _fresh(self, env, title='A Post With A Title', ap_id=None, slug=None):
        post = make_post(env.community, env.author,
                         ap_id='https://test.piefed.local/p/placeholder', title=title)
        post.ap_id = ap_id
        post.slug = slug
        db.session.commit()
        return post

    def test_a_friendly_community_gets_a_readable_id_and_path(self, env):
        """A community with no `post_url_type` gets this shape."""
        env.community.post_url_type = None
        db.session.commit()
        post = self._fresh(env)

        post.generate_ap_id(env.community)

        assert post.ap_id == (f'{env.app.config["SERVER_URL"]}/c/{env.community.name}'
                              f'@{env.community.ap_domain}/p/{post.id}/'
                              'a-post-with-a-title')
        assert post.slug == (f'/c/{env.community.name}@{env.community.ap_domain}'
                             f'/p/{post.id}/a-post-with-a-title')

    def test_a_community_asking_for_the_old_shape_gets_it(self, env):
        env.community.post_url_type = 'legacy'
        db.session.commit()
        post = self._fresh(env)

        post.generate_ap_id(env.community)

        assert post.ap_id == f'{env.app.config["SERVER_URL"]}/post/{post.id}'
        assert post.slug == f'/post/{post.id}'

    def test_a_title_that_cannot_be_slugified_falls_back(self, env):
        """Punctuation, for example, leaves an empty slug."""
        env.community.post_url_type = None
        db.session.commit()
        post = self._fresh(env, title='!!! ???')

        post.generate_ap_id(env.community)

        assert post.ap_id == f'{env.app.config["SERVER_URL"]}/post/{post.id}'
        assert post.slug == f'/post/{post.id}'

    def test_an_existing_id_is_never_rewritten(self, env):
        """Peers have stored the id: rewriting it would orphan the replies and votes that name it."""
        env.community.post_url_type = None
        db.session.commit()
        post = self._fresh(env, ap_id='https://peer.example/p/999',
                           slug='/post/whatever')

        post.generate_ap_id(env.community)

        assert post.ap_id == 'https://peer.example/p/999'
        assert post.slug == '/post/whatever'

    @pytest.mark.parametrize('placeholder', ['', 'abcdefghij'])
    def test_a_placeholder_id_is_replaced(self, env, placeholder):
        """Ten characters is a `gibberish(10)` placeholder, written before the row has an id."""
        env.community.post_url_type = None
        db.session.commit()
        post = self._fresh(env, ap_id=placeholder)

        post.generate_ap_id(env.community)

        assert post.ap_id == (f'{env.app.config["SERVER_URL"]}/c/{env.community.name}'
                              f'@{env.community.ap_domain}/p/{post.id}/'
                              'a-post-with-a-title')

    def test_generate_slug_sets_the_path_without_touching_the_id(self, env):
        """A remote post arrives with its ap_id and needs only a local path."""
        env.community.post_url_type = None
        db.session.commit()
        post = self._fresh(env, ap_id='https://peer.example/p/999')

        post.generate_slug(env.community)

        assert post.ap_id == 'https://peer.example/p/999'
        assert post.slug == f'/c/{env.community.link()}/p/{post.id}/a-post-with-a-title'

    def test_generate_slug_honours_the_old_shape_too(self, env):
        env.community.post_url_type = 'legacy'
        db.session.commit()
        post = self._fresh(env, ap_id='https://peer.example/p/999')

        post.generate_slug(env.community)

        assert post.slug == f'/post/{post.id}'

    def test_generate_slug_leaves_an_existing_path_alone(self, env):
        env.community.post_url_type = None
        db.session.commit()
        post = self._fresh(env, ap_id='https://peer.example/p/999',
                           slug='/post/already-here')

        post.generate_slug(env.community)

        assert post.slug == '/post/already-here'

    def test_a_title_that_cannot_be_slugified_still_gets_a_path(self, env):
        env.community.post_url_type = None
        db.session.commit()
        post = self._fresh(env, title='!!! ???', ap_id='https://peer.example/p/999')

        post.generate_slug(env.community)

        assert post.slug == f'/post/{post.id}'


class TestTheTagsAPostPublishes:
    """`tags_for_activitypub` builds the `tag` array peers receive: flair, hashtags and custom emoji."""

    def test_flair_is_published_with_its_colours(self, env):
        """`blur_images` asks other Lemmy-compatible instances to blur the image too."""
        flair = make_community_flair(env.community, 'Spoilers')
        flair.text_color = '#ffffff'
        flair.background_color = '#000000'
        flair.blur_images = True
        env.post.flair.append(flair)
        db.session.commit()

        tags = env.post.tags_for_activitypub()

        entry = next(t for t in tags if t['type'] == 'lemmy:CommunityTag')
        assert entry['display_name'] == 'Spoilers'
        assert entry['text_color'] == '#ffffff'
        assert entry['background_color'] == '#000000'
        assert entry['blur_images'] is True

    def test_a_hashtag_is_published_with_a_link_to_this_instance(self, env):
        tag = Tag(name='books', display_as='Books')
        db.session.add(tag)
        db.session.commit()
        env.post.tags.append(tag)
        db.session.commit()

        tags = env.post.tags_for_activitypub()

        entry = next(t for t in tags if t['type'] == 'Hashtag')
        assert entry['name'] == '#books'
        assert entry['href'] == f'{env.app.config["SERVER_URL"]}/tag/books'

    def test_an_emoji_used_in_the_body_is_published(self, env):
        """A peer needs the image URL to render the token."""
        db.session.add(Emoji(token=':partyparrot:',
                             url='https://test.piefed.local/e.png', instance_id=1))
        env.post.body = 'hello :partyparrot: world'
        db.session.commit()

        tags = env.post.tags_for_activitypub()

        entry = next(t for t in tags if t['type'] == 'Emoji')
        assert entry['name'] == ':partyparrot:'
        assert entry['icon']['url'] == 'https://test.piefed.local/e.png'
        assert entry['icon']['mediaType'] == 'image/png'

    def test_the_token_is_matched_case_insensitively_and_published_lower_cased(self, env):
        """The tag's name is the token as it is stored, here in lower case, however the body spells it."""
        db.session.add(Emoji(token=':partyparrot:',
                             url='https://test.piefed.local/e.png', instance_id=1))
        env.post.body = 'hello :PartyParrot:'
        db.session.commit()

        tags = env.post.tags_for_activitypub()

        assert any(t.get('name') == ':partyparrot:' for t in tags)

    def test_an_unknown_token_publishes_nothing(self, env):
        """Times, URLs and ratios put colons in ordinary text."""
        env.post.body = 'at 12:30 we saw :nosuchemoji: and http://x/y'
        db.session.commit()

        tags = env.post.tags_for_activitypub()

        assert [t for t in tags if t['type'] == 'Emoji'] == []

    def test_a_body_with_no_colon_is_not_scanned(self, env):
        db.session.add(Emoji(token=':partyparrot:',
                             url='https://test.piefed.local/e.png', instance_id=1))
        env.post.body = 'no emoji here'
        db.session.commit()

        assert env.post.tags_for_activitypub() == []

    def test_a_post_with_no_body_publishes_no_emoji(self, env):
        """A link post has no body."""
        env.post.body = None
        db.session.commit()

        assert env.post.tags_for_activitypub() == []


class TestWhetherAPostIsBlurred:
    """An anonymous viewer gets NSFW, NSFL and spoiler flair blurred. A signed-in viewer's preferences decide, where 2
    means "blur" and 1 means "hide entirely".
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_anonymous_viewer_has_nsfw_blurred(self, env):
        env.post.nsfw = True
        db.session.commit()

        assert env.post.blurred(None) is True

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_anonymous_viewer_has_nsfl_blurred(self, env):
        env.post.nsfl = True
        db.session.commit()

        assert env.post.blurred(None) is True

    def test_an_ordinary_post_is_not_blurred_for_anybody(self, env):
        assert env.post.blurred(None) is False
        assert env.post.blurred(env.author) is False

    @pytest.mark.usefixtures('nsfw_shown')
    @pytest.mark.parametrize('field,flag', [('hide_nsfw', 'nsfw'),
                                            ('hide_nsfl', 'nsfl')])
    def test_a_viewer_who_asked_for_blurring_gets_it(self, env, field, flag):
        """Only 2 blurs; 1 hides the post altogether and is handled elsewhere."""
        setattr(env.author, field, 2)
        setattr(env.post, flag, True)
        db.session.commit()

        assert env.post.blurred(env.author) is True

    @pytest.mark.usefixtures('nsfw_shown')
    @pytest.mark.parametrize('value', [0, 1, 3])
    def test_any_other_preference_does_not_blur(self, env, value):
        env.author.hide_nsfw = value
        env.post.nsfw = True
        db.session.commit()

        assert env.post.blurred(env.author) is False

    def test_a_bot_post_is_blurred_for_a_viewer_who_asked(self, env):
        env.author.ignore_bots = 2
        env.post.from_bot = True
        db.session.commit()

        assert env.post.blurred(env.author) is True

    @pytest.mark.usefixtures('nsfw_shown')
    def test_spoiler_flair_blurs_for_everybody(self, env):
        """This flair is the community's decision, so no preference switches it off."""
        flair = make_community_flair(env.community, 'Spoilers')
        flair.blur_images = True
        env.post.flair.append(flair)
        env.author.hide_nsfw = 0
        env.author.hide_nsfl = 0
        env.author.ignore_bots = 0
        db.session.commit()

        assert env.post.blurred(None) is True
        assert env.post.blurred(env.author) is True

    def test_flair_without_the_blur_flag_does_not(self, env):
        flair = make_community_flair(env.community, 'Discussion')
        flair.blur_images = False
        env.post.flair.append(flair)
        db.session.commit()

        assert env.post.spoiler_flair() is False
        assert env.post.blurred(None) is False


class TestTheRelativeTimeOnAPost:
    """`Post.posted_at_localized`."""

    def test_an_unknown_locale_falls_back_to_english(self, env):
        """pendulum raises ValueError for a locale it has no wording for."""
        env.post.last_active = utcnow()
        db.session.commit()

        assert env.post.posted_at_localized('active', 'not-a-locale') == \
            env.post.posted_at_localized('active', 'en')

    def test_the_active_sort_reads_last_active_rather_than_posted_at(self, env):
        """So a thread with new activity shows as recent."""
        from datetime import timedelta

        env.post.posted_at = utcnow() - timedelta(days=400)
        env.post.last_active = utcnow()
        db.session.commit()

        assert env.post.posted_at_localized('active', 'en') != \
            env.post.posted_at_localized('hot', 'en')


class TestThePeertubeEmbedUrl:
    """A PeerTube link is `/videos/watch/<id>`; its player is at `/videos/embed/<id>`."""

    def test_watch_becomes_embed(self, env):
        env.post.url = 'https://video.example/videos/watch/abc-123'
        db.session.commit()

        assert env.post.peertube_embed() == 'https://video.example/videos/embed/abc-123'

    def test_a_post_with_no_url_embeds_nothing(self, env):
        env.post.url = None
        db.session.commit()

        assert env.post.peertube_embed() is None

    def test_only_the_videos_watch_segment_is_replaced(self, env):
        """A host or query holding the word "watch" must stay as it is, or the player would point at another server."""
        env.post.url = 'https://watch.example/videos/watch/abc?t=watch'

        assert env.post.peertube_embed() == 'https://watch.example/videos/embed/abc?t=watch'
