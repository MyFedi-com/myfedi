"""Small endpoints of app/main/routes.py.

/honey/<anything> is a trap for scrapers: three signed-out visits within 24 hours ban the address for four weeks, and
other pages then answer it 403. /bot_challenge/<uuid> clears an account's bot flag. /webhook hands JSON from a caller
with the secret to the plugins. /share starts a post from a link. /my-year-in-review says there is nothing to show.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import BotChallenge, Site
from tests.factories import make_community, make_community_member, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    g.site.private_instance = False
    g.site.honeypot = True
    user = make_user(api_baseline.instance_local, 'trapwatcher', local=True)
    user.verified = True
    user.private_key = 'x'
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return SimpleNamespace(app=app, client=client, anonymous=app.test_client(),
                           user=user, baseline=api_baseline, site=g.site)


@pytest.fixture
def redis():
    from app import redis_client

    assert redis_client is not None, 'these rows are about what is written to redis'
    for pattern in ('honeypot:*', 'ban:*'):
        keys = redis_client.keys(pattern)
        if keys:
            redis_client.delete(*keys)
    yield redis_client
    for pattern in ('honeypot:*', 'ban:*'):
        keys = redis_client.keys(pattern)
        if keys:
            redis_client.delete(*keys)


class TestTheScraperTrap:

    def test_a_third_visit_bans_the_address_for_four_weeks(self, env, redis):
        """The expiry is checked because a wrong one would lock a real reader out for longer, or let a scraper back in.
        """
        env.anonymous.get('/honey/one')
        env.anonymous.get('/honey/two')

        # the ban is looked up by pattern, so the test need not know the address of the test client
        assert redis.keys('ban:*') == []

        env.anonymous.get('/honey/three')

        banned = redis.keys('ban:*')
        assert len(banned) == 1
        assert 86400 * 7 * 4 - 60 < redis.ttl(banned[0]) <= 86400 * 7 * 4

    def test_the_ban_is_what_refuses_an_ordinary_page(self, env, redis):
        """Pages that have nothing to do with the trap read the ban it wrote."""
        community = make_community('victimland')
        db.session.commit()

        before = env.anonymous.get(f'/c/{community.name}')
        for n in range(3):
            env.anonymous.get(f'/honey/{n}')
        after = env.anonymous.get(f'/c/{community.name}')

        assert before.status_code == 200
        assert after.status_code == 403

    def test_a_signed_in_visitor_is_never_trapped(self, env, redis):
        """An account that follows the hidden link is a person or their prefetcher, not a scraper."""
        for n in range(4):
            env.client.get(f'/honey/{n}')

        assert redis.keys('honeypot:*') == []
        assert redis.keys('ban:*') == []

    @pytest.mark.parametrize('headers', [
        {'Sec-Fetch-Dest': 'image'},
        {'Sec-Fetch-Dest': 'audio'},
        {'Sec-Fetch-Dest': 'video'},
        {'Accept': 'image/avif,image/webp,*/*'},
    ])
    def test_a_media_fetch_is_not_treated_as_a_visit(self, env, redis, headers):
        """A browser that renders or prefetches the trap as an image sends these headers. Banning on them would lock
        out real readers.
        """
        for n in range(4):
            env.anonymous.get(f'/honey/{n}', headers=headers)

        assert redis.keys('ban:*') == []

    def test_the_trap_still_answers_with_something(self, env, redis):
        """A trap that announced itself with an error would be skipped by the next crawler."""
        response = env.anonymous.get('/honey/whatever')

        assert response.status_code == 200
        assert len(response.get_data(as_text=True)) > 0

    def test_the_honeypot_can_be_switched_off_by_the_site(self, env, redis):
        """The ban stays in Redis for weeks after the setting is off, and must not be enforced then."""
        community = make_community('victimland')
        db.session.commit()
        for n in range(3):
            env.anonymous.get(f'/honey/{n}')
        env.site.honeypot = False
        db.session.commit()

        response = env.anonymous.get(f'/c/{community.name}')

        assert response.status_code == 200


class TestTheBotChallenge:
    """The URL needs no login: the uuid is the credential."""

    def test_answering_the_challenge_clears_the_flag(self, env):
        """The answer is read from the database as well as from the page."""
        challenge = BotChallenge(uuid='11111111-1111-1111-1111-111111111111',
                                 user_id=env.user.id, is_a_bot=None)
        db.session.add(challenge)
        db.session.commit()

        response = env.anonymous.get(f'/bot_challenge/{challenge.uuid}')

        assert response.status_code == 200
        assert 'human' in response.get_data(as_text=True)
        assert challenge.is_a_bot is False

    def test_a_challenge_already_marked_a_bot_is_not_cleared(self, env):
        """The flag means that the deadline passed. Following the link afterwards must not undo it."""
        challenge = BotChallenge(uuid='22222222-2222-2222-2222-222222222222',
                                 user_id=env.user.id, is_a_bot=True)
        db.session.add(challenge)
        db.session.commit()

        response = env.anonymous.get(f'/bot_challenge/{challenge.uuid}')

        assert response.status_code == 200
        assert 'flagged as a bot' in response.get_data(as_text=True)
        assert challenge.is_a_bot is True

    def test_an_unknown_uuid_is_a_404(self, env):
        response = env.anonymous.get('/bot_challenge/33333333-3333-3333-3333-333333333333')

        assert response.status_code == 404


class TestTheWebhook:
    """Only a caller that sends `WEBHOOK_SECRET` in `X-Webhook-Secret` reaches the plugins. With no secret configured,
    the endpoint does not exist.
    """

    SECRET = 'a-shared-secret'

    @pytest.fixture
    def fired(self, env, monkeypatch):
        fired = []
        monkeypatch.setattr('app.main.routes.plugins.fire_hook',
                            lambda name, payload: fired.append((name, payload)))
        monkeypatch.setitem(env.app.config, 'WEBHOOK_SECRET', self.SECRET)
        return fired

    def test_a_payload_is_accepted_and_handed_to_the_plugins(self, env, fired):
        response = env.anonymous.post('/webhook', json={'event': 'ping', 'id': 7},
                                      headers={'X-Webhook-Secret': self.SECRET})

        assert response.status_code == 202
        assert fired == [('webhook', {'event': 'ping', 'id': 7})]

    def test_with_no_secret_configured_the_endpoint_does_not_exist(self, env, fired,
                                                                    monkeypatch):
        monkeypatch.setitem(env.app.config, 'WEBHOOK_SECRET', '')

        response = env.anonymous.post('/webhook', json={'event': 'ping'},
                                      headers={'X-Webhook-Secret': ''})

        assert response.status_code == 404
        assert fired == []

    @pytest.mark.parametrize('headers', [{}, {'X-Webhook-Secret': 'wrong'}],
                             ids=['missing', 'wrong'])
    def test_a_caller_without_the_secret_is_refused(self, env, fired, headers):
        response = env.anonymous.post('/webhook', json={'event': 'ping'}, headers=headers)

        assert response.status_code == 403
        assert fired == []

    def test_an_empty_payload_is_refused_without_firing_anything(self, env, fired):
        response = env.anonymous.post('/webhook', json={},
                                      headers={'X-Webhook-Secret': self.SECRET})

        assert response.status_code == 400
        assert response.get_json()['error'] == 'no payload received'
        assert fired == []

    def test_a_body_that_is_not_json_is_refused_too(self, env, fired):
        """Flask refuses the body before the endpoint's own check."""
        response = env.anonymous.post('/webhook', data='not json',
                                      content_type='text/plain',
                                      headers={'X-Webhook-Secret': self.SECRET})

        assert response.status_code >= 400
        assert fired == []


class TestSharingALink:

    def test_a_submitted_share_redirects_and_remembers_the_community(self, env):
        """The cookie makes the next share default to the same community, and the deleted ones held a half-finished
        post.
        """
        community = make_community('sharehere')
        make_community_member(env.user, community)
        db.session.commit()

        response = env.client.post('/share?url=https://example.com/story&title=Story',
                                   data={'which_community': community.id},
                                   follow_redirects=False)

        assert response.status_code == 302
        # community.add_post builds /community/<name>/submit/<type>
        assert response.headers['Location'].startswith(
            f'/community/{community.name}/submit/link')
        assert 'link=https://example.com/story' in response.headers['Location']
        cookies = response.headers.getlist('Set-Cookie')
        assert any(f'cross_post_community_id={community.id}' in c for c in cookies)
        for cleared in ['post_title', 'post_description', 'post_tags']:
            assert any(c.startswith(f'{cleared}=;') for c in cookies), cleared

    def test_an_id_outside_the_form_choices_never_reaches_the_lookup(self, env):
        """The form offers only communities the viewer could post in, so a banned one is refused as an invalid choice
        and the page is shown again.
        """
        mine = make_community('sharehere')
        make_community_member(env.user, mine)
        db.session.commit()

        response = env.client.post(
            '/share?url=https://example.com/story',
            data={'which_community': env.baseline.banned_community.id})

        assert response.status_code == 200
        assert 'Set-Cookie' not in response.headers or \
            not any('cross_post_community_id' in c
                    for c in response.headers.getlist('Set-Cookie'))


class TestTheYearInReview:

    def test_it_says_there_is_nothing_to_show(self, env):
        response = env.client.get('/my-year-in-review/2026')

        assert response.status_code == 200
        # the apostrophe before this is escaped in the page
        assert 'track you' in response.get_data(as_text=True)

    def test_it_needs_a_login(self, env):
        response = env.anonymous.get('/my-year-in-review/2026')

        assert response.status_code == 302
