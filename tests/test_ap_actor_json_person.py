"""actor_json_to_model's guards that run before the type dispatch, and its user branch (`Person`, `Service`,
`Application`).

The `Group` and `Feed` branches are covered in their own files. Documents come from peer_actor_json, whose
baseline holds only the keys this branch needs; every optional key is opted into by name. Most tests create the
peer's Instance with peer_instance first, because find_instance_id would otherwise fetch the peer's nodeinfo
over HTTP.
"""
from datetime import datetime

import re
import pytest

from app import db
from app.activitypub import util as activitypub_util
from app.activitypub.util import actor_json_to_model
from app.models import Community, File, Relay, User, UserExtraField, utcnow
from app.relays import RELAY_ACCEPTED, STYLE_MASTODON
from app.utils import set_setting
from tests.factories import make_user, peer_actor_json, peer_instance

PEER = 'peer.example'


class TestTypeGuard:
    """Akkoma has been seen serving an actor document with no type at all."""

    def test_document_without_a_type_returns_none(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='notype', omit=('type',))
        assert actor_json_to_model(document, 'notype', PEER) is None
        assert db.session.query(User).count() == 0

    def test_document_with_a_type_is_not_rejected_by_this_guard(self, app, db_session):
        peer_instance(PEER)
        result = actor_json_to_model(peer_actor_json(name='hastype'), 'hastype', PEER)
        assert isinstance(result, User)


class TestIdHostMatchesServerGuard:
    """An actor document is refused unless its id is on the server it was looked up at. Otherwise a cooperating
    peer could have a row stored whose ap_profile_id names a third host.

    Both sides go through host_of, since `server` is an authority that may carry a port.
    """

    def test_id_on_a_different_host_is_rejected(self, app, db_session):
        peer_instance('good.example')
        document = peer_actor_json(name='alice', server='good.example',
                                   fields={'id': 'https://other.example/u/alice'})
        assert actor_json_to_model(document, 'alice', 'good.example') is None
        assert db.session.query(User).count() == 0

    def test_id_on_the_real_host_is_accepted(self, app, db_session):
        peer_instance('good.example')
        document = peer_actor_json(name='alice', server='good.example')
        user = actor_json_to_model(document, 'alice', 'good.example')
        assert user.ap_profile_id == 'https://good.example/u/alice'
        assert user.ap_domain == 'good.example'

    def test_suffix_extended_host_is_rejected(self, app, db_session):
        """'good.example' is a substring of this host, which belongs to attacker.net."""
        peer_instance('good.example')
        document = peer_actor_json(
            name='alice', server='good.example',
            fields={'id': 'https://good.example.attacker.net/u/alice'})
        assert actor_json_to_model(document, 'alice', 'good.example') is None
        assert db.session.query(User).count() == 0

    def test_upper_cased_host_in_the_id_is_accepted(self, app, db_session):
        """Hosts are case-insensitive. ap_public_url keeps the id as published; ap_profile_id is lowercased."""
        peer_instance('good.example')
        document = peer_actor_json(name='alice', server='good.example',
                                   fields={'id': 'https://GOOD.EXAMPLE/u/alice'})
        user = actor_json_to_model(document, 'alice', 'good.example')
        assert user is not None
        assert user.ap_public_url == 'https://GOOD.EXAMPLE/u/alice'
        assert user.ap_profile_id == 'https://good.example/u/alice'

    def test_a_mixed_case_server_is_stored_lowercased_in_ap_domain(self, app, db_session):
        """ap_domain must not differ from ap_profile_id's host in case alone."""
        peer_instance('good.example')
        document = peer_actor_json(name='alice', server='good.example')
        user = actor_json_to_model(document, 'alice', 'Good.Example')
        assert user is not None
        assert user.ap_domain == 'good.example'
        assert user.ap_id == 'alice@good.example'

    def test_server_name_only_in_the_query_string_is_rejected(self, app, db_session):
        peer_instance('good.example')
        document = peer_actor_json(
            name='alice', server='good.example',
            fields={'id': 'https://attacker.net/u/x?ref=good.example'})
        assert actor_json_to_model(document, 'alice', 'good.example') is None
        assert db.session.query(User).count() == 0

    def test_server_carrying_a_port_matches_an_id_on_that_port(self, app, db_session):
        """Fails if the '//' prefix is dropped (`server` would parse as a path) or if only one side loses its
        port.
        """
        peer_instance('peer.example:8443')
        document = peer_actor_json(name='alice', server='peer.example:8443')
        user = actor_json_to_model(document, 'alice', 'peer.example:8443')
        assert user is not None
        assert user.ap_public_url == 'https://peer.example:8443/u/alice'


class TestTwoFailedParsesDoNotSatisfyTheGate:
    """host_of gives '' for what urlparse refuses, and two empty strings must not count as the same host.

    httpx accepts some urls that urlparse refuses: for 'https://[@banned.example/u/alice' it strips the
    userinfo and fetches banned.example. validate_remote_actor refuses these first; this guard covers a
    caller that skips it.
    """

    def test_an_unparseable_server_refuses_rather_than_matching_anything(self, app, db_session):
        """The control for the next test: a well-formed id differs from '' anyway."""
        peer_instance('good.example')
        document = peer_actor_json(name='alice', server='good.example',
                                   fields={'id': 'https://attacker.net/u/alice'})

        assert actor_json_to_model(document, 'alice', '') is None
        assert db.session.query(User).count() == 0

    def test_an_unparseable_id_and_an_unparseable_server_do_not_match(self, app, db_session):
        peer_instance('good.example')
        document = peer_actor_json(name='alice', server='good.example',
                                   fields={'id': 'https://[@attacker.net/u/alice'})

        assert actor_json_to_model(document, 'alice', '') is None
        assert db.session.query(User).count() == 0

    def test_an_unparseable_id_is_refused_even_when_the_server_is_good(self, app, db_session):
        """Fails if the guard refuses only an empty server."""
        peer_instance('good.example')
        document = peer_actor_json(name='alice', server='good.example',
                                   fields={'id': 'https://[@good.example/u/alice'})

        assert actor_json_to_model(document, 'alice', 'good.example') is None
        assert db.session.query(User).count() == 0


class TestPersonAndService:
    """Which documents become a User, and that a stored actor is returned instead of duplicated."""

    def test_person_document_creates_a_user_that_is_not_a_bot(self, app, db_session):
        peer_instance(PEER)
        user = actor_json_to_model(peer_actor_json(name='alice'), 'alice', PEER)
        assert isinstance(user, User)
        assert user.user_name == 'alice'
        assert user.bot is False
        assert re.fullmatch(rf'alice_\w{{5}}@{re.escape(PEER)}', user.email)  # the suffix makes it unique
        assert user.ap_preferred_username == 'alice'

    def test_service_document_creates_a_bot_user(self, app, db_session):
        peer_instance(PEER)
        user = actor_json_to_model(peer_actor_json('Service', name='botty'), 'botty', PEER)
        assert isinstance(user, User)
        assert user.bot is True

    def test_group_document_is_not_handled_here(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json('Group', name='memes')
        result = actor_json_to_model(document, '!memes', PEER)
        assert isinstance(result, Community)
        assert result.name == 'memes'
        assert db.session.query(User).count() == 0

    def test_feed_document_is_not_handled_here(self, app, db_session, site):
        """`sensitive` with nsfw off makes the Feed branch return None before it fetches the owners over HTTP."""
        peer_instance(PEER)
        document = peer_actor_json('Feed', name='news', fields={'sensitive': True})
        result = actor_json_to_model(document, '~news', PEER)
        assert result is None
        assert db.session.query(User).count() == 0

    def test_existing_user_is_returned_without_creating_a_second(self, app, db_session):
        """Without the early return, the insert would collide on the unique ap_profile_id."""
        instance = peer_instance(PEER)
        existing = make_user(instance, 'alice')
        document = peer_actor_json(name='alice',
                                   fields={'id': existing.ap_profile_id})
        result = actor_json_to_model(document, 'alice', PEER)
        assert result.id == existing.id
        assert db.session.query(User).count() == 1

    def test_lookup_of_an_existing_user_lowercases_the_id(self, app, db_session):
        """Only the path varies in case; test_upper_cased_host_in_the_id_is_accepted covers the host."""
        instance = peer_instance(PEER)
        existing = make_user(instance, 'alice')
        document = peer_actor_json(name='alice',
                                   fields={'id': f'https://{PEER}/users/ALICE'})
        result = actor_json_to_model(document, 'alice', PEER)
        assert result.id == existing.id
        assert db.session.query(User).count() == 1



class TestApplication:
    """An `Application` actor is a bot account: some sites publish their RSS bots so, and relays deliver their
    posts.

    Instance actors and relays are Applications too, and stay non-users: the actor at the domain root
    (Lemmy's site), one whose preferredUsername is its own domain (Mastodon's and PieFed's /actor), and a
    relay this instance subscribes to.
    """

    def test_an_application_bot_creates_a_bot_user(self, app, db_session):
        peer_instance(PEER)
        user = actor_json_to_model(peer_actor_json('Application', name='bbc_news'), 'bbc_news', PEER)
        assert isinstance(user, User)
        assert user.user_name == 'bbc_news' and user.bot is True

    @pytest.mark.parametrize('fields', [
        {'id': f'https://{PEER}/actor', 'preferredUsername': PEER},
        {'id': f'https://{PEER}/actor', 'preferredUsername': PEER.upper()},
        {'id': f'https://{PEER}/', 'preferredUsername': 'lemmy'},
        {'id': f'https://{PEER}', 'preferredUsername': 'lemmy'},
    ], ids=['domain-name', 'domain-name-upper', 'root', 'root-no-slash'])
    def test_an_instance_actor_is_not_a_user(self, app, db_session, fields):
        peer_instance(PEER)
        assert actor_json_to_model(peer_actor_json('Application', fields=fields), 'x', PEER) is None
        assert db.session.query(User).count() == 0

    def test_a_subscribed_relay_is_not_a_user(self, app, db_session):
        peer_instance(PEER)
        db.session.add(Relay(url=f'https://{PEER}/inbox', style=STYLE_MASTODON, inbox_url=f'https://{PEER}/inbox',
                             actor_id=f'https://{PEER}/actor', state=RELAY_ACCEPTED,
                             follow_activity_id='https://test.piefed.local/activities/relay-follow/x'))
        db.session.commit()
        document = peer_actor_json('Application', fields={'id': f'https://{PEER}/actor', 'preferredUsername': 'relay'})
        assert actor_json_to_model(document, 'relay', PEER) is None
        assert db.session.query(User).count() == 0

    @pytest.mark.parametrize('document', [['Application'], 'Application', None])
    def test_a_body_that_is_not_an_object_is_not_a_user_actor(self, app, db_session, document):
        assert activitypub_util.is_user_actor(document) is False

    def test_an_application_whose_id_is_not_a_string_is_not_taken_for_a_server(self, app, db_session):
        document = {'type': 'Application', 'id': ['https://peer.example/'], 'preferredUsername': PEER}
        assert activitypub_util.is_instance_or_relay_actor(document) is False

class TestConcurrentInsert:
    """A second writer commits the same ap_profile_id after this call's lookup and before its insert, and the
    stored row is returned.

    `find_instance_id` runs in that window, so the test wraps it to commit the rival row first. The collision
    is then a real Postgres unique violation. The rival's title is not in the peer's document, which shows
    whose row came back.
    """

    def test_a_rival_commit_during_the_call_returns_the_row_that_won(
            self, app, db_session, monkeypatch):
        instance = peer_instance(PEER)
        document = peer_actor_json(name='alice')
        real_find_instance_id = activitypub_util.find_instance_id

        def commit_the_rival_row_first(server, **kwargs):
            instance_id = real_find_instance_id(server, **kwargs)
            rival = make_user(instance, 'alice')
            rival.ap_profile_id = document['id'].lower()
            rival.title = 'the row that won'
            db.session.commit()
            return instance_id

        monkeypatch.setattr(activitypub_util, 'find_instance_id',
                            commit_the_rival_row_first)
        result = actor_json_to_model(document, 'alice', PEER)

        assert result is not None
        assert result.title == 'the row that won'
        assert result.ap_profile_id == document['id'].lower()
        assert db.session.query(User).count() == 1


class TestRequiredFieldsMissing:
    """A document without a usable name or public key is refused with None and leaves no User row."""

    def test_missing_preferred_username_returns_none(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', omit=('preferredUsername',))
        assert actor_json_to_model(document, 'alice', PEER) is None
        assert db.session.query(User).count() == 0

    def test_missing_public_key_returns_none(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', omit=('publicKey',))
        assert actor_json_to_model(document, 'alice', PEER) is None
        assert db.session.query(User).count() == 0

    def test_public_key_without_a_pem_returns_none(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'publicKey': {'id': 'x'}})
        assert actor_json_to_model(document, 'alice', PEER) is None
        assert db.session.query(User).count() == 0


class TestScalarOptionalFields:
    """The scalar optional fields of the User() call, each present and absent."""

    def test_every_scalar_optional_present_is_copied(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={
            'name': '  Alice Liddell  ',
            'matrixUserId': '@alice:matrix.example',
            'indexable': False,
            'discoverable': False,
            'published': '2024-01-02T03:04:05Z',
            'followers': f'https://{PEER}/u/alice/followers',
            'manuallyApprovesFollowers': True,
            'acceptPrivateMessages': 1,
            'endpoints': {'sharedInbox': f'https://{PEER}/inbox'},
        })
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.title == 'Alice Liddell'
        assert user.matrix_user_id == '@alice:matrix.example'
        assert user.indexable is False
        assert user.searchable is False
        assert user.created == datetime(2024, 1, 2, 3, 4, 5)
        assert user.ap_followers_url == f'https://{PEER}/u/alice/followers'
        assert user.ap_manually_approves_followers is True
        assert user.accept_private_messages == 1
        assert user.ap_inbox_url == f'https://{PEER}/inbox'

    def test_every_scalar_optional_absent_takes_its_default(self, app, db_session):
        peer_instance(PEER)
        before = utcnow()
        user = actor_json_to_model(peer_actor_json(name='alice'), 'alice', PEER)
        assert user.title is None
        assert user.matrix_user_id == ''
        assert user.indexable is True
        assert user.searchable is True
        # Bounded by now, because `is not None` would also accept a peer's timestamp.
        assert user.created > before
        assert user.created <= utcnow()
        assert user.ap_followers_url is None
        assert user.ap_manually_approves_followers is False
        assert user.accept_private_messages == 3
        assert user.ap_inbox_url == ''


class TestWhitespaceInThePeersNames:
    """Names come from free text a remote user types, so padding is stripped."""

    def test_a_padded_preferred_username_is_stripped_into_the_user_name_column(self, app, db_session):
        """Both name columns are filled from the one validated name."""
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'preferredUsername': ' alice '})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.user_name == 'alice'
        assert db.session.query(User).one().user_name == 'alice'
        assert user.ap_preferred_username == 'alice', \
            'both columns come from one validated name (D1372)'

    def test_present_but_empty_name_falls_back_to_no_title(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'name': ''})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.title is None


class TestInboxResolution:
    """`endpoints.sharedInbox` wins, then the actor's own `inbox`, then an empty string."""

    def test_shared_inbox_wins_when_endpoints_present(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={
            'endpoints': {'sharedInbox': f'https://{PEER}/inbox'},
            'inbox': f'https://{PEER}/u/alice/inbox',
        })
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.ap_inbox_url == f'https://{PEER}/inbox'

    def test_inbox_used_when_endpoints_absent(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice',
                                   fields={'inbox': f'https://{PEER}/u/alice/inbox'})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.ap_inbox_url == f'https://{PEER}/u/alice/inbox'

    def test_empty_string_when_neither_present(self, app, db_session):
        peer_instance(PEER)
        user = actor_json_to_model(peer_actor_json(name='alice'), 'alice', PEER)
        assert user.ap_inbox_url == ''


class TestSummaryAndSource:
    """The bio comes from `summary`: HTML is allowlisted and bare text (PeerTube) is wrapped in a paragraph. A
    markdown `source` replaces it.
    """

    def test_html_summary_is_allowlisted_not_wrapped(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice',
                                   fields={'summary': '<p>hello <script>x</script></p>'})
        user = actor_json_to_model(document, 'alice', PEER)
        assert '<script>' not in user.about_html
        assert 'hello' in user.about_html
        assert user.about_html.startswith('<p>')

    def test_plain_text_summary_is_wrapped_in_a_paragraph(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'summary': 'just words'})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.about_html.strip().startswith('<p>')
        assert 'just words' in user.about_html

    def test_null_summary_is_not_wrapped(self, app, db_session):
        """Several peers send a null summary; wrapping it would store '<p>None</p>'."""
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'summary': None})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.about_html == ''
        assert user.about == ''

    def test_absent_summary_gives_an_empty_about(self, app, db_session):
        peer_instance(PEER)
        user = actor_json_to_model(peer_actor_json(name='alice'), 'alice', PEER)
        assert user.about_html == ''
        assert user.about == ''

    def test_markdown_source_overwrites_the_html_derived_about(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={
            'summary': '<p>from html</p>',
            'source': {'mediaType': 'text/markdown', 'content': '**from markdown**'},
        })
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.about == '**from markdown**'
        assert '<strong>from markdown</strong>' in user.about_html

    def test_source_with_another_media_type_leaves_about_from_the_html(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={
            'summary': '<p>from html</p>',
            'source': {'mediaType': 'text/html', 'content': '**from markdown**'},
        })
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.about.strip() == 'from html'


class TestDeletedTitle:
    """A display name of '[deleted]', in any case, is stored as empty."""

    def test_deleted_display_name_is_blanked(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'name': ' [Deleted] '})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.title == ''

    def test_an_ordinary_display_name_is_kept(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'name': 'Alice'})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.title == 'Alice'


class TestIcon:
    """The avatar is read from a dict, a list (its last entry, conventionally the largest) or a bare url string."""

    def test_icon_as_a_dict(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice',
                                   fields={'icon': {'url': f'https://{PEER}/a.png'}})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.avatar_id is not None
        assert db.session.get(File, user.avatar_id).source_url == f'https://{PEER}/a.png'

    def test_icon_as_a_list_takes_the_last_entry(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'icon': [
            {'url': f'https://{PEER}/small.png'},
            {'url': f'https://{PEER}/large.png'},
        ]})
        user = actor_json_to_model(document, 'alice', PEER)
        assert db.session.get(File, user.avatar_id).source_url == f'https://{PEER}/large.png'

    def test_icon_as_a_bare_string(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'icon': f'https://{PEER}/a.png'})
        user = actor_json_to_model(document, 'alice', PEER)
        assert db.session.get(File, user.avatar_id).source_url == f'https://{PEER}/a.png'

    def test_icon_of_an_unrecognised_shape_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'icon': {'mediaType': 'image/png'}})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.avatar_id is None
        assert db.session.query(File).count() == 0

    def test_null_icon_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'icon': None})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.avatar_id is None

    def test_absent_icon_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        user = actor_json_to_model(peer_actor_json(name='alice'), 'alice', PEER)
        assert user.avatar_id is None
        assert db.session.query(File).count() == 0


class TestImage:
    """The cover is read from the same shapes as the icon, except that a list (sent by bridgy-fed) gives its
    first entry.
    """

    def test_image_as_a_dict(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice',
                                   fields={'image': {'url': f'https://{PEER}/c.png'}})
        user = actor_json_to_model(document, 'alice', PEER)
        assert db.session.get(File, user.cover_id).source_url == f'https://{PEER}/c.png'

    def test_image_as_a_list_takes_the_first_entry(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'image': [
            {'url': f'https://{PEER}/first.png'},
            {'url': f'https://{PEER}/second.png'},
        ]})
        user = actor_json_to_model(document, 'alice', PEER)
        assert db.session.get(File, user.cover_id).source_url == f'https://{PEER}/first.png'

    def test_empty_image_list_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'image': []})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.cover_id is None

    def test_null_image_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'image': None})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.cover_id is None

    def test_absent_image_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        user = actor_json_to_model(peer_actor_json(name='alice'), 'alice', PEER)
        assert user.cover_id is None


class TestPropertyValueAttachments:
    """Each PropertyValue attachment becomes one UserExtraField."""

    def test_property_value_becomes_an_extra_field(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'attachment': [
            {'type': 'PropertyValue', 'name': '  Website  ', 'value': '  example.org  '},
        ]})
        user = actor_json_to_model(document, 'alice', PEER)
        rows = db.session.query(UserExtraField).filter_by(user_id=user.id).all()
        assert len(rows) == 1
        assert rows[0].label == 'Website'
        assert rows[0].text == 'example.org'

    def test_anchor_valued_field_is_reduced_to_its_href(self, app, db_session):
        """mastodon_extra_field_link takes the first anchor's href."""
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'attachment': [
            {'type': 'PropertyValue', 'name': 'Website',
             'value': '<a href="https://example.org/alice" rel="me">example.org</a>'},
        ]})
        user = actor_json_to_model(document, 'alice', PEER)
        rows = db.session.query(UserExtraField).filter_by(user_id=user.id).all()
        assert rows[0].text == 'https://example.org/alice'

    def test_non_property_value_attachments_are_skipped(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={'attachment': [
            {'type': 'Image', 'url': f'https://{PEER}/banner.png'},
            {'type': 'PropertyValue', 'name': 'Pronouns', 'value': 'she/her'},
        ]})
        user = actor_json_to_model(document, 'alice', PEER)
        rows = db.session.query(UserExtraField).filter_by(user_id=user.id).all()
        assert len(rows) == 1
        assert rows[0].label == 'Pronouns'

    def test_attachment_that_is_not_a_list_is_ignored(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json(name='alice', fields={
            'attachment': {'type': 'PropertyValue', 'name': 'Website', 'value': 'example.org'}})
        actor_json_to_model(document, 'alice', PEER)
        assert db.session.query(UserExtraField).count() == 0

    def test_absent_attachment_leaves_no_extra_fields(self, app, db_session):
        peer_instance(PEER)
        actor_json_to_model(peer_actor_json(name='alice'), 'alice', PEER)
        assert db.session.query(UserExtraField).count() == 0


class TestRemoteImageCaching:
    """Avatar and cover are resized only when `cache_remote_images_locally` is on.

    Celery is eager here, so the resize fetches the source url. http_mock fails the test if that fetch never
    happens; the 404 stops the task before it writes files. With the setting off, the missing fetch cannot be
    seen, because the task swallows the harness's block, so that test checks only the rows.
    """

    def test_avatar_is_sent_for_resizing_when_caching_is_on(self, app, db_session, http_mock):
        peer_instance(PEER)
        http_mock.get(f'https://{PEER}/a.png').respond(404)
        document = peer_actor_json(name='alice',
                                   fields={'icon': {'url': f'https://{PEER}/a.png'}})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.avatar_id is not None

    def test_cover_is_sent_for_resizing_when_caching_is_on(self, app, db_session, http_mock):
        peer_instance(PEER)
        http_mock.get(f'https://{PEER}/c.png').respond(404)
        document = peer_actor_json(name='alice',
                                   fields={'image': {'url': f'https://{PEER}/c.png'}})
        user = actor_json_to_model(document, 'alice', PEER)
        assert user.cover_id is not None

    def test_images_are_still_recorded_when_caching_is_off(self, app, db_session):
        peer_instance(PEER)
        set_setting('cache_remote_images_locally', False)
        document = peer_actor_json(name='alice', fields={
            'icon': {'url': f'https://{PEER}/a.png'},
            'image': {'url': f'https://{PEER}/c.png'},
        })
        user = actor_json_to_model(document, 'alice', PEER)
        assert db.session.get(File, user.avatar_id).source_url == f'https://{PEER}/a.png'
        assert db.session.get(File, user.cover_id).source_url == f'https://{PEER}/c.png'
