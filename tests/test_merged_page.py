"""What a merged community page says beside its posts (app/merged_page.py), in both UIs."""
from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from flask_login import login_user
from sqlalchemy import event

import app as app_pkg
from app import db
from app.community_rules import ShownRules
from app.merged_page import count_merged_page, merged_page
from app.models import Community, CommunityMember, DomainConfig, PostReplyVote, PostVote, User, utcnow
from app.plain_names import host_of, merged_view_members, name_is_shared
from app.shared.tasks.maintenance import calculate_community_activity_stats
from app.storefront import clear_domain_cache, current_storefront, domain_by_id, domain_storefront, primary_domain
from tests.discovery_fixtures import fresh_cache  # noqa: F401
from tests.factories import grant_permission, make_community, make_post, make_post_reply, make_user
from tests.test_activitypub_util import real_cache  # noqa: F401 (fixture)
from tests.test_domain_registration_mode import sister  # noqa: F401 (fixture)
from tests.test_microblog_live import local_instance, login
from tests.test_modern_ui import configure
from tests.test_plain_names import as_user, instance_for, join, remote_community, world  # noqa: F401 (fixtures)

pytestmark = pytest.mark.usefixtures('db_session', 'site', 'fresh_cache', 'redis_double')


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def memes(world):  # noqa: F811
    """A local community and two remote ones of one name, in the page's order."""
    local = make_community('memes')
    first = remote_community('memes', 'a.example', subscribers=2)
    second = remote_community('memes', 'b.example', subscribers=1)
    for community in (first, second):
        community.ap_public_url = f'https://{community.ap_domain}/c/memes'
    db.session.commit()
    return local, first, second


def moderator(community, name, owner=False, **values):
    """An account that moderates `community`: the one of that name, or a new remote one."""
    user = User.query.filter_by(user_name=name).first() or make_user(instance_for('people.example'), name)
    for key, value in values.items():
        setattr(user, key, value)
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id, is_moderator=True, is_owner=owner))
    db.session.commit()
    return user


def seen(app, members, reader=None):
    """The page as `reader` finds it now."""
    context = as_user(app, reader)
    try:
        return merged_page(list(members))
    finally:
        context.pop()


def built(app, members, reader=None):
    """The page with figures counted from the rows as they are: the first view has the worker count them."""
    app_pkg.redis_client.flushdb()
    seen(app, members, reader)
    return seen(app, members, reader)


def named(group):
    return [(moderator.user.user_name, moderator.also_on) for moderator in group.moderators]


class TestModerators:
    def test_every_members_moderators_by_host_ours_first(self, app, memes):
        local, first, second = memes
        moderator(first, 'ann')
        moderator(local, 'bob')
        moderator(second, 'cat')
        moderator(second, 'dee', owner=True)

        groups = built(app, [first, local, second]).groups   # as when a variant of the name puts a remote one first

        assert [(group.host, named(group)) for group in groups] == [
            (host_of(local), [('bob', ())]), ('a.example', [('ann', ())]), ('b.example', [('dee', ()), ('cat', ())])]

    def test_somebody_in_several_is_listed_once_with_the_other_hosts(self, app, memes):
        local, first, second = memes
        for community in memes:
            moderator(community, 'ann')
        moderator(second, 'bob')

        groups = built(app, memes).groups

        assert named(groups[0]) == [('ann', ('a.example', 'b.example'))]
        assert groups[1].listed_above and not groups[1].moderators
        assert named(groups[2]) == [('bob', ())] and not groups[2].listed_above

    def test_a_private_list_names_nobody_anywhere(self, app, memes):
        local, first, second = memes
        first.private_mods = True
        moderator(first, 'ann')
        moderator(second, 'ann')

        groups = built(app, memes).groups

        assert groups[0].kept_private and not groups[0].moderators
        assert named(groups[1]) == [('ann', ())]   # not "also on a.example"

    def test_a_community_with_nothing_to_say_has_no_group(self, app, memes):
        assert built(app, memes).groups == ()

    @pytest.mark.parametrize('column', ['new_mods_wanted', 'un_moderated'])
    def test_one_that_wants_moderators_says_so(self, app, memes, column):
        for community in memes[:2]:
            setattr(community, column, True)
        db.session.commit()
        hosts = [group.host for group in built(app, memes).groups if group.wanted]
        # Only ours is known to have lost its moderators
        assert hosts == [host_of(memes[0])] + (['a.example'] if column == 'new_mods_wanted' else [])

    def test_deleted_accounts_and_plain_members_are_left_out(self, app, memes, world):  # noqa: F811
        moderator(memes[0], 'ann', deleted=True)
        join(world, memes[0])
        assert built(app, memes).groups == ()

    def test_a_local_only_moderator_is_hidden_from_a_signed_out_reader(self, app, memes, world, monkeypatch):  # noqa: F811
        hidden = moderator(memes[0], 'ann')
        moderator(memes[0], 'bob')
        monkeypatch.setattr('app.merged_page.without_local_only_actors',
                            lambda query, model: query.filter(model.id != hidden.id))
        assert named(built(app, memes).groups[0]) == [('bob', ())]

    def test_staff_are_told_when_all_have_been_away(self, app, memes, world):  # noqa: F811
        moderator(memes[0], 'ann', last_seen=utcnow() - timedelta(days=61))
        moderator(memes[1], 'bob', last_seen=utcnow() - timedelta(days=61))
        moderator(memes[1], 'cat', last_seen=utcnow())
        assert [group.inactive for group in built(app, memes, world).groups] == [False, False]
        grant_permission(world, 'moderate all communities')
        assert [group.inactive for group in built(app, memes, world).groups] == [True, False]
        assert [group.inactive for group in built(app, memes).groups] == [False, False]


class TestFigures:
    def test_somebody_in_every_community_is_one_person(self, app, memes, world):  # noqa: F811
        for community in memes:
            join(world, community)
        assert built(app, memes).people == 1

    def test_bots_banned_people_and_people_elsewhere_do_not_count(self, app, memes):
        for name, values in {'robot': {'bot': True}, 'banned': {'banned': True}, 'fine': {}}.items():
            user = make_user(local_instance(), name, local=True)
            for key, value in values.items():
                setattr(user, key, value)
            join(user, memes[0])
        join(make_user(instance_for('people.example'), 'far'), memes[0])
        shut_out = make_user(local_instance(), 'shut_out', local=True)
        db.session.add(CommunityMember(user_id=shut_out.id, community_id=memes[0].id, is_banned=True))
        db.session.commit()
        assert built(app, memes).people == 1

    def test_no_total_of_another_server_is_used(self, app, memes):
        memes[1].total_subscriptions_count = memes[1].subscriptions_count = 9000
        db.session.commit()
        assert built(app, memes).people == 0

    def active(self, memes, world):  # noqa: F811
        """`world` posts in one, replies in another and votes in the third; another person votes on a reply long ago."""
        local, first, second = memes
        other = make_user(local_instance(), 'other', local=True)
        for community in memes:
            community.last_active = utcnow()
        post = make_post(local, world, 'https://a.example/post/1')
        far = make_post(first, make_user(instance_for('people.example'), 'far'), 'https://a.example/post/2')
        reply = make_post_reply(far, world)
        db.session.add_all([PostVote(user_id=world.id, author_id=far.user_id, post_id=far.id, effect=1),
                            PostReplyVote(user_id=other.id, author_id=world.id, post_reply_id=reply.id, effect=1,
                                          created_at=utcnow() - timedelta(days=10))])
        db.session.commit()
        return post

    def test_the_same_person_active_in_two_counts_once(self, app, memes, world):  # noqa: F811
        self.active(memes, world)
        page = built(app, memes)
        assert (page.active_weekly, page.active_monthly) == (2, 3)

    def test_for_one_community_it_agrees_with_the_nightly_job(self, app, memes, world):  # noqa: F811
        self.active(memes, world)
        calculate_community_activity_stats()
        db.session.expire_all()
        for community in Community.query.filter_by(name='memes'):
            page = built(app, [community])
            assert (page.active_weekly, page.active_monthly) == (community.active_weekly, community.active_monthly)
        assert max(community.active_monthly for community in Community.query.all()) == 3

    def test_a_cross_post_counts_once_and_a_deleted_one_never(self, app, memes, world):  # noqa: F811
        posts = [make_post(community, world, f'https://a.example/post/{number}') for number, community in enumerate(memes)]
        ids = [post.id for post in posts]
        for post in posts[:2]:
            post.cross_posts = ids[:2]
        db.session.commit()
        assert built(app, memes).posts == 2
        posts[2].deleted = True
        posts[0].deleted = True   # the copy still up is then the one listed
        db.session.commit()
        assert built(app, memes).posts == 1

    def test_comments_add_up_without_deleted_ones(self, app, memes, world):  # noqa: F811
        posts = [make_post(community, world, f'https://a.example/post/{number}') for number, community in enumerate(memes)]
        replies = [make_post_reply(post, world) for number, post in enumerate(posts) for _ in range(number + 1)]
        assert built(app, memes).comments == 6
        replies[0].deleted = True         # the only one on its post
        posts[-1].deleted = True          # the three on this one go with it
        db.session.commit()
        assert built(app, memes).comments == 2

    @pytest.mark.parametrize('values, signed_out, signed_in', [
        ({'local_only': True}, 1, 2), ({'visibility': 'followers'}, 1, 1), ({'visibility': 'unlisted'}, 1, 1),
        ({'nsfw': True}, 1, 2), ({'nsfl': True}, 1, 2)], ids=lambda value: str(value))
    def test_what_a_reader_is_never_shown_is_in_no_figure(self, app, memes, world, site, real_cache, values,  # noqa: F811
                                                          signed_out, signed_in):
        site.enable_nsfw = site.enable_nsfl = True
        posts = [make_post(memes[0], make_user(local_instance(), name, local=True), f'https://a.example/post/{name}')
                 for name in ('ann', 'bob')]
        for post in posts:
            make_post_reply(post, post.author)
        for key, value in values.items():
            setattr(posts[1], key, value)
        db.session.add(PostVote(user_id=world.id, author_id=posts[1].user_id, post_id=posts[1].id, effect=1))
        db.session.commit()

        for reader, shown in ((None, signed_out), (world, signed_in)):   # each has figures of their own
            seen(app, memes, reader)
            page = seen(app, memes, reader)
            people = 1 if shown == 1 else 3   # with the one who voted on the second post
            assert (page.posts, page.comments, page.active_weekly, page.active_monthly) == (shown, shown, people, people)

    @pytest.mark.parametrize('column, value', [('local_only', True), ('nsfw', True), ('visibility', 'followers')])
    def test_a_comment_a_reader_is_never_shown_is_in_no_figure(self, app, memes, world, site, column, value):  # noqa: F811
        site.enable_nsfw = True
        post = make_post(memes[0], world, 'https://a.example/post/1')
        reply = make_post_reply(post, make_user(local_instance(), 'ann', local=True))
        setattr(reply, column, value)
        voter = make_user(local_instance(), 'bob', local=True)
        db.session.add(PostReplyVote(user_id=voter.id, author_id=reply.user_id, post_reply_id=reply.id, effect=1))
        db.session.commit()
        page = built(app, memes)
        assert (page.posts, page.comments, page.active_weekly) == (1, 0, 1)

    def test_the_content_warning_shows_nsfw_to_signed_out_readers(self, app, memes, world, site, monkeypatch):  # noqa: F811
        site.enable_nsfw = True
        make_post(memes[0], world, 'https://a.example/post/1').nsfw = True
        db.session.commit()
        assert built(app, memes).posts == 0
        monkeypatch.setitem(app.config, 'CONTENT_WARNING', True)
        assert built(app, memes).posts == 1

    @pytest.mark.parametrize('mark', ['nsfw', 'nsfl'])
    def test_a_community_this_domain_does_not_show_is_no_member(self, app, memes, world, site, mark):  # noqa: F811
        world.hide_nsfw = world.hide_nsfl = 0
        setattr(memes[1], mark, True)
        db.session.commit()

        def members():
            context = as_user(app, world)
            try:
                return [member.id for member in merged_view_members('memes')]
            finally:
                context.pop()
        setattr(site, f'enable_{mark}', True)
        db.session.commit()
        assert members() == [member.id for member in memes]
        setattr(site, f'enable_{mark}', False)
        db.session.commit()
        assert members() == [memes[0].id, memes[2].id]

    def test_what_a_reader_may_not_see_changes_nothing(self, app, memes, world):  # noqa: F811
        memes[2].private = True
        join(world, memes[2])
        moderator(memes[2], 'ann')
        context = as_user(app, None)
        try:
            page = merged_page(merged_view_members('memes'))
            page = merged_page(merged_view_members('memes'))
        finally:
            context.pop()
        assert page.people == 0 and page.groups == () and memes[2].id not in page.hosts

    def test_the_number_of_queries_does_not_grow_with_the_communities(self, app, memes, world, real_cache):  # noqa: F811
        def queries(members):
            seen = []
            db.session.expire_all()
            for member in members:
                db.session.refresh(member)
            context = as_user(app, world)
            listen = lambda *args: seen.append(args[2])  # noqa: E731
            event.listen(db.engine, 'before_cursor_execute', listen)
            try:
                merged_page(members)
            finally:
                event.remove(db.engine, 'before_cursor_execute', listen)
                context.pop()
            return len(seen)
        many = list(memes) + [remote_community('memes', f'{number}.example') for number in range(17)]
        for number, community in enumerate(many):
            moderator(community, f'mod{number}', last_seen=utcnow() - timedelta(days=61))
        queries(many[:1])   # what a site keeps between requests: its domains, this reader's permissions
        assert queries(many[:2]) == queries(many)


class TestCountingInTheBackground:
    @pytest.fixture
    def asked(self, monkeypatch):
        """What the worker was asked for, which it has not done."""
        calls = []
        monkeypatch.setattr(count_merged_page, 'delay', lambda *args: calls.append(args))
        return calls

    def test_a_first_view_asks_once_and_shows_no_figure(self, app, memes, asked):
        pages = [seen(app, memes) for _ in range(2)]
        assert [(page.people, page.active_weekly, page.active_monthly, page.posts, page.comments) for page in pages] == [
            (None,) * 5] * 2
        assert asked == [(sorted(community.id for community in memes), current_storefront().id, False)]

    def test_old_figures_are_shown_while_new_ones_are_counted(self, app, memes, world, asked):  # noqa: F811
        seen(app, memes)
        count_merged_page(*asked[0])
        join(world, memes[0])
        assert seen(app, memes).people == 0 and len(asked) == 1   # fresh: nobody asks
        for key in app_pkg.redis_client.keys('*:asked'):
            assert app_pkg.redis_client.ttl(key) == 3600
            app_pkg.redis_client.delete(key)   # an hour later
        assert seen(app, memes).people == 0 and len(asked) == 2
        count_merged_page(*asked[1])
        assert seen(app, memes).people == 1

    def test_figures_are_kept_a_day_and_a_lost_request_is_made_again(self, app, memes, asked):
        seen(app, memes)
        assert [app_pkg.redis_client.ttl(key) for key in app_pkg.redis_client.keys('merged_counts:*')] == [300]
        count_merged_page(*asked[0])
        assert sorted(app_pkg.redis_client.ttl(key) for key in app_pkg.redis_client.keys('merged_counts:*')) == [3600, 86400]

    def test_a_failed_count_leaves_the_last_figures(self, app, memes, asked, monkeypatch):
        seen(app, memes)
        count_merged_page(*asked[0])

        def fail(*args):
            raise RuntimeError('no database')
        monkeypatch.setattr('app.merged_page._counts', fail)
        with pytest.raises(RuntimeError):
            count_merged_page(*asked[0])
        assert seen(app, memes).people == 0

    @pytest.mark.parametrize('signed_in', [False, True])
    def test_each_storefronts_readers_get_figures_by_its_rules(self, app, memes, world, site, asked, sister, signed_in):  # noqa: F811
        """The worker, which has no request, counts what that domain shows and files it where its readers look."""
        site.enable_nsfw = True
        db.session.add(DomainConfig(site_domain_id=sister.id, enable_nsfw=False))
        make_post(memes[0], world, 'https://a.example/post/1').nsfw = True
        make_post(memes[0], world, 'https://a.example/post/2')
        db.session.commit()
        clear_domain_cache()
        reader = world if signed_in else None
        found = {}
        for domain in (primary_domain(), domain_by_id(sister.id)):
            for _ in range(2):
                context = as_user(app, reader)
                try:
                    with domain_storefront(domain):
                        page = merged_page(list(memes))
                finally:
                    context.pop()
                while asked:
                    count_merged_page(*asked.pop())
            found[domain.domain] = page.posts
        assert found == {primary_domain().domain: 2 if signed_in else 1, 'sister.example': 1}


class TestRulesAndAbout:
    def test_our_rules_leave_the_description(self, app, memes):
        memes[0].description_html = '<p>Fun</p><h2>Rules</h2><p>Be kind</p>'
        page = built(app, memes)
        assert (page.rules, page.description, page.description_host) == ('<p>Be kind</p>', '<p>Fun</p>', None)
        assert page.elsewhere == memes[1:]

    def test_rules_of_their_own_leave_the_description_whole(self, app, memes):
        memes[0].rules, memes[0].description_html = 'Be kind', '<p>Fun</p><h2>Rules</h2><p>Old</p>'
        page = built(app, memes)
        assert 'Be kind' in page.rules and 'Old' in page.description

    def test_a_remote_first_community_speaks_for_its_server(self, app, memes):
        memes[1].description_html = '<p>Fun</p><h2>Rules</h2><p>Be kind</p>'
        page = built(app, memes[1:])
        assert (page.rules, page.description_host) == (None, 'a.example') and 'Be kind' in page.description
        assert page.elsewhere == memes[1:]

    @pytest.mark.parametrize('kept, shown', [((-1, -1, -1), None), ((30, 30, 30), 30), ((30, -1, 30), None)])
    def test_retention_only_when_true_of_all(self, app, memes, kept, shown):
        for community, days in zip(memes, kept, strict=True):
            community.content_retention = days
        assert built(app, memes).retention == shown

    def test_the_stamp_changes_with_what_the_sidebar_says(self, app, memes, world):  # noqa: F811
        stamps = [built(app, memes).stamp]
        assert built(app, memes).stamp == stamps[0]
        moderator(memes[1], 'ann')
        stamps.append(built(app, memes).stamp)
        memes[0].rules = 'Be kind'
        stamps.append(built(app, memes).stamp)
        join(world, memes[0])
        stamps.append(built(app, memes).stamp)
        memes[1].content_retention = 30
        stamps.append(built(app, memes).stamp)
        assert len(set(stamps)) == 5


@pytest.fixture(params=['classic', 'modern'])
def look(request):
    configure(default_ui=request.param)
    return request.param


def page(client, path):
    response = client.get(path)
    assert response.status_code == 200
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


@pytest.mark.usefixtures('look')
class TestThePage:
    def test_rules_then_moderators_then_figures(self, client, memes, world):  # noqa: F811
        memes[0].description_html = '<p>Fun</p><h2>Rules</h2><p>Be kind</p>'
        moderator(memes[1], 'ann')
        moderator(memes[2], 'bob')
        join(world, memes[0])

        first = page(client, '/c/memes').find(id='about_community').get_text(' ', strip=True)
        assert 'Moderators' in first and 'Members here' not in first   # nobody waits for the figures
        about = page(client, '/c/memes').find(id='about_community')

        rules = about.find(id='merged_rules')
        assert 'Each post follows the rules of the community it was posted in.' in rules.get_text()
        assert 'Be kind' in rules.get_text() and about.get_text().count('Be kind') == 1
        assert [summary.get_text(strip=True) for summary in rules.find_all('summary')] == ['Rules on a.example', 'Rules on b.example']
        links = [link['href'] for link in rules.find_all('a')]
        assert links == ['/community/memes@a.example/rules', '/community/memes@b.example/rules']
        assert [node['hx-get'] for node in rules.find_all(attrs={'hx-get': True})] == links
        moderators = about.find(id='merged_moderators')
        assert [heading.get_text() for heading in moderators.find_all('h4')] == ['a.example', 'b.example']
        assert [link['href'] for link in moderators.find_all('a') if 'modlog' in link['href']] == [
            f'/modlog?communities={community.id}' for community in memes[1:]]
        words = about.get_text(' ', strip=True)
        assert words.index('Each post follows') < words.index('Moderators') < words.index('Fun') < words.index('Members here')

    def test_no_request_is_made_to_show_the_page(self, client, memes, monkeypatch):
        def refuse(*args, **kwargs):
            raise AssertionError('the page fetched')
        monkeypatch.setattr('app.community_rules.fetch_object_capped', refuse)
        page(client, '/c/memes')

    def test_groups_past_the_third_are_folded(self, client, memes):
        others = [remote_community('memes', f'{letter}.example') for letter in 'cde']
        for number, community in enumerate([*memes, *others]):
            moderator(community, f'mod{number}')
        moderators = page(client, '/c/memes').find(id='merged_moderators')
        folded = moderators.find('details')
        assert folded.find('summary').get_text(strip=True) == 'Show 3 more'
        assert len(folded.find_all('h4')) == 3 and len(moderators.find_all('h4')) == 6

    def test_notes_about_groups(self, client, memes):
        memes[0].private_mods = memes[2].new_mods_wanted = True
        moderator(memes[0], 'ann')
        moderator(memes[1], 'bob')
        moderator(memes[2], 'bob')
        words = page(client, '/c/memes').find(id='merged_moderators').get_text(' ', strip=True)
        assert 'This community keeps its moderators private.' in words and 'ann' not in words
        assert 'also on b.example' in words and 'Its moderators are listed above.' in words
        assert 'Contact the b.example admin team' in words

    def test_what_belongs_to_one_community_is_beside_it(self, client, memes):
        memes[1].content_retention = 30
        db.session.commit()
        soup = page(client, '/c/memes')
        members = soup.find(id='merged_members').get_text(' ', strip=True)
        assert members.count('View on original server') == 2 and 'Posts older than 30 days' in members
        about = soup.find(id='about_community').get_text(' ', strip=True)
        assert 'Posts older than' not in about and 'original server' not in about

    def test_a_retention_they_share_is_said_once(self, client, memes):
        for community in memes:
            community.content_retention = 30
        db.session.commit()
        assert page(client, '/c/memes').get_text().count('Posts older than 30 days') == 1

    def test_a_remote_first_community(self, client, memes):
        memes[1].description_html = '<p>Fun</p>'
        memes[0].banned = True
        db.session.commit()
        assert 'From a.example' in page(client, '/c/memes').find(id='about_community').get_text()

    @pytest.mark.parametrize('path', ['/c/memes@a.example', '/c/alone'])
    def test_one_community_is_as_before(self, client, memes, path):
        make_community('alone')
        soup = page(client, path)
        assert soup.find(id='merged_rules') is None and soup.find(id='merged_moderators') is None

    def test_instance_details_keep_the_single_page(self, client, memes, world):  # noqa: F811
        world.show_instance_details = True
        db.session.commit()
        login(client, world)
        assert page(client, '/c/memes').find(id='merged_rules') is None

    def test_the_etag_follows_the_sidebar(self, client, memes):
        uncounted = client.get('/c/memes').headers['ETag']
        counted = client.get('/c/memes', headers={'If-None-Match': uncounted})
        assert counted.status_code == 200
        etag = counted.headers['ETag']
        assert client.get('/c/memes', headers={'If-None-Match': etag}).status_code == 304
        moderator(memes[1], 'ann')
        assert client.get('/c/memes', headers={'If-None-Match': etag}).status_code == 200


def test_the_header_and_the_sidebar_give_one_figure(client, memes, world):  # noqa: F811
    configure(default_ui='modern')
    join(world, memes[0])
    memes[0].total_subscriptions_count = 5000
    db.session.commit()
    assert 'here' not in page(client, '/c/memes').find(class_='m-front-facts').get_text()
    assert '1 member here' in page(client, '/c/memes').find(class_='m-front-facts').get_text(' ', strip=True)


@pytest.mark.usefixtures('look')
class TestAPostsPage:
    def test_it_links_its_own_communitys_rules_and_names_the_host(self, client, memes, world):  # noqa: F811
        moderator(memes[1], 'ann')
        post = make_post(memes[1], world, 'https://a.example/post/1')
        about = page(client, f'/post/{post.id}').find(id='about_community')
        assert about.find(id='community_rules_link')['href'] == '/community/memes@a.example/rules'
        assert 'Moderators on a.example' in about.get_text()

    def test_a_name_nobody_shares_needs_no_host(self, client, world):  # noqa: F811
        community = remote_community('tea', 'a.example')
        moderator(community, 'ann')
        post = make_post(community, world, 'https://a.example/post/1')
        words = page(client, f'/post/{post.id}').find(id='about_community').get_text(' ', strip=True)
        assert 'Moderators' in words and 'Moderators on' not in words


class TestSharedNames:
    @staticmethod
    def shared(app, reader, community):
        context = as_user(app, reader)
        try:
            return name_is_shared(community)
        finally:
            context.pop()

    def test_a_public_namesake(self, app, memes):
        assert all(self.shared(app, None, community) for community in memes)

    def test_not_with_instance_details_nor_for_microblogs(self, app, memes, world):  # noqa: F811
        world.show_instance_details = True
        assert not self.shared(app, world, memes[0])
        remote_community('microblogs', 'a.example')
        assert not self.shared(app, None, remote_community('microblogs', 'b.example'))

    def test_a_hidden_or_private_namesake_is_not_told_of(self, app, world, monkeypatch):  # noqa: F811
        ours = make_community('tea')
        other = remote_community('tea', 'a.example')
        ours_hidden = lambda community: community.id == ours.id  # noqa: E731
        monkeypatch.setattr('app.plain_names.hidden_here', ours_hidden)
        assert not self.shared(app, None, other)
        other.private = True
        db.session.commit()
        assert not self.shared(app, None, ours)

    def test_our_own_private_namesake_is_told_of_to_its_members_only(self, app, world):  # noqa: F811
        ours, other = make_community('tea'), remote_community('tea', 'a.example')
        ours.private = True
        db.session.commit()
        assert not self.shared(app, None, other) and not self.shared(app, world, other)
        join(world, ours)
        assert self.shared(app, world, other)


@pytest.mark.usefixtures('look')
class TestTheRulesPage:
    path = '/community/memes@a.example/rules'

    @pytest.fixture(autouse=True)
    def fetched(self, monkeypatch):
        """What app.community_rules answers, and how often it was asked."""
        self.asked = []
        self.answer = ShownRules('<p>Be kind</p>', False, True)

        def shown(community, may_fetch):
            self.asked.append(community.id)
            self.may_fetch = may_fetch()
            return self.answer
        monkeypatch.setattr('app.community.routes.shown_rules', shown)

    def test_a_page(self, client, memes):
        soup = page(client, self.path)
        assert soup.find('h1').get_text(strip=True) == 'Rules of Memes' and 'Be kind' in soup.get_text()
        assert soup.find('meta', attrs={'name': 'robots'})['content'] == 'noindex'
        assert soup.find('a', href='https://a.example/c/memes') and self.may_fetch
        assert self.asked == [memes[1].id]

    def test_a_fragment_for_htmx(self, client, memes, look):
        headers = {'HX-Request': 'true'} | ({'X-Pf-Ui': 'modern'} if look == 'modern' else {})
        response = client.get(self.path, headers=headers)
        text = response.get_data(as_text=True)
        assert 'Be kind' in text and '<html' not in text and '<h1' not in text
        assert 'HX-Request' in response.vary

    def test_our_copy_says_so(self, client, memes):
        self.answer = ShownRules('<p>Old</p>', True, False, utcnow().replace(year=2026, month=12, day=1))
        words = page(client, self.path).get_text(' ', strip=True)
        assert 'We could not reach a.example. This is our last copy, from 2026-12-01.' in words
        assert "a.example does not list this community's rules separately. This is its full description." in words

    def test_a_copy_of_unknown_age_and_no_text(self, client, memes):
        self.answer = ShownRules('', True, False)
        words = page(client, self.path).get_text(' ', strip=True)
        assert 'This is our last copy.' in words and 'This community has not published any rules.' in words
        assert 'separately' not in words

    def test_our_own_community(self, client, memes):
        soup = page(client, '/community/memes/rules')
        assert self.asked == [memes[0].id] and 'original server' not in soup.get_text()

    def test_nobodys_community(self, client, memes):
        assert client.get('/community/nothing@a.example/rules').status_code == 404
        assert not self.asked

    @pytest.mark.parametrize('column, status', [('banned', 404), ('private', 403), ('nsfw', 302), ('nsfl', 302)])
    def test_a_community_a_signed_out_reader_may_not_open(self, client, memes, site, column, status):
        site.enable_nsfw = site.enable_nsfl = True
        setattr(memes[1], column, True)
        db.session.commit()
        assert client.get(self.path).status_code == status and not self.asked

    def test_one_hidden_here(self, client, memes, monkeypatch):
        monkeypatch.setattr('app.community.routes.hidden_here', lambda community: True)
        assert client.get(self.path).status_code == 404 and not self.asked

    def test_a_private_site(self, client, memes, site):
        site.private_instance = True
        db.session.commit()
        assert client.get(self.path).status_code == 302 and not self.asked

    def test_past_the_limit_the_page_still_answers(self, client, memes, monkeypatch):
        monkeypatch.setattr('app.community.routes._may_fetch_rules', lambda: False)
        assert client.get(self.path).status_code == 200 and self.may_fetch is False


def test_signed_out_readers_may_make_twenty_fetches_in_five_minutes(onion_guard_limits_limited_app, memes, world):  # noqa: F811
    from app.community.routes import _may_fetch_rules
    from app.extensions import limiter

    def ask(reader=None):
        with onion_guard_limits_limited_app.test_request_context('/', environ_base={'REMOTE_ADDR': '203.0.113.9'}):
            if reader is not None:
                login_user(reader)
            return _may_fetch_rules()
    limiter.reset()
    limiter.enabled = True
    try:
        assert [ask() for _ in range(21)] == [True] * 20 + [False]
        assert ask(world)
    finally:
        limiter.reset()
        limiter.enabled = False
