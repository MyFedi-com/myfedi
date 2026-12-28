"""Three pages of app/main/routes.py whose answer depends on what the caller sends: the modlog's name filters,
/manifest.json, which is chosen by the User-Agent, and /r/randomnsfw, which leaves out the instances the viewer
blocked.
"""
from types import SimpleNamespace

import pytest
from flask import current_app, g

from app import db
from app.models import Community, Instance, InstanceBlock, ModLog, Site
from tests.factories import make_community, make_instance, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    return SimpleNamespace(app=app, site=site, baseline=api_baseline,
                           client=app.test_client())


def signed_in_client(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


class TestNamingSomebodyInTheModlog:
    """Both filters take a local account as `name` or `name@this.instance`, and a remote one by its handle. The entries
    are told apart by their `reason`, which appears nowhere else on the page.
    """

    @pytest.fixture
    def seeded(self, env):
        local_mod = make_user(env.baseline.instance_local, 'localmod', local=True)
        peer = make_instance('peer.example')
        remote_suspect = make_user(peer, 'wanderer')
        remote_suspect.ap_id = 'wanderer@peer.example'
        local_suspect = make_user(env.baseline.instance_local, 'localrascal', local=True)
        community = make_community('modlogland')
        db.session.commit()
        db.session.add(ModLog(user_id=local_mod.id, target_user_id=local_suspect.id,
                              community_id=community.id, type='mod',
                              action='delete_post', reason='localspam', public=True,
                              link='post/1', link_text='a post'))
        db.session.add(ModLog(user_id=env.baseline.user1.id,
                              target_user_id=remote_suspect.id,
                              community_id=community.id, type='mod',
                              action='ban_user', reason='remoterudeness', public=True,
                              link='u/1', link_text='someone'))
        db.session.commit()
        env.local_mod = local_mod
        env.local_suspect = local_suspect
        env.remote_suspect = remote_suspect
        return env

    def test_a_suspect_named_with_this_instances_domain_is_the_local_account(self,
                                                                            seeded):
        """A handle copied out of a post carries this server's name, while the account is stored under the bare one."""
        server = current_app.config['SERVER_NAME']

        response = seeded.client.get(
            f'/modlog?suspect_user_name=localrascal@{server}')

        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert 'localspam' in body
        assert 'remoterudeness' not in body

    def test_a_remote_suspect_is_found_by_their_ap_id(self, seeded):
        response = seeded.client.get(
            '/modlog?suspect_user_name=wanderer@peer.example')

        body = response.get_data(as_text=True)
        assert 'remoterudeness' in body
        assert 'localspam' not in body

    def test_a_moderator_named_with_this_instances_domain_is_the_local_account(self,
                                                                              seeded):
        """The two filters read different columns: this one names who acted, not who it was about."""
        server = current_app.config['SERVER_NAME']

        response = seeded.client.get(f'/modlog?user_name=localmod@{server}')

        body = response.get_data(as_text=True)
        assert 'localspam' in body
        assert 'remoterudeness' not in body

    def test_a_name_nobody_holds_narrows_nothing(self, seeded):
        """The log is shown unfiltered, not empty."""
        response = seeded.client.get('/modlog?suspect_user_name=nosuchperson')

        body = response.get_data(as_text=True)
        assert 'localspam' in body
        assert 'remoterudeness' in body


class TestThePwaManifest:
    """Each platform has a manifest of its own under app/static/pwa_manifests, found by the name of the parsed
    operating system. An iPhone parses as "ios", which is a directory; a Mac parses as "mac os x", which the route maps
    to the same one.

    `piefed_manifest_version` in each file names the file. Other fields are the same in more than one.
    """

    IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
              'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 '
              'Safari/604.1')
    MAC = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 '
           '(KHTML, like Gecko) Version/17.0 Safari/605.1.15')
    ANDROID = ('Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 '
               '(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36')

    def _manifest(self, env, user_agent):
        response = env.client.get('/manifest.json',
                                  headers={'User-Agent': user_agent})

        assert response.status_code == 200
        return response.get_json()

    def test_a_mac_is_served_the_ios_manifest(self, env):
        served = self._manifest(env, self.MAC)

        assert served['piefed_manifest_version'] == 'ios'

    def test_an_iphone_is_served_the_ios_manifest_without_the_mapping(self, env):
        served = self._manifest(env, self.IPHONE)

        assert served['piefed_manifest_version'] == 'ios'

    def test_an_android_phone_is_served_the_android_manifest(self, env):
        served = self._manifest(env, self.ANDROID)

        assert served['piefed_manifest_version'] == 'android'

    def test_an_unknown_platform_falls_back_to_the_default(self, env):
        """There is no directory for Windows."""
        served = self._manifest(env, 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)')

        assert served['piefed_manifest_version'] == 'default'

    def test_the_site_name_is_written_into_whichever_file_was_opened(self, env):
        """The file on disk is a template."""
        env.site.name = 'A Named Instance'
        env.site.description = 'with a description'
        db.session.commit()

        served = self._manifest(env, self.MAC)

        assert served['piefed_manifest_version'] == 'ios'
        assert served['name'] == 'A Named Instance'
        assert served['description'] == 'with a description'


class TestTheRandomNsfwCommunity:
    """The query has two forms: with blocked instances to leave out, and without."""

    @pytest.fixture
    def seeded(self, env):
        peer = make_instance('nsfwpeer.example')
        community = make_community('adultsonly', host='nsfwpeer.example')
        community.instance_id = peer.id
        community.nsfw = True
        community.post_count = 5
        community.private = False
        db.session.commit()
        env.peer = peer
        env.community = community
        return env

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_anonymous_viewer_is_sent_to_an_nsfw_community(self, seeded):
        response = seeded.client.get('/r/randomnsfw')

        assert response.status_code == 302
        assert 'adultsonly' in response.headers['Location']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_viewer_who_has_blocked_the_instance_is_told_there_are_none(self, seeded):
        """The only NSFW community is on the blocked instance, so there is nothing to redirect to."""
        reader = make_user(seeded.baseline.instance_local, 'blocker', local=True)
        reader.verified = True
        db.session.add(InstanceBlock(user_id=reader.id, instance_id=seeded.peer.id))
        db.session.commit()

        response = signed_in_client(seeded.app, reader).get('/r/randomnsfw')

        assert response.status_code == 200
        assert 'No communities found' in response.get_data(as_text=True)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_viewer_who_has_blocked_something_else_still_gets_one(self, seeded):
        """A list of blocks must leave out only what is on it."""
        other = make_instance('irrelevant.example')
        reader = make_user(seeded.baseline.instance_local, 'otherblocker', local=True)
        reader.verified = True
        db.session.add(InstanceBlock(user_id=reader.id, instance_id=other.id))
        db.session.commit()

        response = signed_in_client(seeded.app, reader).get('/r/randomnsfw')

        assert response.status_code == 302
        assert 'adultsonly' in response.headers['Location']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_private_community_is_never_the_random_one(self, seeded):
        """A link to an invite-only community would tell anybody that it exists."""
        seeded.community.private = True
        db.session.commit()

        response = seeded.client.get('/r/randomnsfw')

        assert response.status_code == 200
        assert 'No communities found' in response.get_data(as_text=True)
