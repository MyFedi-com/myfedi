"""A peer's Flag about a post, a comment, a user or a community, and what happens to it.

`find_reported_object` can return a Post, a PostReply, a User, a Community or a Feed. `process_report` records the first
three, unless the target is exempt from reports, and says whether it recorded anything, so the inbox logs the others as
ignored, not as a success. Only a report of a post or a comment is relayed, by its community, to the servers of the
community's moderators and of the reported author.
"""
import pytest
from flask import g

from app import db
from app.models import (ActivityPubLog, Conversation, Notification, Report, Site,
                        utcnow)
from tests.factories import (grant_permission, make_community, make_instance,
                             make_post, make_post_reply, make_user)

pytestmark = pytest.mark.usefixtures('site')
PEER = 'peer.test'
HOST = 'test.piefed.local'


@pytest.fixture
def env(app, db_session, monkeypatch):
    """A local community with a post and a reply, a local user, and a remote reporter. `LOG_ACTIVITYPUB_TO_DB`
    is on because the tests read the log row.
    """
    from types import SimpleNamespace
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()

    local = make_instance(HOST, software='piefed')
    admin = make_user(local, 'founder', local=True)
    # A row in `user_role`, not only `g.admin_ids`: the dispatcher runs in its own app context, where `g` has
    # none, and `Site.admins()` then joins `user_role`, so an admin without a row would not be notified.
    grant_permission(admin, 'change instance settings')
    g.admin_ids = [admin.id]
    author = make_user(local, 'author', local=True)
    # A peer names a local account by its `ap_profile_id`, which `make_user(local=True)` leaves None.
    author.ap_profile_id = f'https://{HOST}/u/author'
    community = make_community('general')
    db.session.commit()
    post = make_post(community, author, f'https://{HOST}/c/general/p/1/a-post',
                     title='A POST')
    reply = make_post_reply(post, author, body='a reply')
    reply.ap_id = f'https://{HOST}/comment/1'
    peer = make_instance(PEER)
    reporter = make_user(peer, 'reporter')
    reporter.ap_profile_id = f'https://{PEER}/u/reporter'
    reporter.ap_fetched_at = utcnow()
    db.session.commit()
    return SimpleNamespace(community=community, post=post, reply=reply,
                           author=author, reporter=reporter, admin=admin,
                           peer=peer, local=local)


def _flag(env, target_ap_id):
    """A Flag as Lemmy 0.19 sends one: `to` names the community, which Lemmy's Report requires, with `audience`."""
    return {'@context': 'https://www.w3.org/ns/activitystreams',
            'id': f'https://{PEER}/activities/flag/1', 'type': 'Flag',
            'actor': env.reporter.ap_profile_id, 'to': [env.community.public_url()],
            'audience': env.community.public_url(), 'object': target_ap_id,
            'summary': 'spam'}


def _report(env, reported):
    """What `process_report` returned, and what it wrote."""
    from app.activitypub.util import process_report
    before = Report.query.count()
    answered = process_report(env.reporter, reported,
                              _flag(env, 'https://example.test/x'), db.session)
    db.session.commit()
    return answered, Report.query.count() - before


class TestWhatCanBeReported:
    def test_a_post_resolves_to_a_post(self, env):
        from app.activitypub.util import find_reported_object

        assert find_reported_object(env.post.ap_id) is env.post

    def test_a_reply_resolves_to_a_reply(self, env):
        from app.activitypub.util import find_reported_object

        assert find_reported_object(env.reply.ap_id) is env.reply

    def test_a_user_resolves_to_a_user(self, env):
        from app.activitypub.util import find_reported_object

        assert find_reported_object(env.author.ap_profile_id) is env.author

    def test_a_community_resolves_to_a_community(self, env):
        """Wider than the function's annotation says: `find_actor_or_create` also returns a Community or a Feed."""
        from app.activitypub.util import find_reported_object

        assert find_reported_object(env.community.ap_profile_id) is env.community

    def test_an_id_naming_nothing_resolves_to_nothing(self, env):
        from app.activitypub.util import find_reported_object

        assert find_reported_object('https://peer.test/nothing/here') is None


class TestWhatProcessReportAnswers:
    def test_a_post_is_recorded(self, env):
        answered, written = _report(env, env.post)

        assert answered is True
        assert written == 1

    def test_a_reply_is_recorded(self, env):
        answered, written = _report(env, env.reply)

        assert answered is True
        assert written == 1

    def test_a_user_is_recorded(self, env):
        answered, written = _report(env, env.author)

        assert answered is True
        assert written == 1

    def test_a_community_is_not_recorded_and_says_so(self, env):
        answered, written = _report(env, env.community)

        assert answered is False
        assert written == 0

    def test_a_conversation_is_not_recorded_and_says_so(self, env):
        conversation = Conversation(user_id=env.author.id)
        db.session.add(conversation)
        db.session.commit()

        answered, written = _report(env, conversation)

        assert answered is False
        assert written == 0

    def test_something_no_arm_matches_is_not_recorded_either(self, env):
        """For example a Feed, which `find_actor_or_create` can return."""
        from tests.factories import make_local_feed
        feed = make_local_feed('afeed', public=True)
        db.session.commit()

        answered, written = _report(env, feed)

        assert answered is False
        assert written == 0

    @pytest.mark.parametrize('attribute', ['post', 'reply', 'author'])
    def test_a_target_exempt_from_reports_is_not_recorded(self, env, attribute):
        """`reports == -1` marks a target exempt from reports; nothing is written, so the answer must be False."""
        target = getattr(env, attribute)
        target.reports = -1
        db.session.commit()

        answered, written = _report(env, target)

        assert answered is False
        assert written == 0


def _dispatch(env, target_ap_id, monkeypatch):
    """Put a Flag through the inbox; return the log row and what was announced."""
    import app.activitypub.routes as routes
    announced = []

    def record_announce(*args, **kwargs):
        announced.append({'community': args[0], 'kwargs': kwargs})

    monkeypatch.setattr(routes, 'announce_activity_to_followers', record_announce)
    activity = _flag(env, target_ap_id)
    routes.process_inbox_request(activity, store_ap_json=False)
    rows = ActivityPubLog.query.all()
    return rows, announced


class TestTheInboxFlagBranch:
    def test_a_reported_post_is_a_success_and_is_announced(self, env, monkeypatch):
        """The one kind of target, with a reply, that is recorded, logged as a success and announced."""
        rows, announced = _dispatch(env, env.post.ap_id, monkeypatch)

        assert [row.result for row in rows] == ['success']
        assert len(announced) == 1
        assert announced[0]['community'].id == env.community.id
        assert announced[0]['kwargs']['is_flag'] is True

    def test_a_reported_user_is_recorded_and_no_longer_crashes(self, env,
                                                              monkeypatch):
        """A user has no `community` to announce to. An exception here would come after the report was
        committed, so each retry by the peer would record it again.
        """
        rows, announced = _dispatch(env, env.author.ap_profile_id, monkeypatch)

        assert Report.query.count() == 1
        assert [row.result for row in rows] == ['success']
        assert announced == []

    def test_a_reported_community_is_logged_as_ignored(self, env, monkeypatch):
        """The message names the type, so nobody goes looking for a deleted post."""
        rows, announced = _dispatch(env, env.community.ap_profile_id, monkeypatch)

        assert Report.query.count() == 0
        assert [row.result for row in rows] == ['ignored']
        assert 'Community' in rows[0].exception_message
        assert announced == []

    def test_a_reported_id_naming_nothing_keeps_its_own_message(self, env,
                                                               monkeypatch):
        rows, announced = _dispatch(env, 'https://peer.test/nothing', monkeypatch)

        assert [row.result for row in rows] == ['ignored']
        assert 'missing content' in rows[0].exception_message
        assert announced == []

    def test_a_reported_reply_is_announced_with_its_own_community(self, env,
                                                                 monkeypatch):
        rows, announced = _dispatch(env, env.reply.ap_id, monkeypatch)

        assert [row.result for row in rows] == ['success']
        assert len(announced) == 1
        assert announced[0]['community'].id == env.community.id

    def test_the_report_row_carries_what_the_admin_page_reads(self, env,
                                                             monkeypatch):
        """`targets` is what the admin's report page renders."""
        _dispatch(env, env.post.ap_id, monkeypatch)

        report = Report.query.one()
        assert report.targets['suspect_post_id'] == env.post.id
        assert report.targets['reporter_user_name'] == env.reporter.ap_id
        assert report.reasons == 'spam'

    def test_an_admin_is_notified_about_a_reported_user(self, env, monkeypatch):
        _dispatch(env, env.author.ap_profile_id, monkeypatch)

        notifications = Notification.query.filter_by(user_id=env.admin.id).all()
        assert len(notifications) == 1


@pytest.mark.parametrize('fields, reasons', [
    ({'summary': None, 'content': None}, ''),  # Mbin, when no reason was given
    ({'summary': None, 'content': 'from content'}, 'from content'),
    ({'content': 'peertube puts it here'}, 'peertube puts it here'),
    ({'summary': ['not', 'text']}, ''),
    ({'summary': 'spam', 'content': 'ignored'}, 'spam'),
    ({}, ''),
])
@pytest.mark.parametrize('target', ['post', 'reply'])
def test_a_flag_records_the_first_reason_given_as_text(env, fields, reasons, target):
    from app.activitypub.util import process_report
    flag = {k: v for k, v in _flag(env, 'https://example.test/x').items() if k != 'summary'} | fields

    assert process_report(env.reporter, getattr(env, target), flag, db.session) is True
    db.session.commit()

    assert [(report.reasons, report.description) for report in Report.query.all()] == [(reasons, '')]


@pytest.mark.parametrize('names, reported', [
    (lambda env: [env.author.ap_profile_id, env.post.ap_id], 'post'),     # Mastodon: the account, then a status
    (lambda env: [env.author.ap_profile_id, env.reply.ap_id], 'reply'),
    (lambda env: [env.post.ap_id, env.author.ap_profile_id], 'post'),
    (lambda env: [env.author.ap_profile_id], 'author'),                   # an account reported with no status
    (lambda env: [{'id': env.post.ap_id}, env.author.ap_profile_id], 'post'),
    (lambda env: env.post.ap_id, 'post'),
])
def test_a_flag_reports_the_content_it_names_before_the_account(env, monkeypatch, names, reported):
    """Mastodon's Flag names the reported account and statuses as a list. The first post or comment named is
    reported; with none, the account.
    """
    from app.activitypub.util import find_reported_object
    assert find_reported_object(names(env)) is getattr(env, reported)

    rows, _announced = _dispatch(env, names(env), monkeypatch)

    assert [row.result for row in rows] == ['success']
    assert Report.query.count() == 1


@pytest.mark.parametrize('names', [[], [None, 7], {'no': 'id'}, None, ['https://elsewhere.example/nothing-here']])
def test_a_flag_that_names_nothing_held_here_reports_nothing(env, monkeypatch, names):
    from app.activitypub.util import find_reported_object
    monkeypatch.setattr('app.activitypub.util.find_actor_or_create', lambda *args, **kwargs: None)
    assert find_reported_object(names) is None

    rows, _announced = _dispatch(env, names, monkeypatch)

    assert Report.query.count() == 0
    assert [row.result for row in rows] != ['success']
