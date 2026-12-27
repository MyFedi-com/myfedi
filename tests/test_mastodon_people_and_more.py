"""The smaller Mastodon reads that apps ask for: accounts by id, account search, an account's followers and following,
familiar followers, featured tags, identity proofs, announcements, the notification policy, a hashtag and the instance's
rules. Also PeerTube's quota used.
"""
import pytest

from app import db
from app.models import Tag
from app.oauth_server import tokens
from app.utils import set_setting
from tests.factories import make_follow, make_user


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Mastodon', ['https://app.example/cb'], 'read write follow', None)
    me, alex, blair, casey = (make_user(None, name, local=True) for name in ('peopleme', 'alexp', 'blairp', 'caseyp'))
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'alex': alex, 'blair': blair, 'casey': casey, 'app': registered, 'token': access,
            'client': app.test_client()}


def _get(world, path, token=True, **query):
    headers = {'Authorization': f"Bearer {world['token']}"} if token else {}
    return world['client'].get(path, headers=headers, query_string=query)


def _ids(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return [account['id'] for account in response.get_json()]


def test_accounts_by_id(world):
    alex, blair = world['alex'], world['blair']
    found = _ids(_get(world, '/api/v1/accounts', **{'id[]': [str(alex.id), str(blair.id), '999999999', 'x']}))
    assert found == [str(alex.id), str(blair.id)]
    assert _ids(_get(world, '/api/v1/accounts')) == []


def test_account_search(world):
    found = _ids(_get(world, '/api/v1/accounts/search', q='alexp', limit='5'))
    assert found == [str(world['alex'].id)]
    assert _ids(_get(world, '/api/v1/accounts/search', q='')) == []
    assert _get(world, '/api/v1/accounts/search', token=False, q='alexp').status_code == 401


def test_followers_and_following_follow_the_persons_profile_setting(world):
    alex, blair, casey = world['alex'], world['blair'], world['casey']
    make_follow(blair, alex)
    make_follow(casey, alex)
    make_follow(alex, casey)
    db.session.commit()
    assert sorted(_ids(_get(world, f'/api/v1/accounts/{alex.id}/followers'))) == sorted([str(blair.id),
                                                                                       str(casey.id)])
    first = _get(world, f'/api/v1/accounts/{alex.id}/followers', limit='1')
    assert len(_ids(first)) == 1 and 'max_id=' in first.headers['Link']
    rest = _get(world, f"/api/v1/accounts/{alex.id}/followers", limit='1',
                max_id=first.headers['Link'].split('max_id=')[1].split('>')[0].split('&')[0])
    assert len(_ids(rest)) == 1 and _ids(rest) != _ids(first)
    alex.profile_followers = 'count'
    db.session.commit()
    assert _ids(_get(world, f'/api/v1/accounts/{alex.id}/followers')) == []
    # Whom a person follows is shown to nobody else, and no setting changes that.
    assert _ids(_get(world, f'/api/v1/accounts/{alex.id}/following')) == []
    assert _ids(_get(world, f"/api/v1/accounts/{world['me'].id}/following")) == []
    make_follow(world['me'], alex)
    db.session.commit()
    assert _ids(_get(world, f"/api/v1/accounts/{world['me'].id}/following")) == [str(alex.id)]
    assert _get(world, '/api/v1/accounts/999999999/followers').status_code == 404
    assert _get(world, f'/api/v1/accounts/{2 ** 40}/following').status_code == 404


def test_familiar_followers_are_people_i_follow_who_follow_them(world):
    """Casey's own setting does not hide whom casey follows: alex's setting decides who sees alex's followers."""
    me, alex, blair, casey = world['me'], world['alex'], world['blair'], world['casey']
    make_follow(me, blair)
    make_follow(me, casey)
    make_follow(blair, alex)
    make_follow(casey, alex)
    db.session.commit()
    casey.profile_followers = 'none'
    alex_entry, blair_entry = _get(world, '/api/v1/accounts/familiar_followers',
                                   **{'id[]': [str(alex.id), str(blair.id)]}).get_json()
    assert alex_entry['id'] == str(alex.id)
    assert sorted(account['id'] for account in alex_entry['accounts']) == sorted([str(blair.id), str(casey.id)])
    assert blair_entry == {'id': str(blair.id), 'accounts': []}
    alex.profile_followers = 'none'
    db.session.commit()
    [hidden] = _get(world, '/api/v1/accounts/familiar_followers', **{'id[]': str(alex.id)}).get_json()
    assert hidden == {'id': str(alex.id), 'accounts': []}
    assert _get(world, '/api/v1/accounts/familiar_followers', **{'id[]': ['x', '999999999']}).get_json() == []


@pytest.mark.parametrize('path', ['/api/v1/featured_tags', '/api/v1/featured_tags/suggestions',
                                  'ACCOUNT/featured_tags', 'ACCOUNT/identity_proofs'])
def test_what_piefed_keeps_none_of_is_empty(world, path):
    path = path.replace('ACCOUNT', f"/api/v1/accounts/{world['alex'].id}")
    response = _get(world, path)
    assert response.status_code == 200 and response.get_json() == []


def test_an_unknown_accounts_featured_tags_are_not_found(world):
    assert _get(world, '/api/v1/accounts/999999999/featured_tags').status_code == 404


def test_the_sites_announcement_is_the_one_announcement(world):
    assert _get(world, '/api/v1/announcements').get_json() == []
    set_setting('announcement_html', '<p>Maintenance on Sunday.</p>')
    [announcement] = _get(world, '/api/v1/announcements').get_json()
    assert announcement['content'] == '<p>Maintenance on Sunday.</p>' and announcement['read'] is False
    assert announcement['mentions'] == [] and announcement['reactions'] == [] and announcement['all_day'] is False
    dismissed = world['client'].post(f"/api/v1/announcements/{announcement['id']}/dismiss",
                                     headers={'Authorization': f"Bearer {world['token']}"})
    assert dismissed.status_code == 200 and dismissed.get_json() == {}


def test_the_notification_policy_lets_everything_through(world):
    v2 = _get(world, '/api/v2/notifications/policy').get_json()
    assert v2['for_not_following'] == v2['for_new_accounts'] == v2['for_private_mentions'] == 'accept'
    assert v2['summary'] == {'pending_requests_count': 0, 'pending_notifications_count': 0}
    v1 = _get(world, '/api/v1/notifications/policy').get_json()
    assert v1['filter_not_following'] is False and v1['summary']['pending_requests_count'] == 0
    assert _get(world, '/api/v2/notifications/policy', token=False).status_code == 401


def test_a_hashtag(world):
    db.session.add_all([Tag(name='interopapps', display_as='InteropApps', post_count=3),
                        Tag(name='banned', banned=True)])
    db.session.commit()
    tag = _get(world, '/api/v1/tags/InteropApps').get_json()
    assert tag['name'] == 'InteropApps' and tag['url'].endswith('/tag/interopapps') and tag['following'] is False
    assert tag['history'] == []
    assert _get(world, '/api/v1/tags/banned').status_code == 404
    assert _get(world, '/api/v1/tags/nothing').status_code == 404


def test_the_instance_has_no_rules_of_its_own(world):
    response = _get(world, '/api/v1/instance/rules', token=False)
    assert response.status_code == 200 and response.get_json() == []


def test_peertubes_quota_used_is_none_of_an_unlimited_quota(world):
    response = world['client'].get('/api/v1/users/me/video-quota-used',
                                   headers={'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json() == {'videoQuotaUsed': 0, 'videoQuotaUsedDaily': 0}


def test_a_follower_list_names_whom_the_follower_count_counts(world):
    """A remote follower (an inward row) is listed; a banned or deleted one, and one the person blocked, are not."""
    from app.models import UserBlock
    from tests.factories import make_instance
    alex, blair, casey = world['alex'], world['blair'], world['casey']
    remote = make_user(make_instance('far.example'), 'farfollower')
    gone = make_user(None, 'gonefollower', local=True)
    make_follow(alex, remote, is_inward=True)   # the remote person follows alex
    for follower in (blair, casey, gone):
        make_follow(follower, alex)
    blair.banned, gone.deleted = True, True
    db.session.add(UserBlock(blocker_id=alex.id, blocked_id=casey.id))
    db.session.commit()
    assert _ids(_get(world, f'/api/v1/accounts/{alex.id}/followers')) == [str(remote.id)]
    make_follow(world['me'], remote)
    make_follow(world['me'], casey)
    db.session.commit()
    [familiar] = _get(world, '/api/v1/accounts/familiar_followers', **{'id[]': str(alex.id)}).get_json()
    assert [friend['id'] for friend in familiar['accounts']] == [str(remote.id)]
