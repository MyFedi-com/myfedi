"""A local feed's name and its ActivityPub identity: `make_feed` and `edit_feed` in app/shared/feed.py.

The feed is served at `/f/<name>`, so `name`, `machine_name` and the five `ap_*_url` / `ap_profile_id` columns must
all say the same thing, after creation and after a rename. If they drift, peers are sent to a URL that answers 404.
Remote feeds and private feeds keep their URLs when they are renamed.
"""
import pytest
from flask import current_app, g

from app import db
from app.constants import SRC_API
from app.models import Feed, Site, User
from app.shared.feed import edit_feed, make_feed
from tests.factories import make_instance, make_local_feed, make_user


def token(user):
    return f'Bearer {user.encode_jwt_token()}'


def payload(url, title='A feed', public=True, **overrides):
    """Every key `make_feed` and `edit_feed` read off an API request. They index the dict directly, so a missing key is
    a KeyError.
    """
    body = {'url': url, 'title': title, 'public': public, 'description': '',
            'icon_url': None, 'banner_url': None, 'nsfw': False, 'nsfl': False,
            'communities': '', 'is_instance_feed': False,
            'show_child_posts': True, 'parent_feed_id': None}
    body.update(overrides)
    return body


@pytest.fixture
def env(app, api_baseline):
    """The API baseline's second user, with the site's NSFW and NSFL switches on."""
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    g.site.enable_nsfw = True
    g.site.enable_nsfl = True
    db.session.commit()
    return api_baseline.user2


def urls(feed):
    """The feed's five ActivityPub URL columns, by column name."""
    return {'ap_profile_id': feed.ap_profile_id,
            'ap_public_url': feed.ap_public_url,
            'ap_followers_url': feed.ap_followers_url,
            'ap_following_url': feed.ap_following_url,
            'ap_outbox_url': feed.ap_outbox_url}


def expected_urls(name):
    """What those five columns must hold for a local feed called `name`."""
    base = f"https://{current_app.config['SERVER_NAME']}/f/{name}"
    return {'ap_profile_id': base, 'ap_public_url': base,
            'ap_followers_url': f'{base}/followers',
            'ap_following_url': f'{base}/following',
            'ap_outbox_url': f'{base}/outbox'}


def created(env, url, **overrides):
    """Create a feed through `make_feed`'s API branch and return its row."""
    make_feed(payload(url, **overrides), SRC_API, auth=token(env))
    return Feed.query.order_by(Feed.id.desc()).first()



def assert_identity_is_consistent(feed):
    """For a local public feed, the name and all five URLs agree. A new URL column on Feed is added to `urls` and
    `expected_urls`.
    """
    assert feed.machine_name == feed.name, 'machine_name drifted from name'
    assert urls(feed) == expected_urls(feed.name)
    assert feed.ap_domain == current_app.config['SERVER_NAME']
    # is_local() is computed from ap_profile_id, so a foreign host written there would turn the feed remote for
    # good.
    assert feed.is_local()



class TestCreation:
    """`make_feed` normalises the submitted name once and builds every URL from it."""

    @pytest.mark.parametrize('url', [
        'myfeed',
        'MyFeed',
        'My Feed',
        'my-feed',
        'Mixed_Case_2',
        '  spaced  ',
        'a/b',
        'ÜberFeed',
    ])
    def test_the_name_and_every_url_agree(self, env, url):
        feed = created(env, url)

        assert_identity_is_consistent(feed)

    def test_a_name_typed_in_capitals_gives_one_lower_case_url(self, env):
        """A peer treats an `id` and a `url` that differ only in case as two different actors."""
        feed = created(env, 'MyFeed')

        assert feed.ap_profile_id == feed.ap_public_url
        assert feed.ap_public_url == 'https://test.piefed.local/f/myfeed'

    @pytest.mark.parametrize('url, name', [
        ('MyFeed', 'myfeed'),
        ('My Feed', 'my_feed'),
        ('a/b', 'a'),
        ('a/b/c', 'a'),
        ('  spaced  ', 'spaced'),
    ])
    def test_the_name_the_slug_rule_produces(self, env, url, name):
        """The test above says the columns agree; this says on what. Turning `a/b` into `a_b` would satisfy that one
        too.
        """
        assert created(env, url).name == name

    def test_the_name_is_the_path_the_urls_point_at(self, env):
        feed = created(env, 'MyFeed')

        assert feed.ap_public_url.endswith(f'/f/{feed.name}')
        assert feed.name == 'myfeed'

    def test_a_private_feed_is_named_after_its_owner(self, env):
        """`make_feed` adds the owner suffix itself, so the name does not depend on which caller asked."""
        feed = created(env, 'SecretFeed', public=False)

        assert feed.name == f'secretfeed/{env.user_name.lower()}'

    def test_a_private_feeds_name_still_reaches_post_feed_unchanged(self, env):
        """`post_feed` answers from `make_feed`'s return value rather than deriving the name again."""
        from app.api.alpha.utils.feed import post_feed

        answer = post_feed(token(env), {'name': 'SecretFeed', 'title': 'Secret',
                                        'public': False})

        assert answer['name'] == f'secretfeed/{env.user_name.lower()}'



class TestRenamingALocalPublicFeed:
    """A rename through `edit_feed` rewrites the name and all five URLs together."""

    def test_every_url_follows_the_new_name(self, env):
        feed = created(env, 'MyFeed')

        edit_feed(payload('RenamedFeed'), feed, SRC_API, auth=token(env))

        assert feed.name == 'renamedfeed'
        assert_identity_is_consistent(feed)

    def test_nothing_of_the_old_name_survives(self, env):
        """Checks every column for the old name, so one that was missed cannot hide behind the new one."""
        feed = created(env, 'MyFeed')

        edit_feed(payload('RenamedFeed'), feed, SRC_API, auth=token(env))
        db.session.commit()

        row = db.session.get(Feed, feed.id)
        assert 'myfeed' not in ' '.join(urls(row).values())

    @pytest.mark.parametrize('new_url', ['second', 'Third Name', 'fourth/ignored'])
    def test_it_holds_after_a_further_rename(self, env, new_url):
        """The second rename starts from URLs the first one wrote, not from the spelling used at creation."""
        feed = created(env, 'MyFeed')
        edit_feed(payload('Interim'), feed, SRC_API, auth=token(env))

        edit_feed(payload(new_url), feed, SRC_API, auth=token(env))

        assert_identity_is_consistent(feed)

    def test_a_stale_ap_domain_is_repaired(self, env):
        """A restored backup or a changed SERVER_NAME can leave a local row with another domain. Actor lookups filter
        on `ap_domain`, so the rename must put it right.
        """
        feed = created(env, 'MyFeed')
        feed.ap_domain = 'previous.piefed.local'
        db.session.commit()

        edit_feed(payload('RenamedFeed'), feed, SRC_API, auth=token(env))

        assert feed.ap_domain == current_app.config['SERVER_NAME']

    def test_renaming_to_the_same_name_changes_nothing(self, env):
        feed = created(env, 'MyFeed')
        before = urls(feed)

        edit_feed(payload('MyFeed'), feed, SRC_API, auth=token(env))

        assert urls(feed) == before

    def test_an_edit_that_passes_no_url_leaves_the_name_alone(self, env):
        feed = created(env, 'MyFeed')
        before = urls(feed)

        edit_feed(payload('', title='A new title'), feed, SRC_API,
                  auth=token(env))

        assert feed.name == 'myfeed'
        assert urls(feed) == before
        assert feed.title == 'A new title'


class TestWhatIsDeliberatelyNotRewritten:
    """The renames that must leave the ActivityPub URLs as they are."""

    def test_a_remote_feeds_urls_are_left_alone(self, env):
        """A remote feed's URLs belong to the server that publishes it. An admin may edit a public remote feed, so this
        path is reachable.
        """
        instance = make_instance('remote.piefed.local')
        owner = make_user(instance, 'remoteowner')
        feed = Feed(user_id=owner.id, title='Remote', name='remotefeed',
                    machine_name='remotefeed', public=True,
                    ap_id='remotefeed@remote.piefed.local',
                    ap_profile_id='https://remote.piefed.local/f/remotefeed',
                    ap_public_url='https://remote.piefed.local/f/remotefeed',
                    ap_followers_url='https://remote.piefed.local/f/remotefeed/followers',
                    ap_following_url='https://remote.piefed.local/f/remotefeed/following',
                    ap_outbox_url='https://remote.piefed.local/f/remotefeed/outbox',
                    ap_domain='remote.piefed.local', instance_id=instance.id)
        db.session.add(feed)
        db.session.commit()
        before = urls(feed)
        assert not feed.is_local()

        admin = db.session.get(User, 1)
        assert admin.is_admin()

        edit_feed(payload('RenamedFeed'), feed, SRC_API, auth=token(admin))

        assert urls(feed) == before
        assert feed.ap_domain == 'remote.piefed.local'

    def test_a_private_feed_keeps_its_urls(self, env):
        """A private feed's name ends in `/<owner>`, which no `/f/<actor>` path can serve, and a private feed is not
        federated.
        """
        feed = created(env, 'MyFeed')
        before = urls(feed)

        edit_feed(payload('SecretFeed', public=False), feed, SRC_API,
                  auth=token(env))

        assert feed.name == f'secretfeed/{env.user_name.lower()}'
        assert urls(feed) == before
        assert '/f/secretfeed/' not in ' '.join(urls(feed).values())

    def test_a_private_feed_made_public_again_is_rewritten(self, env):
        """Once the feed is public its name is a bare slug again, so its URLs must catch up."""
        feed = created(env, 'MyFeed')
        edit_feed(payload('SecretFeed', public=False), feed, SRC_API,
                  auth=token(env))

        edit_feed(payload('PublicAgain', public=True), feed, SRC_API,
                  auth=token(env))

        assert feed.name == 'publicagain'
        assert_identity_is_consistent(feed)


class TestAgainstAFeedMadeTheOtherWay:
    """The suite builds its local feeds with `make_local_feed` from tests/factories.py, so those rows must be in a
    state the product can produce.
    """

    def test_the_factorys_local_feed_is_consistent(self, app, api_baseline):
        feed = make_local_feed('factoryfeed', public=True)
        db.session.commit()

        assert_identity_is_consistent(feed)


class TestTheWidthOfTheName:
    """`Feed.machine_name` is a narrower column than `Feed.name` and both get one value, so a long name is cut to fit
    the narrower one instead of failing at commit. The web form has its own limit; the API branch has not.
    """

    def test_a_long_name_is_cut_to_the_narrower_column(self, env):
        feed = created(env, 'n' * 300)

        assert feed.name == 'n' * 50
        assert_identity_is_consistent(feed)

    def test_renaming_to_a_long_name_is_cut_too(self, env):
        feed = created(env, 'MyFeed')

        edit_feed(payload('r' * 300), feed, SRC_API, auth=token(env))

        assert feed.name == 'r' * 50
        assert_identity_is_consistent(feed)

    def test_a_private_feeds_owner_suffix_counts_towards_the_width(self, env):
        """The suffix is added before the cut, so `name` and `machine_name` still agree."""
        feed = created(env, 'n' * 60, public=False)

        assert feed.name == feed.machine_name
        assert len(feed.name) == 50
