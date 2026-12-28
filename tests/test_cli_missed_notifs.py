"""`flask send_missed_notifs` (app/cli.py), run by email_notifs.sh: an account with unread notifications since its last
visit, who asked for these emails, gets one digest listing them and up to 20 recent posts from its communities. The
member's own filters apply to those posts.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import cli, db
from app.constants import NOTIF_POST
from app.models import CronJobLog, Notification, Post, User, utcnow
from tests.factories import (make_community, make_community_block, make_community_member, make_domain,
                             make_domain_block, make_instance, make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')

TITLES = ('plain', 'by a bot', 'by a reposter', 'nsfl', 'nsfw', 'on a blocked domain', 'on another domain',
          'in a blocked community')


@pytest.fixture
def digest(app, db_session, monkeypatch):
    """A member of two communities, last seen two days ago, with one unread notification, and one post of each kind
    since then."""
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)
    member = make_user(instance, 'member', local=True)
    author = make_user(instance, 'author', local=True)
    member.email_unread, member.email_unread_sent = True, False
    member.last_seen = utcnow() - timedelta(days=2)
    member.verification_token = 'tok'
    member.hide_nsfw = member.hide_nsfl = 0   # on by default; the control shows everything
    general, other = make_community('general'), make_community('other')
    make_community_member(member, general)
    make_community_member(member, other)
    blocked_domain, other_domain = make_domain('spam.example'), make_domain('news.example')
    posts = {}
    for n, title in enumerate(TITLES):
        post = make_post(other if title == 'in a blocked community' else general, author,
                         f'https://test.piefed.local/post/{n}', title=title)
        post.from_bot = title == 'by a bot'
        post.from_reposter = title == 'by a reposter'
        post.nsfl = title == 'nsfl'
        post.nsfw = title == 'nsfw'
        post.domain_id = {'on a blocked domain': blocked_domain.id, 'on another domain': other_domain.id}.get(title)
        post.score = 100 - n
        posts[title] = post
    db.session.add(Notification(user_id=member.id, title='someone replied', url='/x', notif_type=NOTIF_POST,
                                created_at=utcnow() - timedelta(hours=1)))
    db.session.commit()
    sent = []
    monkeypatch.setattr('app.cli.send_email', lambda subject, **kw: sent.append(SimpleNamespace(subject=subject, **kw)))
    cli.register(app)
    return SimpleNamespace(member=member, general=general, other=other, blocked_domain=blocked_domain,
                           posts=posts, sent=sent)


def run(app):
    result = app.test_cli_runner().invoke(args=['send_missed_notifs'])
    db.session.expire_all()
    return result


def listed(mail):
    """The post titles the digest's HTML lists, in its order."""
    return [title for title in TITLES if f'>{title}</a>' in mail.html_body]


@pytest.mark.usefixtures('nsfw_shown')
def test_with_no_filters_the_digest_lists_every_recent_post_best_first(app, digest):
    """The control: each filter test below differs from this only in the filter it sets."""
    result = run(app)

    assert result.exit_code == 0, result.exception
    mail, = digest.sent
    assert mail.recipients == [digest.member.email]
    assert 'someone replied' in mail.html_body and 'someone replied' in mail.text_body
    assert listed(mail) == list(TITLES)
    assert db.session.get(User, digest.member.id).email_unread_sent is True
    assert CronJobLog.query.filter_by(name='send_missed_notifs').count() == 1


@pytest.mark.usefixtures('nsfw_shown')
@pytest.mark.parametrize('setting, hidden', [('ignore_bots', 'by a bot'), ('ignore_reposters', 'by a reposter'),
                                             ('hide_nsfl', 'nsfl'), ('hide_nsfw', 'nsfw')])
def test_a_members_content_filter_keeps_those_posts_out_of_the_digest(app, digest, setting, hidden):
    setattr(digest.member, setting, 1)
    db.session.commit()

    run(app)

    assert listed(digest.sent[0]) == [title for title in TITLES if title != hidden]


@pytest.mark.usefixtures('nsfw_shown')
def test_posts_on_a_blocked_domain_are_left_out_and_posts_without_a_domain_kept(app, digest):
    make_domain_block(digest.member, digest.blocked_domain)

    run(app)

    assert listed(digest.sent[0]) == [title for title in TITLES if title != 'on a blocked domain']


@pytest.mark.usefixtures('nsfw_shown')
def test_posts_in_a_blocked_community_are_left_out_even_for_a_member(app, digest):
    make_community_block(digest.member, digest.other)

    run(app)

    assert listed(digest.sent[0]) == [title for title in TITLES if title != 'in a blocked community']


def test_every_filter_at_once_leaves_only_the_plain_post(app, digest):
    member = digest.member
    member.ignore_bots = member.ignore_reposters = member.hide_nsfl = member.hide_nsfw = 1
    db.session.commit()
    make_domain_block(member, digest.blocked_domain)
    make_community_block(member, digest.other)

    run(app)

    assert listed(digest.sent[0]) == ['plain', 'on another domain']


def test_posts_from_before_the_last_visit_are_not_listed(app, digest):
    digest.posts['plain'].posted_at = utcnow() - timedelta(days=3)
    db.session.commit()

    run(app)

    assert 'plain' not in listed(digest.sent[0])


@pytest.mark.parametrize('change', ['already emailed', 'does not want it', 'notification read',
                                    'notification older than the visit'])
def test_no_digest_without_a_reason_to_send_one(app, digest, change):
    member = digest.member
    notification = Notification.query.filter_by(user_id=member.id).one()
    if change == 'already emailed':
        member.email_unread_sent = True
    elif change == 'does not want it':
        member.email_unread = False
    elif change == 'notification read':
        notification.read = True
    else:
        notification.created_at = member.last_seen - timedelta(minutes=1)
    db.session.commit()

    run(app)

    assert digest.sent == []


def test_a_failed_send_fails_the_job_and_leaves_the_member_unsettled(app, digest, monkeypatch):
    """The error reaches cron, and the member is not marked as emailed, so the next run tries again."""
    def refuse(subject, **kwargs):
        raise ConnectionRefusedError('smtp down')
    monkeypatch.setattr('app.cli.send_email', refuse)

    result = run(app)

    assert isinstance(result.exception, ConnectionRefusedError)
    assert db.session.get(User, digest.member.id).email_unread_sent is False
    assert CronJobLog.query.filter_by(name='send_missed_notifs').count() == 0


def test_more_than_twenty_posts_are_cut_to_the_twenty_best(app, digest):
    author = User.query.filter_by(user_name='author').one()
    for n in range(25):
        post = make_post(digest.general, author, f'https://test.piefed.local/post/extra{n}', title=f'extra {n:02}')
        post.score = 1000 + n
    db.session.commit()

    run(app)

    html = digest.sent[0].html_body
    assert [n for n in range(25) if f'>extra {n:02}</a>' in html] == list(range(5, 25))
    assert listed(digest.sent[0]) == []
    assert db.session.query(Post).count() == len(TITLES) + 25
