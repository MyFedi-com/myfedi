"""The two read-only audits of actor rows in app/cli.py: `find_cross_host_actors`, for a row whose `ap_profile_id` host
disagrees with its `ap_domain`, and `find_unhosted_local_actors`, for a local row whose URLs name no domain of ours.

Each must report a bad row, leave a good one out, and write nothing (most tests compare row counts).
"""

from app.cli import find_cross_host_actors, find_unhosted_local_actors
from app.models import Community, Feed, User
from tests.factories import make_instance

import pytest


@pytest.fixture
def instance(app, db_session):
    return make_instance('test.piefed.local', software='piefed')


def _counts(session):
    return (
        session.query(User).count(),
        session.query(Community).count(),
        session.query(Feed).count(),
    )


class TestMismatchedRowsAreReported:
    """One mismatched row per table. Each has a good row beside it, so an audit that reports everything fails."""

    def test_a_mismatched_user_is_reported(self, app, db_session, instance):
        consistent = User(user_name='alice', email='alice@example.com', instance_id=instance.id,
                          verified=True, ap_id='alice@good.example',
                          ap_profile_id='https://good.example/u/alice', ap_domain='good.example')
        mismatched = User(user_name='mallory', email='mallory@example.com', instance_id=instance.id,
                          verified=True, ap_id='mallory@evil.example',
                          ap_profile_id='https://evil.example/u/mallory', ap_domain='good.example')
        db_session.add_all([consistent, mismatched])
        db_session.commit()
        before = _counts(db_session)

        mismatches = find_cross_host_actors(db_session)

        assert _counts(db_session) == before
        reported = {(name, row_id) for name, row_id, _, _ in mismatches}
        assert ('User', mismatched.id) in reported
        assert ('User', consistent.id) not in reported

    def test_a_mismatched_community_is_reported(self, app, db_session, instance):
        consistent = Community(name='ontopic', title='ontopic', instance_id=instance.id,
                               ap_profile_id='https://good.example/c/ontopic', ap_domain='good.example')
        mismatched = Community(name='offtopic', title='offtopic', instance_id=instance.id,
                               ap_profile_id='https://evil.example/c/offtopic', ap_domain='good.example')
        db_session.add_all([consistent, mismatched])
        db_session.commit()
        before = _counts(db_session)

        mismatches = find_cross_host_actors(db_session)

        assert _counts(db_session) == before
        reported = {(name, row_id) for name, row_id, _, _ in mismatches}
        assert ('Community', mismatched.id) in reported
        assert ('Community', consistent.id) not in reported

    def test_a_mismatched_feed_is_reported(self, app, db_session, instance):
        consistent = Feed(name='goodfeed', title='goodfeed', instance_id=instance.id,
                          ap_profile_id='https://good.example/f/goodfeed', ap_domain='good.example')
        mismatched = Feed(name='evilfeed', title='evilfeed', instance_id=instance.id,
                          ap_profile_id='https://evil.example/f/evilfeed', ap_domain='good.example')
        db_session.add_all([consistent, mismatched])
        db_session.commit()
        before = _counts(db_session)

        mismatches = find_cross_host_actors(db_session)

        assert _counts(db_session) == before
        reported = {(name, row_id) for name, row_id, _, _ in mismatches}
        assert ('Feed', mismatched.id) in reported
        assert ('Feed', consistent.id) not in reported


class TestNullColumnsAreNotReported:
    """A row with either column NULL has nothing to disagree with. An ordinary local user has both NULL."""

    def test_a_local_user_with_both_columns_null_is_not_reported(self, app, db_session, instance):
        local = User(user_name='localonly', email='localonly@example.com', instance_id=instance.id,
                    verified=True)
        db_session.add(local)
        db_session.commit()
        before = _counts(db_session)

        mismatches = find_cross_host_actors(db_session)

        assert _counts(db_session) == before
        reported = {(name, row_id) for name, row_id, _, _ in mismatches}
        assert ('User', local.id) not in reported

    def test_a_row_with_only_ap_domain_null_is_not_reported(self, app, db_session, instance):
        half_null = Community(name='halfnull', title='halfnull', instance_id=instance.id,
                              ap_profile_id='https://good.example/c/halfnull', ap_domain=None)
        db_session.add(half_null)
        db_session.commit()
        before = _counts(db_session)

        mismatches = find_cross_host_actors(db_session)

        assert _counts(db_session) == before
        reported = {(name, row_id) for name, row_id, _, _ in mismatches}
        assert ('Community', half_null.id) not in reported

    def test_a_row_with_only_ap_profile_id_null_is_not_reported(self, app, db_session, instance):
        half_null = Feed(name='onlydomain', title='onlydomain', instance_id=instance.id,
                         ap_profile_id=None, ap_domain='good.example')
        db_session.add(half_null)
        db_session.commit()
        before = _counts(db_session)

        mismatches = find_cross_host_actors(db_session)

        assert _counts(db_session) == before
        reported = {(name, row_id) for name, row_id, _, _ in mismatches}
        assert ('Feed', half_null.id) not in reported


class TestCaseFoldedDomainIsNotReported:
    """Older User rows may hold `ap_domain` with the capitals the peer used, while `ap_profile_id` was always
    lowercased. Such a row is on one host and must not be reported.
    """

    def test_a_domain_differing_only_in_case_is_not_reported(self, app, db_session, instance):
        row = User(user_name='carol', email='carol@example.com', instance_id=instance.id,
                  verified=True, ap_id='carol@good.example',
                  ap_profile_id='https://good.example/u/carol', ap_domain='Good.Example')
        db_session.add(row)
        db_session.commit()
        before = _counts(db_session)

        mismatches = find_cross_host_actors(db_session)

        assert _counts(db_session) == before
        reported = {(name, row_id) for name, row_id, _, _ in mismatches}
        assert ('User', row.id) not in reported


class TestReportedTupleShape:
    """The (model name, row id, ap_profile_id, ap_domain) tuple that the CLI command prints from."""

    def test_the_mismatch_tuple_carries_the_original_column_values(self, app, db_session, instance):
        mismatched = Community(name='offtopic', title='offtopic', instance_id=instance.id,
                               ap_profile_id='https://evil.example/c/offtopic', ap_domain='good.example')
        db_session.add(mismatched)
        db_session.commit()

        mismatches = find_cross_host_actors(db_session)

        assert (
            'Community', mismatched.id, 'https://evil.example/c/offtopic', 'good.example'
        ) in mismatches


class TestUnhostedLocalActors:
    """A local row has no `ap_domain`, so `find_cross_host_actors` skips it. An account made while SERVER_NAME was a
    test address keeps that address after a rename, and peers refuse everything it sends.
    """

    def _user(self, db_session, instance, name, base, **extra):
        user = User(user_name=name, email=f'{name}@example.com', instance_id=instance.id, verified=True,
                    ap_profile_id=f'{base}/u/{name}', ap_public_url=f'{base}/u/{name}',
                    ap_inbox_url=f'{base}/u/{name}/inbox', **extra)
        db_session.add(user)
        db_session.commit()
        return user

    def test_a_local_user_on_a_loopback_address_is_reported_column_by_column(self, app, db_session, instance):
        stale = self._user(db_session, instance, 'bofh', 'https://127.0.0.1:8030')
        fine = self._user(db_session, instance, 'alice', 'https://test.piefed.local')
        before = _counts(db_session)

        found = find_unhosted_local_actors(db_session)

        assert _counts(db_session) == before
        assert [row for row in found if row[1] == stale.id] == [
            ('User', stale.id, 'ap_profile_id', 'https://127.0.0.1:8030/u/bofh'),
            ('User', stale.id, 'ap_public_url', 'https://127.0.0.1:8030/u/bofh'),
            ('User', stale.id, 'ap_inbox_url', 'https://127.0.0.1:8030/u/bofh/inbox')]
        assert not [row for row in found if row[1] == fine.id]

    def test_a_remote_user_is_not_reported(self, app, db_session, instance):
        remote = self._user(db_session, instance, 'carol', 'https://remote.example', ap_id='carol@remote.example')

        assert not [row for row in find_unhosted_local_actors(db_session) if row[1] == remote.id]

    def test_a_local_user_not_yet_set_up_is_not_reported(self, app, db_session, instance):
        """finalize_user_setup sets the URLs. Until then all three are NULL."""
        pending = User(user_name='pending', email='pending@example.com', instance_id=instance.id)
        db_session.add(pending)
        db_session.commit()

        assert not [row for row in find_unhosted_local_actors(db_session) if row[1] == pending.id]

    def test_a_sister_domain_is_ours(self, app, db_session, instance):
        from app.models import SiteDomain
        from app.storefront import clear_domain_cache
        db_session.add(SiteDomain(domain='shop.example', scheme='https'))
        db_session.commit()
        clear_domain_cache()
        try:
            sister = self._user(db_session, instance, 'dave', 'https://shop.example')
            found = find_unhosted_local_actors(db_session)
        finally:
            clear_domain_cache()

        assert not [row for row in found if row[1] == sister.id]

    def test_a_local_community_and_feed_are_checked_too(self, app, db_session, instance):
        community = Community(name='stale', title='stale', instance_id=instance.id,
                              ap_profile_id='https://localhost:5000/c/stale',
                              ap_public_url='https://test.piefed.local/c/stale')
        feed = Feed(name='stalefeed', title='stalefeed', instance_id=instance.id,
                    ap_profile_id='https://test.piefed.local/f/stalefeed',
                    ap_inbox_url='https://10.0.0.5/f/stalefeed/inbox')
        db_session.add_all([community, feed])
        db_session.commit()

        found = find_unhosted_local_actors(db_session)

        assert ('Community', community.id, 'ap_profile_id', 'https://localhost:5000/c/stale') in found
        assert ('Feed', feed.id, 'ap_inbox_url', 'https://10.0.0.5/f/stalefeed/inbox') in found
        assert not [row for row in found if row[:3] in (('Community', community.id, 'ap_public_url'),
                                                        ('Feed', feed.id, 'ap_profile_id'))]
